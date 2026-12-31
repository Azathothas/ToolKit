"""Durable transport stand-ins for a three-machine, two-profile replacement."""

import json
from types import SimpleNamespace

from dot_bridge import compute_group as group, compute_keys, slot_holders
from dot_bridge import compute_guest_tailnet as guest
from dot_bridge.env_access import Environments
from dot_bridge.tailnet_worker import sha
from test_compute_group import Machine, answer
from test_tailnet_worker import FakeApi, FakePc, TAG

LOCAL = "env-" + "c" * 32
FOREIGN = "env-" + "d" * 32


class Rig:
    def __init__(self, home, old, die):
        self.home, self.old, self.die = home, old, die
        self.foreign = home / "foreign"
        self.foreign.mkdir(exist_ok=True)
        self.devices = home / "device-list.json"
        if not self.devices.exists():
            self.devices.write_text("{}")
        self.doors = {}

    def inventory(self):
        return json.loads(self.devices.read_text())

    def store_device(self, device, hostname):
        devices = self.inventory()
        devices[device] = dict(nodeId=device, hostname=hostname, name=hostname + ".example.ts.net", tags=[TAG])
        self.devices.write_text(json.dumps(devices))

    def enroll(self, handle):
        name = "guest-" + handle[-8:]
        device = "n" + handle[4:]
        self.store_device(device, name)
        if handle == self.old:
            devices = self.inventory()
            devices[device]["name"] = "published.example.ts.net"
            self.devices.write_text(json.dumps(devices))
        return dict(
            uml_identity=dict(name=name, machine_id=handle[4:]),
            guest_options=dict(persistent=True),
            guest_allocation=dict(cpus=1, mem_mib=2048, disk_bytes=999),
            guest_node=dict(device_ref=device, node_sha=sha(device), tag=TAG, host_sha=sha(name), persistent=True),
        )

    def service(self, *_):
        rig = self

        class Api(FakeApi):
            def list_devices(self):
                self.devices = rig.inventory()
                return super().list_devices()

            def mint_key(self, tag, *, expiry_s, description, persistent):
                assert persistent
                return super().mint_key(tag, expiry_s=expiry_s, description=description)

            def delete_device(self, device):
                self.devices = rig.inventory()
                code = super().delete_device(device)
                rig.devices.write_text(json.dumps(self.devices))
                return code

        class Pc(FakePc):
            def status(self):
                self.peers = {
                    k: dict(ID=k, DNSName=d["name"] + ".", HostName=d["hostname"], Tags=d["tags"], Online=True)
                    for k, d in rig.inventory().items()
                }
                return super().status()

        api = Api()
        return SimpleNamespace(config=SimpleNamespace(tag=TAG), pc=Pc(), require_api=lambda: api)

    def rename(self, m, row, argv):
        device, tag, before, after = argv[-4:]
        assert row["compute"]["guest_node"]["device_ref"] == device and tag == TAG
        assert self.inventory()[device]["hostname"] == before
        self.store_device(device, after)
        self.die("rename-source" if row["compute"]["generation"] == self.old else "rename-candidate")
        return {"exit_code": 0}

    def machine(self, worker):
        if worker not in self.doors:
            machine = Machine()
            seed = worker[-2:]
            machine.says = answer(
                seed, token="layer-ways1+\n" + seed * 16, login={"name": "login-" + seed * 8, "token": seed * 16}
            )
            path = self.home / (worker + ".door")
            machine.list = json.loads(path.read_text()) if path.exists() else None
            self.doors[worker] = machine
        return self.doors[worker]

    def configure(self, mp, manager):
        from dot_bridge import compute_guest, compute_draft, compute_share

        mp.setattr(slot_holders, "_profiles", lambda: {self.home: "one", self.foreign: "two"})
        mp.setattr(group, "local", lambda *a: None)
        mp.setattr(compute_draft, "local", lambda m, h, row, **kw: row["compute"])
        mp.setattr(guest, "workers", self.service)
        mp.setattr(compute_guest, "direct", self.rename)

        def send(m, w, row, spec):
            with compute_keys.directory(m.home, w, create=True):
                pass
            machine = self.machine(w)
            machine.files = {"spec": spec}
            reply = machine.run(m, row, [], given="spec")
            (self.home / (w + ".door")).write_text(json.dumps(machine.list))
            if w not in (self.old, LOCAL, FOREIGN):
                self.die("door-published")
            return reply

        def on_machine(m, row, argv, **kw):
            w = row["compute"]["generation"]
            result = self.machine(w).run(m, row, argv, **kw)
            if argv[-2:] == ["leave", "0"]:
                (self.home / (w + ".door")).write_text("null")
                self.die("door-withdrawn")
            return result

        mp.setattr(group, "send", send)
        mp.setattr(compute_share, "on_machine", on_machine)
        remote = Environments(self.foreign, None, None)
        if not remote.record(FOREIGN):
            for m, w, label in ((manager, LOCAL, "peer"), (remote, FOREIGN, "far")):
                m._store(
                    w,
                    dict(
                        mode="draft",
                        state="running",
                        compute=dict(schema=2, alias=label, generation=w, group=dict(name="team", since=1)),
                    ),
                )
            row = manager.record(self.old)
            row["compute"]["group"] = dict(name="team", since=1)
            manager._store(self.old, row)
            for _ in range(2):
                for m, w in ((manager, self.old), (manager, LOCAL), (remote, FOREIGN)):
                    group.sync(m, w)
        self.remote = remote

    def after(self, candidate):
        oldkey = self.machine(self.old).says["host"]
        newkey = self.machine(candidate).says["host"]
        for w in (LOCAL, FOREIGN, candidate):
            spec = self.machine(w).list
            winner_pair = self.machine(candidate).says["pair"]
            assert spec["pairs"]["work"]["token"] == winner_pair["token"]
            assert spec["pairs"]["work"]["login"] == winner_pair["login"]
            assert "work " + newkey in spec["known_hosts"] and oldkey not in spec["known_hosts"]
        assert self.machine(self.old).list is None
        assert self.inventory()["n" + candidate[4:]]["hostname"] == "published"
