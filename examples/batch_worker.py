"""Restart-safe local batch worker for checkpoint validation.

Input files contain one record per line. Each committed output line names the
input record, making duplicate processing visible during restore testing.
"""
import hashlib
import json
from pathlib import Path
import sys
import time

source, output = Path(sys.argv[1]), Path(sys.argv[2])
records = source.read_text(encoding="utf-8").splitlines()
completed = 0
while completed < len(records):
    record = records[completed]
    digest = hashlib.sha256(record.encode()).hexdigest()
    item = {"index": completed, "digest": digest, "value": record.upper()}
    temporary = output.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        if output.exists():
            stream.write(output.read_text(encoding="utf-8"))
        stream.write(json.dumps(item) + "\n")
    temporary.replace(output)
    completed += 1
    time.sleep(0.1)
