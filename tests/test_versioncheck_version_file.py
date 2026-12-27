import os

import pytest

import plexpy
from plexpy import common, versioncheck, webserve


@pytest.fixture
def flatpak(app_config, tmp_path, monkeypatch):
    for name, value in (('FLATPAK', True), ('DOCKER', False), ('SNAP', False), ('FROZEN', False)):
        monkeypatch.setattr(plexpy, name, value)
    for name in ('INSTALL_TYPE', 'CURRENT_VERSION', 'LATEST_VERSION', 'LATEST_RELEASE',
                 'UPDATE_AVAILABLE', 'COMMITS_BEHIND', 'WIN_SYS_TRAY_ICON', 'MAC_SYS_TRAY_ICON'):
        monkeypatch.setattr(plexpy, name, None)
    monkeypatch.setattr(plexpy, 'PROG_DIR', str(tmp_path))
    monkeypatch.setattr(versioncheck, 'github_cache', lambda *args, **kwargs: None)
    app_config.GIT_TOKEN = ''
    return tmp_path


def test_version_file_is_used_when_present(flatpak):
    (flatpak / 'version.txt').write_text('abc123\n')
    (flatpak / 'branch.txt').write_text('beta\n')

    assert versioncheck.get_version() == ('abc123', 'origin', 'beta')


def test_missing_version_file_still_finds_a_new_release(flatpak, monkeypatch):
    urls = []

    def fake_request_json(url, **kwargs):
        urls.append(url)
        if '/commits/' in url:
            return {'sha': 'c' * 40}
        if '/compare/' in url:
            return {'ahead_by': 3, 'commits': []}
        return [{'tag_name': 'v99.0.0', 'prerelease': False, 'target_commitish': 'master'}]

    monkeypatch.setattr(versioncheck.request, 'request_json', fake_request_json)

    plexpy.CURRENT_VERSION, _, plexpy.CONFIG.GIT_BRANCH = versioncheck.get_version()
    versioncheck.check_update()

    assert plexpy.CURRENT_VERSION == common.RELEASE
    assert urls[1].endswith('/compare/%s...%s' % (common.RELEASE, 'c' * 40))
    assert plexpy.UPDATE_AVAILABLE == 'release'


@pytest.mark.parametrize('version, shown', [('abc123', True), (common.RELEASE, False), (None, False)])
def test_git_rows_show_only_for_a_commit(app_config, monkeypatch, version, shown):
    monkeypatch.setattr(plexpy, 'PROG_DIR', os.path.dirname(os.path.dirname(plexpy.__file__)))
    monkeypatch.setattr(webserve, 'TEMPLATE_LOOKUP', None)
    monkeypatch.setattr(webserve, 'get_session_csrf_token', lambda: '')
    monkeypatch.setattr(plexpy, 'CURRENT_VERSION', version)

    page = webserve.WebInterface().get_configuration_table()

    assert 'Configuration File:' in page
    assert ('Git Commit Hash:' in page) is shown
    assert ('/commit/%s' % version in page) is shown
