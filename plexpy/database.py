# This file is part of Tautulli.
#
#  Tautulli is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Tautulli is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Tautulli.  If not, see <http://www.gnu.org/licenses/>.

import asyncio
import os
import sqlite3
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import copy_context
from functools import partial

from anyio import to_thread

import plexpy
from plexpy import helpers
from plexpy import logger
from plexpy.executor import WorkAdmission, wait_for_completion


FILENAME = "tautulli.db"
_INTERACTIVE_WORKERS = 4
_BACKGROUND_WORKERS = 1
_PENDING_OPERATIONS = 128


class DatabaseWork:
    """Run complete SQLite operations on workers reserved for database work."""

    def __init__(self):
        self._interactive = ThreadPoolExecutor(_INTERACTIVE_WORKERS, thread_name_prefix="SQLite request")
        self._background = ThreadPoolExecutor(_BACKGROUND_WORKERS, thread_name_prefix="SQLite background")
        self._interactive_slots = asyncio.Semaphore(_INTERACTIVE_WORKERS)
        self._background_slots = asyncio.Semaphore(_BACKGROUND_WORKERS)
        self._interactive_admission = WorkAdmission(_INTERACTIVE_WORKERS + _PENDING_OPERATIONS)
        self._background_admission = WorkAdmission(_BACKGROUND_WORKERS + _PENDING_OPERATIONS)
        self._closing = False

    async def run(self, operation, /, *args, **kwargs):
        """Run an operation, returning only materialized results."""
        with self._interactive_admission.admit():
            return await self._run(self._interactive, self._interactive_slots, operation, *args, **kwargs)

    async def run_background(self, operation, /, *args, **kwargs):
        """Run an operation using the background work budget."""
        with self._background_admission.admit():
            return await self._run(self._background, self._background_slots, operation, *args, **kwargs)

    async def _run(self, executor, slots, operation, /, *args, **kwargs):
        async with slots:
            if self._closing:
                raise RuntimeError("Database workers are shutting down")
            operation = partial(copy_context().run, operation, *args, **kwargs)
            future = asyncio.get_running_loop().run_in_executor(executor, operation)
            # Release the slot only after the operation commits or rolls back.
            return await wait_for_completion(future)

    async def aclose(self):
        # Reject admission before joining the workers so queued callers
        # cannot submit new transactions during shutdown.
        self._closing = True
        # A saturated loop executor must not prevent releasing the separate
        # database pools. AnyIO acquires a worker before handing off the join.
        await wait_for_completion(asyncio.create_task(to_thread.run_sync(self._shutdown)))

    def _shutdown(self):
        self._interactive.shutdown()
        self._background.shutdown()

# Serializes database writes within the process. Reads run lock-free:
# the default WAL journal mode supports concurrent readers alongside a
# single writer, and other journal modes fall back to SQLite's busy
# timeout for read/write contention. Re-entrant so that a write to a
# second database file inside a transaction() block cannot self-deadlock.
db_lock = threading.RLock()

# Per-thread persistent connections keyed by database filename, plus the
# connection of the explicit transaction currently open on the thread
_thread_connections = threading.local()

# Lock-free reads are only safe with WAL's snapshot isolation; other
# journal modes serialize readers behind the write lock like before.
# Resolved once (changing the journal mode requires a restart anyway).
_reads_lock_free = None


def _use_lock_free_reads():
    global _reads_lock_free
    if _reads_lock_free is None:
        _reads_lock_free = str(plexpy.CONFIG.JOURNAL_MODE).upper() == 'WAL'
    return _reads_lock_free

IS_IMPORTING = False

# Bumped whenever session_history contents change, so expensive history
# aggregates can be cached until the next write. A lost concurrent bump
# costs at most one extra recompute.
history_version = 0


def bump_history_version():
    global history_version
    history_version += 1


