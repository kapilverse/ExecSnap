"""Finite smoke-test workload; the token is generated once and held in memory."""
import json
from pathlib import Path
import secrets
import sys
import time

state = Path(sys.argv[1])
token = secrets.token_hex(32)
for counter in range(200):
    temporary = state.with_suffix(".tmp")
    temporary.write_text(json.dumps({"token": token, "counter": counter}))
    temporary.replace(state)
    time.sleep(0.1)
