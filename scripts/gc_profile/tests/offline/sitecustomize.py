"""Imported at start-up by every Python a test starts (tests/conftest.py puts this directory on PYTHONPATH):
the same offline guard as the pytest process's, for good."""

import gcp_offline_guard

gcp_offline_guard.install()
