# SPDX-License-Identifier: 0BSD
"""Bounded storage for lookups that can be repeated on a cache miss."""


def remember(cache, key, value):
    """Insert under the caller's cache lock, evicting the oldest key at capacity."""
    cache[key] = value
    if len(cache) > 128:
        del cache[next(iter(cache))]
