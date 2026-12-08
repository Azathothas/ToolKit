"""A `keyring` backend that keeps the official CLI's token in the profile's secrets.

`gc_profile colab ...` runs the official CLI with
    PYTHON_KEYRING_BACKEND=gcprofile.keyring_backend.ProfileKeyring
    GC_PROFILE_DIR=<profile directory>
so its single global entry ("google-colab-cli", "oauth_token") lands in that
profile's sealed `token` secret - the same one `gc_profile login` writes -
instead of the one Windows Credential Manager slot every account would share.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from .secrets import SecretStore

PROFILE_DIR_ENV = "GC_PROFILE_DIR"
UPSTREAM_SLOT = ("google-colab-cli", "oauth_token")


def _slot(service: str, username: str) -> str:
    if (service, username) == UPSTREAM_SLOT:
        return "token"
    digest = hashlib.sha256(f"{service}\0{username}".encode("utf-8")).hexdigest()[:32]
    return f"kr-{digest}"


class ProfileKeyring(KeyringBackend):
    priority = 1  # only ever selected explicitly through PYTHON_KEYRING_BACKEND

    def _store(self) -> SecretStore:
        root = os.environ.get(PROFILE_DIR_ENV)
        if not root:
            raise RuntimeError(f"{PROFILE_DIR_ENV} is not set; run the CLI through gc_profile")
        return SecretStore(Path(root))

    def get_password(self, service: str, username: str) -> str | None:
        value = self._store().get(_slot(service, username))
        if value is None:
            return None
        text = value.decode("utf-8")
        quota = os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
        if quota and (service, username) == UPSTREAM_SLOT:
            # google-auth sends x-goog-user-project for a token that carries
            # quota_project_id (the env var alone only reaches ADC).
            import json

            try:
                data = json.loads(text)
                data.setdefault("quota_project_id", quota)
                text = json.dumps(data)
            except ValueError:
                pass
        return text

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store().put(_slot(service, username), password.encode("utf-8"))

    def delete_password(self, service: str, username: str) -> None:
        if not self._store().delete(_slot(service, username)):
            raise PasswordDeleteError("not found")
