"""Check the installed migr8 license metadata and files against the build inputs."""

import sys
from importlib.metadata import distribution
from pathlib import Path


def check_installed_licenses(source: Path) -> None:
    dist = distribution("migr8")
    expression = dist.metadata["License-Expression"]
    if expression != "AGPL-3.0-only":
        sys.exit(f"License-Expression metadata is {expression!r}, expected 'AGPL-3.0-only'")

    expected = {"LICENSE", "LICENSING.md", "COMMERCIAL.md"}
    declared = set(dist.metadata.get_all("License-File") or ())
    if declared != expected:
        sys.exit(f"License-File metadata {sorted(declared)} != {sorted(expected)}")

    files = {
        entry.name: entry
        for entry in dist.files or ()
        if entry.parent.name == "licenses" and entry.parent.parent.name.endswith(".dist-info")
    }
    for name in sorted(expected):
        entry = files.get(name)
        if entry is None:
            sys.exit(f"installed license file unavailable in the dist-info: {name}")
        installed = Path(str(dist.locate_file(entry)))
        if not installed.is_file():
            sys.exit(f"installed license file missing: {installed}")
        if installed.read_bytes() != (source / name).read_bytes():
            sys.exit(f"installed license file {installed} differs from {source / name}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <source-dir>")
    check_installed_licenses(Path(sys.argv[1]))
