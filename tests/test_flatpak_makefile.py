import shutil
import subprocess
from pathlib import Path

import pytest

FLATPAK_DIR = Path(__file__).resolve().parents[1] / 'package' / 'flatpak'
MAKEFILE = FLATPAK_DIR / 'Makefile'

SOURCE_FILES = ('Tautulli.py', 'CHANGELOG.md', 'LICENSE', 'data/interfaces/default/images/logo-circle.svg',
                'lib/lib.py', 'plexpy/plexpy.py', 'package/flatpak/tautulli.sh',
                'package/flatpak/com.tautulli.Tautulli.desktop', 'package/flatpak/com.tautulli.Tautulli.metainfo.xml')

INSTALLED_FILES = ('share/tautulli/Tautulli.py', 'share/tautulli/CHANGELOG.md', 'share/tautulli/LICENSE',
                   'share/tautulli/data/interfaces/default/images/logo-circle.svg', 'share/tautulli/lib/lib.py',
                   'share/tautulli/plexpy/plexpy.py', 'bin/tautulli',
                   'share/applications/com.tautulli.Tautulli.desktop',
                   'share/metainfo/com.tautulli.Tautulli.metainfo.xml',
                   'share/icons/hicolor/scalable/apps/com.tautulli.Tautulli.svg')


@pytest.mark.skipif(not shutil.which('make'), reason='make is not installed')
@pytest.mark.parametrize('version_files', [True, False])
def test_install_puts_each_file_where_the_flatpak_expects_it(tmp_path, version_files):
    source = tmp_path / 'source'
    prefix = tmp_path / 'app'
    names = SOURCE_FILES + (('version.txt', 'branch.txt') if version_files else ())
    for name in names:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)

    subprocess.run(['make', '-s', '-f', str(MAKEFILE), 'install', 'PREFIX=%s' % prefix], cwd=source, check=True)

    for name in INSTALLED_FILES:
        assert (prefix / name).is_file(), name
    assert (prefix / 'bin/tautulli').read_text() == 'package/flatpak/tautulli.sh'
    assert (prefix / 'bin/tautulli').stat().st_mode & 0o777 == 0o755
    for name in INSTALLED_FILES[7:]:
        assert (prefix / name).stat().st_mode & 0o777 == 0o644, name
    for name in ('version.txt', 'branch.txt'):
        assert (prefix / 'share/tautulli' / name).is_file() is version_files


@pytest.mark.skipif(not shutil.which('make'), reason='make is not installed')
def test_install_defaults_to_the_flatpak_prefix(tmp_path):
    result = subprocess.run(['make', '-n', '-f', str(MAKEFILE), 'install'], cwd=tmp_path,
                            check=True, capture_output=True, text=True)

    assert 'mkdir -p /app/share/tautulli\n' in result.stdout


def test_manifest_installs_through_the_makefile():
    lines = (FLATPAK_DIR / 'com.tautulli.Tautulli.yml').read_text().splitlines()
    commands = []
    for line in lines[lines.index('    build-commands:') + 1:]:
        if not line.startswith('      - '):
            break
        commands.append(line[len('      - '):])

    assert commands == ['make -f package/flatpak/Makefile install']
