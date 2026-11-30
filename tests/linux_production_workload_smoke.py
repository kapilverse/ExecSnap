"""Operator-triggered four-workload recovery measurement on one Linux host."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]


def cli(store, *arguments):
    environment = dict(__import__('os').environ, EXECSNAP_STORE=str(store))
    return subprocess.run([sys.executable, str(PROJECT / 'execsnap.py'), *arguments],
                          cwd=PROJECT, env=environment, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          check=True, timeout=180).stdout


def main():
    if sys.platform != 'linux':
        raise SystemExit('run on Linux')
    root = Path(tempfile.mkdtemp(prefix='execsnap-production-workloads-'))
    workloads = []
    restored_pids = []
    try:
        for index in range(2):
            store, data = root / f'cpu-{index}-store', root / f'cpu-{index}-data'
            data.mkdir()
            workloads.append((f'cpu-{index}', store, data,
                              ['python3', 'examples/cpu_simulation.py', str(data / 'state.json')], False))
        for index in range(2):
            store, data = root / f'batch-{index}-store', root / f'batch-{index}-data'
            data.mkdir()
            (data / 'input.txt').write_text('\n'.join(f'record-{n}' for n in range(100)), encoding='utf-8')
            workloads.append((f'batch-{index}', store, data,
                              ['python3', 'examples/batch_worker.py', str(data / 'input.txt'), str(data / 'output.jsonl')], True))
        for name, store, data, command, capture_files in workloads:
            cli(store, 'run', '--checkpointable', name, '--', *command)
        time.sleep(1)
        checkpoint_start = time.monotonic()
        for name, store, data, command, capture_files in workloads:
            args = ['checkpoint-run', name, name + '-base']
            if capture_files:
                args += ['--files', str(data)]
            cli(store, *args)
            cli(store, 'verify', name + '-base')
        checkpoint_seconds = time.monotonic() - checkpoint_start
        stop_start = time.monotonic()
        for name, store, *_ in workloads:
            cli(store, 'stop', name)
        stop_seconds = time.monotonic() - stop_start
        restore_start = time.monotonic()
        for name, store, *_ in workloads:
            cli(store, 'branch', name + '-base', name + '-recovery')
            output = cli(store, 'restore', name + '-recovery')
            cli(store, 'verify', name + '-recovery')
            for line in output.splitlines():
                if 'pid=' in line:
                    restored_pids.append(int(line.rsplit('pid=', 1)[1].split()[0]))
        restore_seconds = time.monotonic() - restore_start
        result = {'workloads': len(workloads), 'checkpoint_seconds': checkpoint_seconds,
                  'stop_seconds': stop_seconds, 'restore_seconds': restore_seconds,
                  'under_ten_minute_restore': restore_seconds < 600}
        print(json.dumps(result, sort_keys=True))
        if not result['under_ten_minute_restore']:
            raise SystemExit('restore target exceeded')
    finally:
        for pid in restored_pids:
            try:
                __import__('os').kill(pid, 9)
            except ProcessLookupError:
                pass
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    main()
