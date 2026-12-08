from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from gcprofile.fake_provider import Authority, FakeProvider, ProviderRefusal, ResponseLost
from gcprofile.lifecycle import Lifecycle, LifecycleError


ROOT = Path(__file__).resolve().parents[1]
PROFILE = '00000000-0000-4000-8000-0000000000bb'
START = '00000000-0000-4000-8000-0000000000b1'
STOP = '00000000-0000-4000-8000-0000000000b2'
NEXT = '00000000-0000-4000-8000-0000000000b3'
ATTEMPT = '00000000-0000-4000-8000-0000000000b4'
OTHER = '00000000-0000-4000-8000-0000000000b5'


class Interrupted(Exception):
    pass


class FakeJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gc-fake-jobs-', dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'fake.db'
        self.provider = FakeProvider()
        self.authority = Authority(PROFILE, 'fixture-issuer', 'fixture-subject')
        self.credential = self.provider.issue(self.authority)
        self.now = 40.0
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.life = self.open(self.db)
        self.created = self.life.start(self.credential, name='work', shape='standard', operation_id=START)
        self.runtime_id = self.created.runtime_id
        self.session = self.provider.install_session(self.credential, self.runtime_id, 'python')

    def open(self, db, *, provider=None, fault=None, busy_timeout_ms=100):
        coord = Lifecycle(db, self.provider if provider is None else provider, clock=lambda: self.now,
                          fault=fault, busy_timeout_ms=busy_timeout_ms)
        coord.initialize()
        return coord

    def competing_connection(self):
        return closing(sqlite3.connect(self.path, isolation_level=None))

    def attach(self):
        return self.life.attach(self.credential, name='work', lifetime_id=START, session='python')

    def execute(self, *, coord=None, **changes):
        params = {'name': 'work', 'lifetime_id': START, 'session': 'python', 'session_epoch': self.session.epoch,
                  'attempt_id': ATTEMPT, 'workload': 'success', 'timeout': 1.0}
        owner = self.life if coord is None else coord
        return owner.exec(self.credential, **(params | changes))

    def recover(self, coord=None):
        owner = self.life if coord is None else coord
        return owner.reconcile_attempt(self.credential, attempt_id=ATTEMPT)

    def stop(self, coord=None):
        owner = self.life if coord is None else coord
        return owner.stop(self.credential, name='work', lifetime_id=START, operation_id=STOP)

    def sends(self):
        return [(entry.verb, entry.request_key) for entry in self.provider.dispatches]

    def expect_error(self, code, method, *args, **kwargs):
        with self.assertRaises(LifecycleError) as error:
            method(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def test_attach_observes_exact_session_without_mutating_either_side(self):
        self.db.execute('PRAGMA query_only = ON')
        self.assertEqual(self.attach(), self.session)
        self.assertEqual(self.sends(), [('start', START)])
        self.provider.expire_session(self.credential, self.session)
        self.expect_error('session_unavailable', self.attach)
        self.expect_error('session_unavailable', self.execute)
        self.expect_error('session_unavailable', self.attach)
        self.assertEqual(self.sends(), [('start', START)])

    def test_synthetic_success_returns_only_attempt_bound_result_metadata(self):
        result = self.execute()
        self.assertEqual((result.phase, result.effect, result.dispatch_generation, result.deadline),
                         ('finished', 'effect-confirmed', 1, 41.0))
        self.assertEqual(result.binding.session, self.session)
        self.assertEqual(result.result.workload_status, 'succeeded')
        self.assertEqual(result.result.output_sha256, sha256(b'fake job output\n').hexdigest())
        self.assertEqual(result.result.result_ref, 'result-' + ATTEMPT)
        self.assertNotIn('fake job output', repr(result))
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_workload_failure_is_verified_execution_not_transport_failure(self):
        result = self.execute(workload='failure')
        self.assertEqual((result.phase, result.effect, result.result.workload_status),
                         ('finished', 'effect-confirmed', 'failed'))
        self.assertEqual(result.result.output_sha256, sha256(b'fake job failure\n').hexdigest())
        self.assertEqual(self.execute(workload='failure'), result)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_same_attempt_returns_history_across_rotation_but_changed_intent_conflicts(self):
        finished = self.execute()
        self.now += 90
        self.credential = self.provider.issue(self.authority)
        with self.competing_connection() as con:
            other = self.open(con)
            self.assertEqual(self.execute(coord=other), finished)
            for change in ({'workload': 'failure'}, {'timeout': 2}, {'session': 'other'},
                           {'session_epoch': OTHER}, {'lifetime_id': NEXT}, {'name': 'other'}):
                with self.subTest(change=change):
                    self.expect_error('intent_conflict', self.execute, coord=other, **change)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_start_uuid_cannot_be_used_for_exec(self):
        with self.competing_connection() as con:
            try:
                self.expect_error('intent_conflict', self.execute, coord=self.open(con), attempt_id=START)
            finally:
                self.assertEqual(self.sends(), [('start', START)])
        self.assertEqual(self.life.start(self.credential, name='work', shape='standard', operation_id=START),
                         self.created)

    def test_exec_uuid_cannot_be_used_for_start(self):
        finished = self.execute()
        with self.competing_connection() as con:
            self.expect_error('intent_conflict', self.open(con).start, self.credential,
                              name='spare', shape='standard', operation_id=ATTEMPT)
        self.assertEqual(self.execute(), finished)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_stop_uuid_cannot_be_used_for_exec_on_the_next_lifetime(self):
        stopped = self.stop()
        self.assertEqual(self.stop(), stopped)
        next_life = self.life.start(self.credential, name='work', shape='standard', operation_id=NEXT)
        session = self.provider.install_session(self.credential, next_life.runtime_id, 'python')
        self.expect_error('intent_conflict', self.execute, attempt_id=STOP,
                          lifetime_id=NEXT, session_epoch=session.epoch)
        self.assertEqual(self.sends(), [('start', START), ('stop', STOP), ('start', NEXT)])

    def test_exec_uuid_cannot_be_used_for_stop(self):
        finished = self.execute()
        with self.competing_connection() as con:
            self.expect_error('intent_conflict', self.open(con).stop, self.credential,
                              name='work', lifetime_id=START, operation_id=ATTEMPT)
        self.assertEqual(self.execute(), finished)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_exec_checks_uuid_again_if_start_claims_it_during_preflight(self):
        observe = self.provider.observe_session
        with self.competing_connection() as con:
            other = self.open(con)

            def claim(*args, **kwargs):
                session = observe(*args, **kwargs)
                other.start(self.credential, name='spare', shape='standard', operation_id=ATTEMPT)
                return session

            with patch.object(self.provider, 'observe_session', side_effect=claim):
                self.expect_error('intent_conflict', self.execute)
        self.assertEqual(self.sends(), [('start', START), ('start', ATTEMPT)])

    def test_only_bounded_allowlisted_workload_is_accepted(self):
        for change in ({'workload': 'print(1)'}, {'workload': b'success'}, {'timeout': 0}, {'timeout': 61},
                       {'timeout': True}, {'timeout': float('nan')}, {'attempt_id': 'not-a-uuid'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.execute(**change)
        self.assertEqual(self.sends(), [('start', START)])

    def test_generation_rotated_while_queued_refuses_without_send(self):
        launch = self.provider.launch_attempt

        def rotate(*args, **kwargs):
            self.credential = self.provider.issue(self.authority)
            return launch(*args, **kwargs)

        with patch.object(self.provider, 'launch_attempt', side_effect=rotate):
            attempt = self.execute()
        self.assertEqual((attempt.phase, attempt.effect, attempt.reason, attempt.dispatch_generation),
                         ('refused', 'not-dispatched', 'generation_mismatch', 1))
        self.assertEqual(self.execute(), attempt)
        self.assertEqual(self.sends(), [('start', START)])

    def test_runtime_replacement_at_acceptance_refuses_without_send(self):
        launch = self.provider.launch_attempt
        replacements = []

        def swap(*args, **kwargs):
            original = self.provider.observe_runtime(self.credential, self.runtime_id).runtime
            replacements.append(self.provider.install_runtime(self.credential, self.runtime_id, original.spec))
            return launch(*args, **kwargs)

        with patch.object(self.provider, 'launch_attempt', side_effect=swap):
            attempt = self.execute()
        self.assertEqual((attempt.phase, attempt.reason), ('refused', 'incarnation_mismatch'))
        self.assertEqual(self.sends(), [('start', START)])
        self.assertEqual(self.provider.observe_runtime(self.credential, self.runtime_id).runtime, replacements[0])

    def test_session_epoch_replacement_at_acceptance_does_not_retarget(self):
        launch = self.provider.launch_attempt

        def swap(*args, **kwargs):
            self.provider.install_session(self.credential, self.runtime_id, 'python')
            return launch(*args, **kwargs)

        with patch.object(self.provider, 'launch_attempt', side_effect=swap):
            attempt = self.execute()
        self.assertEqual((attempt.phase, attempt.reason), ('refused', 'session_mismatch'))
        self.assertNotEqual(self.attach().epoch, self.session.epoch)
        self.assertEqual(self.sends(), [('start', START)])

    def test_cpu_eligibility_is_rechecked_at_acceptance(self):
        launch = self.provider.launch_attempt

        def withdraw(*args, **kwargs):
            self.provider.set_eligible_shapes(self.credential, {'highmem'})
            return launch(*args, **kwargs)

        with patch.object(self.provider, 'launch_attempt', side_effect=withdraw):
            attempt = self.execute()
        self.assertEqual((attempt.phase, attempt.reason), ('refused', 'cpu_shape_ineligible'))
        self.assertEqual(self.sends(), [('start', START)])

    def test_cutoff_checked_at_acceptance_after_queue(self):
        launch = self.provider.launch_attempt

        def wait(*args, clock, **kwargs):
            def elapsed_with_lock():
                self.assertTrue(self.provider._profiles[PROFILE].lock.locked())
                self.now = 41.0
                return clock()
            return launch(*args, clock=elapsed_with_lock, **kwargs)

        with patch.object(self.provider, 'launch_attempt', side_effect=wait):
            attempt = self.execute()
        self.assertEqual((attempt.phase, attempt.effect, attempt.reason),
                         ('refused', 'not-dispatched', 'read_deadline'))
        self.assertEqual(self.sends(), [('start', START)])

    def test_retirement_and_reuse_winning_before_reservation_blocks_job(self):
        observe = self.provider.observe_session
        with self.competing_connection() as con:
            other = self.open(con)

            def retire(*args, **kwargs):
                observed = observe(*args, **kwargs)
                self.assertEqual(self.stop(other).phase, 'stopped')
                other.start(self.credential, name='work', shape='standard', operation_id=NEXT)
                return observed

            with patch.object(self.provider, 'observe_session', side_effect=retire):
                self.expect_error('stale_lifetime', self.execute)
        self.assertEqual(self.sends(), [('start', START), ('stop', STOP), ('start', NEXT)])

    def test_concurrent_attempt_and_stop_cannot_displace_committed_reservation(self):
        reserved, release = threading.Event(), threading.Event()
        outcome = []

        def pause(where, result):
            if where == 'before_attempt_dispatch':
                reserved.set()
                if not release.wait(5):
                    raise TimeoutError('Test did not release the attempt sender.')

        def send():
            try:
                with self.competing_connection() as con:
                    outcome.append(self.execute(coord=self.open(con, fault=pause)))
            except Exception as exc:
                outcome.append(exc)

        worker = threading.Thread(target=send, daemon=True)
        worker.start()
        try:
            self.assertTrue(reserved.wait(5))
            self.assertEqual(self.execute().phase, 'submitting')
            self.expect_error('attempt_reserved', self.execute, attempt_id=OTHER)
            self.expect_error('attempt_reserved', self.stop)
            self.assertEqual(self.sends(), [('start', START)])
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcome), 1)
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        self.assertEqual(outcome[0].phase, 'finished')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_lost_response_recovers_only_after_correlated_completion(self):
        self.provider.queue_attempt(self.credential, pending=True, lose_response=True)
        lost = self.execute()
        self.assertEqual((lost.phase, lost.reason, lost.result), ('unknown', 'response_lost', None))
        self.assertEqual(self.execute(), lost)
        self.assertEqual(self.recover().reason, 'attempt_pending')
        self.expect_error('attempt_reserved', self.stop)
        self.credential = self.provider.issue(self.authority)
        self.provider.finish_attempt(self.credential, ATTEMPT)
        recovered = self.recover()
        self.assertEqual((recovered.phase, recovered.dispatch_generation, recovered.result.workload_status),
                         ('finished', 1, 'succeeded'))
        self.assertEqual(self.stop().phase, 'stopped')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('stop', STOP)])

    def test_new_epoch_cannot_bypass_an_unfinished_named_session_attempt(self):
        self.provider.queue_attempt(self.credential, pending=True)
        self.assertEqual(self.execute().reason, 'attempt_pending')
        replacement = self.provider.install_session(self.credential, self.runtime_id, 'python')
        self.expect_error('attempt_reserved', self.execute, attempt_id=OTHER, session_epoch=replacement.epoch)
        self.provider.finish_attempt(self.credential, ATTEMPT)
        self.assertEqual(self.recover().phase, 'finished')
        self.assertEqual(self.execute(attempt_id=OTHER, session_epoch=replacement.epoch).phase, 'finished')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('exec', OTHER)])

    def test_absence_does_not_resolve_an_unfinished_attempt_or_retire_its_lifetime(self):
        def cut(where, attempt):
            if where == 'before_attempt_dispatch':
                raise Interrupted

        self.life = self.open(self.db, fault=cut)
        with self.assertRaises(Interrupted):
            self.execute()
        self.provider.remove_runtime(self.credential, self.runtime_id)
        self.expect_error('runtime_absent', self.attach)
        missing = self.recover()
        self.assertEqual((missing.phase, missing.reason), ('unknown', 'attempt_unobserved'))
        self.assertEqual(self.execute(), missing)
        self.expect_error('attempt_reserved', self.stop)
        self.assertEqual(self.life.current(self.credential, name='work').lifetime_id, START)
        self.assertEqual(self.sends(), [('start', START)])

    def test_timeout_after_send_keeps_unknown_until_fresh_observation(self):
        def delay(where, attempt):
            if where == 'after_attempt_response':
                self.now = 41.0

        self.life = self.open(self.db, fault=delay)
        timed_out = self.execute()
        self.assertEqual((timed_out.phase, timed_out.reason, timed_out.result), ('unknown', 'read_deadline', None))
        self.assertEqual(self.execute(), timed_out)
        self.assertEqual(self.recover().phase, 'finished')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_wrong_binding_and_unsafe_result_reference_do_not_resolve_attempt(self):
        self.provider.queue_attempt(self.credential, lose_response=True)
        self.execute()
        proof = self.provider.observe_attempt(self.credential, ATTEMPT)
        altered = (replace(proof, binding=replace(proof.binding, attempt_id=OTHER)),
                   replace(proof, binding=replace(proof.binding, fingerprint='0' * 64)),
                   replace(proof, binding=replace(proof.binding, session=replace(self.session, epoch=OTHER))),
                   replace(proof, authority=replace(self.authority, subject='other')),
                   replace(proof, generation=2),
                   replace(proof, result=replace(proof.result, result_ref='../different-run')))
        for wrong in altered:
            with self.subTest(wrong=wrong):
                self.assert_attempt_remains_reserved(wrong)
        self.assertEqual(self.recover().phase, 'finished')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def assert_attempt_remains_reserved(self, wrong):
        with self.competing_connection() as con:
            other = self.open(con)
            with patch.object(self.provider, 'observe_attempt', return_value=wrong):
                unknown = self.recover(other)
            with self.subTest(check='proof'):
                self.assertEqual((unknown.phase, unknown.reason, unknown.result), ('unknown', 'attempt_mismatch', None))
            with self.subTest(check='stop'):
                self.expect_error('attempt_reserved', self.stop, other)
            with self.subTest(check='next attempt'):
                self.expect_error('attempt_reserved', self.execute, coord=other, attempt_id=OTHER)

    def test_correctly_bound_wrong_digest_does_not_release_success_attempt(self):
        self.provider.queue_attempt(self.credential, lose_response=True)
        self.assertEqual(self.execute().reason, 'response_lost')
        proof = self.provider.observe_attempt(self.credential, ATTEMPT)
        wrong = replace(proof.result, output_sha256=sha256(b'fake job failure\n').hexdigest())
        self.assert_attempt_remains_reserved(replace(proof, result=wrong))
        recovered = self.recover()
        self.assertEqual((recovered.phase, recovered.result.output_sha256),
                         ('finished', sha256(b'fake job output\n').hexdigest()))
        self.assertEqual(self.stop().phase, 'stopped')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('stop', STOP)])

    def test_correctly_bound_wrong_status_does_not_release_failure_attempt(self):
        self.provider.queue_attempt(self.credential, lose_response=True)
        self.assertEqual(self.execute(workload='failure').reason, 'response_lost')
        proof = self.provider.observe_attempt(self.credential, ATTEMPT)
        self.assert_attempt_remains_reserved(replace(proof, result=replace(proof.result, workload_status='succeeded')))
        recovered = self.recover()
        self.assertEqual((recovered.phase, recovered.result.workload_status), ('finished', 'failed'))
        self.assertEqual(self.stop().phase, 'stopped')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('stop', STOP)])

    def test_late_response_keeps_retired_lifetime_history_without_retargeting(self):
        recovered = []

        def retire(where, attempt):
            if where == 'after_attempt_response':
                with self.competing_connection() as con:
                    other = self.open(con)
                    recovered.append(self.recover(other))
                    self.assertEqual(self.stop(other).phase, 'stopped')
                    other.start(self.credential, name='work', shape='standard', operation_id=NEXT)

        self.life = self.open(self.db, fault=retire)
        self.assertEqual(self.execute(), recovered[0])
        self.assertEqual(recovered[0].lifetime_id, START)
        self.assertEqual(self.execute(), recovered[0])
        self.expect_error('stale_lifetime', self.execute, attempt_id=OTHER)
        self.assertEqual(self.life.current(self.credential, name='work').lifetime_id, NEXT)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('stop', STOP), ('start', NEXT)])

    def test_blank_fixture_and_stale_journal_cannot_recover_or_send(self):
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as copy:
            self.db.backup(copy)
            stale = self.open(copy)
            self.provider.queue_attempt(self.credential, lose_response=True)
            lost = self.execute()
            self.expect_error('journal_mismatch', self.execute, coord=stale)
            self.expect_error('journal_mismatch', self.recover, stale)
        blank = FakeProvider()
        verified = blank.issue(self.authority)
        with self.competing_connection() as con:
            other = self.open(con, provider=blank)
            self.expect_error('provider_fixture_mismatch', other.reconcile_attempt, verified, attempt_id=ATTEMPT)
            self.expect_error('provider_fixture_mismatch', other.attach, verified,
                              name='work', lifetime_id=START, session='python')
            self.assertEqual(blank.dispatches, ())
        self.assertEqual(self.execute(), lost)
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def assert_proof_survives_profile_contention(self, complete):
        from gcprofile.fake_provider import synthetic_result

        ready, begin, waiting = threading.Event(), threading.Event(), threading.Event()
        computed, outcomes = [], []
        profile_lock = self.provider._profiles[PROFILE].lock

        def compete():
            try:
                with self.competing_connection() as con:
                    other = self.open(con, busy_timeout_ms=1000)
                    execute = other._execute

                    def track(sql, params=()):
                        if sql == 'BEGIN IMMEDIATE':
                            self.assertTrue(profile_lock.locked())
                            waiting.set()
                        return execute(sql, params)

                    with patch.object(other, '_execute', side_effect=track):
                        ready.set()
                        if not begin.wait(5):
                            raise TimeoutError('Test did not start the competing writer.')
                        outcomes.append(other.start(self.credential, name='spare', shape='standard',
                                                    operation_id=NEXT))
            except Exception as exc:
                outcomes.append(exc)

        with self.competing_connection() as guard:
            def compute(*args):
                result = synthetic_result(*args)
                computed.append(result)
                guard.execute('BEGIN IMMEDIATE')
                begin.set()
                self.assertTrue(waiting.wait(5), 'Writer did not enter SQLite with the profile lock.')
                return result

            worker = threading.Thread(target=compete, daemon=True)
            worker.start()
            try:
                self.assertTrue(ready.wait(5))
                with patch('gcprofile.fake_provider.synthetic_result', side_effect=compute):
                    try:
                        complete()
                    except ResponseLost:
                        pass
                    except LifecycleError as exc:
                        self.assertIn(exc.code, ('fixture_busy', 'state_busy'))
            finally:
                if guard.in_transaction:
                    guard.execute('ROLLBACK')
                begin.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 1)
        if isinstance(outcomes[0], Exception):
            raise outcomes[0]
        self.assertEqual(outcomes[0].phase, 'ready')
        self.assertEqual(len(computed), 1)
        proof = self.provider.observe_attempt(self.credential, ATTEMPT)
        self.assertEqual(proof.result, computed[0])
        with self.assertRaises(ProviderRefusal) as raised:
            self.provider.finish_attempt(self.credential, ATTEMPT)
        self.assertEqual(raised.exception.code, 'attempt_not_pending')
        finished = self.recover()
        self.assertEqual((finished.phase, finished.result), ('finished', computed[0]))
        self.assertEqual(self.execute(), finished)
        self.assertEqual(self.stop().phase, 'stopped')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT), ('start', NEXT), ('stop', STOP)])

    def test_deferred_proof_survives_profile_contention_at_completion(self):
        self.provider.queue_attempt(self.credential, pending=True, lose_response=True)
        self.assertEqual(self.execute().reason, 'response_lost')
        self.assert_proof_survives_profile_contention(
            lambda: self.provider.finish_attempt(self.credential, ATTEMPT))

    def test_immediate_proof_survives_profile_contention_at_completion(self):
        self.assert_proof_survives_profile_contention(self.execute)

    def test_completed_proof_survives_sqlite_acknowledgement_contention(self):
        with self.competing_connection() as con:
            def hold_write(where, attempt):
                if where == 'after_attempt_response':
                    con.execute('BEGIN IMMEDIATE')

            self.life = self.open(self.db, fault=hold_write, busy_timeout_ms=5)
            try:
                self.expect_error('state_busy', self.execute)
            finally:
                if con.in_transaction:
                    con.execute('ROLLBACK')
        self.assertEqual(self.execute().phase, 'submitting')
        proof = self.provider.observe_attempt(self.credential, ATTEMPT)
        self.assertEqual(proof.result.output_sha256, sha256(b'fake job output\n').hexdigest())
        self.assertEqual(self.recover().phase, 'finished')
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_fixture_completion_cannot_rerun_work_already_executing(self):
        from gcprofile.fake_provider import synthetic_result

        calls = []

        def compute(*args):
            calls.append(args)
            if len(calls) == 1:
                with self.assertRaises(ProviderRefusal) as raised:
                    self.provider.finish_attempt(self.credential, ATTEMPT)
                self.assertEqual(raised.exception.code, 'attempt_not_pending')
            return synthetic_result(*args)

        with patch('gcprofile.fake_provider.synthetic_result', side_effect=compute):
            self.assertEqual(self.execute().phase, 'finished')
        self.assertEqual(calls, [('success', ATTEMPT)])
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])

    def test_work_runs_without_sqlite_transaction_or_profile_lock(self):
        from gcprofile.fake_provider import synthetic_result

        checked = []
        with self.competing_connection() as con:
            def compute(*args):
                con.execute('BEGIN EXCLUSIVE')
                con.execute('ROLLBACK')
                self.provider.verify(self.credential)
                checked.append(True)
                return synthetic_result(*args)

            with patch('gcprofile.fake_provider.synthetic_result', side_effect=compute):
                self.assertEqual(self.execute().phase, 'finished')
        self.assertEqual(checked, [True])
        self.assertEqual(self.sends(), [('start', START), ('exec', ATTEMPT)])


if __name__ == '__main__':
    unittest.main(verbosity=2)
