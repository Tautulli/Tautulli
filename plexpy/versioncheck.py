# -*- coding: utf-8 -*-

#  This file is part of Tautulli.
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
from dataclasses import dataclass
import gzip
from io import BytesIO
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
from tempfile import NamedTemporaryFile, TemporaryFile
from threading import Lock
import zlib

import plexpy
from plexpy import common
from plexpy import helpers
from plexpy import logger
from plexpy import request
from plexpy.async_http import AsyncHTTPClient


# The GitHub Nightly source archive is approximately 18 MiB in transit
# and 44 MiB expanded with 4,047 members. Leave room for future releases.
_SOURCE_DOWNLOAD_LIMIT = 64 * 1024 * 1024
_SOURCE_EXPANSION_LIMIT = 256 * 1024 * 1024
_SOURCE_MEMBER_LIMIT = 16_384


class _SourceArchive(tarfile.TarFile):
    _materialized_bytes = 0

    def next(self):
        member = super().next()
        if len(self.members) > _SOURCE_MEMBER_LIMIT:
            raise ValueError('Too many members in the source archive')
        return member

    def makefile(self, tarinfo, targetpath):
        # Count files when they are written, including sparse sizes and
        # any link that tarfile falls back to copying.
        self._materialized_bytes += tarinfo.size
        if self._materialized_bytes > _SOURCE_EXPANSION_LIMIT:
            raise ValueError('Source archive would materialize too many bytes')
        return super().makefile(tarinfo, targetpath)


class _SourceArchiveReader:
    def __init__(self, file):
        self._file = file

    def seek(self, offset, whence=os.SEEK_SET):
        return self._file.seek(offset, whence)

    def tell(self):
        return self._file.tell()

    def read(self, size):
        # tarfile normally reads fixed-size blocks, but large extension
        # headers can request one allocation based on the archive contents.
        if not 0 <= size <= 1024 * 1024:
            raise ValueError('Source archive contains oversized metadata')
        return self._file.read(size)


def runGit(args):

    if plexpy.CONFIG.GIT_PATH:
        git_locations = [plexpy.CONFIG.GIT_PATH]
    else:
        git_locations = ['git']

    if platform.system().lower() == 'darwin':
        git_locations.append('/usr/local/git/bin/git')

    output = err = None
    git_args = helpers.split_args(args)

    for cur_git in git_locations:
        cmd = [cur_git] + git_args

        try:
            logger.debug('Trying to execute: "' + ' '.join(cmd) + '" in ' + plexpy.PROG_DIR)
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=plexpy.PROG_DIR)
            output, err = p.communicate()
            output = output.strip().decode()

            logger.debug('Git output: ' + output)
        except OSError:
            logger.warn('Command failed: %s', cmd)
            continue

        if 'not found' in output or "not recognized as an internal or external command" in output:
            logger.warn('Unable to find git with command: %s', cmd)
            output = None
        elif 'fatal:' in output or err:
            logger.error('Git returned bad info. Are you sure this is a git installation? %s', err or output)
            output = None
        elif output:
            break

    return output, err


GIT_NAME_RE = re.compile(r'\w[\w./@+-]*')


def valid_git_refs():
    """Return True if GIT_REMOTE and GIT_BRANCH are safe to pass to git as single arguments."""
    remote, branch = plexpy.CONFIG.GIT_REMOTE, plexpy.CONFIG.GIT_BRANCH
    if not GIT_NAME_RE.fullmatch(remote or '') or not GIT_NAME_RE.fullmatch(branch or ''):
        logger.error('Invalid git remote or branch name, skipping git command.')
        return False
    output, err = runGit('remote')
    if remote not in (output or '').split():
        logger.error('Git remote "%s" does not exist, skipping git command.', remote)
        return False
    return True


