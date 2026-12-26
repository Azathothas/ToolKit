# SPDX-License-Identifier: 0BSD
"""Enroll a service of one profile in the user's scheduler: its pinned gateway or its lease timer."""

import json
from pathlib import Path

from . import user_scheduler as scheduler
from .distribution import installed_command
from .errors import ValidationError
from .gateway import _saved_settings, _wired, manage
from .machines import keep_supervisor, load as registered_machines, require_gateway
from .updater import gateway_info


class Gateway:
    """What the shared registration has to know about the gateway."""

    kind, label = scheduler.GATEWAY, "gateway autostart"

    @staticmethod
    def matches(saved, spec):
        # The installation that registered the task can use another Python than the selected release.
        return bool(saved) and all(saved.get(key) == spec[key] for key in ("home", "launcher"))

    @staticmethod
    def check(home, launcher):
        keep_supervisor(home)
        port = _saved_settings(home).get("port")
        if not port or not _wired(home, port):
            if registered_machines(home):
                return dict(machine_gateway=require_gateway(home))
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

    @staticmethod
    def require_ready(home, launcher):
        port = _saved_settings(home).get("port")
        if not launcher.is_file() or not ((port and _wired(home, port)) or registered_machines(home)):
            raise ValidationError("Configure the profile's pinned gateway and installed launcher first.")
        status = gateway_info(home, launcher)
        if status["running"] and not status["owned"]:
            raise ValidationError("The running gateway belongs to an unverified installation.")


def registration(home, action, *, dry_run=False, service=Gateway):
    launcher = installed_command().absolute()
    spec = scheduler.settings(home.resolve(), launcher, service.kind)
    helper = Path(spec["helper"])
    receipt = helper.with_name("receipt.json")
    source = Path(scheduler.__file__).read_bytes()
    try:
        saved = json.loads(receipt.read_bytes()) if receipt.exists() else None
        if saved and (saved.get("name") != spec["name"] or saved.get("home") != spec["home"]):
            raise ValidationError("Registration receipt belongs to another profile.")
        if action == "check":
            if dry_run or not service.matches(saved, spec):
                return {"refused": True, "reason": "Registration does not match this installation."}
            return service.check(home, launcher)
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
            service.require_ready(home, launcher)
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
                raise ValidationError(f"Scheduler removal is incomplete. Retry {service.label} disable.")
            out.update(registered=False, drift=False)
        return out
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Cannot {action} {service.label}: {exc}") from exc
