# SPDX-License-Identifier: 0BSD
"""Use private creation permissions each time a profile log rolls over."""

from logging.handlers import RotatingFileHandler
from pathlib import Path

from .profile_paths import creation_mode, private_opener


class ProfileRotatingHandler(RotatingFileHandler):
    def __init__(self, filename, *args, **kwargs):
        self._opener = private_opener if creation_mode(Path(filename), None) is not None else None
        super().__init__(filename, *args, **kwargs)

    def _open(self):
        return self._builtin_open(
            self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors, opener=self._opener
        )