def get_version():

    if plexpy.FROZEN and common.PLATFORM == 'Windows':
        plexpy.INSTALL_TYPE = 'windows'
        current_version, current_branch = get_version_from_file()
        return current_version, 'origin', current_branch

    elif plexpy.FROZEN and common.PLATFORM == 'Darwin':
        plexpy.INSTALL_TYPE = 'macos'
        current_version, current_branch = get_version_from_file()
        return current_version, 'origin', current_branch

    elif os.path.isdir(os.path.join(plexpy.PROG_DIR, '.git')):
        plexpy.INSTALL_TYPE = 'git'
        output, err = runGit('rev-parse HEAD')

        if not output:
            logger.error('Could not find latest installed version.')
            cur_commit_hash = None
        else:
            cur_commit_hash = str(output)

            if not re.match('^[a-z0-9]+$', cur_commit_hash):
                logger.error('Output does not look like a hash, not using it.')
                cur_commit_hash = None

        if plexpy.CONFIG.DO_NOT_OVERRIDE_GIT_BRANCH and plexpy.CONFIG.GIT_BRANCH:
            remote_name = None
            branch_name = plexpy.CONFIG.GIT_BRANCH

        else:
            remote_branch, err = runGit('rev-parse --abbrev-ref --symbolic-full-name @{u}')
            remote_branch = remote_branch.rsplit('/', 1) if remote_branch else []
            if len(remote_branch) == 2:
                remote_name, branch_name = remote_branch
            else:
                remote_name = branch_name = None

            if not remote_name and plexpy.CONFIG.GIT_REMOTE:
                logger.error('Could not retrieve remote name from git. Falling back to %s.' % plexpy.CONFIG.GIT_REMOTE)
                remote_name = plexpy.CONFIG.GIT_REMOTE
            if not remote_name:
                logger.error('Could not retrieve remote name from git. Defaulting to origin.')
                branch_name = 'origin'

            if not branch_name and plexpy.CONFIG.GIT_BRANCH:
                logger.error('Could not retrieve branch name from git. Falling back to %s.' % plexpy.CONFIG.GIT_BRANCH)
                branch_name = plexpy.CONFIG.GIT_BRANCH
            if not branch_name:
                logger.error('Could not retrieve branch name from git. Defaulting to master.')
                branch_name = 'master'

        return cur_commit_hash, remote_name, branch_name

    else:
        if plexpy.DOCKER:
            plexpy.INSTALL_TYPE = 'docker'
        elif plexpy.SNAP:
            plexpy.INSTALL_TYPE = 'snap'
        elif plexpy.FLATPAK:
            plexpy.INSTALL_TYPE = 'flatpak'
        else:
            plexpy.INSTALL_TYPE = 'source'

        current_version, current_branch = get_version_from_file()
        return current_version, 'origin', current_branch


def get_version_from_file():
    version_file = os.path.join(plexpy.PROG_DIR, 'version.txt')
    branch_file = os.path.join(plexpy.PROG_DIR, 'branch.txt')

    if os.path.isfile(version_file):
        with open(version_file, 'r') as f:
            current_version = f.read().strip(' \n\r')
    else:
        current_version = None

    if os.path.isfile(branch_file):
        with open(branch_file, 'r') as f:
            current_branch = f.read().strip(' \n\r')
    else:
        current_branch = common.BRANCH

    return current_version, current_branch


@dataclass(frozen=True)
class _Update:
    available: str | bool | None
    current_version: str | None
    latest_version: str | None
    latest_release: str | None
    commits_behind: int


_update_lock = Lock()


