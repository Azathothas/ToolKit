# SPDX-License-Identifier: 0BSD
import asyncio
from unittest.mock import Mock

from dot_bridge.machine_supervisor import Link, Supervisor


def test_removed_machines_release_per_machine_state(tmp_path):
    supervisor = Supervisor(tmp_path, "test", "test")

    async def churn():
        for n in range(50):
            name = f"unit-{n}"
            supervisor.machines[name] = {"host": name}
            supervisor.servers[name] = Mock()
            supervisor.ports[name] = 10000 + n
            supervisor.tasks[name] = asyncio.create_task(asyncio.sleep(60))
            supervisor.used[name] = {"host": name}
            supervisor.slots[name] = asyncio.Semaphore(10)
            await supervisor.pace(name)
            supervisor.note(name, "turn", 503, "unavailable", None)
            del supervisor.machines[name]
            await supervisor.end(name)
        for table in (supervisor.used, supervisor.slots, supervisor.recent, supervisor.notes):
            assert len(table) == 0

    asyncio.run(churn())


def test_one_way_notes_do_not_queue_an_answer(tmp_path):
    supervisor = Supervisor(tmp_path, "test", "test")
    link = supervisor.links["unit"] = Link(Mock())
    supervisor.machines["unit"] = {"dir": "work"}

    async def tell():
        key, pending = link.ask({"op": "list"})
        for i in range(100):
            supervisor.tell("unit", str(i), None)
        assert len(link.waiting) == 1
        link.answer({"id": key, "result": 1})
        assert await pending == {"result": 1}

    asyncio.run(tell())
