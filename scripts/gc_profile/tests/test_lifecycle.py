from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from gcprofile.fake_provider import Authority, FakeProvider, ProviderRefusal, RuntimeSpec
from gcprofile.lifecycle import Lifecycle, LifecycleError


ROOT = Path(__file__).resolve().parents[1]
PROFILE = '00000000-0000-4000-8000-0000000000aa'
START = '00000000-0000-4000-8000-0000000000a1'
STOP = '00000000-0000-4000-8000-0000000000a2'
NEXT = '00000000-0000-4000-8000-0000000000a3'
STOP_NEXT = '00000000-0000-4000-8000-0000000000a4'
RUNTIME = 'runtimes/gc-000000000000400080000000000000a1'


class CutPower(Exception):
    pass


class Clock:
    def __init__(self):
        self.now = 40.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class LifetimeTests(unittest.TestCase):
    def setUp(self):
        self.cpu = RuntimeSpec('VARIANT_CPU', 'NONE', 'SHAPE_STANDARD')
        self.highmem = RuntimeSpec('VARIANT_CPU', 'NONE', 'SHAPE_HIGHMEM')
        self.provider = FakeProvider()
        self.authority = Authority(PROFILE, 'fixture-issuer', 'fixture-subject')
        self.credential = self.provider.issue(self.authority)
        temp = tempfile.TemporaryDirectory(prefix='gc-lifecycle-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'fake.db'
        self.clock = Clock()
        self.connection = self.connect()
        self.coordinator = self.open(self.connection)

    def connect(self):
        con = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(con.close)
        return con

    def open(self, con=None, *, provider=None, **options):
        if con is None:
            con = self.connect()
        coordinator = Lifecycle(con, self.provider if provider is None else provider,
                                     clock=self.clock, wall=self.clock, sleep=self.clock.sleep, **options)
        coordinator.initialize()
        return coordinator

    def state(self, operation, phase, effect, reason=None):
        self.assertEqual((operation.phase, operation.effect), (phase, effect))
        if reason is not None:
            self.assertEqual(operation.reason, reason)

    def start(self, **changes):
        params = {'name': 'work', 'shape': 'standard', 'operation_id': START}
        return self.coordinator.start(self.credential, **(params | changes))

    def stop(self, **changes):
        params = {'name': 'work', 'lifetime_id': START, 'operation_id': STOP}
        return self.coordinator.stop(self.credential, **(params | changes))

    def current(self):
        return self.coordinator.current(self.credential, name='work')

    def reconcile(self, operation=START):
        return self.coordinator.reconcile(self.credential, operation_id=operation)

    def expect_error(self, code, call, *args, **kwargs):
        with self.assertRaises(LifecycleError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def crash(self, checkpoint):
        def fault(where, operation):
            if where == checkpoint:
                raise CutPower(where)
        return fault

    def test_creation_and_conditioned_stop_retains_history(self):
        created = self.start()
        self.state(created, 'ready', 'effect-confirmed')
        self.assertEqual((created.lifetime_id, created.runtime_id, created.request_key), (START, RUNTIME, START))
        self.assertEqual(created.dispatch_generation, 1)
        self.assertEqual(created.created_at, 40.0)
        target = self.coordinator.verified_target(self.credential, name='work', lifetime_id=START)
        self.assertEqual(target.spec, self.cpu)
        self.assertEqual(self.current().actual_spec, self.cpu)
        self.assertEqual(self.start(), created)
        stopped = self.stop()
        self.state(stopped, 'stopped', 'effect-confirmed')
        self.assertEqual((stopped.operation_id, stopped.lifetime_id), (STOP, START))
        self.assertIsNone(self.current())
        self.assertIsNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)
        self.assertEqual(self.stop(), stopped)
        self.assertEqual(self.reconcile(), created)
        historical = self.coordinator.lifetime(self.credential, lifetime_id=START)
        self.assertEqual((historical.phase, historical.is_current), ('stopped', False))
        sent = self.provider.dispatches
        self.assertEqual([(d.verb, d.request_key) for d in sent], [('start', START), ('stop', STOP)])
        self.assertEqual(sent[1].expected_incarnation, target.incarnation)

    def test_verified_target_works_with_query_only_connection(self):
        self.start()
        expected = self.provider.observe_runtime(self.credential, RUNTIME).runtime
        self.connection.execute('PRAGMA query_only = ON')
        self.assertEqual(self.coordinator.verified_target(self.credential, name='work', lifetime_id=START), expected)
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START])

    def test_admission_releases_sqlite_before_provider_dispatch(self):
        competing = self.connect()
        create = self.provider.create
        exclusive = []

        def check(*args, clock, **kwargs):
            def before_acceptance():
                competing.execute('BEGIN EXCLUSIVE')
                competing.execute('ROLLBACK')
                exclusive.append(True)
                return clock()
            return create(*args, clock=before_acceptance, **kwargs)

        with patch.object(self.provider, 'create', side_effect=check):
            self.state(self.start(), 'ready', 'effect-confirmed')
        self.assertEqual(exclusive, [True])
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START])

    def test_canonical_v4_uuid_safe_label_and_intent_fingerprint(self):
        for invalid in (START.upper(), START.replace('-', ''), '{' + START + '}',
                        '00000000-0000-1000-8000-0000000000a1', ' ' + START, 0):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.start(operation_id=invalid)
        for invalid in ('CON', 'con', '../work', 'ok\n'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.start(name=invalid)
        self.assertEqual(self.provider.dispatches, ())
        self.start()
        self.expect_error('intent_conflict', self.start, shape='highmem')
        self.expect_error('intent_conflict', self.start, name='other')
        self.expect_error('intent_conflict', self.stop, operation_id=START)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_fresh_eligibility_refuses_without_send_then_accepts_explicit_new_intent(self):
        self.provider.set_eligible_shapes(self.credential, {'standard'})
        refused = self.start(shape='highmem')
        self.state(refused, 'refused', 'not-dispatched', 'cpu_shape_ineligible')
        self.assertIsNone(self.current())
        self.assertEqual(self.provider.dispatches, ())
        self.provider.set_eligible_shapes(self.credential, {'standard', 'highmem'})
        self.assertEqual(self.start(shape='highmem'), refused)
        self.state(self.start(shape='highmem', operation_id=NEXT), 'ready', 'effect-confirmed')
        self.assertEqual(self.current().actual_spec, self.highmem)

    def test_actual_cpu_tuple_is_observed_not_copied_from_request(self):
        wrong = replace(self.cpu, accelerator='T4')
        self.provider.queue_create(self.credential, actual_spec=wrong)
        self.state(self.start(), 'unknown', 'unknown', 'actual_spec_mismatch')
        self.assertEqual(self.current().actual_spec, wrong)
        self.expect_error('lifetime_not_ready', self.stop)
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.assertEqual([d.verb for d in self.provider.dispatches], ['start'])

    def test_reservation_rollback_before_commit_leaves_no_intent_or_dispatch(self):
        self.coordinator = self.open(fault=self.crash('before_reservation_commit'))
        with self.assertRaises(CutPower):
            self.start()
        self.coordinator = self.open()
        self.assertIsNone(self.current())
        self.expect_error('unknown_operation', self.reconcile)
        self.assertEqual(self.provider.dispatches, ())
        self.state(self.start(), 'ready', 'effect-confirmed')

    def test_crash_after_reservation_never_implicitly_resumes_planned_intent(self):
        self.coordinator = self.open(fault=self.crash('after_reservation_commit'))
        with self.assertRaises(CutPower):
            self.start()
        self.coordinator = self.open()
        self.state(self.start(), 'planned', 'not-dispatched')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.state(self.reconcile(), 'refused', 'not-dispatched', 'plan_not_dispatched')
        self.assertIsNone(self.current())
        self.assertEqual(self.provider.dispatches, ())
        self.state(self.start(operation_id=NEXT), 'ready', 'effect-confirmed')

    def test_crash_between_dispatch_marker_and_send_stays_ambiguous(self):
        self.coordinator = self.open(fault=self.crash('before_dispatch'))
        with self.assertRaises(CutPower):
            self.start()
        self.coordinator = self.open()
        self.state(self.start(), 'submitting', 'unknown')
        self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.assertEqual(self.provider.dispatches, ())

    def test_crash_after_provider_response_before_receipt_never_adopts_by_name(self):
        self.coordinator = self.open(fault=self.crash('after_response_before_receipt'))
        with self.assertRaises(CutPower):
            self.start()
        self.coordinator = self.open()
        self.assertEqual(self.provider.observe_runtime(self.credential, RUNTIME).runtime.spec, self.cpu)
        self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
        self.state(self.start(), 'unknown', 'unknown')
        self.expect_error('lifetime_not_ready', self.stop)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_lost_create_handle_stays_ambiguous_before_and_after_elapsed_time(self):
        self.provider.queue_create(self.credential, lose_response=True)
        self.state(self.start(), 'unknown', 'unknown', 'response_lost')
        self.coordinator = self.open()
        self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
        self.clock.now += 86_400
        self.state(self.start(), 'unknown', 'unknown')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_second_journal_cannot_resend_fixture_intent_after_lost_response(self):
        self.provider.queue_create(self.credential, lose_response=True)
        lost = self.start()
        self.provider.remove_runtime(self.credential, RUNTIME)
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as other:
            coordinator = self.open(other)
            self.expect_error('journal_mismatch', coordinator.start, self.credential,
                              name='work', shape='standard', operation_id=START)
        self.coordinator = self.open()
        self.assertEqual(self.start(), lost)
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START])

    def test_stale_journal_copy_cannot_resend_fixture_intent_after_lost_response(self):
        self.start(name='spare', operation_id=NEXT)
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as copy:
            self.connection.backup(copy)
            coordinator = self.open(copy)
            self.provider.queue_create(self.credential, lose_response=True)
            lost = self.start()
            self.provider.remove_runtime(self.credential, RUNTIME)
            self.expect_error('journal_mismatch', coordinator.start, self.credential,
                              name='work', shape='standard', operation_id=START)
            self.expect_error('journal_mismatch', coordinator.reconcile, self.credential,
                              operation_id=NEXT)
        self.coordinator = self.open()
        self.assertEqual(self.start(), lost)
        self.assertEqual([d.request_key for d in self.provider.dispatches], [NEXT, START])

    def test_pending_create_early_absence_is_not_retirement(self):
        self.provider.queue_create(self.credential, status='pending')
        pending = self.start()
        self.state(pending, 'unknown', 'unknown', 'create_pending')
        self.assertIsNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)
        self.coordinator = self.open()
        self.state(self.reconcile(), 'unknown', 'unknown', 'create_pending')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.provider.finish_create(self.credential, pending.handle)
        self.state(self.reconcile(), 'ready', 'effect-confirmed')
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_known_handle_lost_before_receipt_verification_does_not_adopt(self):
        self.provider.queue_create(self.credential, status='pending')
        pending = self.start()
        self.provider.finish_create(self.credential, pending.handle)
        self.provider.forget_operation(self.credential, pending.handle)
        self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
        self.assertEqual(self.coordinator.operation(self.credential, operation_id=START).handle, pending.handle)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_mismatched_operation_receipt_does_not_prove_creation(self):
        self.provider.queue_create(self.credential, status='pending')
        pending = self.start()
        actual = self.provider.finish_create(self.credential, pending.handle)
        for changes in ({'request_key': NEXT}, {'runtime_id': 'runtimes/wrong'},
                        {'authority': replace(self.authority, subject='other')},
                        {'handle': 'operations/fake-9'}, {'incarnation': None}):
            with self.subTest(fields=tuple(changes)):
                with patch.object(self.provider, 'read_operation', return_value=replace(actual, **changes)):
                    self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_mismatch')
        self.state(self.reconcile(), 'ready', 'effect-confirmed')

    def test_terminal_error_requires_explicit_correlated_no_effect_proof(self):
        self.provider.queue_create(self.credential, status='failed')
        self.state(self.start(), 'unknown', 'unknown', 'terminal_error_without_proof')
        self.assertIsNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)
        self.state(self.reconcile(), 'unknown', 'unknown', 'terminal_error_without_proof')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.provider.queue_create(self.credential, status='no-effect')
        self.state(self.start(name='spare', operation_id=NEXT), 'refused', 'no-effect-proved')
        self.assertIsNone(self.coordinator.current(self.credential, name='spare'))
        self.state(self.start(name='spare', operation_id=STOP_NEXT), 'ready', 'effect-confirmed')

    def test_already_exists_does_not_adopt_or_delete_foreign_runtime(self):
        foreign = self.provider.install_runtime(self.credential, RUNTIME, self.cpu)
        self.state(self.start(), 'unknown', 'unknown', 'already_exists')
        self.expect_error('lifetime_not_ready', self.stop)
        self.assertEqual(self.provider.observe_runtime(self.credential, RUNTIME).runtime, foreign)
        self.assertEqual([d.verb for d in self.provider.dispatches], ['start'])

    def test_replacement_before_preflight_is_not_an_actionable_current_lifetime(self):
        created = self.start()
        replacement = self.provider.install_runtime(self.credential, RUNTIME, self.cpu)
        self.assertNotEqual(replacement.incarnation, self.current().incarnation)
        self.expect_error('incarnation_mismatch', self.coordinator.verified_target,
                          self.credential, name='work', lifetime_id=START)
        self.state(self.stop(), 'unknown', 'not-dispatched', 'incarnation_mismatch')
        self.assertEqual(self.reconcile(), created)
        self.assertEqual(self.provider.observe_runtime(self.credential, RUNTIME).runtime, replacement)
        self.assertEqual([d.verb for d in self.provider.dispatches], ['start'])

    def test_conditional_stop_refuses_replacement_in_preflight_dispatch_gap(self):
        self.start()
        original = self.current().incarnation
        replacements = []

        def fault(where, operation):
            if where == 'before_dispatch' and operation.verb == 'stop':
                replacements.append(self.provider.install_runtime(self.credential, RUNTIME, self.cpu))

        self.coordinator = self.open(fault=fault)
        stopped = self.stop()
        self.state(stopped, 'unknown', 'no-effect-proved', 'incarnation_mismatch')
        self.assertEqual(self.provider.dispatches[-1].expected_incarnation, original)
        self.assertEqual(self.provider.observe_runtime(self.credential, RUNTIME).runtime, replacements[0])
        self.state(self.reconcile(STOP), 'unknown', 'no-effect-proved', 'incarnation_mismatch')
        self.assertEqual(len(self.provider.dispatches), 2)
        self.expect_error('label_reserved', self.start, operation_id=NEXT)

    def test_stop_receipt_is_not_independent_absence_confirmation(self):
        self.start()
        self.provider.queue_stop(self.credential, retain_runtime=True)
        stopped = self.stop()
        self.state(stopped, 'stopping', 'unknown', 'absence_not_verified')
        self.assertEqual(stopped.receipt_status, 'succeeded')
        self.assertIsNotNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.provider.forget_operation(self.credential, stopped.handle)
        self.provider.remove_runtime(self.credential, RUNTIME)
        for code in ('read_denied', 'data_plane_not_found'):
            self.provider.queue_read_failure(self.credential, 'runtime', code)
            self.state(self.reconcile(STOP), 'unknown', 'unknown', code)
            self.assertIsNotNone(self.current())
        self.state(self.reconcile(STOP), 'stopped', 'effect-confirmed', 'absence_verified')
        self.assertIsNone(self.current())
        self.assertEqual(len(self.provider.dispatches), 2)

    def test_lost_stop_receipt_can_verify_retirement_without_attributing_effect(self):
        self.start()
        self.provider.queue_stop(self.credential, lose_response=True)
        self.state(self.stop(), 'unknown', 'unknown', 'response_lost')
        self.coordinator = self.open()
        self.state(self.reconcile(STOP), 'stopped', 'unknown', 'absence_verified')
        self.assertIsNone(self.current())
        self.assertEqual(len(self.provider.dispatches), 2)

    def test_already_absent_verified_lifetime_can_retire_without_mutation(self):
        self.start()
        self.provider.remove_runtime(self.credential, RUNTIME)
        self.state(self.stop(), 'stopped', 'not-dispatched', 'absence_verified')
        self.assertIsNone(self.current())
        self.assertEqual([d.verb for d in self.provider.dispatches], ['start'])

    def test_stop_cannot_dispatch_after_reconciliation_retires_its_lifetime(self):
        self.start()
        concurrent = self.open()
        delete = self.provider.delete
        replacements = []

        def queue_behind_retirement(*args, **kwargs):
            self.assertFalse(self.connection.in_transaction)
            self.provider.remove_runtime(self.credential, RUNTIME)
            retired = concurrent.reconcile(self.credential, operation_id=STOP)
            self.state(retired, 'stopped', 'unknown', 'absence_verified')
            concurrent.start(self.credential, name='work', shape='standard', operation_id=NEXT)
            replacements.append(self.provider.install_runtime(self.credential, RUNTIME, self.cpu))
            return delete(*args, **kwargs)

        with patch.object(self.provider, 'delete', side_effect=queue_behind_retirement):
            self.state(self.stop(), 'stopped', 'unknown', 'absence_verified')
        self.assertEqual(self.current().lifetime_id, NEXT)
        self.assertEqual(self.provider.observe_runtime(self.credential, RUNTIME).runtime, replacements[0])
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START, NEXT])

    def test_late_stop_response_cannot_change_a_reused_label(self):
        self.start()
        settled = []

        def finish_elsewhere(where, operation):
            if where == 'after_response_before_receipt' and operation.verb == 'stop':
                concurrent = self.open()
                retired = concurrent.reconcile(self.credential, operation_id=STOP)
                self.state(retired, 'stopped', 'unknown', 'absence_verified')
                settled.append(retired)
                created = concurrent.start(self.credential, name='work', shape='standard', operation_id=NEXT)
                self.state(created, 'ready', 'effect-confirmed')

        self.coordinator = self.open(fault=finish_elsewhere)
        self.assertEqual(self.stop(), settled[0])
        self.assertEqual(self.current().lifetime_id, NEXT)
        self.assertEqual([d.verb for d in self.provider.dispatches], ['start', 'stop', 'start'])

    def test_stale_stop_and_job_target_cannot_follow_reused_label(self):
        first = self.start()
        stopped = self.stop()
        second = self.start(operation_id=NEXT)
        self.assertNotEqual(second.runtime_id, first.runtime_id)
        self.expect_error('stale_lifetime', self.stop, operation_id=STOP_NEXT)
        self.expect_error('stale_lifetime', self.stop)
        self.expect_error('stale_lifetime', self.coordinator.verified_target,
                          self.credential, name='work', lifetime_id=START)
        self.assertEqual(self.reconcile(STOP), stopped)
        self.assertEqual(self.reconcile(START), first)
        self.assertEqual(self.current().lifetime_id, NEXT)
        self.assertEqual([(d.verb, d.runtime_id) for d in self.provider.dispatches],
                         [('start', first.runtime_id), ('stop', first.runtime_id), ('start', second.runtime_id)])

    def test_full_authority_context_applies_to_recovery_even_under_verified_fixture(self):
        self.provider.queue_create(self.credential, status='pending')
        pending = self.start()
        alternatives = {'subject': 'different-sub', 'issuer': 'different-issuer',
                        'origin': 'fake://other', 'route_set': 'different-routes',
                        'adapter_pin': 'different-pin', 'oauth_client': 'other-client',
                        'quota_project': 'explicit-project'}
        for field, value in alternatives.items():
            with self.subTest(field=field):
                other = type(self.provider)()
                substituted = other.issue(replace(self.authority, **{field: value}))
                reader = self.open(provider=other)
                self.expect_error('authority_mismatch', reader.reconcile, substituted, operation_id=START)
                self.expect_error('authority_mismatch', reader.start, substituted,
                                  name='different', shape='standard', operation_id=NEXT)
                self.assertEqual(other.dispatches, ())
        forged = replace(self.credential)
        self.expect_error('credential_unverified', self.coordinator.reconcile, forged, operation_id=START)
        old = self.credential
        self.credential = self.provider.issue(self.authority)
        self.expect_error('generation_mismatch', self.coordinator.reconcile, old, operation_id=START)
        self.provider.finish_create(self.credential, pending.handle)
        self.state(self.reconcile(), 'ready', 'effect-confirmed')
        self.assertEqual(self.reconcile().dispatch_generation, 1)

    def test_blank_same_authority_provider_cannot_supply_proof_of_absence(self):
        self.start()
        self.provider.queue_stop(self.credential, retain_runtime=True, lose_response=True)
        stopped = self.stop()
        self.state(stopped, 'unknown', 'unknown', 'response_lost')
        blank = type(self.provider)()
        verified_in_blank = blank.issue(self.authority)
        other = self.open(provider=blank)
        self.assertEqual(other.operation(verified_in_blank, operation_id=STOP), stopped)
        self.expect_error('provider_fixture_mismatch', other.reconcile, verified_in_blank, operation_id=STOP)
        self.assertEqual(blank.dispatches, ())
        self.assertIsNotNone(self.current())
        self.assertIsNotNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)

    def test_logout_before_handoff_proves_no_dispatch_for_captured_generation(self):
        def logout(where, operation):
            if where == 'before_dispatch':
                self.provider.logout(self.credential)

        old = self.credential
        self.coordinator = self.open(fault=logout)
        result = self.start()
        self.state(result, 'refused', 'not-dispatched', 'generation_mismatch')
        self.assertEqual(result.dispatch_generation, 1)
        self.assertEqual(self.provider.dispatches, ())
        self.expect_error('generation_mismatch', self.coordinator.current, old, name='work')
        self.credential = self.provider.issue(self.authority)
        self.coordinator = self.open()
        self.assertIsNone(self.current())
        self.assertEqual(self.start(), result)
        allowed = self.start(operation_id=NEXT)
        self.state(allowed, 'ready', 'effect-confirmed')
        self.assertEqual(allowed.dispatch_generation, 2)
        self.assertEqual(self.provider.dispatches[0].generation, 2)

    def test_rotate_after_handoff_does_not_retarget_the_dispatched_generation(self):
        def rotate(where, operation):
            if where == 'after_response_before_receipt':
                self.credential = self.provider.issue(self.authority)

        self.coordinator = self.open(fault=rotate)
        self.state(self.start(), 'unknown', 'unknown', 'generation_mismatch')
        self.assertEqual(self.provider.dispatches[0].generation, 1)
        self.state(self.reconcile(), 'ready', 'effect-confirmed')
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_generation_overflow_fails_closed_without_invalidating_active_credential(self):
        self.credential = self.provider.issue(self.authority, generation=(1 << 63) - 1)
        with self.assertRaises(ProviderRefusal) as raised:
            self.provider.issue(self.authority)
        self.assertEqual(raised.exception.code, 'generation_exhausted')
        self.state(self.start(), 'ready', 'effect-confirmed')
        self.assertEqual(self.provider.dispatches[0].generation, (1 << 63) - 1)
        with self.assertRaises(ValueError):
            self.provider.issue(self.authority, generation=1 << 100)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_read_budget_retries_only_transient_faults_and_accepts_timely_success(self):
        self.start()
        self.coordinator = self.open(timeout=1.0)
        for _ in range(2):
            self.provider.queue_read_failure(self.credential, 'runtime', 'transient', retry_after=0.1)
        self.state(self.stop(), 'stopped', 'effect-confirmed')
        self.assertEqual(self.clock.sleeps, [0.1, 0.1])
        self.assertEqual(len(self.provider.dispatches), 2)

    def test_read_budget_never_sleeps_past_deadline_or_sends_after_timeout(self):
        self.start()
        self.coordinator = self.open(timeout=0.5)
        self.provider.queue_read_failure(self.credential, 'runtime', 'transient', retry_after=1.0)
        self.state(self.stop(), 'unknown', 'not-dispatched', 'read_deadline')
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(len(self.provider.dispatches), 1)
        self.provider.remove_runtime(self.credential, RUNTIME)
        self.state(self.reconcile(STOP), 'stopped', 'not-dispatched')

    def test_exhausted_read_retries_allow_only_a_new_explicit_stop_after_known_no_send(self):
        self.start()
        for _ in range(3):
            self.provider.queue_read_failure(self.credential, 'runtime', 'transient')
        self.state(self.stop(), 'unknown', 'not-dispatched', 'read_unavailable')
        self.assertEqual(self.clock.sleeps, [0.25, 0.5])
        self.assertEqual(len(self.provider.dispatches), 1)
        self.state(self.reconcile(STOP), 'refused', 'not-dispatched', 'target_verified_no_dispatch')
        self.assertEqual(self.current().phase, 'ready')
        self.state(self.stop(), 'refused', 'not-dispatched')
        self.state(self.stop(operation_id=STOP_NEXT), 'stopped', 'effect-confirmed')
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START, STOP_NEXT])

    def test_deadline_checked_again_before_handoff(self):
        def elapse(where, operation):
            if where == 'before_dispatch':
                self.clock.now += 2

        self.coordinator = self.open(timeout=1.0, fault=elapse)
        self.state(self.start(), 'refused', 'not-dispatched', 'read_deadline')
        self.assertIsNone(self.current())
        self.assertEqual(self.provider.dispatches, ())
        for interval in (0, -1, float('inf'), 1 << 10000, True):
            with self.subTest(interval_type=type(interval)), self.assertRaises(ValueError):
                self.open(timeout=interval)

    @contextmanager
    def queue_handoff(self, method):
        profile = self.provider._profiles[PROFILE]
        lock = profile.lock
        mutate = getattr(self.provider, method)
        acquired, expire, released = threading.Event(), threading.Event(), threading.Event()
        clock = self.clock

        class QueuedLock:
            def acquire(self, *, timeout):
                expire.set()
                if not released.wait(5):
                    raise TimeoutError('Test did not release the provider lock.')
                return lock.acquire(timeout=timeout)

            def release(self):
                lock.release()

        def preceding_dispatch():
            with lock:
                acquired.set()
                if expire.wait(5):
                    clock.now = 41.0
            released.set()

        def queued(*args, **kwargs):
            worker = threading.Thread(target=preceding_dispatch, daemon=True)
            worker.start()
            try:
                self.assertTrue(acquired.wait(5))
                with patch.object(profile, 'lock', QueuedLock()):
                    return mutate(*args, **kwargs)
            finally:
                expire.set()
                worker.join(5)
                self.assertFalse(worker.is_alive())

        with patch.object(self.provider, method, side_effect=queued):
            yield

    def test_queued_create_expires_before_provider_dispatch(self):
        self.coordinator = self.open(timeout=1.0)
        with self.queue_handoff('create'):
            result = self.start()
        self.assertEqual(self.provider.dispatches, ())
        self.state(result, 'refused', 'not-dispatched', 'read_deadline')
        self.assertIsNone(self.current())
        self.assertIsNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)

    def test_queued_stop_expires_before_provider_dispatch(self):
        self.start()
        self.coordinator = self.open(timeout=1.0)
        with self.queue_handoff('delete'):
            result = self.stop()
        self.assertEqual([d.request_key for d in self.provider.dispatches], [START])
        self.state(result, 'refused', 'not-dispatched', 'read_deadline')
        self.assertEqual(self.current().phase, 'ready')
        self.assertIsNotNone(self.provider.observe_runtime(self.credential, RUNTIME).runtime)

    def test_distinct_uuid_race_one_reservation_and_no_transaction_during_dispatch(self):
        arrived, release = threading.Event(), threading.Event()
        outcome = []

        def pause(where, operation):
            if where == 'before_dispatch':
                arrived.set()
                if not release.wait(5):
                    raise TimeoutError('Test did not release the first caller.')

        def first():
            try:
                with closing(sqlite3.connect(self.path, isolation_level=None)) as connection:
                    coordinator = self.open(connection, fault=pause)
                    outcome.append(coordinator.start(self.credential, name='work', shape='standard',
                                                     operation_id=START))
            except Exception as exc:
                outcome.append(exc)

        worker = threading.Thread(target=first, daemon=True)
        worker.start()
        try:
            self.assertTrue(arrived.wait(5), 'First caller did not reach committed dispatch marker.')
            self.expect_error('label_reserved', self.start, operation_id=NEXT)
            self.state(self.start(), 'submitting', 'unknown')
            self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
            self.assertEqual(self.provider.dispatches, ())
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcome), 1)
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        self.state(outcome[0], 'ready', 'effect-confirmed')
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_sqlite_lock_contention_is_bounded_and_preserves_no_send(self):
        other = self.connect()
        self.coordinator = self.open(busy_timeout_ms=5)
        other.execute('BEGIN IMMEDIATE')
        try:
            self.expect_error('state_busy', self.start)
            self.assertEqual(self.provider.dispatches, ())
        finally:
            other.execute('ROLLBACK')
        self.expect_error('unknown_operation', self.reconcile)
        self.state(self.start(), 'ready', 'effect-confirmed')
        for timeout in (-1, 1001, 1 << 80, True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.open(busy_timeout_ms=timeout)

    def test_lock_after_acceptance_leaves_durable_marker_not_a_replay_permit(self):
        competing = self.connect()

        def reserve_writer(where, operation):
            if where == 'after_response_before_receipt':
                competing.execute('BEGIN IMMEDIATE')

        self.coordinator = self.open(fault=reserve_writer, busy_timeout_ms=5)
        try:
            self.expect_error('state_busy', self.start)
            self.assertEqual(len(self.provider.dispatches), 1)
        finally:
            if competing.in_transaction:
                competing.execute('ROLLBACK')
        self.coordinator = self.open()
        self.state(self.start(), 'submitting', 'unknown')
        self.state(self.reconcile(), 'unknown', 'unknown', 'receipt_unavailable')
        self.expect_error('label_reserved', self.start, operation_id=NEXT)
        self.assertEqual(len(self.provider.dispatches), 1)

    def test_fake_memory_database_is_explicitly_supported(self):
        with closing(sqlite3.connect(':memory:')) as con:
            self.coordinator = self.open(con)
            self.state(self.start(), 'ready', 'effect-confirmed')
            self.assertEqual(con.execute('PRAGMA journal_mode').fetchone(), ('memory',))
            self.assertEqual(con.execute('PRAGMA synchronous').fetchone(), (2,))

    def test_fake_schema_does_not_extend_or_bootstrap_production_registry(self):
        from gcprofile.profiles import Registry, StateSchemaError

        connection = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(connection.close)
        registry = Registry(connection)
        registry.initialize('a' * 64, manifest_sha256='b' * 64,
                            interpreter='tools/python/python.exe')
        self.expect_error('foreign_schema', self.open, connection)
        self.assertEqual(registry.resolve().name, 'acct1-pro')
        with self.assertRaises(StateSchemaError):
            Registry(self.connection).resolve()
        self.assertEqual(self.connection.execute('PRAGMA journal_mode').fetchone(), ('delete',))
        self.assertEqual(self.connection.execute('PRAGMA synchronous').fetchone(), (2,))
        with self.assertRaises(TypeError):
            Lifecycle(connection, object())


if __name__ == '__main__':
    unittest.main(verbosity=2)
