"""Where a test can put the keys of a real SSH server (not a test module)."""

import getpass
import os
import tempfile
from pathlib import Path

LOGIN = ["-l", getpass.getuser()]  # The settings of the bridge name `agent`, the user of every machine.


def closed(folder):
    """Only this user or root can write to the folder and to each one above it."""
    folder = Path(folder).resolve()
    return not any(one.stat().st_mode & 0o022 for one in (folder, *folder.parents))


def key_place():
    """sshd takes no keys from below a folder that others can write to, as /tmp. It looks no higher than the home folder
    of the login, where the keys lie on a machine. So that one is used if the folder for temporary files is no good."""
    import pwd  # Windows has none.

    temporary = tempfile.gettempdir()
    return temporary if closed(temporary) else pwd.getpwuid(os.getuid()).pw_dir