def get_connection(filename):
    """Return this thread's persistent connection to the database file.

    SQLite connections cannot be shared across threads, and opening a new
    connection per operation discards the page cache and re-runs the
    setup PRAGMAs for every statement. Each thread keeps one long-lived
    connection per database file instead; it is closed when the thread
    exits. Workers may outlive individual operations, so use a short-lived
    connection for one-off temporary database files.
    """
    connections = getattr(_thread_connections, 'connections', None)
    if connections is None:
        connections = {}
        _thread_connections.connections = connections

    connection = connections.get(filename)
    if connection is None:
        connection = sqlite3.connect(filename, timeout=20)
        try:
            # Set database synchronous mode (default NORMAL)
            connection.execute("PRAGMA synchronous = %s" % plexpy.CONFIG.SYNCHRONOUS_MODE)
            # Set database journal mode (default WAL)
            connection.execute("PRAGMA journal_mode = %s" % plexpy.CONFIG.JOURNAL_MODE)
            # Set database cache size (default 32MB)
            connection.execute("PRAGMA cache_size = -%s" % (get_cache_size() * 1024))
        except Exception:
            # A transient failure here (a full disk fails the first PRAGMA)
            # must not leak the half-open connection; the caller retries
            # and gets a fresh one
            connection.close()
            raise
        connection.row_factory = dict_factory
        connections[filename] = connection

    return connection


def set_is_importing(value):
    global IS_IMPORTING
    IS_IMPORTING = value


def validate_database(database=None):
    try:
        connection = sqlite3.connect(database, timeout=20)
    except (sqlite3.OperationalError, sqlite3.DatabaseError, ValueError) as e:
        logger.error("Tautulli Database :: Invalid database specified: %s", e)
        return 'Invalid database specified'
    except Exception as e:
        logger.exception("Tautulli Database :: Uncaught exception: %s", e)
        return 'Uncaught exception'

    try:
        with closing(connection):
            connection.execute("SELECT started from session_history")
    except (sqlite3.OperationalError, sqlite3.DatabaseError, ValueError) as e:
        logger.error("Tautulli Database :: Invalid database specified: %s", e)
        return 'Invalid database specified'
    except Exception as e:
        logger.exception("Tautulli Database :: Uncaught exception: %s", e)
        return 'Uncaught exception'

    return 'success'


def import_tautulli_db(database=None, method=None, backup=False):
    if IS_IMPORTING:
        logger.warn("Tautulli Database :: Another Tautulli database is currently being imported. "
                    "Please wait until it is complete before importing another database.")
        return False

    db_validate = validate_database(database=database)
    if not db_validate == 'success':
        logger.error("Tautulli Database :: Failed to import Tautulli database: %s", db_validate)
        return False

    if method not in ('merge', 'overwrite'):
        logger.error("Tautulli Database :: Failed to import Tautulli database: invalid import method '%s'", method)
        return False

    if backup:
        # Make a backup of the current database first
        logger.info("Tautulli Database :: Creating a database backup before importing.")
        if not make_backup():
            logger.error("Tautulli Database :: Failed to import Tautulli database: failed to create database backup")
            return False

    logger.info("Tautulli Database :: Importing Tautulli database '%s' with import method '%s'...", database, method)
    set_is_importing(True)
    try:
        _import_tautulli_db_rows(database, method)
    finally:
        set_is_importing(False)


def _import_tautulli_db_rows(database, method):
    db = MonitorDatabase()
    connection = db.connection
    with db_lock:
        connection.execute("ATTACH ? AS import_db", [database])
        try:
            with db.transaction():
                _copy_imported_rows(db, method)
        finally:
            # The database worker and connection outlive this import. Detach
            # only after transaction commit or rollback, even on failure.
            connection.execute("DETACH import_db")

    optimize_db()

    bump_history_version()
    logger.info("Tautulli Database :: Tautulli database import complete.")

    logger.info("Tautulli Database :: Deleting cached database: %s", database)
    os.remove(database)


