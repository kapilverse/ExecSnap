"""Portable, verified transfer of one checkpoint and its immutable ancestry."""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
import zipfile


FORMAT = "execsnap.migration.v1"
MANIFEST_LIMIT = 16 * 1024 * 1024
HASH = re.compile(r"[0-9a-f]{64}")


def _directory(path):
    if path.is_symlink() or not path.is_dir() or path.resolve() != path:
        raise ValueError(f"expected a real store directory: {path}")


def _pairs(items):
    mapping = {}
    for key, value in items:
        if key in mapping:
            raise ValueError(f"duplicate JSON key: {key}")
        mapping[key] = value
    return mapping


def _metadata(engine, name, ref):
    if not isinstance(name, str):
        raise ValueError("invalid migration snapshot name")
    engine.snapshot_path(name)
    if not isinstance(ref, dict) or not isinstance(ref.get("object"), str) or not HASH.fullmatch(ref["object"]):
        raise ValueError("invalid migration image identifier")
    if ref.get("backend", "criu") != "criu" or any(k in ref for k in ("daemon", "container")):
        raise ValueError("only native process checkpoints support migration")
    parent = ref.get("branched_from")
    if parent is not None:
        if not isinstance(parent, str):
            raise ValueError("invalid migration parent")
        engine.snapshot_path(parent)
    files = ref.get("files_object")
    if files is not None and not engine.valid_files_key(files):
        raise ValueError("invalid migration files identifier")
    if "files_source" in ref and (not isinstance(ref["files_source"], str) or not ref["files_source"]
                                  or "\x00" in ref["files_source"]):
        raise ValueError("invalid migration files source")
    return parent


def _lineage(engine, leaf, read):
    refs = {}
    name = leaf
    if not isinstance(leaf, str):
        raise ValueError("invalid migration leaf")
    while name is not None:
        if name in refs:
            raise ValueError("cycle in migration ancestry")
        engine.snapshot_path(name)
        ref = read(name)
        name, current = _metadata(engine, name, ref), name
        refs[current] = ref
    return dict(reversed(refs.items()))


def _roots(refs):
    roots = {("objects", ref["object"]) for ref in refs.values()}
    roots.update(("files", ref["files_object"]) for ref in refs.values() if ref.get("files_object"))
    return sorted(roots)


def _verify_tree(engine, folder, kind, key):
    _directory(folder)
    actual = engine.digest(folder) if kind == "objects" else engine.files_digest(folder, key)
    if actual != key:
        raise ValueError(f"migration content integrity failure: {kind}/{key}")
    if kind == "objects":
        inventory = folder / "inventory.img"
        if not inventory.is_file() or not inventory.stat().st_size:
            raise ValueError("checkpoint lacks a CRIU inventory")


def _parts(name):
    parts = name.split("/")
    if any(part in ("", ".", "..") or "\\" in part or ":" in part or "\x00" in part
           or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved() for part in parts):
        raise ValueError(f"unsafe migration member name: {name!r}")
    return parts


def _add_tree(archive, folder, kind, key):
    for entry in [folder, *sorted(folder.rglob("*"))]:
        name = (Path(kind) / key / entry.relative_to(folder)).as_posix()
        _parts(name)
        mode = entry.lstat().st_mode
        is_dir = stat.S_ISDIR(mode)
        if not is_dir and not stat.S_ISREG(mode):
            raise ValueError(f"unsupported migration file: {entry}")
        if stat.S_IMODE(mode) & ~0o777:
            raise ValueError(f"unsupported special permission bits: {entry}")
        info = zipfile.ZipInfo(name + ("/" if is_dir else ""))
        info.create_system = 3
        info.external_attr = mode << 16
        if is_dir:
            archive.writestr(info, b"")
        else:
            with entry.open("rb") as source, archive.open(info, "w", force_zip64=True) as dest:
                shutil.copyfileobj(source, dest, 1024 * 1024)


def export_bundle(engine, name, destination):
    """Publish a private, no-overwrite archive containing the selected reference chain."""
    dest = Path(destination).absolute()
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    if dest.parent.resolve().is_relative_to(engine.ROOT):
        raise ValueError("export destination must be outside the store")
    _directory(engine.ROOT / "refs")

    def read_source(ref_name):
        ref_path = engine.snapshot_path(ref_name)
        if ref_path.is_symlink() or not ref_path.is_file():
            raise ValueError(f"missing or unsafe source reference: {ref_name}")
        return engine.read_ref(ref_name)

    refs = _lineage(engine, name, read_source)
    body = json.dumps({"format": FORMAT, "leaf": name, "refs": refs},
                      sort_keys=True, allow_nan=False).encode("utf-8")
    if len(body) > MANIFEST_LIMIT:
        raise ValueError("migration manifest exceeds 16 MiB")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".execsnap-export-") as tmp:
        staged = Path(tmp) / "bundle"
        with staged.open("xb") as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as archive:
                archive.writestr("manifest.json", body)
                for kind, key in _roots(refs):
                    folder = engine.ROOT / kind / key
                    _verify_tree(engine, folder, kind, key)
                    _add_tree(archive, folder, kind, key)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staged, dest)
        engine.sync_directory(dest.parent)
    return dest


