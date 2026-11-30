"""Create a verified online SQLite coordinator backup without replacing files."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile


def backup(database, destination):
    source = Path(database).resolve(strict=True)
    target = Path(destination).absolute()
    if not source.is_file() or target.exists() or target.is_symlink():
        raise ValueError('source must exist and destination must be new')
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.execsnap-db-', dir=target.parent)
    os.close(descriptor)
    try:
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as reader:
            with closing(sqlite3.connect(temporary)) as writer:
                reader.backup(writer)
                result = writer.execute('PRAGMA integrity_check').fetchall()
                if result != [('ok',)]:
                    raise ValueError('coordinator backup failed integrity check')
                if not writer.execute("SELECT value FROM cluster_config WHERE key='id'").fetchone():
                    raise ValueError('coordinator backup has no cluster identity')
        with open(temporary, 'r+b') as stream:
            os.fsync(stream.fileno())
        os.link(temporary, target)
        if os.name == 'posix':
            directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    backup(args.database, args.destination)
    print(f'Coordinator backup created: {args.destination}')


if __name__ == '__main__':
    main()
