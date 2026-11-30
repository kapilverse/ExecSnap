"""Long-running, checkpoint-friendly CPU simulation.

It keeps a rolling state in memory and atomically publishes progress so an
operator can verify that restore resumes from the saved iteration.
"""
import hashlib
import json
from pathlib import Path
import sys
import time

state = Path(sys.argv[1])
token = hashlib.sha256(b"execsnap-cpu-simulation").hexdigest()
iteration = 0
accumulator = 0
while True:
    accumulator = (accumulator * 1664525 + iteration + 1013904223) & 0xFFFFFFFF
    payload = {"token": token, "iteration": iteration, "accumulator": accumulator}
    temporary = state.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    temporary.replace(state)
    iteration += 1
    time.sleep(0.05)
