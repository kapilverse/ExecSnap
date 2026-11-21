"""Parent-relative storage for CRIU images and captured application files."""
import json
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile


def write_delta(archive, trees):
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
                with path.open("rb") as current, (base if base.is_file() else Path(os.devnull)).open("rb") as old:
                    offset = 0
                    while chunk := current.read(block):
                        if chunk == old.read(block):
                            reused += len(chunk)
                        else:
                            member = f"{len(entries)}-{offset}"
                            out.writestr(member, chunk)
                            patches.append([offset, member])
                            changed += len(chunk)
                        offset += len(chunk)
        out.writestr("manifest", json.dumps(entries))
    return reused, changed


def expand_delta(archive, trees):
    import shutil
    directories = []
    with zipfile.ZipFile(archive) as src:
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
            base = parent / rel
            with dest.open("xb") as handle:
                if base.is_file():
                    with base.open("rb") as old:
                        shutil.copyfileobj(old, handle)
                handle.truncate(size)
                for offset, member in patches:
                    chunk = src.read(member)
                    if offset < 0 or offset + len(chunk) > size:
                        raise ValueError("invalid incremental block offset")
                    handle.seek(offset)
                    handle.write(chunk)
            dest.chmod(mode)
    for path, mode in reversed(directories):
        path.chmod(mode)
