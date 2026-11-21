"""Parent-relative storage for CRIU images and captured application files."""
import json
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile

from private_copy import PrivateCopier

ARCHIVE_VERSION = 2
PACK_BYTES = 1024 * 1024


def changed_packs(current, old, block_size):
    """Yield bounded payloads with their destination (offset, length) ranges."""
    payload = bytearray()
    ranges = []
    offset = 0
    changed_end = 0
    while chunk := current.read(block_size):
        if chunk != old.read(block_size):
            if len(payload) + len(chunk) > PACK_BYTES:
                yield ranges, payload
                ranges, payload = [], bytearray()
            if ranges and changed_end == offset:
                ranges[-1][1] += len(chunk)
            else:
                ranges.append([offset, len(chunk)])
            payload.extend(chunk)
            changed_end = offset + len(chunk)
        offset += len(chunk)
    if payload:
        yield ranges, payload


def write_delta(archive, trees, header):
    entries = []
    reused = changed = 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
        for kind, (parent, child) in trees.items():
            for path in sorted(child.rglob("*")):
                rel = path.relative_to(child)
                mode = path.lstat().st_mode
                entry = [kind, rel.as_posix(), stat.S_IMODE(mode), None]
                entries.append(entry)
                if stat.S_ISDIR(mode):
                    continue
                if not stat.S_ISREG(mode):
                    raise ValueError(f"unsupported delta entry: {path}")
                base = parent / rel
                size = path.stat().st_size
                block = 4096 if kind == "images" and path.name.startswith("pages-") else 65536
                patches = []
                entry[3] = [size, patches]
                file_changed = 0
                with path.open("rb") as current, (base if base.is_file() else Path(os.devnull)).open("rb") as old:
                    for ranges, payload in changed_packs(current, old, block):
                        member = f"{len(entries)}-{ranges[0][0]}"
                        out.writestr(member, payload)
                        patches.append([member, ranges])
                        file_changed += len(payload)
                changed += file_changed
                reused += size - file_changed
        out.writestr("manifest", json.dumps(entries))
        out.writestr("header", json.dumps({**header, "version": ARCHIVE_VERSION}))
    return reused, changed


def apply_patches(src, destination, size, patches, version):
    previous_end = 0
    for patch in patches:
        if version == 1:
            # Original archives put a single block in each member.
            offset, member = patch
            info = src.getinfo(member)
            ranges = [(offset, info.file_size)]
        else:
            member, ranges = patch
            info = src.getinfo(member)
        if not ranges or not 0 < info.file_size <= PACK_BYTES:
            raise ValueError("invalid delta payload size")
        data = memoryview(src.read(info))
        cursor = 0
        for offset, length in ranges:
            if (type(offset) is not int or type(length) is not int or length <= 0
                    or offset < previous_end or offset + length > size or cursor + length > len(data)):
                raise ValueError("invalid incremental patch range")
            destination.seek(offset)
            destination.write(data[cursor:cursor + length])
            cursor += length
            previous_end = offset + length
        if cursor != len(data):
            raise ValueError("delta patch lengths do not match the payload")


def expand_delta(src, version, trees):
    copier = PrivateCopier()
    directories = []
    for kind, name, mode, file_spec in json.loads(src.read("manifest")):
        rel = PurePosixPath(name)
        if (kind not in trees or rel.is_absolute() or not rel.parts or ".." in rel.parts
                or "\\" in name or ":" in name or rel.as_posix() != name):
            raise ValueError("invalid path in incremental manifest")
        parent, child = trees[kind]
        dest = child / rel
        if file_spec is None:
            dest.mkdir()
            directories.append((dest, mode))
            continue
        size, patches = file_spec
        if type(size) is not int or size < 0:
            raise ValueError("invalid incremental file size")
        base = parent / rel
        with dest.open("xb") as handle:
            if base.is_file():
                with base.open("rb") as old:
                    copier.copy_data(old, handle)
            handle.truncate(size)
            apply_patches(src, handle, size, patches, version)
        dest.chmod(mode)
    for path, mode in reversed(directories):
        path.chmod(mode)
    return copier.counts()