async def check_update(client, scheduler=False, notify=False, use_cache=False, *,
                       run_blocking=asyncio.to_thread, update_tray=True):
    current_version = plexpy.CURRENT_VERSION
    branch = plexpy.CONFIG.GIT_BRANCH
    latest_version, commits_behind, release = await _check_github(
        client, run_blocking, current_version, branch, use_cache,
    )
    packaged_release = plexpy.SNAP or plexpy.FLATPAK or plexpy.FROZEN

    # The web and scheduler run on different loops. Publish each completed
    # check together and give the caller the same snapshot for its response.
    with _update_lock:
        latest_release = release['tag_name'] if release else plexpy.LATEST_RELEASE
        if not current_version:
            available = None
        elif commits_behind > 0 and (common.BRANCH in ('master', 'beta') or packaged_release) and \
                common.RELEASE != latest_release:
            available = 'release'
        elif commits_behind > 0 and not packaged_release and current_version != latest_version:
            available = 'commit'
        else:
            available = False

        if latest_version is None:
            latest_version = plexpy.LATEST_VERSION
        plexpy.LATEST_VERSION = latest_version
        plexpy.LATEST_RELEASE = latest_release
        plexpy.COMMITS_BEHIND = commits_behind
        plexpy.UPDATE_AVAILABLE = available

    if release and not (branch in ('master', 'beta') and release['target_commitish'] == current_version):
        if notify:
            plexpy.NOTIFY_QUEUE.put({'notify_action': 'on_plexpyupdate',
                                     'plexpy_download_info': release,
                                     'plexpy_update_commit': latest_version,
                                     'plexpy_update_behind': commits_behind})

        if scheduler and plexpy.CONFIG.PLEXPY_AUTO_UPDATE and not (plexpy.DOCKER or packaged_release):
            if not plexpy.SIGNAL:
                logger.info('Running automatic update.')
                # The supervisor stops the web and background loops before replacing files.
                plexpy.SIGNAL = 'update'

    if update_tray and (tray := plexpy.WIN_SYS_TRAY_ICON or plexpy.MAC_SYS_TRAY_ICON):
        await run_blocking(tray.change_tray_update_icon)

    return _Update(available, current_version, latest_version, latest_release, commits_behind)


def check_tray_update():
    jobs = plexpy._BACKGROUND_JOBS
    if jobs:
        try:
            check = jobs.submit(check_update(jobs.github_client, update_tray=False))
        except BlockingIOError:
            logger.warning("Tautulli Update :: Background worker could not accept an update check.")
        else:
            check.result()


async def _check_github(client, run_blocking, current_version, branch, use_cache):
    base_url = f'https://api.github.com/repos/{plexpy.CONFIG.GIT_USER}/{plexpy.CONFIG.GIT_REPO}'

    if plexpy.CONFIG.GIT_TOKEN:
        headers = {'Authorization': 'token {}'.format(plexpy.CONFIG.GIT_TOKEN)}
    else:
        headers = {}

    async def fetch(cache, path, *, log=None, **kwargs):
        if use_cache:
            cached = await run_blocking(github_cache, cache)
            if cached:
                return cached
        if log:
            logger.info(log)
        result = await request.request_json_async(client, base_url + path, timeout=20, **kwargs)
        if result:
            await run_blocking(github_cache, cache, github_data=result)
        return result

    version = await fetch('version', f'/commits/{branch}', headers=headers, validator=lambda x: type(x) == dict,
                          log='Retrieving latest version information from GitHub')
    if version is None:
        logger.warn('Could not get the latest version from GitHub. Are you running a local development version?')
        return None, 0, None

    latest_version = version['sha']
    logger.debug("Latest version is %s", latest_version)

    if not current_version:
        logger.info('You are running an unknown version of Tautulli. Run the updater to identify your version')
        return latest_version, 0, None

    if latest_version == current_version:
        logger.info('Tautulli is up to date')
        return latest_version, 0, None

    commits = await fetch('commits', f'/compare/{current_version}...{latest_version}', headers=headers,
                          whitelist_status_code=404, validator=lambda x: type(x) == dict,
                          log='Comparing currently installed version with latest GitHub version')

    if commits is None:
        logger.warn('Could not get commits behind from GitHub.')
        return latest_version, 0, None

    try:
        ahead_by = int(commits['ahead_by'])
        logger.debug("In total, %d commits behind", ahead_by)

        # Do not count [skip ci] commits for Docker, Snap or Flatpak on the nightly branch
        if (plexpy.DOCKER or plexpy.SNAP or plexpy.FLATPAK) and branch == 'nightly':
            for commit in reversed(commits['commits']):
                if '[skip ci]' not in commit['commit']['message']:
                    latest_version = commit['sha']
                    break
                ahead_by -= 1
            install = 'Docker container' if plexpy.DOCKER else 'Snap package' if plexpy.SNAP else 'Flatpak'
            logger.debug("%s %d commits behind", install, ahead_by)
    except KeyError:
        logger.info('Cannot compare versions. Are you running a local development version?')
        ahead_by = 0

    if ahead_by <= 0:
        if ahead_by == 0:
            logger.info('Tautulli is up to date')
        return latest_version, ahead_by, None

    logger.info('New version is available. You are %s commits behind', ahead_by)
    releases = await fetch('releases', '/releases', whitelist_status_code=404, validator=lambda x: type(x) == list)
    if not releases:
        logger.warn('Could not get releases from GitHub.')
        return latest_version, ahead_by, None

    if branch == 'master':
        release = next((r for r in releases if not r['prerelease']), releases[0])
    elif branch == 'beta':
        release = next((r for r in releases if not r['tag_name'].endswith('-nightly')), releases[0])
    else:
        release = releases[0]

    if branch in ('master', 'beta') and release['target_commitish'] == current_version:
        logger.info('Tautulli is up to date')

    return latest_version, ahead_by, release


