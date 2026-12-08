from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import hashlib
import multiprocessing
from pathlib import Path
import os
import sqlite3
import sys
import tempfile
from threading import Event, Lock
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from gcprofile.bindings import BindingFailure, FixtureBindings
from gcprofile.oauth_wire import OAuthFailure, VerifiedLogin
from gcprofile.oidc import GoogleIdentity, ISSUER
from gcprofile.rest_reads import Response, TransportFault
from test_refresh import ACCESS, CLIENT, NOW, PROFILE, REPLACEMENT, REPLY, SCOPE, SECRET, SUBJECT, FakeWire, obj


class Envelopes:
    def __init__(self, values=None):
        self._values = {} if values is None else dict(values)
        self._pins = {}
        self._lock = Lock()
        self.after_stage = None

    def stage(self, generation, blob):
        with self._lock:
            if generation in self._values:
                raise FileExistsError
            self._values[generation] = blob
        if self.after_stage is not None:
            self.after_stage(generation, blob)

    @contextmanager
    def lease(self, generation):
        with self._lock:
            blob = self._values[generation]
            self._pins[generation] = self._pins.get(generation, 0) + 1
        try:
            yield blob
        finally:
            with self._lock:
                self._pins[generation] -= 1
                if not self._pins[generation]:
                    del self._pins[generation]

    def snapshot(self):
        with self._lock:
            return self._values.copy()

    def tamper(self, generation, replacement=None):
        with self._lock:
            if generation in self._pins:
                raise PermissionError
            if replacement is None:
                del self._values[generation]
            else:
                self._values[generation] = replacement


class ReadWire:
    def __init__(self, action=None):
        self.action = action
        self.calls = []

    def get(self, path, headers, deadline):
        self.calls.append((path, headers, deadline))
        if self.action:
            self.action()
        return Response(200, {}, b'{"name":"subscription","tier":"SUBSCRIPTION_TIER_PRO"}')


def _die_after_handoff(db, values):
    journal = FixtureBindings(db, Envelopes(values), profile_instance=PROFILE, client_id=CLIENT, adapter_sha256='2' * 64,
                              quota_project='fixture-quota-project', clock=lambda: 10., wall=lambda: NOW)

    class ExitWire:
        def _exchange_refresh(self, *_):
            os._exit(23)

    journal.refresh(ExitWire())


