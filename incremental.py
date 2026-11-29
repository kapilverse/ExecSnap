"""Parent-relative storage for CRIU images and captured application files."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile

from private_copy import PrivateCopier

ARCHIVE_VERSION = 3
PACK_BYTES = 1024 * 1024


def changed_packs(current, old, block_size):
    """Yield bounded payloads with their destination (offset, length) ranges."""
    payload = bytearray()
    ranges = []
    offset = 0
    changed_end = 0
    # Compare large equal windows in C; inspect individual blocks only when
    # a window differs. Keep the existing on-disk pack layout unchanged.
    window_size = max(block_size, 65536 // block_size * block_size)
    while window := current.read(window_size):
        previous = old.read(window_size)
        if window == previous:
            offset += len(window)
            continue
        changed_blocks = 0
        for start in ((0,) if window_size == block_size else range(0, len(window), block_size)):
            chunk = window if window_size == block_size else window[start:start + block_size]
            if chunk == (previous if window_size == block_size else previous[start:start + block_size]):
                offset += len(chunk)
                continue
            changed_blocks += 1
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
        # Dense rewrites benefit from the simpler streaming block loop.
        if changed_blocks * block_size > len(window) // 2:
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
            break
    if payload:
        yield ranges, payload


def write_delta(archive, trees, header, block_store=None):
    entries = []
    reused = changed = 0
    stored = set()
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
                        member = "blocks/" + hashlib.sha256(payload).hexdigest()
                        if member not in stored:
                            if block_store is None:
                                out.writestr(member, payload)
                            else:
                                store_block(block_store, member[7:], payload)
                            stored.add(member)
                        patches.append([member, ranges])
                        file_changed += len(payload)
                changed += file_changed
                reused += size - file_changed
        out.writestr("manifest", json.dumps(entries))
        out.writestr("header", json.dumps({**header, "version": 4 if block_store else ARCHIVE_VERSION,
                                            **({"blocks": sorted(stored)} if block_store else {})}))
    return reused, changed


def apply_patches(src, destination, size, patches, version, block_store=None):
    previous_end = 0
    if version not in (1, 2, 3, 4):
        raise ValueError("unsupported delta version")
    for patch in patches:
        if version == 1:
            # Original archives put a single block in each member.
            offset, member = patch
            info = src.getinfo(member)
            ranges = [(offset, info.file_size)]
        else:
            member, ranges = patch
            info = None if version == 4 else src.getinfo(member)
        payload = read_block(block_store, member) if version == 4 else src.read(info)
        if not ranges or not 0 < len(payload) <= PACK_BYTES:
            raise ValueError("invalid delta payload size")
        if version in (3, 4) and member != "blocks/" + hashlib.sha256(payload).hexdigest():
            raise ValueError("delta block hash mismatch")
        data = memoryview(payload)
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


def expand_delta(src, version, trees, block_store=None):
    copier = PrivateCopier()
    directories = []
    seen = set()
    names = src.namelist()
    if len(names) != len(set(names)):
        raise ValueError("duplicate archive members")
    for kind, name, mode, file_spec in json.loads(src.read("manifest")):
        rel = PurePosixPath(name)
        if (kind not in trees or rel.is_absolute() or not rel.parts or ".." in rel.parts
                or "\\" in name or ":" in name or rel.as_posix() != name):
            raise ValueError("invalid path in incremental manifest")
        if (kind, name) in seen or type(mode) is not int or not 0 <= mode <= 0o7777:
            raise ValueError("duplicate entry or invalid mode in incremental manifest")
        seen.add((kind, name))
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
            apply_patches(src, handle, size, patches, version, block_store)
        dest.chmod(mode)
    for path, mode in reversed(directories):
        path.chmod(mode)
    return copier.counts()


def read_block(store, member):
    if not isinstance(member, str) or not member.startswith("blocks/"):
        raise ValueError("invalid shared block name")
    key = member[7:]
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key) or store is None:
        raise ValueError("invalid shared block identifier")
    path = Path(store) / key
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= PACK_BYTES:
        raise ValueError("missing or invalid shared delta block")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != key:
        raise ValueError("shared delta block hash mismatch")
    return payload


def store_block(store, key, payload):
    import tempfile
    store = Path(store)
    store.mkdir(parents=True, exist_ok=True)
    target = store / key
    if target.exists() or target.is_symlink():
        read_block(store, "blocks/" + key)
        return
    fd, temporary = tempfile.mkstemp(dir=store, prefix=".block-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            read_block(store, "blocks/" + key)
        if os.name == "posix":
            directory = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)