def update():
    if plexpy.INSTALL_TYPE in ('docker', 'snap', 'flatpak', 'windows', 'macos'):
        logger.info('Tautulli cannot update itself for install type %s', plexpy.INSTALL_TYPE)
        return

    elif plexpy.INSTALL_TYPE == 'git':
        if not valid_git_refs():
            return

        output, err = runGit('pull --ff-only {} {}'.format(plexpy.CONFIG.GIT_REMOTE,
                                                           plexpy.CONFIG.GIT_BRANCH))

        if not output:
            logger.error('Unable to download latest version')
            return

        for line in output.split('\n'):
            if 'Already up-to-date.' in line or 'Already up to date.' in line:
                logger.info('No update available, not updating')
                return
            elif line.endswith(('Aborting', 'Aborting.')):
                logger.error('Unable to update from git: ' + line)
                return

        _, _ = runGit('clean -fd')
        clean_pyc()
        logger.info('Update downloaded from git')

    elif plexpy.INSTALL_TYPE == 'source':
        # The supervisor has already drained the application and closed its HTTP pools.
        asyncio.run(_update_source())


async def _update_source():
    config = plexpy.CONFIG
    url = f'https://github.com/{config.GIT_USER}/{config.GIT_REPO}/tarball/{config.GIT_BRANCH}'
    logger.info('Downloading update from: %s', url)

    # A source archive is larger than an API response and gets a separate
    # transfer budget so updates can complete on slow connections.
    client = AsyncHTTPClient(max_connections=1, max_response_bytes=_SOURCE_DOWNLOAD_LIMIT, total_timeout=600)
    try:
        data = await request.request_content_async(client, url)
    finally:
        await client.aclose()
    if not data:
        logger.error("Unable to retrieve new version from '%s', can't update", url)
        return

    await asyncio.to_thread(_install_archive, data)


def _extract_source_archive(data, update_dir):
    downloaded = BytesIO(data)
    if data.startswith(b'\x1f\x8b'):
        downloaded = gzip.GzipFile(fileobj=downloaded)

    # Materialize the archive once with a hard limit before tarfile
    # interprets any metadata. A seekable file preserves link extraction.
    expanded_size = 0
    with downloaded, TemporaryFile(dir=plexpy.DATA_DIR) as expanded:
        while chunk := downloaded.read(256 * 1024):
            expanded_size += len(chunk)
            if expanded_size > _SOURCE_EXPANSION_LIMIT:
                raise ValueError('Expanded source archive exceeds its byte limit')
            expanded.write(chunk)
        expanded.seek(0)
        with _SourceArchive.open(fileobj=_SourceArchiveReader(expanded), mode='r:') as archive:
            safe_extract(archive, update_dir)


def _install_archive(data):
    update_dir = os.path.join(plexpy.DATA_DIR, 'update')
    version_path = os.path.join(plexpy.PROG_DIR, 'version.txt')

    # Finish the download and validate/extract it into staging before modifying the installation.
    logger.info('Extracting the update archive')
    shutil.rmtree(update_dir, ignore_errors=True)
    try:
        _extract_source_archive(data, update_dir)
    except (ValueError, tarfile.TarError, OSError, EOFError, zlib.error) as e:
        shutil.rmtree(update_dir, ignore_errors=True)
        logger.error('Invalid update archive: %s', e)
        return

    update_dir_contents = [x for x in os.listdir(update_dir) if os.path.isdir(os.path.join(update_dir, x))]
    if len(update_dir_contents) != 1:
        logger.error("Invalid update data, update failed: " + str(update_dir_contents))
        return
    content_dir = os.path.join(update_dir, update_dir_contents[0])

    for dirname, _, filenames in os.walk(content_dir):
        dirname = dirname[len(content_dir) + 1:]
        for curfile in filenames:
            old_path = os.path.join(content_dir, dirname, curfile)
            new_path = os.path.join(plexpy.PROG_DIR, dirname, curfile)

            os.makedirs(os.path.dirname(new_path), exist_ok=True)
            os.replace(old_path, new_path)
    shutil.rmtree(update_dir, ignore_errors=True)

    try:
        with open(version_path, 'w') as f:
            f.write(str(plexpy.LATEST_VERSION))
    except IOError as e:
        logger.error("Unable to write current version to version.txt, update not complete: %s", e)
        return

    clean_pyc()
    logger.info('Update extracted from the downloaded archive')


