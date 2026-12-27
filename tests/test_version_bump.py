import importlib.util
from pathlib import Path

from packaging.version import Version

SCRIPT = Path(__file__).resolve().parents[1] / 'package' / 'version_bump.py'
spec = importlib.util.spec_from_file_location('version_bump', SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def test_bump_version():
    """Make sure bump_version returns the expected version for each bump type."""
    assert script.bump_version(Version("2.1.0"), "patch") == Version("2.1.1")
    assert script.bump_version(Version("2.1.0"), "minor") == Version("2.2.0")
    assert script.bump_version(Version("2.1.3"), "minor") == Version("2.2.0")
    assert script.bump_version(Version("2.1.0"), "major") == Version("3.0.0")
    assert script.bump_version(Version("2.1.3"), "major") == Version("3.0.0")
    assert script.bump_version(Version("3.0.0"), "major") == Version("4.0.0")
