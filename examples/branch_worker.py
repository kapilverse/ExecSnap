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
while time.monotonic() < deadline:
    # Reopen on every iteration so a branch's later bind mount takes effect.
    mode = (data / "mode.txt").read_text().strip()
    if mode != "hold":
        counter += 1
        (data / "state.json").write_text(json.dumps({
            "token": token, "mode": mode, "counter": counter
        }))
    time.sleep(0.1)