def _extract(engine, archive, stage):
    members = archive.infolist()
    if len({i.filename for i in members}) != len(members):
        raise ValueError("duplicate migration bundle member")
    try:
        header = archive.getinfo("manifest.json")
    except KeyError as exc:
        raise ValueError("missing migration manifest") from exc
    if header.file_size > MANIFEST_LIMIT or header.compress_type != zipfile.ZIP_STORED:
        raise ValueError("invalid migration manifest encoding")
    manifest = json.loads(archive.read(header), object_pairs_hook=_pairs)
    if (not isinstance(manifest, dict) or manifest.get("format") != FORMAT
            or not isinstance(manifest.get("refs"), dict)):
        raise ValueError("unsupported migration manifest")
    supplied = manifest["refs"]
    refs = _lineage(engine, manifest.get("leaf"), supplied.get)
    if supplied.keys() != refs.keys():
        raise ValueError("extraneous migration references")
    roots = set(_roots(refs))
    for kind in {kind for kind, _ in roots}:
        (stage / kind).mkdir()
    modes = []
    for member in members:
        if member is header:
            continue
        parts = _parts(member.filename.removesuffix("/"))
        if (len(parts) < 2 or tuple(parts[:2]) not in roots or member.compress_type != zipfile.ZIP_STORED
                or member.flag_bits & 1 or member.orig_filename != member.filename):
            raise ValueError(f"unexpected migration member: {member.filename}")
        mode = member.external_attr >> 16
        if member.create_system != 3 or stat.S_IMODE(mode) & ~0o777:
            raise ValueError("unsupported migration entry attributes")
        path = stage.joinpath(*parts)
        if member.is_dir() and stat.S_ISDIR(mode) and member.file_size == 0:
            path.mkdir()
            modes.append((path, stat.S_IMODE(mode)))
        elif len(parts) > 2 and not member.is_dir() and stat.S_ISREG(mode):
            with archive.open(member) as source, path.open("xb") as destination:
                shutil.copyfileobj(source, destination, 1024 * 1024)
            path.chmod(stat.S_IMODE(mode))
        else:
            raise ValueError("unsupported migration entry type")
    for path, mode in reversed(modes):
        path.chmod(mode)
    for kind, key in roots:
        _verify_tree(engine, stage / kind / key, kind, key)
    return manifest["leaf"], refs


def _existing_ref(engine, name, expected):
    path = engine.snapshot_path(name)
    if path.is_symlink():
        raise ValueError(f"unsafe destination reference: {name}")
    if not path.exists():
        return False
    if engine.read_ref(name) != expected:
        raise FileExistsError(f"conflicting destination reference: {name}")
    return True


def import_bundle(engine, archive):
    """Verify everything before publishing immutable objects and then ancestors first."""
    source = Path(archive)
    if source.is_symlink() or not source.is_file():
        raise ValueError("expected a regular migration bundle")
    staging = engine.ROOT / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    _directory(staging)
    with tempfile.TemporaryDirectory(dir=staging, prefix="import-") as tmp:
        stage = Path(tmp)
        try:
            with zipfile.ZipFile(source) as opened:
                leaf, refs = _extract(engine, opened, stage)
        except zipfile.BadZipFile as exc:
            raise ValueError("invalid or corrupt migration bundle") from exc
        roots = _roots(refs)
        for kind in {"refs", *(kind for kind, _ in roots)}:
            parent = engine.ROOT / kind
            parent.mkdir(exist_ok=True)
            _directory(parent)
        for name, ref in refs.items():
            _existing_ref(engine, name, ref)
        missing = []
        for kind, key in roots:
            dest = engine.ROOT / kind / key
            if dest.exists() or dest.is_symlink():
                _verify_tree(engine, dest, kind, key)
            else:
                missing.append((kind, key))
        for kind, key in missing:
            dest = engine.ROOT / kind / key
            try:
                engine.publish_object(stage / kind / key, dest)
            except OSError:
                if not dest.is_dir():
                    raise
                _verify_tree(engine, dest, kind, key)
        for name, ref in refs.items():
            if not _existing_ref(engine, name, ref):
                try:
                    engine.publish_ref(name, ref)
                except FileExistsError:
                    if not _existing_ref(engine, name, ref):
                        raise
        return leaf
