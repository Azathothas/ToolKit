"""An in-process fixture. No URLs are fetched and no credentials are used."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
import math
import re
import sys
from threading import Event, Lock
from uuid import UUID, uuid4
from weakref import WeakSet

from .fake_jobs import AttemptBinding, JobResult, Session, synthetic_result, valid_digest, validate_workload
from .metadata import safe_alias


MAX_GENERATION = (1 << 63) - 1
RUNTIME_ID = re.compile(r'runtimes/[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?', re.ASCII)
HANDLE = re.compile(r'operations/fake-[1-9][0-9]{0,18}', re.ASCII)
INCARNATION = re.compile(r'inc-[1-9][0-9]{0,18}', re.ASCII)


def canonical_uuid4(value: str) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise ValueError('Expected a canonical UUIDv4.')
    try:
        identifier = UUID(value)
    except ValueError:
        raise ValueError('Expected a canonical UUIDv4.') from None
    if identifier.version != 4 or str(identifier) != value:
        raise ValueError('Expected a canonical UUIDv4.')
    return value


@dataclass(frozen=True)
class Authority:
    profile_instance: str
    issuer: str = field(repr=False)
    subject: str = field(repr=False)
    adapter_pin: str = 'fake-lifecycle-v1'
    origin: str = 'fake://lifecycle'
    route_set: str = 'fake-runtimes-and-operations-v1'
    oauth_client: str = 'fixture-client'
    quota_project: str | None = None

    def __post_init__(self):
        canonical_uuid4(self.profile_instance)
        fields = (self.issuer, self.subject, self.adapter_pin, self.origin,
                  self.route_set, self.oauth_client)
        if self.quota_project is not None:
            fields += (self.quota_project,)
        if not all(type(value) is str and 0 < len(value) <= 256 and value.isascii()
                   and value.isprintable() for value in fields) or not self.origin.startswith('fake://'):
            raise ValueError('Invalid fixture authority.')


@dataclass(frozen=True, eq=False)
class Credential:
    authority: Authority = field(repr=False)
    generation: int


@dataclass(frozen=True)
class RuntimeSpec:
    variant: str
    accelerator: str
    shape: str


CPU_SPECS = {
    'standard': RuntimeSpec('VARIANT_CPU', 'NONE', 'SHAPE_STANDARD'),
    'highmem': RuntimeSpec('VARIANT_CPU', 'NONE', 'SHAPE_HIGHMEM'),
}


@dataclass(frozen=True)
class Runtime:
    runtime_id: str
    incarnation: str
    spec: RuntimeSpec


@dataclass(frozen=True)
class Observation:
    authority: Authority = field(repr=False)
    runtime_id: str
    runtime: Runtime | None


@dataclass(frozen=True)
class Receipt:
    authority: Authority = field(repr=False)
    handle: str
    verb: str
    request_key: str
    runtime_id: str
    status: str
    incarnation: str | None = None


@dataclass(frozen=True)
class Dispatch:
    verb: str
    request_key: str
    runtime_id: str
    generation: int
    expected_incarnation: str | None = None
    session_epoch: str | None = None


@dataclass(frozen=True)
class JobObservation:
    authority: Authority = field(repr=False)
    binding: AttemptBinding
    generation: int
    result: JobResult | None = None


class _Completion:
    """Single-writer result slot; publication does not wait for the profile lock."""

    def __init__(self):
        self._ready = Event()
        self._result = None

    def publish(self, result):
        self._result = result
        self._ready.set()

    def observe(self):
        return self._result if self._ready.is_set() else None


@dataclass(frozen=True)
class _Job:
    observation: JobObservation
    workload: str
    deferred: bool
    completion: _Completion = field(default_factory=_Completion, repr=False)

    def complete(self):
        self.completion.publish(synthetic_result(self.workload, self.observation.binding.attempt_id))


class ProviderRefusal(Exception):
    """The fixture refused before sending anything."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class ReadFault(Exception):
    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class ResponseLost(Exception):
    """The fixture accepted a mutation but did not deliver its receipt."""


