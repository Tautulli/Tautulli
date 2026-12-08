#!/usr/bin/env python3
"""Helper script to bump the current version."""
import argparse
import re
import subprocess

from packaging.version import Version
from pathlib import Path


script_dir = Path(__file__).resolve().parent
SUPPORTED_BUMP_TYPES = ["major", "minor", "patch"]


def _bump_release(release, bump_type):
    """Return a bumped release tuple consisting of 3 numbers."""
    major, minor, patch = release

    if bump_type == "patch":
        patch += 1
    elif bump_type == "minor":
        minor += 1
        patch = 0
    elif bump_type == "major":
        major += 1
        minor = 0
        patch = 0

    return major, minor, patch


def bump_version(version, bump_type):
    """Return a new version given a current version and action."""
    new_release = _bump_release(version.release, bump_type)
    return Version.from_parts(release=new_release)


def write_version(version):
    """Update plexpy version file with new version."""
    with open(script_dir / "../plexpy/version.py") as f:
        content = f.read()

    version_values = str(version).split(".", 2)

    for n, v in zip(SUPPORTED_BUMP_TYPES, version_values):
        version_line = f"{n.upper()}_VERSION = "
        content = re.sub(f"{version_line}.*\n", f"{version_line}{v}\n", content)

    with open(script_dir / "../plexpy/version.py", "wt") as f:
        content = f.write(content)


def current_version():
    """Return the current version of plexpy."""
    with open(script_dir / "../plexpy/version.py") as f:
        content = f.read()

    major = minor = patch = None

    for n in SUPPORTED_BUMP_TYPES:
        match = re.search(f"{n.upper()}_VERSION = (\\d+)", content)
        if not match:
            raise ValueError(f"Could not find {n.upper()}_VERSION in version.py")
        value = int(match.group(1))
        if n == "major":
            major = value
        elif n == "minor":
            minor = value
        elif n == "patch":
            patch = value
    return Version(f"{major}.{minor}.{patch}")


def main():
    """Execute script."""
    parser = argparse.ArgumentParser(description="Bump version of plexpy")
    parser.add_argument(
        "bump_type",
        help="The type of version bump to perform",
        choices=SUPPORTED_BUMP_TYPES,
    )
    parser.add_argument(
        "--commit", action="store_true", help="Create a version bump commit"
    )
    parser.add_argument(
        "--tag", action="store_true", help="Tag the commit with the release version"
    )
    arguments = parser.parse_args()

    if arguments.tag and not arguments.commit:
        parser.error("--tag requires use of --commit")

    if arguments.commit and subprocess.run(["git", "diff", "--quiet"]).returncode == 1:
        print("Cannot use --commit because git is dirty")
        return

    current = current_version()
    bumped = bump_version(current, arguments.bump_type)
    assert bumped > current, "Bumped version is not newer than old version"

    write_version(bumped)

    subprocess.run(["python", script_dir / "flatpak/update-metainfo-releases.py"])

    if not arguments.commit:
        return

    subprocess.run(["git", "commit", "-nam", f"v{bumped}"])

    if arguments.tag:
        subprocess.run(["git", "tag", str(bumped), "-m", f"v{bumped}"])


if __name__ == "__main__":
    main()
