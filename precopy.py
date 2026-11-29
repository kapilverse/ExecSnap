"""Bounded CRIU pre-copy within one capture operation."""
import os
from pathlib import Path
import shutil

import branch_runtime


def prepare(engine, pid, images, work, rounds):
    if type(rounds) is not int or not 0 <= rounds <= 8:
        raise ValueError("--pre-dump-rounds must be between 0 and 8")
    previous = None
    identity = branch_runtime.identity(pid)
    for index in range(rounds):
        if branch_runtime.identity(pid) != identity:
            raise ValueError("workload identity changed during pre-copy")
        directory = work / f"pre-{index}"
        directory.mkdir()
        options = ["--prev-images-dir", os.path.relpath(previous, directory)] if previous else []
        engine.command("criu", "pre-dump", "-t", str(pid), "-D", str(directory),
                       "-W", str(work), "--track-mem", *options)
        if previous:
            materialize(directory, previous)
        previous = directory
    if branch_runtime.identity(pid) != identity:
        raise ValueError("workload identity changed during pre-copy")
    return (["--prev-images-dir", os.path.relpath(previous, images), "--track-mem"] if previous else []), previous


def materialize(images, previous):
    """CRIU stores a parent link. Persist a private ordinary directory in its place."""
    parent = images / "parent"
    if not parent.is_symlink() or parent.resolve(strict=True) != previous.resolve(strict=True):
        raise ValueError("CRIU did not produce the expected pre-copy parent")
    parent.unlink()
    shutil.copytree(previous, parent)
