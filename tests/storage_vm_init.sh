#!/busybox sh
set -eu

[ "$$" = 1 ] || exit 2
export PATH=/bin:/usr/bin

/busybox mkdir -p /bin /proc /dev /usr /project /seed /disk /tmp
/busybox --install -s /bin

mount -t proc proc /proc
mount -t devtmpfs dev /dev

for name in netfs 9pnet 9pnet_virtio 9p; do
    /busybox insmod "/modules/$name.ko"
done

for tag in usr project seed; do
    mount -t 9p -o trans=virtio,version=9p2000.L,ro "$tag" "/$tag"
done

ln -s usr/lib /lib
ln -s usr/lib64 /lib64
mount -t ext4 /dev/vda /disk

export EXECSNAP_STORE=/disk/store PYTHONDONTWRITEBYTECODE=1
cd /project

cli() {
    python3 execsnap.py "$@"
}

if grep -qw phase=interrupt /proc/cmdline; then
    mkdir -p "$EXECSNAP_STORE"
    cp -a /seed/objects /seed/files /seed/refs "$EXECSNAP_STORE/"
    sync

    cli workspace base work
    dd if=/dev/zero of="$EXECSNAP_STORE/workspaces/work/data/payload" bs=1M count=8
    cli workspace-commit work committed
    sync

    dd if=/dev/zero of="$EXECSNAP_STORE/workspaces/work/data/extra" bs=1M count=4

    python3 - <<'PY'
import os, signal, sys
import execsnap
from pathlib import Path

copy = execsnap.shutil.copy2

def interrupted_copy(source, destination, **kwargs):
    if source.name == "payload":
        with source.open("rb") as reader, Path(destination).open("wb") as writer:
            writer.write(reader.read(65536))
            writer.flush()
            print("CUT_HERE", flush=True)
            signal.pause()
    return copy(source, destination, **kwargs)

execsnap.shutil.copy2 = interrupted_copy
sys.argv = ["execsnap", "workspace-commit", "work", "interrupted"]
execsnap.main()
PY

elif grep -qw phase=delta-after /proc/cmdline; then
    cli verify-delta acknowledged
    test ! -e "$EXECSNAP_STORE/deltas/before.zip"
    cli repack-delta acknowledged before

elif grep -qw phase=delta-before /proc/cmdline; then
    cli verify committed
    test ! -e "$EXECSNAP_STORE/refs/interrupted"
    cli fsck

    # Consume space only inside this guest disk, leaving room for diagnostics.
    dd if=/dev/zero of="$EXECSNAP_STORE/workspaces/work/data/extra" bs=1M count=4
    sync

    python3 - <<'PY'
import errno, os

with open("/disk/filler", "wb") as filler:
    offset = 0
    while True:
        try:
            os.posix_fallocate(filler.fileno(), offset, 1048576)
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            break
        offset += 1048576
PY

    if cli workspace-commit work retry >/tmp/failure 2>&1; then
        echo "workspace commit unexpectedly succeeded on full disk"
        exit 1
    fi

    cat /tmp/failure
    grep -q 'No space left on device' /tmp/failure
    test ! -e "$EXECSNAP_STORE/refs/retry"

    rm /disk/filler
    cli verify committed
    cli workspace-commit work retry
    cli verify retry
    cli fsck

    python3 - <<'PY'
import execsnap

revision, images, files = execsnap.delta_parent("retry")
execsnap.save_delta(
    "acknowledged",
    "base",
    images,
    files,
    {**revision, "branched_from": "base"},
)
PY

else
    cli verify-delta acknowledged
    cli verify-delta before

    # An unacknowledged link may survive journal replay. Either outcome
    # must allow a complete, verified archive under this name.
    if [ ! -e "$EXECSNAP_STORE/deltas/after.zip" ]; then
        cli repack-delta acknowledged after
    fi

    cli verify-delta after

    python3 - <<'PY'
import execsnap

expected = execsnap.read_ref("retry")
for name in ("acknowledged", "before", "after"):
    result = execsnap.check_delta(name)
    assert result["parent"] == "base"
    assert all(
        result[key] == expected[key]
        for key in ("object", "files_object")
    )
PY

    cli fsck
    echo RECOVERY_PASSED
    poweroff -f
fi

# Exercise the normal repack command, pausing at its atomic publication link.
python3 - <<'PY'
from pathlib import Path
import signal
import sys
import execsnap

before = "phase=delta-before" in Path("/proc/cmdline").read_text().split()
name = "before" if before else "after"
link = execsnap.os.link

def cut_at_link(source, destination, **kwargs):
    if destination != execsnap.delta_path(name):
        return link(source, destination, **kwargs)
    if not before:
        link(source, destination, **kwargs)
    print("CUT_HERE", flush=True)
    signal.pause()

execsnap.os.link = cut_at_link
sys.argv = ["execsnap", "repack-delta", "acknowledged", name]
execsnap.main()
PY 