def reset_git_install():
    if plexpy.INSTALL_TYPE == 'git':
        if not valid_git_refs():
            return False

        if not all(GIT_NAME_RE.fullmatch(v or '') for v in (plexpy.CONFIG.GIT_USER, plexpy.CONFIG.GIT_REPO)):
            logger.error('Invalid git user or repo name, skipping git command.')
            return False

        logger.info('Attempting to reset git install to "{}/{}/{}"'.format(plexpy.CONFIG.GIT_REMOTE,
                                                                           plexpy.CONFIG.GIT_BRANCH,
                                                                           common.RELEASE))

        output, err = runGit('remote set-url {} https://github.com/{}/{}.git'.format(plexpy.CONFIG.GIT_REMOTE,
                                                                                     plexpy.CONFIG.GIT_USER,
                                                                                     plexpy.CONFIG.GIT_REPO))
        output, err = runGit('fetch {}'.format(plexpy.CONFIG.GIT_REMOTE))
        output, err = runGit('checkout {}'.format(plexpy.CONFIG.GIT_BRANCH))
        output, err = runGit('branch -u {}/{}'.format(plexpy.CONFIG.GIT_REMOTE,
                                                      plexpy.CONFIG.GIT_BRANCH))
        output, err = runGit('reset --hard {}'.format(common.RELEASE))
        _, _ = runGit('clean -fd')

        if not output:
            logger.error('Unable to reset Tautulli installation.')
            return False

        for line in output.split('\n'):
            if 'Already up-to-date.' in line or 'Already up to date.' in line:
                logger.info('Tautulli installation reset successfully.')
                return True
            elif line.endswith(('Aborting', 'Aborting.')):
                logger.error('Unable to reset Tautulli installation: ' + line)
                return False

        logger.info('Tautulli installation reset.')


def checkout_git_branch():
    if plexpy.INSTALL_TYPE == 'git':
        if not valid_git_refs():
            return

        logger.info('Attempting to checkout git branch "{}/{}"'.format(plexpy.CONFIG.GIT_REMOTE,
                                                                       plexpy.CONFIG.GIT_BRANCH))

        output, err = runGit('fetch {}'.format(plexpy.CONFIG.GIT_REMOTE))
        output, err = runGit('checkout {}'.format(plexpy.CONFIG.GIT_BRANCH))

        if not output:
            logger.error('Unable to change git branch.')
            return

        for line in output.split('\n'):
            if line.endswith(('Aborting', 'Aborting.')):
                logger.error('Unable to checkout from git: ' + line)
                return

        output, err = runGit('pull {} {}'.format(plexpy.CONFIG.GIT_REMOTE,
                                                 plexpy.CONFIG.GIT_BRANCH))
        if output:
            logger.info('Checked out git branch "{}/{}"'.format(plexpy.CONFIG.GIT_REMOTE,
                                                               plexpy.CONFIG.GIT_BRANCH))


