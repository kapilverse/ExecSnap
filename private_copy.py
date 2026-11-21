"""Create independent writable files, using filesystem reflinks where available."""
import errno
import shutil

try:
    from fcntl import FICLONE, ioctl
except ImportError:
    FICLONE = None


class PrivateCopier:
    def __init__(self):
        self.reflinked = 0
        self.copied = 0

    def copy_data(self, source, destination):
        """Populate a new empty file, leaving it ready for random writes."""
        if FICLONE is not None:
            try:
                ioctl(destination.fileno(), FICLONE, source.fileno())
            except OSError as exc:
                if exc.errno not in (errno.EXDEV, errno.EINVAL, errno.EBADF,
                                     errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS):
                    raise
                destination.seek(0)
                destination.truncate()
                source.seek(0)
            else:
                self.reflinked += 1
                return
        shutil.copyfileobj(source, destination, length=1024 * 1024)
        self.copied += 1

    def copy_file(self, source, destination):
        """copytree callback for a new destination in a private tree."""
        with open(source, "rb") as reader, open(destination, "xb") as writer:
            self.copy_data(reader, writer)
        shutil.copystat(source, destination)
        return destination

    def counts(self):
        return {"reflinked_files": self.reflinked, "copied_files": self.copied}
