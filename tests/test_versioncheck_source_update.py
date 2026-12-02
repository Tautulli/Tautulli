import io
import os
import tarfile

import httpx
import pytest

import plexpy
from plexpy import versioncheck
from tests.test_async_requests import upstream as upstream


def make_tar(members):
    """Build a gzip tar. Each member is (name, kind, payload)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        for name, kind, payload in members:
            info = tarfile.TarInfo(name)
            if kind == 'file':
                data = payload.encode()
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif kind == 'dir':
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == 'sym':
                info.type = tarfile.SYMTYPE
                info.linkname = payload
                tar.addfile(info)
            elif kind == 'hard':
                info.type = tarfile.LNKTYPE
                info.linkname = payload
                tar.addfile(info)
    return buf.getvalue()


@pytest.fixture
def src(monkeypatch, tmp_path, upstream):
    """Source install with its archive served by a fake GitHub transport."""
    class Config:
        GIT_BRANCH = 'nightly'
        GIT_USER = 'Tautulli'
        GIT_REPO = 'Tautulli'
        VERIFY_SSL_CERT = True

    class Src:
        data = b''
        disconnect = False
        redirect = False
        urls = []
        prog = tmp_path / 'prog'
        data_dir = tmp_path / 'data'
        outside = tmp_path / 'outside'

    s = Src()
    s.prog.mkdir()
    s.data_dir.mkdir()
    s.outside.mkdir()

    async def fake_request(outbound):
        s.urls.append(str(outbound.url))
        if s.redirect and outbound.url.host == 'github.com':
            return httpx.Response(302, headers={'Location': 'https://codeload.github.com/Tautulli/Tautulli/tar.gz/nightly'})
        if s.disconnect:
            raise httpx.RemoteProtocolError('Connection closed before the download finished')
        return httpx.Response(200, content=s.data)

    monkeypatch.setattr(plexpy, 'CONFIG', Config(), raising=False)
    monkeypatch.setattr(plexpy, 'INSTALL_TYPE', 'source', raising=False)
    monkeypatch.setattr(plexpy, 'PROG_DIR', str(s.prog), raising=False)
    monkeypatch.setattr(plexpy, 'DATA_DIR', str(s.data_dir), raising=False)
    monkeypatch.setattr(plexpy, 'LATEST_VERSION', 'abc', raising=False)
    upstream(fake_request)
    monkeypatch.setattr(versioncheck, 'clean_pyc', lambda: None)
    s.urls = []
    return s


def extract(data, dest):
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        versioncheck.safe_extract(tar, str(dest))


def test_symlink_then_file_escape_is_rejected(src, tmp_path):
    data = make_tar([
        ('top/lnk', 'sym', str(src.outside)),
        ('top/lnk/pwn.txt', 'file', 'pwned'),
    ])
    with pytest.raises(ValueError, match='link to an absolute path'):
        extract(data, tmp_path / 'dest')
    assert not (src.outside / 'pwn.txt').exists()


def test_hardlink_overwrite_is_rejected(src, tmp_path):
    victim = src.outside / 'victim.txt'
    victim.write_text('original')
    data = make_tar([
        ('top/h', 'hard', str(victim)),
        ('top/h', 'file', 'pwned'),
    ])
    with pytest.raises(ValueError, match='link to an absolute path'):
        extract(data, tmp_path / 'dest')
    assert victim.read_text() == 'original'


@pytest.mark.parametrize('name', ['../evil.txt', 'top/../../evil.txt'])
def test_dotdot_members_are_rejected(src, tmp_path, name):
    with pytest.raises(ValueError, match='outside the destination'):
        extract(make_tar([(name, 'file', 'x')]), tmp_path / 'dest')
    assert not (tmp_path / 'evil.txt').exists()


def test_in_tree_relative_symlink_extracts(src, tmp_path):
    data = make_tar([
        ('top/init-scripts/init.freebsd', 'file', 'rc'),
        ('top/init-scripts/init.freenas', 'sym', 'init.freebsd'),
    ])
    dest = tmp_path / 'dest'
    extract(data, dest)
    link = dest / 'top' / 'init-scripts' / 'init.freenas'
    assert link.is_symlink()
    assert link.read_text() == 'rc'


def test_old_python_is_refused(src, tmp_path, monkeypatch):
    monkeypatch.delattr(tarfile, 'data_filter')
    dest = tmp_path / 'dest'
    with pytest.raises(ValueError, match='3.11.4'):
        extract(make_tar([('top/a.txt', 'file', 'x')]), dest)
    assert not dest.exists()


def test_absolute_member_stays_inside_dest(src, tmp_path):
    target = src.outside / 'evil.txt'
    # data_filter strips a leading slash. It refuses a Windows drive letter.
    name = '/' + target.relative_to(target.anchor).as_posix()
    dest = tmp_path / 'dest'
    extract(make_tar([(name, 'file', 'x')]), dest)
    assert not target.exists()
    assert (dest / name.lstrip('/')).read_text() == 'x'


def run_update(src, data):
    src.data = data
    versioncheck.update()


def downloads(src):
    """Files in data_dir other than the update directory."""
    return [n for n in os.listdir(src.data_dir) if n != 'update']


def test_traversal_archive_does_not_crash_update(src, caplog):
    run_update(src, make_tar([('../evil.txt', 'file', 'x')]))
    assert downloads(src) == []
    assert 'Invalid update archive' in caplog.text


def test_html_body_does_not_crash(src, caplog):
    run_update(src, b'<html>')
    assert downloads(src) == []
    assert 'Invalid update archive' in caplog.text


def test_truncated_gzip_does_not_crash(src, caplog):
    good = make_tar([('top/a.txt', 'file', 'x' * 5000)])
    run_update(src, good[:len(good) // 2])
    assert downloads(src) == []
    assert 'Invalid update archive' in caplog.text


def test_cannot_open_staging_file_leaves_install_intact(src, caplog, monkeypatch):
    data = make_tar([('top/a.txt', 'file', 'x')])

    def boom(*a, **k):
        raise PermissionError('denied')

    monkeypatch.setattr(versioncheck, 'TemporaryFile', boom)
    run_update(src, data)
    assert downloads(src) == []
    assert not (src.prog / 'a.txt').exists()
    assert 'Invalid update archive' in caplog.text


def test_stale_update_dir_does_not_block_update(src):
    (src.data_dir / 'update' / 'stale').mkdir(parents=True)
    run_update(src, make_tar([('top/new.txt', 'file', 'fresh')]))
    assert (src.prog / 'new.txt').read_text() == 'fresh'
    assert (src.prog / 'version.txt').read_text() == 'abc'
    assert not (src.data_dir / 'update' / 'stale').exists()
    assert downloads(src) == []


def test_slash_in_branch_does_not_crash(src):
    plexpy.CONFIG.GIT_BRANCH = 'feature/x'
    src.data = make_tar([('top/new.txt', 'file', 'fresh')])
    versioncheck.update()
    assert 'feature/x' in src.urls[0]
    assert (src.prog / 'new.txt').read_text() == 'fresh'


def test_github_archive_redirect_updates_the_source_install(src):
    src.redirect = True
    run_update(src, make_tar([('top/new.txt', 'file', 'fresh')]))

    assert len(src.urls) == 2
    assert src.urls[-1].startswith('https://codeload.github.com/')
    assert (src.prog / 'new.txt').read_text() == 'fresh'


def test_failed_download_leaves_source_install_intact(src):
    existing = src.prog / 'new.txt'
    existing.write_text('installed')
    version = src.prog / 'version.txt'
    version.write_text('old')
    src.disconnect = True
    run_update(src, make_tar([('top/new.txt', 'file', 'fresh')]))

    assert existing.read_text() == 'installed'
    assert version.read_text() == 'old'
    assert list(src.data_dir.iterdir()) == []


@pytest.mark.parametrize('limit, cap, reason', [
    ('_SOURCE_EXPANSION_LIMIT', 1024, 'Expanded source archive exceeds its byte limit'),
    ('_SOURCE_MEMBER_LIMIT', 1, 'Too many members in the source archive'),
])
def test_update_budget_rejections_preserve_installed_files(src, caplog, monkeypatch, limit, cap, reason):
    monkeypatch.setattr(versioncheck, limit, cap)
    existing = src.prog / 'new.txt'
    existing.write_text('installed')
    version = src.prog / 'version.txt'
    version.write_text('old')

    run_update(src, make_tar([
        ('top/new.txt', 'file', 'candidate' * 250),
        ('top/extra.txt', 'file', 'new file'),
    ]))

    assert existing.read_text() == 'installed'
    assert version.read_text() == 'old'
    assert not (src.prog / 'extra.txt').exists()
    assert list(src.data_dir.iterdir()) == []
    assert reason in caplog.text
