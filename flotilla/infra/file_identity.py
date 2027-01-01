"""Read local file generation evidence from Linux statx."""

import ctypes
import os
from pathlib import Path

AT_FDCWD = -100
AT_SYMLINK_NOFOLLOW = 0x100
STATX_INO = 0x100
STATX_BTIME = 0x800


class _Timestamp(ctypes.Structure):
    """Represent the fixed-width Linux statx timestamp."""

    _fields_ = [
        ("seconds", ctypes.c_int64),
        ("nanoseconds", ctypes.c_uint32),
        ("reserved", ctypes.c_int32),
    ]


class _Statx(ctypes.Structure):
    """Represent Linux statx through the device fields and reserve its full buffer."""

    _fields_ = [
        ("mask", ctypes.c_uint32),
        ("block_size", ctypes.c_uint32),
        ("attributes", ctypes.c_uint64),
        ("nlink", ctypes.c_uint32),
        ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32),
        ("mode", ctypes.c_uint16),
        ("pad", ctypes.c_uint16),
        ("inode", ctypes.c_uint64),
        ("size", ctypes.c_uint64),
        ("blocks", ctypes.c_uint64),
        ("attributes_mask", ctypes.c_uint64),
        ("atime", _Timestamp),
        ("btime", _Timestamp),
        ("ctime", _Timestamp),
        ("mtime", _Timestamp),
        ("rdev_major", ctypes.c_uint32),
        ("rdev_minor", ctypes.c_uint32),
        ("dev_major", ctypes.c_uint32),
        ("dev_minor", ctypes.c_uint32),
        ("reserve", ctypes.c_uint8 * 112),
    ]


_statx = getattr(ctypes.CDLL(None), "statx", None)
if _statx is not None:
    _statx.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(_Statx),
    ]
    _statx.restype = ctypes.c_int


def birth_ns(path: Path, info: os.stat_result) -> int | None:
    """Return the observed inode's birth time when its filesystem reports it."""
    if (born := getattr(info, "st_birthtime_ns", None)) is not None:
        return born
    if _statx is None:
        return None
    metadata = _Statx()
    wanted = STATX_INO | STATX_BTIME
    if _statx(AT_FDCWD, os.fsencode(path), AT_SYMLINK_NOFOLLOW, wanted, metadata) != 0:
        return None
    if metadata.mask & wanted != wanted or (
        metadata.dev_major,
        metadata.dev_minor,
        metadata.inode,
    ) != (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino):
        return None
    return metadata.btime.seconds * 1_000_000_000 + metadata.btime.nanoseconds
