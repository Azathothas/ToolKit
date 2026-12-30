# SPDX-License-Identifier: 0BSD
"""Checksums covering the logical length, each data extent's position and bytes, and all holes."""

import errno
import hashlib
import os
import struct


def data_extents(stream, size):
    if not hasattr(os, "SEEK_HOLE") or not hasattr(os, "SEEK_DATA"):
        return None
    extents = []
    pos = 0
    try:
        while pos < size:
            try:
                start = os.lseek(stream.fileno(), pos, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                raise
            stop = min(os.lseek(stream.fileno(), start, os.SEEK_HOLE), size)
            if not pos <= start < stop:
                raise ValueError("Invalid filesystem extent")
            extents.append((start, stop - start))
            pos = stop
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            return None
        raise
    finally:
        stream.seek(0)
    return extents


def sparse_checksum(stream, size, extents):
    digest = hashlib.sha256(b"dot-bridge sparse extents v1\0" + struct.pack("!Q", size))
    previous = 0
    for offset, length in extents:
        if length == 0:
            continue
        if offset < previous or length < 0 or offset + length > size:
            raise ValueError("Invalid sparse extent")
        digest.update(struct.pack("!QQ", offset, length))
        stream.seek(offset)
        left = length
        while left:
            data = stream.read(min(left, 1 << 20))
            if not data:
                raise OSError("Sparse data ended during verification")
            digest.update(data)
            left -= len(data)
        previous = offset + length
    return digest.hexdigest()


def file_checksum(stream, info):
    sparse = hasattr(info, "st_blocks") and info.st_blocks * 512 < info.st_size
    if sparse:
        extents = data_extents(stream, info.st_size)
        if extents is not None:
            return sparse_checksum(stream, info.st_size, extents), "sha256-sparse-extents/1"
    return hashlib.file_digest(stream, "sha256").hexdigest(), "sha256"
