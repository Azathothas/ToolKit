# SPDX-License-Identifier: 0BSD
"""Read-only capacity planning for the filesystem where each copy stage will live."""

import errno
import os
import shutil
import stat
from collections import namedtuple


HOST_ROOM_BYTES = 2 * 10**9
Room = namedtuple("Room", "bytes inodes block sparse", defaults=(None,))
Job = namedtuple("Job", "index data released releases_inode stage_inodes")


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
    if info is None or info.st_nlink != 1:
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
    jobs.sort(
        key=lambda j: (
            not j.releases_inode,
            j.data > j.released,
            j.data if j.data <= j.released else -j.released,
        )
    )
    data = peak = 0
    inodes = most = directories
    for job in jobs:
        peak = max(peak, data + job.data)
        # The stage directory and its lock also live until the data file is published.
        most = max(most, inodes + job.stage_inodes)
        data += job.data - job.released
        inodes += 1 - job.releases_inode
    for creates, removes in sorted(links):
        most = max(most, inodes + creates)
        inodes += creates - removes
    if not fits(room, peak, most):
        free_nodes = "unreported" if room.inodes is None else str(room.inodes)
        raise OSError(
            errno.ENOSPC,
            f"Copy needs {peak} data bytes and {most} free inodes. The destination has {room.bytes} bytes "
            f"after its {HOST_ROOM_BYTES}-byte reserve and {free_nodes} free inodes. Free space or choose another volume.",
        )
    # Only serialize stages when overlapping them could exhaust the budget.
    if not fits(room, sum(j.data for j in jobs), directories + 3 * len(jobs) + sum(c for c, _ in links)):
        return [j.index for j in jobs]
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
    same_link,
    small_limit,
    progress,
):
    """Return compared files and an optional publication order. Unknown allocations retain the normal receiver."""
    try:
        rooms, places = layout(root, rows, folders, entry, missing_root, progress)
    except (OSError, KeyError):
        return {}, []
    tight = {
        dev for dev, room in rooms.items() if room and not fits(room, total + len(rows) * room.block, 3 * len(rows))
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
                    if i in links and same_link(parent, leaf, current, links[i]):
                        continue
                    if i not in links and parent.existing(staging_name(leaf)) is not None:
                        break  # The allocation shared with an interrupted stage is unknown.
            if i in links:
                link_steps.append((int("symlink" in links[i]), int(current is not None and current.st_nlink == 1)))
            else:
                regular[i] = current
        else:
            jobs = []
            for i, match, data in inspect_files(regular, room):
                if match is not None:
                    matched[i] = match
                    continue
                current = regular[i]
                old = released(current, room.block)
                if old is None or data is None:
                    break
                # An anonymous new small file uses just the final inode. Support
                # for linking it may only be determined at publication time.
                anonymous = current is None and i and 0 < rows[i][1] <= small_limit
                jobs.append(
                    Job(i, data, old, int(current is not None and current.st_nlink == 1), 1 if anonymous else 3)
                )
            else:
                order.extend(stage_order(room, jobs, directories, link_steps))
    return matched, order