@dataclass
class _Profile:
    authority: Authority
    lock: Lock = field(default_factory=Lock)
    issued: WeakSet = field(default_factory=WeakSet)
    active: Credential | None = None
    generation: int = 0
    journal_stamp: str | None = None
    incarnation: int = 0
    eligible: frozenset = field(default_factory=lambda: frozenset(CPU_SPECS.values()))
    runtimes: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    pending: dict = field(default_factory=dict)
    creates: deque = field(default_factory=deque)
    stops: deque = field(default_factory=deque)
    sessions: dict = field(default_factory=dict)
    jobs: dict = field(default_factory=dict)
    job_outcomes: deque = field(default_factory=deque)
    faults: dict = field(default_factory=lambda: {kind: deque() for kind in ('runtime', 'operation', 'session', 'job')})
    dispatches: list = field(default_factory=list)


@contextmanager
def _acquire(lock):
    if not lock.acquire(timeout=0.1):
        raise ProviderRefusal('fixture_busy')
    try:
        yield
    finally:
        lock.release()


def _runtime_id(runtime_id):
    if not isinstance(runtime_id, str) or not RUNTIME_ID.fullmatch(runtime_id):
        raise ValueError('Invalid fake runtime resource ID.')


def validate_runtime_spec(spec):
    if type(spec) is not RuntimeSpec or not all(
        type(value) is str and 0 < len(value) <= 64 and value.isascii() and value.isprintable()
        for value in (spec.variant, spec.accelerator, spec.shape)
    ):
        raise ValueError('Invalid fake runtime spec.')


def valid_clock_value(value):
    return type(value) in (float, int) and -sys.float_info.max <= value <= sys.float_info.max