def github_cache(cache, github_data=None, use_cache=True):
    timestamp = helpers.timestamp()
    cache_filepath = os.path.join(plexpy.CONFIG.CACHE_DIR, 'github_{}.json'.format(cache))

    if github_data:
        cache_data = {'github_data': github_data,
                      '_cache_time': timestamp,
                      '_release_version': common.RELEASE}
        temp_name = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(cache_filepath),
                                    prefix='.github-', delete=False) as cache_file:
                temp_name = cache_file.name
                json.dump(cache_data, cache_file)
            # Other workloads can read the cache while this check refreshes it.
            os.replace(temp_name, cache_filepath)
            temp_name = None
        except Exception as e:
            logger.debug('Unable to write GitHub %s cache: %s', cache, e, exc_info=True)
        finally:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    logger.debug('Unable to remove temporary GitHub cache file', exc_info=True)
    else:
        if not use_cache:
            return
        try:
            with open(cache_filepath, 'r', encoding='utf-8') as cache_file:
                cache_data = json.load(cache_file)
            if (
                timestamp - cache_data['_cache_time'] < plexpy.CONFIG.CHECK_GITHUB_CACHE_SECONDS and
                cache_data['_release_version'] == common.RELEASE
            ):
                logger.debug('Using cached GitHub %s data', cache)
                return cache_data['github_data']
        except:
            pass


def read_changelog(latest_only=False, since_prev_release=False):
    changelog_file = os.path.join(plexpy.PROG_DIR, 'CHANGELOG.md')

    if not os.path.isfile(changelog_file):
        return '<h4>Missing changelog file</h4>'

    try:
        output = ['']
        prev_level = 0

        latest_version_found = False

        header_pattern = re.compile(r'(^#+)\s(.+)')
        list_pattern = re.compile(r'(^[ \t]*\*\s)(.+)')

        beta_release = False
        prev_release = str(plexpy.PREV_RELEASE)

        with open(changelog_file, "r") as logfile:
            for line in logfile:
                line_header_match = re.search(header_pattern, line)
                line_list_match = re.search(list_pattern, line)

                if line_header_match:
                    header_level = str(len(line_header_match.group(1)))
                    header_text = line_header_match.group(2)

                    if header_text.lower() == 'changelog':
                        continue

                    if latest_version_found:
                        break
                    elif latest_only:
                        latest_version_found = True
                    # Add a space to the end of the release to match tags
                    elif since_prev_release:
                        if prev_release.endswith('-beta') and not beta_release:
                            if prev_release + ' ' in header_text:
                                break
                            elif prev_release.replace('-beta', '') + ' ' in header_text:
                                beta_release = True
                        elif prev_release.endswith('-beta') and beta_release:
                            break
                        elif prev_release + ' ' in header_text:
                            break

                    output[-1] += '<h' + header_level + '>' + header_text + '</h' + header_level + '>'

                elif line_list_match:
                    line_level = len(line_list_match.group(1)) // 2
                    line_text = line_list_match.group(2)

                    if line_level > prev_level:
                        output[-1] += '<ul>' * (line_level - prev_level) + '<li>' + line_text + '</li>'
                    elif line_level < prev_level:
                        output[-1] += '</ul>' * (prev_level - line_level) + '<li>' + line_text + '</li>'
                    else:
                        output[-1] += '<li>' + line_text + '</li>'

                    prev_level = line_level

                elif line.strip() == '' and prev_level:
                    output[-1] += '</ul>' * (prev_level)
                    output.append('')
                    prev_level = 0

        if since_prev_release:
            output.reverse()

        return ''.join(output)

    except IOError as e:
        logger.error('Tautulli Version Checker :: Unable to open changelog file. %s' % e)
        return '<h4>Unable to open changelog file</h4>'


def clean_pyc():
    logger.debug('Cleaning __pycache__ and .pyc files.')

    for root, dirs, files in os.walk(plexpy.PROG_DIR):
        for _dir in dirs:
            if _dir.lower() == '__pycache__':
                dirpath = os.path.join(root, _dir)
                try:
                    shutil.rmtree(dirpath)
                except OSError as e:
                    logger.warn('Failed to remove directory %s: %s', dirpath, e)

        for _file in files:
            if _file.lower().endswith('.pyc'):
                filepath = os.path.join(root, _file)
                try:
                    os.remove(filepath)
                except OSError as e:
                    logger.warn('Failed to remove file %s: %s', filepath, e)


def safe_extract(tar, path):
    if not hasattr(tarfile, 'data_filter'):
        raise ValueError('Python 3.11.4 or later is required to extract updates. Update Python and try again.')

    try:
        tar.extractall(path, filter='data')
    except tarfile.FilterError as e:
        raise ValueError(str(e)) from e