@unittest.skipUnless(os.name == 'nt', 'Uses Windows current-user DPAPI on synthetic inputs.')
class Bindings(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='.bindings-test-', dir=Path(__file__).resolve().parents[1])
        self.addCleanup(scratch.cleanup)
        self.db = Path(scratch.name) / 'fixture.db'
        self.envelopes = Envelopes()
        self.clock = [10.]
        self.wall = [NOW]
        self.journal = self.reopen()
        self.journal.initialize()
        self.identity = GoogleIdentity(ISSUER, SUBJECT, CLIENT, NOW + 60)
        self.login = VerifiedLogin(self.identity, ACCESS, 'synthetic.login-refresh', SCOPE, 70., 120)

    def reopen(self, **changes):
        args = dict(envelopes=self.envelopes, profile_instance=PROFILE, client_id=CLIENT, adapter_sha256='2' * 64,
                    quota_project='fixture-quota-project', clock=lambda: self.clock[0], wall=lambda: self.wall[0])
        return FixtureBindings(self.db, **(args | changes))

    def bind(self, login=None):
        return self.journal.bind(self.journal.observe(), self.login if login is None else login,
                                 verified_started_utc=NOW, client_secret=SECRET)

    def denies(self, code, action):
        with self.assertRaises(BindingFailure) as error:
            action()
        self.assertEqual(error.exception.code, code)
        for private in (ACCESS, SUBJECT, SECRET, CLIENT, 'synthetic.login-refresh'):
            self.assertNotIn(private, str(error.exception))

    def at_statement(self, action, transaction, statement, during):
        connect = sqlite3.connect
        reached, resume, timed_out = Event(), Event(), Event()
        begins = 0

        def trace(sql):
            nonlocal begins
            if sql == 'BEGIN IMMEDIATE':
                begins += 1
            if begins == transaction and sql == statement:
                reached.set()
                if not resume.wait(5):
                    timed_out.set()

        def traced_connect(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(trace)
            return db

        with patch.object(sqlite3, 'connect', traced_connect), ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(action)
            try:
                self.assertTrue(reached.wait(5), f'Did not reach {statement} of transaction {transaction}.')
                during()
            finally:
                resume.set()
            try:
                return pending.result(timeout=5)
            finally:
                self.assertFalse(timed_out.is_set(), 'SQLite trace was not released.')

    def at_locked_statement(self, action, transaction, statement, prior_state, advance):
        with closing(sqlite3.connect(self.db, isolation_level=None)) as blocker:
            def advance_under_lock():
                blocker.execute('BEGIN IMMEDIATE' if statement == 'BEGIN IMMEDIATE' else 'BEGIN')
                try:
                    self.assertEqual(blocker.execute('SELECT state FROM fixture_binding').fetchone(), (prior_state,))
                    advance()
                finally:
                    blocker.rollback()

            return self.at_statement(action, transaction, statement, advance_under_lock)

    def assert_quarantined(self, ready):
        journal = self.reopen()
        current = journal.observe()
        self.assertEqual((current.state, current.generation, current._digest, current._revision),
                         ('refreshing', ready.generation, ready._digest, ready._revision + 1))
        next_wire = FakeWire()
        self.denies('binding_not_ready', lambda: journal.refresh(next_wire))
        self.assertEqual(next_wire.calls, [])

    def test_only_bound_generation_can_refresh_and_dispatch(self):
        wire = FakeWire()
        empty = self.journal.observe()
        self.denies('binding_not_ready', lambda: self.journal.refresh(wire))
        ready = self.bind()
        self.assertEqual((empty.state, ready.state), ('unbound', 'ready'))
        self.assertEqual(ready, self.reopen().observe())
        self.assertEqual(len(self.envelopes.snapshot()), 1)
        permit = self.journal.refresh(wire)
        self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])
        self.assertEqual(wire.calls[0][1:4], (CLIENT, 'synthetic.login-refresh', SECRET))
        self.assertEqual(wire.calls[1][1], ACCESS)
        self.assertEqual(self.journal.observe().generation, ready.generation)
        transport = ReadWire()
        self.journal.reader(permit, transport).subscription()
        self.assertEqual(transport.calls, [('/v1beta/subscription', {'Authorization': f'Bearer {ACCESS}',
                          'Accept': 'application/json', 'X-Goog-User-Project': 'fixture-quota-project'}, 18.)])
        with closing(sqlite3.connect(self.db)) as db:
            for line in db.iterdump():
                for private in (ACCESS, 'synthetic.login-refresh', SECRET):
                    self.assertNotIn(private, line)
        for value in (permit, self.journal.observe()):
            for private in (ACCESS, SUBJECT, SECRET, CLIENT):
                self.assertNotIn(private, repr(value))

    def test_login_compare_and_publish_and_sticky_authority_after_logout(self):
        old = self.journal.observe()
        ready = self.bind()
        self.denies('binding_changed', lambda: self.journal.bind(old, self.login, verified_started_utc=NOW))
        self.journal.logout()
        self.assertEqual(self.journal.observe().state, 'logged_out')
        self.denies('binding_identity_mismatch', lambda: self.bind(replace(self.login,
                    identity=replace(self.identity, subject='different-fixture-subject'))))
        self.denies('binding_identity_mismatch', lambda: self.bind(replace(self.login,
                    identity=replace(self.identity, client_id='wrong.apps.googleusercontent.com'))))
        self.denies('binding_identity_mismatch', lambda: self.reopen(quota_project=None).observe())
        self.assertNotEqual(self.bind().generation, ready.generation)

    def test_every_explicit_logout_invalidates_a_bind_that_is_already_staged(self):
        for state in ('ready', 'logged_out'):
            with self.subTest(state=state):
                self.bind()
                if state == 'logged_out':
                    self.journal.logout()
                prior = self.journal.observe()

                def logout_during_stage(*_):
                    self.envelopes.after_stage = None
                    self.reopen().logout()

                self.envelopes.after_stage = logout_during_stage
                self.denies('binding_changed', self.bind)
                current = self.journal.observe()
                self.assertEqual((prior.state, current.state, current._revision, current.generation, current._subject),
                                 (state, 'logged_out', prior._revision + 1, None, SUBJECT))
                wire = FakeWire()
                self.denies('binding_not_ready', lambda: self.reopen().refresh(wire))
                self.assertEqual(wire.calls, [])

    def test_competing_login_wins_cas_after_other_envelope_was_staged(self):
        competing = self.reopen()
        result = []

        def publish_first(*_):
            self.envelopes.after_stage = None
            result.append(competing.bind(competing.observe(), replace(self.login, refresh_token=REPLACEMENT),
                                         verified_started_utc=NOW))

        self.envelopes.after_stage = publish_first
        self.denies('binding_changed', self.bind)
        self.assertEqual(len(self.envelopes.snapshot()), 2)
        self.assertEqual(self.journal.observe(), result[0])
        wire = FakeWire()
        self.journal.refresh(wire)
        self.assertEqual(wire.calls[0][2], REPLACEMENT)

    def test_missing_or_replaced_envelope_refuses_without_dispatch(self):
        ready = self.bind()
        good = self.envelopes.snapshot()[ready.generation]
        self.envelopes.tamper(ready.generation)
        wire = FakeWire()
        self.denies('binding_envelope_unavailable', lambda: self.reopen().refresh(wire))
        self.envelopes.stage('orphan', good)
        self.envelopes.tamper(ready.generation, good[:-1] + bytes([good[-1] ^ 1]))
        self.denies('binding_envelope_unavailable', lambda: self.reopen().refresh(wire))
        self.assertEqual(wire.calls, [])
        self.assertEqual(self.journal.observe(), ready)

    def test_unleased_path_readback_cannot_publish_a_missing_envelope(self):
        directory = self.db.parent
        staged = []

        class ReadbackOnlyPaths:
            def stage(self, generation, blob):
                path = directory / generation
                with path.open('xb') as output:
                    output.write(blob)
                staged.append(path)

            def read(self, generation):
                path = directory / generation
                blob = path.read_bytes()
                path.unlink()
                return blob

        reason = None
        try:
            journal = self.reopen(envelopes=ReadbackOnlyPaths())
            journal.bind(journal.observe(), self.login, verified_started_utc=NOW)
        except BindingFailure as error:
            reason = error.code
        self.assertEqual((self.journal.observe().state, reason, [path.exists() for path in staged]),
                         ('unbound', 'binding_envelope_unavailable', []))

    def test_bind_and_rotation_refuse_nonexact_stage_readback(self):
        for rotate in (False, True):
            for problem, corrupt in (('mutable', bytearray), ('wrong bytes', lambda blob: blob[:-1]),
                                     ('missing', lambda _: None)):
                with self.subTest(rotate=rotate, problem=problem):
                    ready = self.bind()
                    self.envelopes.after_stage = lambda generation, blob: self.envelopes.tamper(generation, corrupt(blob))
                    wire = FakeWire(response=obj(REPLY | {'refresh_token': REPLACEMENT}))
                    action = (lambda: self.journal.refresh(wire)) if rotate else self.bind
                    try:
                        self.denies('binding_envelope_unavailable', action)
                    finally:
                        self.envelopes.after_stage = None
                    if rotate:
                        self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])
                        self.assert_quarantined(ready)
                    else:
                        self.assertEqual(self.reopen().observe(), ready)

    def test_publication_holds_the_exact_envelope_through_commit(self):
        for mode in ('bind', 'rotate', 'reuse'):
            with self.subTest(mode=mode):
                ready = self.bind()
                before = self.envelopes.snapshot().keys()
                refused = []

                def race_delete():
                    generation = ready.generation
                    if mode != 'reuse':
                        generation, = self.envelopes.snapshot().keys() - before
                    try:
                        self.envelopes.tamper(generation)
                    except PermissionError:
                        refused.append(generation)

                if mode == 'bind':
                    self.at_statement(self.bind, 3, 'COMMIT', race_delete)
                else:
                    reply = REPLY | {'refresh_token': REPLACEMENT} if mode == 'rotate' else REPLY
                    wire = FakeWire(response=obj(reply))
                    self.at_statement(lambda: self.journal.refresh(wire), 4, 'COMMIT', race_delete)
                    self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])
                current = self.reopen().observe()
                blob = self.envelopes.snapshot().get(current.generation)
                self.assertEqual((current.state, refused, type(blob)), ('ready', [current.generation], bytes))
                self.assertEqual(hashlib.sha256(blob).hexdigest(), current._digest)

    def test_unchanged_refresh_cannot_publish_after_its_envelope_was_lost_or_replaced(self):
        for replacement in (None, b'not the exact ciphertext'):
            with self.subTest(missing=replacement is None):
                ready = self.bind()
                envelopes = self.envelopes

                class LoseEnvelope(FakeWire):
                    def get_userinfo(self, token, deadline):
                        reply = super().get_userinfo(token, deadline)
                        envelopes.tamper(ready.generation, replacement)
                        return reply

                wire = LoseEnvelope()
                self.denies('binding_envelope_unavailable', lambda: self.journal.refresh(wire))
                self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])
                self.assert_quarantined(ready)

    def test_expiry_before_handoff_leaves_no_marker(self):
        ready = self.bind()
        self.wall[0] = NOW + 120
        wire = FakeWire()
        with self.assertRaises(OAuthFailure) as error:
            self.journal.refresh(wire)
        self.assertEqual(error.exception.code, 'oauth_token_expired')
        self.assertEqual(self.journal.observe(), ready)
        self.assertEqual(wire.calls, [])

    def test_expiry_at_begin_or_commit_refuses_oauth_before_transport(self):
        cases = (
            ('POST grant', 2, 'ready', self.wall, NOW + 120, {}, []),
            ('POST overall', 2, 'ready', self.clock, 18., {}, []),
            ('UserInfo access', 3, 'refreshing', self.clock, 12., {'expires_in': 2}, ['refresh']),
            ('UserInfo shortened grant', 3, 'refreshing', self.wall, NOW + 2,
             {'refresh_token_expires_in': 2}, ['refresh']),
            ('UserInfo overall', 3, 'refreshing', self.clock, 18., {}, ['refresh']),
        )
        for statement in ('BEGIN IMMEDIATE', 'COMMIT'):
            for case, transaction, state, clock, cutoff, reply, expected_calls in cases:
                with self.subTest(statement=statement, cutoff=case):
                    self.clock[0], self.wall[0] = 10., NOW
                    ready = self.bind()
                    wire = FakeWire(response=obj(REPLY | reply))
                    reason = None
                    try:
                        self.at_locked_statement(lambda: self.journal.refresh(wire), transaction, statement,
                                                 state, lambda: clock.__setitem__(0, cutoff))
                    except (BindingFailure, OAuthFailure) as error:
                        reason = error.code
                    self.assertEqual([call[0] for call in wire.calls], expected_calls)
                    self.assertEqual(reason, 'binding_expired')
                    if transaction == 2 and statement == 'BEGIN IMMEDIATE':
                        self.assertEqual(self.reopen().observe(), ready)
                    else:
                        self.assert_quarantined(ready)

    def test_in_budget_oauth_crosses_the_same_begin_and_commit_boundaries(self):
        for statement in ('BEGIN IMMEDIATE', 'COMMIT'):
            for transaction, state in ((2, 'ready'), (3, 'refreshing')):
                with self.subTest(statement=statement, stage=state):
                    self.clock[0] = 10.
                    self.bind()
                    wire = FakeWire(response=obj(REPLY | {'expires_in': 2}))
                    permit = self.at_locked_statement(lambda: self.journal.refresh(wire), transaction, statement,
                                                     state, lambda: self.clock.__setitem__(0, 11.))
                    self.assertEqual([call[0] for call in wire.calls], ['refresh', 'userinfo'])
                    transport = ReadWire()
                    self.journal.reader(permit, transport).subscription()
                    self.assertEqual(len(transport.calls), 1)

    def test_read_rechecks_overall_cutoff_after_commit_wait(self):
        self.bind()
        permit = self.journal.refresh(FakeWire())
        wire = ReadWire()
        self.denies('binding_expired', lambda: self.at_locked_statement(
            lambda: self.journal.reader(permit, wire).subscription(), 1, 'COMMIT', 'ready',
            lambda: self.clock.__setitem__(0, 18.)))
        self.assertEqual(wire.calls, [])

    def test_lost_post_or_invalid_userinfo_never_retries_old_envelope(self):
        class InterruptedWire(FakeWire):
            def _exchange_refresh(self, *args):
                super()._exchange_refresh(*args)
                raise KeyboardInterrupt

        for wire, error, number in ((InterruptedWire(), KeyboardInterrupt, 1),
                                    (FakeWire(claim=obj({'sub': 'different'})), OAuthFailure, 2)):
            self.bind()
            with self.assertRaises(error):
                self.journal.refresh(wire)
            self.assertEqual(len(wire.calls), number)
            reopened = self.reopen()
            self.assertEqual(reopened.observe().state, 'refreshing')
            next_wire = FakeWire()
            self.denies('binding_not_ready', lambda: reopened.refresh(next_wire))
            self.assertEqual(next_wire.calls, [])

    def test_refresh_marker_commits_before_post_and_logout_defeats_userinfo(self):
        entered, release = Event(), Event()
        journal = self.journal

        class Paused(FakeWire):
            def _exchange_refresh(self, *args):
                reply = super()._exchange_refresh(*args)
                entered.set()
                if not release.wait(5):
                    raise AssertionError('Fixture did not release refresh.')
                return reply

        self.bind()
        wire = Paused()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(journal.refresh, wire)
            try:
                self.assertTrue(entered.wait(5))
                reopened = self.reopen()
                self.assertEqual(reopened.observe().state, 'refreshing')
                self.denies('binding_not_ready', lambda: reopened.refresh(wire))
                reopened.logout()
                rebound = self.bind()
            finally:
                release.set()
            self.denies('binding_changed', lambda: pending.result(timeout=5))
        self.assertEqual([call[0] for call in wire.calls], ['refresh'])
        self.assertEqual(self.journal.observe(), rebound)

    def test_rotation_replaces_exact_generation_and_stale_permit_cannot_dispatch(self):
        self.bind()
        prior = self.journal.refresh(FakeWire())
        old = self.journal.observe()
        new = self.journal.refresh(FakeWire(response=obj(REPLY | {'refresh_token': REPLACEMENT})))
        self.assertNotEqual(old.generation, self.journal.observe().generation)
        transport = ReadWire()
        self.denies('binding_changed', lambda: self.journal.reader(prior, transport).subscription())
        self.journal.reader(new, transport).subscription()
        self.assertEqual(len(transport.calls), 1)
        next_wire = FakeWire()
        self.reopen().refresh(next_wire)
        self.assertEqual(next_wire.calls[0][2], REPLACEMENT)

    def test_read_retries_cross_admission_again_and_expiry_is_inclusive(self):
        self.bind()
        permit = self.journal.refresh(FakeWire())

        def disconnect():
            self.reopen().logout()
            raise TransportFault

        transport = ReadWire(disconnect)
        self.denies('binding_changed', lambda: self.journal.reader(permit, transport, sleep=lambda _: None).subscription())
        self.assertEqual(len(transport.calls), 1)
        self.bind()
        permit = self.journal.refresh(FakeWire())
        self.clock[0] = 130.
        transport = ReadWire()
        self.denies('binding_expired', lambda: self.journal.reader(permit, transport).subscription())
        self.assertEqual(transport.calls, [])

    def test_process_exit_after_post_admission_leaves_durable_quarantine(self):
        original = self.bind()
        worker = multiprocessing.get_context('spawn').Process(target=_die_after_handoff,
                                                               args=(self.db, self.envelopes.snapshot()))
        worker.start()
        try:
            worker.join(8)
            self.assertEqual(worker.exitcode, 23)
        finally:
            if worker.is_alive():
                worker.kill()
                worker.join(5)
            worker.close()
        reopened = self.reopen()
        self.assertEqual((reopened.observe().state, reopened.observe().generation), ('refreshing', original.generation))
        wire = FakeWire()
        self.denies('binding_not_ready', lambda: reopened.refresh(wire))
        self.assertEqual(wire.calls, [])
        self.assertNotEqual(self.bind().generation, original.generation)

    def test_read_token_cutoff_applies_even_if_transport_returns_success_late(self):
        self.bind()
        self.clock[0] = 128.
        self.wall[0] = NOW + 118
        permit = self.journal.refresh(FakeWire())
        transport = ReadWire(lambda: self.clock.__setitem__(0, 130.))
        self.denies('binding_expired', lambda: self.journal.reader(permit, transport).subscription())
        self.assertEqual(transport.calls[0][2], 130.)

    def test_unreviewed_wal_journal_mode_cannot_be_accepted(self):
        self.bind()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('PRAGMA journal_mode = WAL').fetchone(), ('wal',))
        wire = FakeWire()
        self.denies('binding_journal_unavailable', lambda: self.reopen().refresh(wire))
        self.assertEqual(wire.calls, [])

    def test_admitted_read_remains_on_original_authority(self):
        self.bind()
        permit = self.journal.refresh(FakeWire())
        transport = ReadWire(lambda: self.reopen().logout())
        self.journal.reader(permit, transport).subscription()
        self.assertEqual(transport.calls[0][1]['Authorization'], f'Bearer {ACCESS}')
        self.denies('binding_changed', lambda: self.journal.reader(permit, transport).subscription())


if __name__ == '__main__':
    unittest.main()
