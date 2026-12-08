"""Bindings and result projections for fixed in-process workloads."""
from dataclasses import dataclass
from hashlib import sha256
import re


_DIGEST = re.compile(r'[0-9a-f]{64}', re.ASCII)
_WORKLOADS = {
    'success': ('succeeded', b'fake job output\n'),
    'failure': ('failed', b'fake job failure\n'),
}


@dataclass(frozen=True)
class Session:
    runtime_id: str
    incarnation: str
    name: str
    epoch: str


@dataclass(frozen=True)
class AttemptBinding:
    attempt_id: str
    lifetime_id: str
    fingerprint: str
    session: Session
    deadline: float


@dataclass(frozen=True)
class JobResult:
    workload_status: str
    output_sha256: str
    result_ref: str


@dataclass(frozen=True)
class Attempt:
    binding: AttemptBinding
    profile_instance: str
    timeout: float
    dispatch_generation: int
    phase: str
    reason: str
    result: JobResult | None

    @property
    def attempt_id(self):
        return self.binding.attempt_id

    @property
    def lifetime_id(self):
        return self.binding.lifetime_id

    @property
    def deadline(self):
        return self.binding.deadline

    @property
    def effect(self):
        if self.phase == 'finished':
            return 'effect-confirmed'
        if self.phase == 'refused':
            return 'not-dispatched'
        return 'unknown'


def valid_digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def validate_workload(workload):
    if type(workload) is not str or workload not in _WORKLOADS:
        raise ValueError('Expected an allowlisted fake workload.')


def result_ref(attempt_id):
    return 'result-' + attempt_id


def synthetic_result(workload, attempt_id):
    validate_workload(workload)
    status, output = _WORKLOADS[workload]
    return JobResult(status, sha256(output).hexdigest(), result_ref(attempt_id))
