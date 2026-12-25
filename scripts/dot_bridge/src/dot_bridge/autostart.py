# SPDX-License-Identifier: 0BSD
"""Enroll one explicitly pinned gateway in the user's scheduler."""

import json
from pathlib import Path

from . import user_scheduler as scheduler
from .distribution import installed_command
from .errors import ValidationError
from .gateway import _saved_settings, _wired, manage
from .updater import gateway_info


def registration(home, action, *, dry_run=False):
    launcher = installed_command().absolute()
    spec = scheduler.settings(home.resolve(), launcher)
    helper = Path(spec["helper"])
    receipt = helper.with_name("receipt.json")
    source = Path(scheduler.__file__).read_bytes()
    try:
        saved = json.loads(receipt.read_bytes()) if receipt.exists() else None
        if saved and (saved.get("name") != spec["name"] or saved.get("home") != spec["home"]):
            raise ValidationError("Registration receipt belongs to another profile.")
        if action == "check":
            # The installation that registered the task can use another Python than the selected release.
            if dry_run or not saved or any(saved.get(key) != spec[key] for key in ("home", "launcher")):
                return {"refused": True, "reason": "Registration does not match this installation."}
            port = _saved_settings(home).get("port")
            if not port or not _wired(home, port):
                return {"refused": True, "reason": "Profile no longer uses its pinned gateway."}
            status = gateway_info(home, launcher)
            if status["running"]:
                if not status["owned"]:
                    return dict(status, refused=True, reason="Gateway belongs to an unverified installation.")
                if status["healthy"]:
                    return status
                result = manage(home, "stop", maintenance="health", expected_instance=status["instance"])
                if result.get("refused"):
                    return result
            return manage(home, "start", maintenance="start", environ={})
        installed, drift = scheduler.inspect(spec)
        drift = bool(
            (installed or saved)
            and (
                drift
                or not installed
                or not launcher.is_file()
                or not home.is_dir()
                or saved != spec
                or not helper.is_file()
                or helper.read_bytes() != source
            )
        )
        out = dict(
            profile=str(home),
            launcher=str(launcher),
            name=spec["name"],
            registered=installed,
            drift=drift,
            helper=str(helper),
            action=action,
            dry_run=dry_run,
        )
        if action == "status":
            return out
        if installed and not saved:
            raise ValidationError("A scheduler entry with this name has no matching ownership receipt.")
        if action == "enable":
            port = _saved_settings(home).get("port")
            if not port or not _wired(home, port) or not launcher.is_file():
                raise ValidationError("Configure the profile's pinned gateway and installed launcher first.")
            status = gateway_info(home, launcher)
            if status["running"] and not status["owned"]:
                raise ValidationError("The running gateway belongs to an unverified installation.")
            if dry_run or (installed and not drift):
                return out
            scheduler.atomic(receipt, json.dumps(spec).encode())
            try:
                scheduler.atomic(helper, source)
                scheduler.enable(spec, installed)
                registered, differs = scheduler.inspect(spec)
                if not registered or differs:
                    raise ValidationError("The scheduler did not retain the expected registration.")
            except BaseException:
                if not installed:
                    scheduler.disable(spec)
                raise
            return dict(out, registered=True, drift=False)
        if not dry_run and saved:
            scheduler.disable(saved)
            if scheduler.inspect(spec)[0] or helper.exists() or receipt.exists():
                raise ValidationError("Scheduler removal is incomplete. Retry gateway autostart disable.")
            out.update(registered=False, drift=False)
        return out
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Cannot {action} gateway autostart: {exc}") from exc
