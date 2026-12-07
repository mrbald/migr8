"""Build or verify the standalone archive of a migr8 release wheel."""

import argparse
import re
import stat
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile, ZipInfo

_ENTRYPOINT = b"from migr8.cli import main\n\nraise SystemExit(main())\n"


def _read(archive: ZipFile) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for entry in archive.infolist():
        path = PurePosixPath(entry.filename)
        if path.is_absolute() or ".." in path.parts or str(path) != entry.filename.rstrip("/"):
            raise ValueError(f"invalid archive path {entry.filename!r}")
        if entry.is_dir():
            continue
        if entry.filename in files:
            raise ValueError(f"duplicate archive member {entry.filename}")
        files[entry.filename] = archive.read(entry)
    return files


def payload(wheel: Path, zipapp: Path) -> dict[str, bytes]:
    match = re.fullmatch(r"migr8-([^-]+)-py3-none-any\.whl", wheel.name)
    if not match:
        raise ValueError("expected the migr8 py3-none-any wheel")
    version = match[1]
    if zipapp.name != f"migr8-{version}.pyz":
        raise ValueError(f"expected archive name migr8-{version}.pyz")

    with ZipFile(wheel) as archive:
        files = _read(archive)
    dist_info = f"migr8-{version}.dist-info"
    wheel_info = BytesParser().parsebytes(files[f"{dist_info}/WHEEL"])
    if wheel_info["Root-Is-Purelib"] != "true" or wheel_info.get_all("Tag") != ["py3-none-any"]:
        raise ValueError("expected a pure py3-none-any wheel")
    if any(not name.startswith(("migr8/", f"{dist_info}/")) for name in files):
        raise ValueError("the wheel may contain only migr8 and its distribution metadata")
    if "migr8/cli.py" not in files:
        raise ValueError("migr8/cli.py is missing from the wheel")

    files["__main__.py"] = _ENTRYPOINT
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="compare the archive with the wheel")
    parser.add_argument("wheel", type=Path)
    parser.add_argument("zipapp", type=Path)
    args = parser.parse_args()

    try:
        expected = payload(args.wheel, args.zipapp)
        if args.verify:
            with ZipFile(args.zipapp) as archive:
                actual = _read(archive)
            if actual != expected:
                changed = sorted(
                    name
                    for name in expected.keys() | actual
                    if expected.get(name) != actual.get(name)
                )
                raise ValueError(f"archive payload differs: {', '.join(changed)}")
        else:
            args.zipapp.parent.mkdir(parents=True, exist_ok=True)
            with ZipFile(args.zipapp, "x") as archive:
                # Fixed ZIP metadata and stored entries give reproducible bytes across hosts.
                for name, data in sorted(expected.items()):
                    entry = ZipInfo(name)
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFREG | 0o644) << 16
                    archive.writestr(entry, data)
    except (BadZipFile, KeyError, OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
