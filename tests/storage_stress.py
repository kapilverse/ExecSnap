"""Bounded concurrent publication stress, not a power-loss simulation.

Run: python tests/storage_stress.py --workers 8 --rounds 100
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import execsnap
from store_lock import locked


def writer(arguments):
    root, worker, rounds, key = arguments
    execsnap.ROOT = Path(root)
    for number in range(rounds):
        with locked(execsnap.ROOT):
            execsnap.publish_ref(f'w{worker}-{number}', {'object': key})
            try:
                execsnap.publish_ref('contested', {'object': key, 'winner': worker})
            except FileExistsError:
                pass
    return rounds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--rounds', type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.workers <= 32 or not 1 <= args.rounds <= 10000:
        parser.error('workers must be 1..32; rounds must be 1..10000')
    with tempfile.TemporaryDirectory(prefix='execsnap-stress-') as temporary:
        execsnap.ROOT = Path(temporary)
        staged = execsnap.ROOT / 'seed'
        staged.mkdir()
        (staged / 'inventory.img').write_bytes(os.urandom(1024 * 1024))
        key = execsnap.digest(staged)
        target = execsnap.ROOT / 'objects' / key
        target.parent.mkdir()
        execsnap.publish_object(staged, target)
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            completed = sum(pool.map(writer, [(temporary, n, args.rounds, key) for n in range(args.workers)]))
        with locked(execsnap.ROOT):
            report = execsnap.audit_store()
            count = len(list((execsnap.ROOT / 'refs').iterdir()))
            if not report['ok'] or count != completed + 1:
                raise RuntimeError(report)
            if list((execsnap.ROOT / 'staging').iterdir()):
                raise RuntimeError('publication leaked staging files')
        print(json.dumps({'workers': args.workers, 'acknowledged_writes': completed,
                          'duplicate_attempts': completed, 'verified_refs': count, 'audit_ok': True}))


if __name__ == '__main__':
    main()
