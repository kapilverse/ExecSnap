#!/usr/bin/env python3
"""Create a verified, portable offline backup of immutable ExecSnap data."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import time

import execsnap
from execsnap_service import ServiceLock

BACKUP_ROOTS = ("refs", "objects", "files", "deltas")


def backup_members(store):
    members = []
    for name in BACKUP_ROOTS:
        root = store / name
        if not root.exists():
            continue
        if root.is_symlink() or not root.is_dir():
            raise ValueError(f"backup root is not a real directory: {root}")
        members.append(root)
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError(f"backup refuses link or special file: {path}")
            members.append(path)
    return members


def create_backup(store, destination):
    store, destination = Path(store).resolve(), Path(destination).resolve()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"backup destination already exists: {destination}")
    if destination.parent == store or store in destination.parents:
        raise ValueError("backup destination must be outside the store")
    destination.parent.mkdir(parents=True, exist_ok=True)
    previous_root = execsnap.ROOT
    execsnap.ROOT = store
    try:
        if not execsnap.audit_store()["ok"]:
            raise RuntimeError("refusing to back up a store that fails fsck")
        manifest = []
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix="execsnap-backup-") as staging:
            archive = Path(staging) / destination.name
            with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
                for path in backup_members(store):
                    arcname = path.relative_to(store).as_posix()
                    tar.add(path, arcname=arcname, recursive=False)
                    if path.is_file():
                        manifest.append({"path": arcname, "bytes": path.stat().st_size,
                                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
                payload = json.dumps({"format": 1, "created_at": time.time(), "files": manifest}, sort_keys=True).encode()
                info = tarfile.TarInfo("manifest.json")
                info.size, info.mode, info.mtime = len(payload), 0o600, int(time.time())
                tar.addfile(info, io.BytesIO(payload))
            archive.replace(destination)
    finally:
        execsnap.ROOT = previous_root
    return {"destination": str(destination), "files": len(manifest), "bytes": destination.stat().st_size}


def main():
    parser = argparse.ArgumentParser(description="Create a verified offline ExecSnap store backup")
    parser.add_argument("destination", help="new .tar.gz file outside the ExecSnap store")
    args = parser.parse_args()
    lock = ServiceLock(execsnap.ROOT / "service.lock")
    lock.acquire()
    print(json.dumps(create_backup(execsnap.ROOT, args.destination), indent=2))


if __name__ == "__main__":
    main()
