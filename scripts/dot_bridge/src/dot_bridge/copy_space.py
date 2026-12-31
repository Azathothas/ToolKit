# SPDX-License-Identifier: 0BSD
"""Read-only capacity planning for the filesystem where each copy stage will live."""

import errno
import os
import shutil
import stat
from collections import namedtuple


HOST_ROOM_BYTES = 2 * 10**9
Room = namedtuple("Room", "bytes inodes block sparse", defaults=(None,))
Job = namedtuple("Job", "index data before stage_inodes")


def available(path):
    try:
        if hasattr(os, "statvfs"):
            stats = os.statvfs(path)
            unit = stats.f_frsize or stats.f_bsize
            if not 0 < unit < 2**32 or stats.f_bavail < 0:
                return None
            inodes = stats.f_favail if stats.f_files > 0 and 0 <= stats.f_favail < 2**63 else None
            return Room(max(0, stats.f_bavail * unit - HOST_ROOM_BYTES), inodes, unit)
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            sectors, block = wintypes.DWORD(), wintypes.DWORD()
            free, total = wintypes.DWORD(), wintypes.DWORD()
            if ctypes.windll.kernel32.GetDiskFreeSpaceW(
                str(path.anchor), ctypes.byref(sectors), ctypes.byref(block), ctypes.byref(free), ctypes.byref(total)
            ):
                unit = sectors.value * block.value
                if 0 < unit < 2**32:
                    flags = wintypes.DWORD()
                    known = ctypes.windll.kernel32.GetVolumeInformationW(
                        str(path.anchor), None, 0, None, None, ctypes.byref(flags), None, 0
                    )
                    sparse = bool(flags.value & 0x40) if known else None
                    return Room(max(0, shutil.disk_usage(path).free - HOST_ROOM_BYTES), None, unit, sparse)
    except (OSError, NotImplementedError):
        pass
    return None


def fits(room, data, inodes):
    return data <= room.bytes and (room.inodes is None or inodes <= room.inodes)


def layout(root, rows, folders, entry, missing_root, progress):
    """Missing directories inherit their parent's volume. Open existing directories without following redirects."""
    device = os.fstat(root.fd).st_dev
    rooms = {device: available(root.path)}
    places = {(): (device, not missing_root)}
    for position, i in enumerate(folders):
        if position % 512 == 0:
            progress()
        parts = tuple(rows[i][0])
        if not parts:
            continue
        parent_device, exists = places[parts[:-1]]
        place = (parent_device, False)
        if exists:
            try:
                with entry(parts) as (parent, leaf), parent.subdir(leaf) as directory:
                    dev = os.fstat(directory.fd).st_dev
                    if dev not in rooms:
                        rooms[dev] = available(directory.path)
                    place = (dev, True)
            except FileNotFoundError:
                pass
        places[parts] = place
    return rooms, places


def released(info, unit):
    if info is None:
        return 0
    if hasattr(info, "st_blocks"):
        return info.st_blocks * 512
    # A compressed or sparse Windows file need not occupy its logical size.
    if getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_COMPRESSED | stat.FILE_ATTRIBUTE_SPARSE_FILE):
        return None
    if stat.S_ISREG(info.st_mode):
        return (info.st_size + unit - 1) // unit * unit
    return 0


