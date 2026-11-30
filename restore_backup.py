#!/usr/bin/env python3
"""Verify and restore an ExecSnap engine-store backup into a new directory."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import tarfile
import tempfile


ALLOWED_ROOTS = {"refs", "objects", "files", "deltas", "blocks", "checkpoint_pins"}


def safe_member_path(name):
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or path.parts[0] not in ALLOWED_ROOTS:
        raise ValueError(f"unsafe archive member: {name}")
    if os.name == "nt":
        for part in path.parts:
            if (any(char in '\\:<>"|?*' or ord(char) < 32 for char in part)
                    or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()):
                raise ValueError(f"invalid Windows archive member: {name}")
    return path


def restore_backup(archive_path, destination):
    archive_path, destination = Path(archive_path), Path(destination)
    if not archive_path.is_file() or archive_path.is_symlink():
        raise ValueError("backup archive must be a regular file")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"restore destination already exists: {destination}")
    archive_path, destination = archive_path.resolve(), destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as archive:
        manifest_member = archive.getmember("manifest.json")
        if not manifest_member.isreg():
            raise ValueError("backup manifest must be a regular file")
        manifest = json.loads(archive.extractfile(manifest_member).read())
        if manifest.get("format") != 1 or not isinstance(manifest.get("files"), list):
            raise ValueError("unsupported backup manifest")
        expected = {item["path"]: item for item in manifest["files"]
                    if isinstance(item, dict) and set(item) == {"path", "bytes", "sha256"}}
        if len(expected) != len(manifest["files"]):
            raise ValueError("invalid backup manifest entries")
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix="execsnap-restore-") as staging:
            tree = Path(staging) / "store"
            tree.mkdir()
            tree = tree.resolve(strict=True)
            restored = {}
            directory_modes = []
            for member in archive.getmembers():
                if member.name == "manifest.json":
                    continue
                relative = safe_member_path(member.name)
                target = tree.joinpath(*relative.parts).resolve()
                if not target.is_relative_to(tree / relative.parts[0]):
                    raise ValueError(f"archive member resolves outside its store directory: {member.name}")
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=False)
                    directory_modes.append((target, member.mode & 0o777))
                    continue
                if not member.isreg() or member.name not in expected:
                    raise ValueError(f"unexpected archive member: {member.name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.extractfile(member) as source, target.open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk); output.write(chunk)
                restored[member.name] = {"path": member.name, "bytes": target.stat().st_size,
                                         "sha256": digest.hexdigest()}
                target.chmod(member.mode & 0o777)
            if restored != expected:
                raise ValueError("backup content does not match its manifest")
            for directory, mode in reversed(directory_modes):
                directory.chmod(mode)
            tree.rename(destination)
    return {"destination": str(destination), "files": len(expected)}


def main():
    parser = argparse.ArgumentParser(description="Verify and restore an ExecSnap offline backup")
    parser.add_argument("archive")
    parser.add_argument("destination", help="new empty store directory")
    args = parser.parse_args()
    print(json.dumps(restore_backup(args.archive, args.destination), indent=2))


if __name__ == "__main__":
    main()
