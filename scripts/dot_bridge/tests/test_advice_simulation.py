# SPDX-License-Identifier: 0BSD
"""Literal agent against a deterministic worker, workspace, transport and disk."""

import random
import time
from types import SimpleNamespace

from dot_bridge import advice, agent_spec, agents, rescue
from dot_bridge.result_files import TurnArtifacts

# Complete sibling, paged rescue, contention, late file, missed question, peer,
# lost spawn, repeated repair, replacement, empty member and deferred discard.
REVIEW_SEEDS = (2601, 2602, 2610, 2603, 2705, 2710, 2708, 2709, 2701, 2716, 2717)
STARTS = {
    2952: "upstream_unavailable",
    2991: "queue_timeout",
    29139: "not_submitted",
    29140: "asb_rpc_error",
    29141: "admitted",
}
STATES = ("present", "never", "late", "offline", "question", "unsent", "uncertain", "failed", "silent")


def block(path):
    return f"=== FILE: {path} ===\nvalue\n=== END FILE ===\n"


class World:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.managed = self.rng.choice([True, False])
        self.names = list("abcd"[: self.rng.randint(1, 4)])
        self.modes = [self.rng.choice(STATES) for _ in self.names]
        self.events = {}
        self.seed = seed
        if seed in STARTS:
            self.managed = False
            self.names = ["a", "b"] if seed == 2991 else ["a"]
            self.modes = ["present"] * (len(self.names) - 1) + [STARTS[seed]]
        if seed in REVIEW_SEEDS:
            self.managed = seed not in (2705, 2709, 2710)
            self.names = ["a", "b"]
            self.modes = [
                "present",
                {2705: "question", 2708: "unsent", 2710: "question", 2603: "late", 2716: "empty"}.get(seed, "never"),
            ]
        self.team = object.__new__(agents.AgentTeam)
        self.team.http = False
        self.team.session = "local"
        self.team.pending = {}
        self.team._reserved = set()
        self.team.seen = set()
        self.team._discard_closes = {}
        self.team.result_root = None
        # The simulated writer has a fresh root for every walk.
        self.team.client_roots = ["."]
        self.team._absent = lambda row: row["owner"] == "lost"
        self.team.artifacts = SimpleNamespace(
            available=lambda *a: True, unpinned_history=TurnArtifacts.unpinned_history
        )
        self.row = dict(
            name="batch" if len(self.names) > 1 else "a",
            helpers=self.names,
            id="generation",
            turn=1,
            owner="local",
            status="completed",
            turns=[],
            captures={},
            text_outputs={},
            rescuing=True,
            send_receipts={},
            original_calls={},
        )
        self.original = dict(name=self.row["name"], files=["source"], outputs=["x", "y"])
        if seed in STARTS:
            self.original["request_key"] = "original"
        if len(self.names) > 1:
            self.original["assignments"] = [dict(name=h, prompt="make " + h, files=[h]) for h in self.names]
        else:
            self.original["prompt"] = "make"
        self.row["original_calls"]["1"] = dict(tool="spawn", required=list(self.original))
        self.files = set()
        self.saved = set()
        self.shown = {}
        self.submitted = set()
        self.refused = set()
        self.closed = False
        self.questions = set()
        self.trace = []
        self.add(dict(zip(self.names, self.modes, strict=True)))
        if seed in STARTS:
            if STARTS[seed] == "admitted":
                self.row["inflight"] = {"1": self.names}
            return
        if seed in REVIEW_SEEDS:
            if seed == 2710:
                self.row["owner"] = "peer"
            if seed in (2610, 2705, 2708):
                self.row["owner"] = "lost"
            if seed == 2610:
                self.row["inflight"] = {"1": self.names}
                self.events[2] = "loss"
            if seed == 2701:
                self.events[1] = "reuse"
            if seed == 2717:
                self.saved.update(self.files)
                self.team._discard_closes[self.row["id"]] = True
            return
        if self.rng.random() < 0.15:
            self.row["owner"] = "peer"
        if self.rng.random() < 0.25:
            self.row["owner"] = "lost"
        if self.rng.random() < 0.2:
            self.row["inflight"] = {"1": self.names}
        if self.rng.random() < 0.08 and len(self.names) > 1:
            self.row["released_names"] = [self.names[-1]]
            self.questions.discard(self.names[-1])
            self.saved.update(f for f in self.files if f[1] == self.names[-1])
        if self.rng.random() < 0.04:
            # A deliberate discard is simulated only after the files have been taken out.
            self.row["owner"] = "local"
            self.saved.update(self.files)
            self.team._discard_closes[self.row["id"]] = True
        self.row["rescuing"] = bool(self.rng.getrandbits(1))
        for index in range(25):
            if self.rng.random() < 0.07:
                self.events[index] = "loss"
        if self.rng.random() < 0.08:
            self.events[self.rng.randrange(6)] = "reuse"

    def add(self, modes):
        n = self.row["turn"] = len(self.row["turns"]) + 1
        parts, confirmed = {}, {}
        turn = dict(turn=n, status="completed", helpers=list(modes), parts=parts, settings=dict(confirmed=confirmed))
        self.row["turns"].append(turn)
        for member, mode in modes.items():
            info = confirmed[member] = dict(status="completed")
            parts[member] = ""
            if mode in ("not_submitted", "queue_timeout", "upstream_unavailable", "asb_rpc_error"):
                rejected = mode != "asb_rpc_error"
                turn["request_key_reusable"] = mode == "not_submitted"
                if turn["request_key_reusable"]:
                    turn["retry_target"] = member
                info.update(
                    status="failed",
                    error_code=mode,
                    diagnostics=dict(
                        error_stage="queue" if mode == "queue_timeout" else "start",
                        submission="rejected" if rejected else "unknown",
                        remote_turn_created=False if rejected else None,
                        retry_safe=rejected,
                        retryable=rejected,
                    ),
                )
                continue
            if mode == "unsent":
                info.update(status="interrupted", error_code="not_submitted")
                continue
            if mode == "uncertain":
                info.update(status="interrupted", unresolved=True)
                continue
            if mode == "failed":
                info.update(status="failed", error_code="worker_failed", diagnostics=dict(submission="admitted"))
            if mode == "question":
                self.questions.add(member)
                info.update(status="needs_input")
                parts[member] = "Which city?"
            elif mode != "silent":
                parts[member] = "Result " + member + "!" * (82 if self.seed == 2602 else self.rng.randint(1, 82))
            if self.managed:
                paths = ["x", "y"]
                plan = dict(paths=paths, items={}, attempts={}, exported={})
                self.row["captures"].setdefault(str(n), {})[member] = plan
                for path in paths:
                    if mode in ("present", "failed") or (path == "x" and mode not in ("question", "empty")):
                        self.appear(n, member, path)
                    else:
                        cause = "transfer_failed" if mode == "offline" else "missing_in_workspace"
                        plan["attempts"][path] = dict(cause=cause, tries=1)
            elif mode not in ("failed", "question", "silent"):
                self.row["text_outputs"].setdefault(str(n), {})[member] = ["x", "y"]
                parts[member] = block("x") + (block("y") if mode == "present" else "")
        turn["text"] = "\n".join(parts.values())

    def appear(self, n, h, p):
        self.files.add((n, h, p))
        plan = self.row["captures"][str(n)][h]
        plan["items"][p] = dict(path=p, sha256=f"{n}-{h}-{p}")
        plan["attempts"].pop(p, None)

    def reply(self):
        if self.closed:
            return dict(suggested_action="closed")
        if self.row["id"] != "generation":
            try:
                self.team._check_generation(self.row, dict(expected_generation_id="generation"))
            except agents.ValidationError as exc:
                assert exc.code == "generation_mismatch" and not exc.details.get("next_call")
                return exc.details
            raise AssertionError("the replacement was exposed")
        page = self.team._project(
            self.row,
            dict(
                name=self.row["name"],
                turn=self.row["turn"],
                generation_id=self.row["id"],
                status="completed",
                assignments=[dict(name=h, turn=1, status="completed") for h in self.names],
            ),
        )
        for member in page["assignments"]:
            h = member["name"]
            if h in self.row.get("released_names", ()):
                assert not member.get("next_call")
            elif member.get("question"):
                assert h in self.questions and member["question"] == "Which city?"
        if self.rng.getrandbits(1):
            compact = agent_spec.wait_receipt(page)
            assert compact.get("next_call") == page.get("next_call")
            for part, short in zip(page["assignments"], compact["assignments"], strict=True):
                assert part.get("next_call") == short.get("next_call")
            return compact
        return page

    def execute(self, page):
        call = page.get("next_call") or page["next_call_template"]
        op = call["tool"]
        args = call["arguments"].copy()
        h = args.get("name")
        n = args.get("turn")
        self.trace.append((op, h, n, args.get("offset")))
        mutation = (op, h, n, tuple(args.get("abandon", ())))
        assert mutation not in self.refused
        if call.get("template"):
            if page.get("question"):
                assert page["question"] == "Which city?"
                args["message"] = "Tokyo"
            else:
                assert set(self.original) <= set(call["required"]) | args.keys()
                for key in call["required"]:
                    args.setdefault(key, self.original[key])
        assert args["expected_generation_id"] == self.row["id"]
        assert self.row["owner"] != "peer"
        if op == "worker_adopt":
            assert self.row["owner"] == "lost"
            self.row["owner"] = "local"
        elif op == "worker_wait":
            # A default wait returns text. Count only the page the fake transport really showed.
            for key, helpers in self.row.pop("inflight").items():
                turn = self.row["turns"][int(key) - 1]
                for member in helpers:
                    body = turn["parts"][member]
                    if body and member not in self.row.get("released_names", ()):
                        self.show(turn, member, 0)
        elif op == "worker_send":
            task = (h, "question" if call.get("template") else "repair")
            assert task not in self.submitted
            self.submitted.add(task)
            if task[1] == "repair":
                assert args["outputs"] == ["x", "y"]
                self.row["send_receipts"][args["request_key"]] = dict(name=h, turn=self.row["turn"] + 1)
            else:
                self.questions.remove(h)
            if task[1] == "question" and self.managed:
                plan = self.row["captures"]["1"][h]
                assert set(args["outputs"]) == set(plan["paths"]) - set(plan["items"])
                plan["continued_by"] = {p: self.row["turn"] + 1 for p in args["outputs"]}
            self.add({h: "never" if self.seed == 2709 else self.rng.choice(["present", "never"])})
            self.row["inflight"] = {str(self.row["turn"]): [h]}
        elif op == "worker_spawn":
            assert args["files"] == ["source"] and args["outputs"] == ["x", "y"]
            if "assignments" in self.original:
                assert args["assignments"] == self.original["assignments"]
            if self.seed == 29139:
                assert args["request_key"] == "original" and page["request_key_reusable"]
                h = "a"
            else:
                (h,) = [m for m in self.names if args["request_key"] == rescue.retry_key(self.row, m, 1, "spawn")]
            assert self.modes[self.names.index(h)] in (
                "unsent",
                "not_submitted",
                "queue_timeout",
                "upstream_unavailable",
            )
            assert (h, "spawn") not in self.submitted
            self.submitted.add((h, "spawn"))
            self.add({h: "present"})
            self.row["inflight"] = {str(self.row["turn"]): [h]}
        elif op == "worker_result":
            turn = self.row["turns"][n - 1]
            if args.get("export_artifacts"):
                assert not args.get("ack")
                plan = self.row["captures"][str(n)][h]
                if args.get("allow_partial"):
                    assert args["dest"] and args["unpublished_only"]
                    todo = [p for p in plan["items"] if (n, h, p) not in self.saved]
                    assert todo
                    for p in todo:
                        self.saved.add((n, h, p))
                        plan["exported"][p] = plan["items"][p]["sha256"]
                else:
                    for attempt in plan["attempts"].values():
                        attempt["tries"] += 1
                    self.refused.add(mutation)
            elif args.get("verbose"):
                assert not self.row.get("inspected", {}).get(str(n), []).count(h)
                rescue.record(self.row, [], [(n, h)])
            else:
                assert args["ack"]
                start = args.get("offset", 0)
                assert start == len(self.shown.get((n, h), ""))
                if turn["parts"][h]:
                    self.show(turn, h, start)
                else:
                    self.row.setdefault("owner_delivered", {}).setdefault(str(n), []).append(h)
        elif op == "worker_close":
            if not args.get("discard_unread"):
                for turn in self.row["turns"]:
                    for member, body in turn["parts"].items():
                        if member not in self.row.get("released_names", ()):
                            assert self.shown.get((turn["turn"], member), "") == body
                assert not self.questions
                absent = [
                    p
                    for k, plans in self.row["captures"].items()
                    for m, plan in plans.items()
                    if m not in self.row.get("released_names", ())
                    for p in plan["paths"]
                    if (int(k), m, p) not in self.files and p not in plan.get("continued_by", {})
                ]
                assert sorted(args.get("abandon", ())) == sorted(absent)
                late = False
                for member, mode in zip(self.names, self.modes, strict=True):
                    if (
                        self.managed
                        and mode == "late"
                        and member not in self.row.get("released_names", ())
                        and (1, member, "y") not in self.files
                    ):
                        self.appear(1, member, "y")
                        late = True
                if late:
                    self.refused.add(mutation)
                    return
            assert self.files <= self.saved
            self.closed = True
        else:
            raise AssertionError(op)

    def show(self, turn, h, start):
        text = turn["parts"][h][start : start + 64]
        assert text
        key = turn["turn"], h
        self.shown[key] = self.shown.get(key, "") + text
        part = dict(turn, assignment=h, text=turn["parts"][h], parts=None)
        rescue.record(self.row, rescue.displayed(self.row, part, [h], dict(text=text), start))

    def walk(self):
        for step in range(26):
            if not self.closed and self.row["id"] == "generation":
                if self.events.get(step) == "loss":
                    self.row["owner"] = "lost"
                if self.events.get(step) == "reuse":
                    self.row["id"] = "new"
            page = self.reply()
            if not page.get("next_call") and not page.get("next_call_template"):
                assert self.closed or page.get("suggested_action")
                if page.get("suggested_action") == advice.DELIVERED:
                    assert not self.questions and self.files <= self.saved
                    assert self.row["owner"] == "local" and self.row["id"] == "generation"
                return
            assert step < 25
            before = self.files.copy()
            self.execute(page)
            assert before - self.files <= self.saved
            assert not self.closed or self.files <= self.saved
            for t in self.row["turns"]:
                for h, answer in t["parts"].items():
                    shown = self.shown.get((t["turn"], h), "")
                    assert answer.startswith(shown)
                    assert rescue.progress(self.row, t, h) <= len(shown)
        raise AssertionError("walk did not finish")


def test_seeded_walks():
    started = time.monotonic()
    for seed in (*REVIEW_SEEDS, *STARTS, *range(2000)):
        world = World(seed)
        try:
            world.walk()
            if seed in STARTS:
                ops = [op for op, *_ in world.trace]
                if STARTS[seed] == "admitted":
                    assert ops[0] == "worker_wait" and "worker_spawn" not in ops
                elif STARTS[seed] == "asb_rpc_error":
                    assert ops == ["worker_result"] and world.row["inspected"]["1"] == ["a"]
                else:
                    assert ops.count("worker_spawn") == 1
        except Exception as exc:
            raise AssertionError((seed, world.managed, world.modes, world.events, world.trace)) from exc
    assert time.monotonic() - started < 60