def stage_order(room, jobs, directories, links):
    """A replacement holds both inodes until publication. Spend recovered space before staging growing files."""
    # A shared destination inode releases its allocation only when its last
    # name is replaced. Keep such replacements together when all names are known.
    by_inode = {}
    for job in jobs:
        old = job.before
        key = (old.st_dev, old.st_ino) if old is not None and old.st_ino else (None, job.index)
        by_inode.setdefault(key, []).append(job)
    groups = []
    for group in by_inode.values():
        old = group[0].before
        if old is not None and old.st_ino and len(group) == old.st_nlink:
            credit = released(old, room.block)
            if credit is None:
                return []  # The compressed allocation cannot be measured on this volume.
            groups.append((group, sum(j.data for j in group), credit, True))
        else:
            groups.extend(([j], j.data, 0, False) for j in group)
    groups.sort(key=lambda g: (not g[3], g[1] > g[2], g[1] if g[1] <= g[2] else -g[2]))
    data = peak = 0
    inodes = most = directories
    ordered = []
    removed = {}
    for group, _, credit, releases_inode in groups:
        for job in group:
            ordered.append(job.index)
            data += job.data
            # A named stage writes one short lock record until publication.
            peak = max(peak, data + (room.block if job.stage_inodes > 1 else 0))
            most = max(most, inodes + job.stage_inodes)
            inodes += 1
            if job.before is not None:
                key = job.before.st_dev, job.before.st_ino
                removed[key] = removed.get(key, 0) + 1
        data -= credit
        inodes -= releases_inode
    # The receiver installs hard links first, then symbolic links.
    for creates, old in sorted(links, key=lambda link: link[0]):
        most = max(most, inodes + creates)
        inodes += creates
        if old is not None and old.st_ino:
            key = old.st_dev, old.st_ino
            removed[key] = removed.get(key, 0) + 1
            inodes -= removed[key] == old.st_nlink
    if not fits(room, peak, most):
        free_nodes = "unreported" if room.inodes is None else str(room.inodes)
        raise OSError(
            errno.ENOSPC,
            f"Copy needs {peak} staging bytes and {most} free inodes. The destination has {room.bytes} bytes "
            f"after its {HOST_ROOM_BYTES}-byte reserve and {free_nodes} free inodes. Free space or choose another volume.",
        )
    # Only serialize stages when overlapping them could exhaust the budget.
    if not fits(room, sum(j.data + room.block for j in jobs), directories + 3 * len(jobs) + sum(c for c, _ in links)):
        return ordered
    return []


def plan(
    root,
    rows,
    folders,
    links,
    entry,
    missing_root,
    total,
    inspect_files,
    staging_name,
    small_limit,
    progress,
):
    """Return compared files and an optional publication order. Unknown allocations retain the normal receiver."""
    try:
        rooms, places = layout(root, rows, folders, entry, missing_root, progress)
    except (OSError, KeyError):
        return {}, []
    tight = {
        dev for dev, room in rooms.items() if room and not fits(room, total + 2 * len(rows) * room.block, 3 * len(rows))
    }
    if not tight:
        return {}, []
    groups = {dev: [] for dev in tight}
    for i, (parts, size) in enumerate(rows):
        place = places.get(tuple(parts[:-1]))
        if place is None:
            return {}, []
        dev, exists = place
        if dev in groups and size is not None:
            groups[dev].append((i, exists))
    matched, order = {}, []
    for dev, entries in groups.items():
        room = rooms[dev]
        directories = sum(not exists for d, exists in places.values() if d == dev)
        regular = {}
        link_steps = []
        for position, (i, exists) in enumerate(entries):
            if position % 512 == 0:
                progress()
            current = None
            if exists:
                with entry(rows[i][0]) as (parent, leaf):
                    current = parent.existing(leaf)
                    if i not in links and parent.existing(staging_name(leaf)) is not None:
                        break  # The allocation shared with an interrupted stage is unknown.
            if i in links:
                link_steps.append((int("symlink" in links[i]), current))
            else:
                regular[i] = current
        else:
            jobs = []
            for i, match, data in inspect_files(regular, room):
                if match is not None:
                    matched[i] = match
                    continue
                current = regular[i]
                if data is None:
                    break
                # An anonymous new small file uses just the final inode. Support
                # for linking it may only be determined at publication time.
                anonymous = current is None and i and 0 < rows[i][1] <= small_limit
                jobs.append(Job(i, data, current, 1 if anonymous else 3))
            else:
                order.extend(stage_order(room, jobs, directories, link_steps))
    return matched, order