def _copy_imported_rows(db, method):
    try:
        version_info = db.select_single("SELECT * FROM import_db.version_info WHERE key = 'version'")
        import_db_version = version_info['value']
    except (sqlite3.OperationalError, KeyError):
        import_db_version = 'v2.6.10'

    logger.info("Tautulli Database :: Import Tautulli database version: %s", import_db_version)
    import_db_version = helpers.version_to_tuple(import_db_version)

    # Get the current number of used ids in the session_history table
    session_history_seq = db.select_single("SELECT seq FROM sqlite_sequence WHERE name = 'session_history'")
    session_history_rows = session_history_seq.get('seq', 0)

    session_history_tables = ('session_history', 'session_history_metadata', 'session_history_media_info')

    if method == 'merge':
        logger.info("Tautulli Database :: Creating temporary database tables to re-index grouped session history.")
        for table_name in session_history_tables:
            db.action("CREATE TABLE {table}_copy AS SELECT * FROM import_db.{table}".format(table=table_name))
            db.action("UPDATE {table}_copy SET id = id + ?".format(table=table_name),
                      [session_history_rows])
            if table_name == 'session_history':
                db.action("UPDATE {table}_copy SET reference_id = reference_id + ?".format(table=table_name),
                          [session_history_rows])

    if method == 'merge':
        from_db_name = 'main'
        copy = '_copy'
    else:
        from_db_name = 'import_db'
        copy = ''

    # Migrate section_id from session_history_metadata to session_history
    if import_db_version < helpers.version_to_tuple('v2.7.0'):
        db.action("ALTER TABLE {from_db}.session_history{copy} "
                  "ADD COLUMN section_id INTEGER".format(from_db=from_db_name,
                                                         copy=copy))
        db.action("UPDATE {from_db}.session_history{copy} SET section_id = ("
                  "SELECT section_id FROM {from_db}.session_history_metadata{copy} "
                  "WHERE {from_db}.session_history_metadata{copy}.id = "
                  "{from_db}.session_history{copy}.id)".format(from_db=from_db_name,
                                                               copy=copy))

    # Migrate live and transcode_decision to session_history. An import
    # carries over only the columns it already has, so without this the
    # imported history reads as not live and matches no decision filter.
    import_history_columns = [
        c['name'] for c in
        db.select("PRAGMA {from_db}.table_info(session_history{copy})".format(from_db=from_db_name,
                                                                             copy=copy))
    ]
    for column, definition, from_table in (
            ('live', 'INTEGER DEFAULT 0', 'session_history_metadata'),
            ('transcode_decision', 'TEXT', 'session_history_media_info')):
        if column in import_history_columns:
            continue
        db.action("ALTER TABLE {from_db}.session_history{copy} "
                  "ADD COLUMN {column} {definition}".format(from_db=from_db_name, copy=copy,
                                                            column=column, definition=definition))
        db.action("UPDATE {from_db}.session_history{copy} SET {column} = ("
                  "SELECT {column} FROM {from_db}.{from_table}{copy} "
                  "WHERE {from_db}.{from_table}{copy}.id = "
                  "{from_db}.session_history{copy}.id)".format(from_db=from_db_name, copy=copy,
                                                               column=column, from_table=from_table))

    # Keep track of all table columns so that duplicates can be removed after importing
    table_columns = {}

    tables = db.select("SELECT name FROM import_db.sqlite_master "
                       "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                       "ORDER BY name")
    for table in tables:
        table_name = table['name']
        if table_name == 'sessions' or table_name == 'version_info':
            # Skip temporary sessions table
            continue

        current_table = db.select("PRAGMA main.table_info({table})".format(table=table_name))
        if not current_table:
            # Skip table does not exits
            continue

        logger.info("Tautulli Database :: Importing database table '%s'.", table_name)

        if method == 'overwrite':
            # Clear the table and reset the autoincrement ids
            db.action("DELETE FROM {table}".format(table=table_name))
            db.action("DELETE FROM sqlite_sequence WHERE name = ?", [table_name])

        if method == 'merge' and table_name in session_history_tables:
            from_db_name = 'main'
            from_table_name = table_name + '_copy'
        else:
            from_db_name = 'import_db'
            from_table_name = table_name

        # Get the list of columns to import
        current_columns = [c['name'] for c in current_table]
        import_table = db.select("PRAGMA {from_db}.table_info({from_table})".format(from_db=from_db_name,
                                                                                    from_table=from_table_name))

        if method == 'merge' and table_name not in session_history_tables:
            import_columns = [c['name'] for c in import_table if c['name'] in current_columns and not c['pk']]
        else:
            import_columns = [c['name'] for c in import_table if c['name'] in current_columns]

        table_columns[table_name] = import_columns
        insert_columns = ', '.join(import_columns)

        # Insert the data with ignore instead of replace to be safe
        db.action("INSERT OR IGNORE INTO {table} ({columns}) "
                  "SELECT {columns} FROM {from_db}.{from_table}".format(table=table_name,
                                                                        columns=insert_columns,
                                                                        from_db=from_db_name,
                                                                        from_table=from_table_name))

    if method == 'merge':
        for table_name, columns in sorted(table_columns.items()):
            duplicate_columns = ', '.join([c for c in columns if c not in ('id', 'reference_id')])
            logger.info("Tautulli Database :: Removing duplicate rows from database table '%s'.", table_name)
            if table_name in session_history_tables[1:]:
                db.action("DELETE FROM {table} WHERE id NOT IN "
                          "(SELECT id FROM session_history)".format(table=table_name))
            else:
                db.action("DELETE FROM {table} WHERE id NOT IN "
                          "(SELECT MIN(id) FROM {table} GROUP BY {columns})".format(table=table_name,
                                                                                    columns=duplicate_columns))

        logger.info("Tautulli Database :: Deleting temporary database tables.")
        for table_name in session_history_tables:
            db.action("DROP TABLE {table}_copy".format(table=table_name))


def integrity_check():
    monitor_db = MonitorDatabase()
    result = monitor_db.select_single("PRAGMA integrity_check")
    return result


# Cached quick check for the status endpoint: monitoring tools poll it,
# and a whole-database scan takes ~15 s on a multi-GB file
_quick_check_cache = {'expiry': 0.0, 'result': None}
_QUICK_CHECK_CACHE_TTL = 30  # seconds


def quick_check_cached():
    """Run a bounded database check outside the write lock.

    Uses its own short-lived connection so neither readers nor writers
    are blocked while the file is scanned, and caches the result
    briefly so polling cannot stack scans.
    """
    now = time.time()
    if _quick_check_cache['result'] is not None and now < _quick_check_cache['expiry']:
        return _quick_check_cache['result']

    connection = sqlite3.connect(db_filename(), timeout=20)
    try:
        connection.row_factory = dict_factory
        result = connection.execute("PRAGMA quick_check(1)").fetchone()
    finally:
        connection.close()

    _quick_check_cache['result'] = result
    _quick_check_cache['expiry'] = now + _QUICK_CHECK_CACHE_TTL
    return result


def quick_check():
    monitor_db = MonitorDatabase()
    result = monitor_db.select_single("PRAGMA quick_check")
    return result


def clear_table(table=None):
    if table:
        monitor_db = MonitorDatabase()

        logger.debug("Tautulli Database :: Clearing database table '%s'." % table)
        try:
            monitor_db.action("DELETE FROM %s" % table)
            return True
        except Exception as e:
            logger.exception("Tautulli Database :: Failed to clear database table '%s': %s." % (table, e))
            return False


def delete_sessions():
    logger.info("Tautulli Database :: Clearing temporary sessions from database.")
    return clear_table('sessions')


def delete_recently_added():
    logger.info("Tautulli Database :: Clearing recently added items from database.")
    return clear_table('recently_added')


def delete_exports():
    logger.info("Tautulli Database :: Clearing exported items from database.")
    return clear_table('exports')


def delete_rows_from_table(table, row_ids):
    if row_ids and isinstance(row_ids, str):
        row_ids = list(map(helpers.cast_to_int, row_ids.split(',')))

    if row_ids:
        logger.info("Tautulli Database :: Deleting row ids %s from %s database table", row_ids, table)

        # SQlite versions prior to 3.32.0 (2020-05-22) have maximum variable limit of 999
        # https://sqlite.org/limits.html
        sqlite_max_variable_number = 999

        monitor_db = MonitorDatabase()
        try:
            for row_ids_group in helpers.chunk(row_ids, sqlite_max_variable_number):
                query = "DELETE FROM " + table + " WHERE id IN (%s) " % ','.join(['?'] * len(row_ids_group))
                monitor_db.action(query, row_ids_group)
        except Exception as e:
            logger.exception("Tautulli Database :: Failed to delete rows from %s database table: %s" % (table, e))
            return False

    return True


def delete_session_history_rows(row_ids=None):
    success = []
    monitor_db = MonitorDatabase()
    with monitor_db.transaction():
        for table in ('session_history', 'session_history_media_info', 'session_history_metadata'):
            success.append(delete_rows_from_table(table=table, row_ids=row_ids))
    # Bump after the commit. A reader that ran before it must not cache the old total as current.
    bump_history_version()
    return all(success)


def _delete_session_history_where(where_column, where_value):
    monitor_db = MonitorDatabase()

    try:
        # Delete the side tables through the main table's id set, then
        # the main table itself — one transaction, without materializing
        # the id list in Python and issuing thousands of chunked DELETEs
        with monitor_db.transaction():
            for table in ('session_history_media_info', 'session_history_metadata'):
                monitor_db.action("DELETE FROM {table} WHERE id IN "
                                  "(SELECT id FROM session_history WHERE {column} = ?)".format(
                                      table=table, column=where_column),
                                  [where_value])
            monitor_db.action("DELETE FROM session_history WHERE {column} = ?".format(column=where_column),
                              [where_value])
        bump_history_version()
        return True
    except Exception as e:
        logger.exception("Tautulli Database :: Failed to delete history for %s %s: %s"
                         % (where_column, where_value, e))
        return False


def delete_user_history(user_id=None):
    if str(user_id).isdigit():
        logger.info("Tautulli Database :: Deleting all history for user_id %s from database." % user_id)
        return _delete_session_history_where('user_id', user_id)


def delete_library_history(section_id=None):
    if str(section_id).isdigit():
        logger.info("Tautulli Database :: Deleting all history for library section_id %s from database." % section_id)
        return _delete_session_history_where('section_id', section_id)


def vacuum():
    monitor_db = MonitorDatabase()

    try:
        freelist_count = monitor_db.select_single("PRAGMA freelist_count").get('freelist_count', 0)
        page_count = monitor_db.select_single("PRAGMA page_count").get('page_count', 0)
        if page_count > 0 and freelist_count / page_count >= 0.20:
            logger.info("Tautulli Database :: Vacuuming database.")
            monitor_db.action("VACUUM")
            logger.info("Tautulli Database :: Vacuum complete.")
    except Exception as e:
        logger.exception("Tautulli Database :: Failed to vacuum database: %s" % e)


def optimize():
    monitor_db = MonitorDatabase()

    logger.info("Tautulli Database :: Optimizing database.")
    try:
        monitor_db.action("PRAGMA analysis_limit=400")
        # The 0x10000 bit makes optimize examine all tables, not just the
        # ones queried on this connection (which is none for a fresh
        # connection); it is ignored by SQLite < 3.46, where the boot-time
        # ANALYZE in dbcheck() covers statistics instead
        monitor_db.action("PRAGMA optimize(0x10002)")
        logger.info("Tautulli Database :: Optimize complete.")
    except Exception as e:
        logger.exception("Tautulli Database :: Failed to optimize database: %s" % e)


def optimize_db():
    vacuum()
    optimize()


def db_filename(filename=None):
    """ Returns the filepath to the db """
    if filename is None:
        return os.path.join(plexpy.DATA_DIR, FILENAME)
    return filename


def make_backup(cleanup=False, scheduler=False):
    """ Makes a backup of db, removes all but the last 5 backups """

    # Check the integrity of the database first
    integrity = (quick_check()['quick_check'] == 'ok')

    corrupt = ''
    if not integrity:
        corrupt = '.corrupt'
        logger.error("Tautulli Database :: Database integrity check failed. The backup is marked as corrupt.")
        plexpy.NOTIFY_QUEUE.put({'notify_action': 'on_plexpydbcorrupt'})

    if scheduler:
        backup_file = 'tautulli.backup-{}{}.sched.db.zip'.format(helpers.now(), corrupt)
    else:
        backup_file = 'tautulli.backup-{}{}.db.zip'.format(helpers.now(), corrupt)
    backup_folder = plexpy.CONFIG.BACKUP_DIR
    backup_file_fp = os.path.join(backup_folder, backup_file)

    # In case the user has deleted it manually
    if not os.path.exists(backup_folder):
        os.makedirs(backup_folder)

    with tempfile.NamedTemporaryFile(delete=False, dir=plexpy.DATA_DIR, suffix=f".{FILENAME}") as temp:
        temp_path = temp.name

    try:
        db = MonitorDatabase()
        temp_db = sqlite3.connect(temp_path, timeout=20)
        try:
            db.connection.backup(temp_db)
        finally:
            temp_db.close()

        with zipfile.ZipFile(backup_file_fp, 'w', zipfile.ZIP_DEFLATED) as zipf:
            zipf.write(temp_path, arcname=FILENAME)

    except Exception as e:
        logger.exception("Tautulli Database :: Failed to backup database: %s", e)
        return False

    finally:
        helpers.delete_file(temp_path)

    # Only cleanup if the database integrity is okay
    if cleanup and integrity:
        now = time.time()
        # Delete all scheduled backup older than BACKUP_DAYS.
        for root, dirs, files in os.walk(backup_folder):
            db_files = [os.path.join(root, f) for f in files if '.sched.db' in f]
            for file_ in db_files:
                if os.stat(file_).st_mtime < now - plexpy.CONFIG.BACKUP_DAYS * 86400:
                    try:
                        os.remove(file_)
                        logger.info("Tautulli Database :: Deleted old backup %s from the backup folder." % file_)
                    except OSError as e:
                        logger.warn("Tautulli Database :: Failed to delete %s from the backup folder: %s" % (file_, e))

    if backup_file in os.listdir(backup_folder):
        logger.info("Tautulli Database :: Successfully backed up %s to %s" % (db_filename(), backup_file))
        return True
    else:
        logger.error("Tautulli Database :: Failed to backup %s to %s" % (db_filename(), backup_file))
        return False


def get_cache_size():
    # This will protect against typecasting problems produced by empty string and None settings
    if not plexpy.CONFIG.CACHE_SIZEMB:
        # sqlite will work with this (very slowly)
        return 0
    return int(plexpy.CONFIG.CACHE_SIZEMB)


def dict_factory(cursor, row):
    d = {}
    for idx, col in enumerate(cursor.description):
        d[col[0]] = row[idx]

    return d


class MonitorDatabase(object):

    def __init__(self, filename=None):
        self.filename = db_filename(filename)

    @property
    def connection(self):
        return get_connection(self.filename)

    @contextmanager
    def transaction(self):
        """Group multiple statements into a single transaction.

        All action() calls made on this thread for the same database file
        inside the block run in one transaction, which is committed on
        exit or rolled back on error. The write lock is held for the
        whole block.
        """
        connection = self.connection
        if getattr(_thread_connections, 'tx_connection', None) is connection:
            # Already inside a transaction on this thread
            yield self
            return

        with db_lock:
            # Tolerate an external process holding the write lock with
            # the same retry budget individual statements get
            attempts = 0
            while True:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as e:
                    if "unable to open database file" not in str(e) and "database is locked" not in str(e):
                        raise
                    logger.warn("Tautulli Database :: Database Error: %s", e)
                    attempts += 1
                    if attempts >= 5:
                        logger.error("Tautulli Database :: Giving up starting a transaction after %d attempts: %s", attempts, e)
                        raise
                    time.sleep(1)
            # Save and restore any enclosing transaction's connection (a
            # nested transaction on a different database file must not
            # clear the outer marker, or the outer block's remaining
            # writes would silently auto-commit per statement)
            previous_tx_connection = getattr(_thread_connections, 'tx_connection', None)
            _thread_connections.tx_connection = connection
            try:
                yield self
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                _thread_connections.tx_connection = previous_tx_connection

    def action(self, query, args=None, return_last_id=False):
        if query is None:
            return

        connection = self.connection
        # Writes are serialized by db_lock; reads run concurrently (WAL)
        is_read = query.lstrip()[:7].upper().startswith(('SELECT', 'EXPLAIN')) and _use_lock_free_reads()
        in_transaction = getattr(_thread_connections, 'tx_connection', None) is connection

        sql_result = None
        attempts = 0

        while attempts < 5:
            try:
                if in_transaction:
                    # This thread already holds db_lock via transaction();
                    # do not commit until the transaction block exits
                    sql_result = self._execute(connection, query, args)
                elif is_read:
                    sql_result = self._execute(connection, query, args)
                else:
                    with db_lock:
                        with connection as c:
                            sql_result = self._execute(c, query, args)
                # Our transaction was successful, leave the loop
                break

            except sqlite3.OperationalError as e:
                if "unable to open database file" in str(e) or "database is locked" in str(e):
                    logger.warn("Tautulli Database :: Database Error: %s", e)
                    attempts += 1
                    if attempts >= 5:
                        logger.error("Tautulli Database :: Giving up after %d attempts: %s", attempts, e)
                        logger.debug("Tautulli Database :: Failed query: %s", query)
                        # Do not return None after exhausting the retries:
                        # a silent failure inside a transaction() block
                        # would let the block commit an incomplete write,
                        # and select() would crash fetching from None
                        raise
                    time.sleep(1)
                else:
                    logger.error("Tautulli Database :: Database error: %s", e)
                    logger.debug("Tautulli Database :: Failed query: %s", query)
                    raise

            except sqlite3.DatabaseError as e:
                logger.error("Tautulli Database :: Fatal Error executing query :: %s", e)
                logger.debug("Tautulli Database :: Failed query: %s", query)
                raise

        if return_last_id:
            return sql_result.lastrowid if sql_result is not None else None

        return sql_result

    @staticmethod
    def _execute(connection, query, args):
        if args is None:
            return connection.execute(query)
        return connection.execute(query, args)

    def select(self, query, args=None):

        sql_results = self.action(query, args).fetchall()

        if sql_results is None or sql_results == [None]:
            return []

        return sql_results

    def select_single(self, query, args=None):

        sql_results = self.action(query, args).fetchone()

        if sql_results is None or sql_results == "":
            return {}

        return sql_results

    def insert(self, table_name, value_dict):
        """Insert a new row and return its rowid.

        Unlike upsert(), no UPDATE probe is attempted first; use this
        when the row is known not to exist yet.
        """
        columns = list(value_dict.keys())
        insert_query = (
            "INSERT INTO " + table_name + " (" + ", ".join(columns) + ")" +
            " VALUES (" + ", ".join(["?"] * len(columns)) + ")"
        )
        return self.action(insert_query, list(value_dict.values()), return_last_id=True)

    def upsert(self, table_name, value_dict, key_dict):

        trans_type = 'update'
        changes_before = self.connection.total_changes

        gen_params = lambda my_dict: [x + " = ?" for x in my_dict]

        update_query = "UPDATE " + table_name + " SET " + ", ".join(gen_params(value_dict)) + \
                       " WHERE " + " AND ".join(gen_params(key_dict))

        self.action(update_query, list(value_dict.values()) + list(key_dict.values()))

        if self.connection.total_changes == changes_before:
            trans_type = 'insert'
            insert_query = (
                "INSERT INTO " + table_name + " (" + ", ".join(list(value_dict.keys()) + list(key_dict.keys())) + ")" +
                " VALUES (" + ", ".join(["?"] * len(list(value_dict.keys()) + list(key_dict.keys()))) + ")"
            )
            try:
                self.action(insert_query, list(value_dict.values()) + list(key_dict.values()))
            except sqlite3.IntegrityError:
                trans_type = None
                logger.debug("Tautulli Database :: Queries failed: %s and %s", update_query, insert_query)

        # We want to know if it was an update or insert
        return trans_type

    def last_insert_id(self):
        # Get the last insert row id
        result = self.select_single(query="SELECT last_insert_rowid() AS last_id")
        if result:
            return result.get('last_id', None)
