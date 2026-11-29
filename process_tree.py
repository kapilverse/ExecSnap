"""Describe a CRIU process tree while its post-dump hook holds the tasks frozen."""
import json
import os
from pathlib import Path
import sys


def describe(pid, proc=Path("/proc")):
    if type(pid) is not int or pid <= 1:
        raise ValueError("process-tree root must be greater than 1")
    pending = [pid]
    records = []
    seen = set()
    while pending:
        current = pending.pop()
        if current in seen:
            raise ValueError("inconsistent process tree")
        seen.add(current)
        directory = proc / str(current)
        fields = (directory / "stat").read_bytes().rsplit(b")", 1)[1].split()
        if fields[0] in (b"Z", b"X"):
            raise ValueError("exited task in checkpoint tree")
        threads = sorted(int(path.name) for path in (directory / "task").iterdir())
        children = []
        for thread in threads:
            children.extend(int(value) for value in
                            (directory / "task" / str(thread) / "children").read_text().split())
        records.append({"pid": current, "parent": int(fields[1]),
                        "start_ticks": int(fields[19]), "threads": threads})
        pending.extend(children)
    return {"root": pid, "processes": sorted(records, key=lambda row: row["pid"]),
            "process_count": len(records), "thread_count": sum(len(row["threads"]) for row in records)}


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(describe(int(sys.argv[1]))))
