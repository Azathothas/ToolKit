import json
import multiprocessing
import os
import sys

import pytest

if sys.platform != "linux":
    pytest.skip("Machine wait runs on Linux.", allow_module_level=True)

from dot_bridge import machine_crew as crew


@pytest.mark.parametrize("named", [False, True])
def test_racing_wait_and_reader_death(tmp_path, monkeypatch, named):
    turn = "1" * 32
    key = "m/child"
    (tmp_path / "crew.json").write_text(json.dumps({key: dict(turn=turn, id="2" * 32)}))
    monkeypatch.setattr(crew, "me", lambda: ("lead", tmp_path))
    monkeypatch.setattr(crew, "one", lambda name: name)

    def completed(machine, names, own, end, found, away, over):
        found.put(
            (
                [
                    dict(
                        kind="worker",
                        machine=machine,
                        name="child",
                        turn=turn,
                        note=turn,
                        state="completed",
                        why="done",
                        last_line="",
                    )
                ],
                None,
            )
        )

    monkeypatch.setattr(crew, "follow", completed)
    argv = ["wait", "--json", "--timeout", "2s", *(["worker/m/child"] if named else [])]

    def read():
        text, _, code, acknowledge, _ = crew.execute(argv, lambda: "")
        return json.loads(text), code, acknowledge

    def dying(pipe):
        result, code, acknowledge = read()
        pipe.send((result, code))
        pipe.recv()  # The reader dies before output and acknowledgment.
        os._exit(0)

    ctx = multiprocessing.get_context("fork")
    pc, remote = ctx.Pipe()
    reader = ctx.Process(target=dying, args=(remote,))
    reader.start()
    try:
        assert pc.poll(10) and pc.recv()[0]["ended"]
        result, code, _ = read()
        assert not result["ended"] and code == 75
    finally:
        pc.send(True)
        reader.join(5)
        if reader.is_alive():
            reader.kill()
            reader.join()
        pc.close()
        remote.close()
    result, code, acknowledge = read()
    assert code == 0 and [row["name"] for row in result["ended"]] == ["child"]
    acknowledge()
    assert not json.loads(crew.execute(["wait", "--json"], lambda: "")[0])["ended"]


@pytest.mark.parametrize("named", [False, True])
def test_reader_with_stale_list_after_other_reader_prints(tmp_path, monkeypatch, named):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    turn = "1" * 32
    (tmp_path / "crew.json").write_text(json.dumps({"m/w": dict(turn=turn, id="2" * 32)}))
    monkeypatch.setattr(crew, "me", lambda: ("lead", tmp_path))
    monkeypatch.setattr(crew, "one", lambda name: name)
    listed, printed = threading.Event(), threading.Event()

    def follow(machine, names, own, end, found, away, over):
        if not listed.is_set():
            listed.set()
            assert printed.wait(5)
        found.put(([dict(machine=machine, name="w", turn=turn, note=turn, state="completed", why="done")], None))

    monkeypatch.setattr(crew, "follow", follow)
    argv = ["wait", "--timeout", "10s", "--json", *(["worker/m/w"] if named else [])]
    with ThreadPoolExecutor(1) as pool:
        stale = pool.submit(crew.execute, argv, lambda: "")
        assert listed.wait(5)
        try:
            text, _, code, acknowledge, _ = crew.execute(argv, lambda: "")
            assert json.loads(text)["ended"] and code == 0
            acknowledge()
        finally:
            printed.set()
        assert not json.loads(stale.result()[0])["ended"]
    if named:
        text, _, code, acknowledge, _ = crew.execute(argv, lambda: "")
        assert json.loads(text)["ended"] and code == 0  # A later explicit query still works.
        acknowledge()
