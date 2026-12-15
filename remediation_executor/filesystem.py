"""Local POSIX file checks for the isolated gateway, without automatic repair."""
import os
import stat
from pathlib import Path


def protected_parent(path):
    path = Path(path)
    if not path.is_absolute() or path.name in ('', '.', '..'):
        raise ValueError('Absolute protected file path required')
    parent = path.parent
    # Deployment must also protect all ancestors and mount boundaries.
    info = parent.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o022):
        raise ValueError('Untrusted file directory')
    return path


def private_ledger_identity(path):
    path = protected_parent(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError('Ledger must be a private regular file owned by the gateway')
    return info.st_dev, info.st_ino


def read_protected(path, maximum):
    """Reject symlinks, special files, untrusted writers, and oversized input."""
    path = protected_parent(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022
                or info.st_size > maximum):
            raise ValueError('Untrusted or oversized protected file')
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError('Oversized protected file')
        return data