class FakeProvider:
    """Isolated runtime state with atomic profile and journal admission.

    Reopen the local database against the same fixture. A new fixture has a
    distinct identity even when it verifies the same synthetic subject.
    """

    def __init__(self):
        self._fixture_id = str(uuid4())
        self._profiles = {}
        self._profiles_lock = Lock()

    @property
    def fixture_id(self) -> str:
        return self._fixture_id

    def issue(self, authority: Authority, *, generation: int | None = None) -> Credential:
        """Issue a verified fixture snapshot and invalidate the previous one."""
        if type(authority) is not Authority:
            raise TypeError('Expected synthetic authority.')
        if generation is not None and (type(generation) is not int or not 1 <= generation <= MAX_GENERATION):
            raise ValueError('Fixture generation is outside the SQLite integer range.')
        with _acquire(self._profiles_lock):
            profile = self._profiles.get(authority.profile_instance)
            if profile is None:
                profile = _Profile(authority)
                self._profiles[authority.profile_instance] = profile
        with _acquire(profile.lock):
            if authority != profile.authority:
                raise ProviderRefusal('authority_mismatch')
            if profile.generation == MAX_GENERATION:
                raise ProviderRefusal('generation_exhausted')
            next_generation = profile.generation + 1 if generation is None else generation
            if next_generation <= profile.generation:
                raise ProviderRefusal('generation_mismatch')
            credential = Credential(authority, next_generation)
            profile.issued.add(credential)
            profile.generation = next_generation
            profile.active = credential
            return credential

    @contextmanager
    def _locked_profile(self, credential):
        if type(credential) is not Credential or type(credential.authority) is not Authority:
            raise ProviderRefusal('credential_unverified')
        with _acquire(self._profiles_lock):
            profile = self._profiles.get(credential.authority.profile_instance)
        if profile is None:
            raise ProviderRefusal('credential_unverified')
        with _acquire(profile.lock):
            if credential.authority != profile.authority:
                raise ProviderRefusal('authority_mismatch')
            if credential not in profile.issued:
                raise ProviderRefusal('credential_unverified')
            yield profile

    @contextmanager
    def _verified(self, credential):
        with self._locked_profile(credential) as profile:
            if credential is not profile.active:
                raise ProviderRefusal('generation_mismatch')
            yield profile

    def verify(self, credential: Credential) -> None:
        with self._verified(credential):
            pass

    def logout(self, credential: Credential) -> None:
        with self._verified(credential) as profile:
            profile.active = None

    @property
    def dispatches(self) -> tuple[Dispatch, ...]:
        with _acquire(self._profiles_lock):
            profiles = tuple(self._profiles.values())
        sent = []
        for profile in profiles:
            with _acquire(profile.lock):
                sent.extend(profile.dispatches)
        return tuple(sent)

    def set_eligible_shapes(self, credential: Credential, shapes) -> None:
        specs = frozenset(CPU_SPECS[shape] for shape in shapes)
        with self._verified(credential) as profile:
            profile.eligible = specs

    def queue_create(self, credential: Credential, *, status='succeeded', actual_spec=None,
                     lose_response=False) -> None:
        if status not in ('succeeded', 'pending', 'failed', 'no-effect'):
            raise ValueError('Invalid create outcome fixture.')
        if actual_spec is not None:
            validate_runtime_spec(actual_spec)
        with self._verified(credential) as profile:
            profile.creates.append((status, actual_spec, lose_response))

    def queue_stop(self, credential: Credential, *, status='succeeded', retain_runtime=False,
                   lose_response=False) -> None:
        if status not in ('succeeded', 'failed', 'no-effect'):
            raise ValueError('Invalid stop outcome fixture.')
        with self._verified(credential) as profile:
            profile.stops.append((status, retain_runtime, lose_response))

    def queue_read_failure(self, credential: Credential, kind: str, code: str, *, retry_after=None) -> None:
        if kind not in ('runtime', 'operation', 'session', 'job') or code not in (
                'transient', 'read_denied', 'data_plane_not_found'):
            raise ValueError('Invalid read fault fixture.')
        if retry_after is not None and (type(retry_after) not in (int, float)
                                        or not 0 <= retry_after <= 86400 or not math.isfinite(retry_after)):
            raise ValueError('Invalid read fault delay.')
        with self._verified(credential) as profile:
            profile.faults[kind].append((code, retry_after))

    @staticmethod
    def _maybe_read_fault(profile, kind):
        if profile.faults[kind]:
            raise ReadFault(*profile.faults[kind].popleft())

    def observe_runtime(self, credential: Credential, runtime_id: str) -> Observation:
        _runtime_id(runtime_id)
        with self._verified(credential) as profile:
            self._maybe_read_fault(profile, 'runtime')
            return Observation(profile.authority, runtime_id, profile.runtimes.get(runtime_id))

    def read_operation(self, credential: Credential, handle: str) -> Receipt | None:
        if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
            raise ValueError('Invalid fake operation handle.')
        with self._verified(credential) as profile:
            self._maybe_read_fault(profile, 'operation')
            return profile.receipts.get(handle)

    @staticmethod
    def _install_runtime(profile, runtime_id, spec):
        profile.incarnation += 1
        runtime = Runtime(runtime_id, f'inc-{profile.incarnation}', spec)
        profile.runtimes[runtime_id] = runtime
        return runtime

    def install_runtime(self, credential: Credential, runtime_id: str, spec: RuntimeSpec) -> Runtime:
        """Simulate another client creating or replacing a runtime."""
        _runtime_id(runtime_id)
        validate_runtime_spec(spec)
        with self._verified(credential) as profile:
            return self._install_runtime(profile, runtime_id, spec)

    def remove_runtime(self, credential: Credential, runtime_id: str) -> None:
        _runtime_id(runtime_id)
        with self._verified(credential) as profile:
            profile.runtimes.pop(runtime_id, None)

    def forget_operation(self, credential: Credential, handle: str) -> None:
        with self._verified(credential) as profile:
            profile.receipts.pop(handle, None)

    @staticmethod
    def _dispatch(profile, credential, verb, request_key, runtime_id, *, admit, deadline, clock,
                  expected_incarnation=None, session_epoch=None):
        if not admit(profile.journal_stamp):
            raise ProviderRefusal('intent_not_current')
        now = clock()
        if not valid_clock_value(now) or not valid_clock_value(deadline):
            raise ProviderRefusal('clock_out_of_range')
        if now >= deadline:
            raise ProviderRefusal('read_deadline')
        profile.dispatches.append(Dispatch(verb, request_key, runtime_id, credential.generation,
                                           expected_incarnation, session_epoch))
        return f'operations/fake-{len(profile.dispatches)}'

    def _finish_create(self, profile, receipt, spec, status):
        if receipt.runtime_id in profile.runtimes:
            status = 'already-exists'
        incarnation = None
        if status == 'succeeded':
            incarnation = self._install_runtime(profile, receipt.runtime_id, spec).incarnation
        receipt = replace(receipt, status=status, incarnation=incarnation)
        profile.receipts[receipt.handle] = receipt
        return receipt

    def finish_create(self, credential: Credential, handle: str, *, status='succeeded') -> Receipt:
        if status not in ('succeeded', 'failed', 'no-effect'):
            raise ValueError('Invalid terminal create outcome fixture.')
        with self._verified(credential) as profile:
            receipt, spec = profile.pending.pop(handle)
            return self._finish_create(profile, receipt, spec, status)

    def create(self, credential: Credential, *, request_key: str, runtime_id: str, spec: RuntimeSpec,
               admit, deadline: float, clock) -> Receipt:
        canonical_uuid4(request_key)
        _runtime_id(runtime_id)
        validate_runtime_spec(spec)
        with self._verified(credential) as profile:
            if spec not in profile.eligible:
                raise ProviderRefusal('cpu_shape_ineligible')
            handle = self._dispatch(profile, credential, 'start', request_key, runtime_id,
                                    admit=admit, deadline=deadline, clock=clock)
            status, actual, lose_response = profile.creates.popleft() if profile.creates else ('succeeded', None, False)
            receipt = Receipt(profile.authority, handle, 'start', request_key, runtime_id, status)
            if status == 'pending' and runtime_id not in profile.runtimes:
                profile.pending[handle] = (receipt, actual or spec)
                profile.receipts[handle] = receipt
            else:
                receipt = self._finish_create(profile, receipt, actual or spec, status)
            if lose_response:
                raise ResponseLost
            return receipt

    def delete(self, credential: Credential, *, request_key: str, runtime_id: str, expected_incarnation: str,
               admit, deadline: float, clock) -> Receipt:
        canonical_uuid4(request_key)
        _runtime_id(runtime_id)
        if not isinstance(expected_incarnation, str) or not INCARNATION.fullmatch(expected_incarnation):
            raise ValueError('An exact fake runtime incarnation is required.')
        with self._verified(credential) as profile:
            handle = self._dispatch(profile, credential, 'stop', request_key, runtime_id,
                                    admit=admit, deadline=deadline, clock=clock,
                                    expected_incarnation=expected_incarnation)
            status, retain, lose_response = profile.stops.popleft() if profile.stops else ('succeeded', False, False)
            runtime = profile.runtimes.get(runtime_id)
            if runtime is None or runtime.incarnation != expected_incarnation:
                status = 'precondition-failed'
            elif status == 'succeeded' and not retain:
                del profile.runtimes[runtime_id]
            receipt = Receipt(profile.authority, handle, 'stop', request_key, runtime_id, status,
                              expected_incarnation)
            profile.receipts[handle] = receipt
            if lose_response:
                raise ResponseLost
            return receipt

    def install_session(self, credential: Credential, runtime_id: str, name: str) -> Session:
        """Seed or replace a session explicitly as a fixture action."""
        _runtime_id(runtime_id)
        safe_alias(name)
        with self._verified(credential) as profile:
            runtime = profile.runtimes.get(runtime_id)
            if runtime is None:
                raise ProviderRefusal('runtime_absent')
            session = Session(runtime_id, runtime.incarnation, name, str(uuid4()))
            profile.sessions[runtime_id, name] = session
            return session

    def expire_session(self, credential: Credential, session: Session) -> None:
        with self._verified(credential) as profile:
            key = session.runtime_id, session.name
            if profile.sessions.get(key) == session:
                del profile.sessions[key]

    @staticmethod
    def _job_session(profile, runtime_id, incarnation, name, spec):
        runtime = profile.runtimes.get(runtime_id)
        if runtime is None:
            raise ProviderRefusal('runtime_absent')
        if runtime.incarnation != incarnation:
            raise ProviderRefusal('incarnation_mismatch')
        if runtime.spec != spec:
            raise ProviderRefusal('actual_spec_mismatch')
        if spec not in profile.eligible:
            raise ProviderRefusal('cpu_shape_ineligible')
        session = profile.sessions.get((runtime_id, name))
        if session is None or session.incarnation != incarnation:
            raise ProviderRefusal('session_unavailable')
        return session

    def observe_session(self, credential: Credential, runtime_id: str, incarnation: str,
                        name: str, spec: RuntimeSpec) -> Session:
        _runtime_id(runtime_id)
        safe_alias(name)
        validate_runtime_spec(spec)
        with self._verified(credential) as profile:
            self._maybe_read_fault(profile, 'session')
            return self._job_session(profile, runtime_id, incarnation, name, spec)

    def queue_attempt(self, credential: Credential, *, pending=False, lose_response=False) -> None:
        if type(pending) is not bool or type(lose_response) is not bool:
            raise ValueError('Invalid fake job outcome.')
        with self._verified(credential) as profile:
            profile.job_outcomes.append((pending, lose_response))

    def launch_attempt(self, credential: Credential, *, binding: AttemptBinding, workload: str,
                       spec: RuntimeSpec, admit, clock) -> None:
        if type(binding) is not AttemptBinding or type(binding.session) is not Session:
            raise TypeError('Expected a bound fake attempt.')
        session = binding.session
        canonical_uuid4(binding.attempt_id)
        canonical_uuid4(binding.lifetime_id)
        canonical_uuid4(session.epoch)
        _runtime_id(session.runtime_id)
        safe_alias(session.name)
        validate_runtime_spec(spec)
        validate_workload(workload)
        if not valid_digest(binding.fingerprint):
            raise ValueError('Invalid fake attempt fingerprint.')
        with self._verified(credential) as profile:
            live = self._job_session(profile, session.runtime_id, session.incarnation, session.name, spec)
            if live != session:
                raise ProviderRefusal('session_mismatch')
            if binding.attempt_id in profile.jobs:
                raise ProviderRefusal('attempt_already_accepted')
            self._dispatch(profile, credential, 'exec', binding.attempt_id, session.runtime_id,
                           admit=admit, deadline=binding.deadline, clock=clock,
                           expected_incarnation=session.incarnation, session_epoch=session.epoch)
            pending, lose_response = profile.job_outcomes.popleft() if profile.job_outcomes else (False, False)
            accepted = _Job(JobObservation(profile.authority, binding, credential.generation), workload, pending)
            profile.jobs[binding.attempt_id] = accepted
        if not pending:
            accepted.complete()
        if lose_response:
            raise ResponseLost

    def finish_attempt(self, credential: Credential, attempt_id: str) -> None:
        """Advance a pending result as a fixture action, not as recovery."""
        canonical_uuid4(attempt_id)
        with self._verified(credential) as profile:
            job = profile.jobs.get(attempt_id)
            if job is None or not job.deferred:
                raise ProviderRefusal('attempt_not_pending')
            job = replace(job, deferred=False)
            profile.jobs[attempt_id] = job
        job.complete()

    def observe_attempt(self, credential: Credential, attempt_id: str) -> JobObservation | None:
        canonical_uuid4(attempt_id)
        with self._verified(credential) as profile:
            self._maybe_read_fault(profile, 'job')
            job = profile.jobs.get(attempt_id)
            if job is None:
                return None
            return replace(job.observation, result=job.completion.observe())

    def expected_attempt_result(self, credential: Credential, attempt_id: str) -> JobResult | None:
        """Return the fixture's own computed result, never the delivery channel.

        This is the independent oracle a caller compares a delivered result
        against. It reads the recorded completion directly, so a caller that
        substitutes observe_attempt() cannot also substitute the oracle.
        """
        canonical_uuid4(attempt_id)
        with self._verified(credential) as profile:
            job = profile.jobs.get(attempt_id)
            return None if job is None else job.completion.observe()
