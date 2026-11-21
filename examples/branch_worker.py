"""Finite stateful worker for the live branch workspace integration test."""
import json
from pathlib import Path
import secrets
import sys
import time

data = Path(sys.argv[1])
token = secrets.token_hex(16)
deadline = time.monotonic() + 90
counter = 0
last_mode = None
while time.monotonic() < deadline:
    # Reopen on every iteration so a branch's later bind mount takes effect.
    mode = (data / "mode.txt").read_text().strip()
    if mode != "hold":
        if mode != last_mode:
            first_counter = counter
            last_mode = mode
        counter += 1
        pending = data / "state.tmp"
        pending.write_text(json.dumps({
            "token": token, "mode": mode, "counter": counter, "first_counter": first_counter
        }))
        pending.replace(data / "state.json")
    time.sleep(0.1)
