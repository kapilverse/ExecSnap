"""Compare delta scan CPU overhead; run from the repository root."""
import io
import json
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from incremental import changed_packs
from test_delta_windows import reference

base = b'A' * (64 * 1024 * 1024)
report = {}
for name, child in [('unchanged', base), ('sparse', base[:32*1024*1024] + b'B'*4096 + base[32*1024*1024+4096:]),
                    ('full', b'B' * len(base))]:
    samples = {'original': [], 'windowed': []}
    for _ in range(5):
        for label, fn in [('original', reference), ('windowed', changed_packs)]:
            start = time.perf_counter()
            changed = sum(len(payload) for _, payload in fn(io.BytesIO(child), io.BytesIO(base), 4096))
            samples[label].append((time.perf_counter()-start)*1000)
    report[name] = {'changed_bytes': changed, 'median_ms': {k: statistics.median(v) for k,v in samples.items()}}
print(json.dumps(report, indent=2))
