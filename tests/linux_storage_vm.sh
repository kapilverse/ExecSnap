#!/usr/bin/env bash
# Run with a bootable Linux kernel, static busybox, and a real store containing
# a checkpoint named base with captured files. The seed is mounted read-only.
set -euo pipefail

kernel=$(realpath "${1:?supply a kernel with built-in virtio, 9p, and ext4}")
seed=$(realpath "${2:?supply a seed store}")
project=$(cd "$(dirname "$0")/.." && pwd)

test -s "$seed/refs/base"

scratch=$(mktemp -d)
echo "VM diagnostics: $scratch"
cd "$scratch"

mkdir initrd
cp "$(command -v busybox)" initrd/busybox
cp "$project/tests/storage_vm_init.sh" initrd/init

modules=/lib/modules/$(uname -r)
mkdir -p initrd/modules
for name in netfs 9pnet 9pnet_virtio 9p; do
    path=$(modinfo -n "$name")
    zstd -dc "$path" >"initrd/modules/$name.ko"
done

chmod 755 initrd/init
(cd initrd && find . | busybox cpio -o -H newc) >initrd.cpio

truncate -s 128M disk.raw
mkfs.ext4 -q -F disk.raw

guest() {
    exec qemu-system-x86_64 -machine accel=kvm:tcg -m 384 -nographic -no-reboot \
        -monitor none -nic none -kernel "$kernel" -initrd initrd.cpio \
        -append "console=ttyS0 quiet panic=1 phase=$1" \
        -drive file=disk.raw,format=raw,if=virtio,cache=none \
        -virtfs local,path=/usr,mount_tag=usr,security_model=none,readonly=on \
        -virtfs local,path="$project",mount_tag=project,security_model=none,readonly=on \
        -virtfs local,path="$seed",mount_tag=seed,security_model=none,readonly=on
}

# Signal QEMU itself (the subshell is replaced by the emulator).
guest_pid=
trap 'if [[ -n "$guest_pid" ]]; then kill "$guest_pid" 2>/dev/null || true; fi' EXIT

for phase in interrupt delta-before delta-after recover; do
    (guest "$phase") >"$phase.log" 2>&1 &
    guest_pid=$!

    marker=CUT_HERE
    [[ $phase == recover ]] && marker=RECOVERY_PASSED

    for ((i=0; i<600; i++)); do
        grep -q "^$marker" "$phase.log" && break
        kill -0 "$guest_pid" 2>/dev/null || break
        sleep 0.2
    done

    grep -q "^$marker" "$phase.log" || {
        tail -30 "$phase.log"
        exit 1
    }

    if [[ $phase != recover ]]; then
        kill -KILL "$guest_pid"
    fi

    wait "$guest_pid" || [[ $phase != recover ]]
    guest_pid=
done

echo "PASS: interrupted commit, ENOSPC, and delta recovery before and after publication"