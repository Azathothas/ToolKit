import re

from .jsonio import decode_object


RESPONSE_LIMIT = 1_048_576
RUNTIME_NAME = re.compile(r'runtimes/[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?', re.ASCII)
CPU_SHAPES = {'SHAPE_STANDARD': 'standard', 'SHAPE_HIGHMEM': 'highmem'}
TIERS = {'SUBSCRIPTION_TIER_FREE': 'free', 'SUBSCRIPTION_TIER_PRO': 'pro',
         'SUBSCRIPTION_TIER_PRO_PLUS': 'pro_plus'}


def subscription(raw: bytes) -> dict:
    document = decode_object(raw, RESPONSE_LIMIT)
    tier = document.get('tier')
    if document.get('name') != 'subscription' or not isinstance(tier, str) or tier not in TIERS:
        raise ValueError('Invalid or unsupported consumer subscription response.')
    return {'tier': TIERS[tier], 'remaining_ccu': None, 'balance_reason': 'not_exposed_by_consumer_rest'}


def _list(raw: bytes, key: str) -> list:
    document = decode_object(raw, RESPONSE_LIMIT)
    items = document.get(key)
    if not isinstance(items, list):
        raise ValueError('Missing or invalid list in consumer response.')
    if 'nextPageToken' in document:
        raise ValueError('Unexpected pagination in consumer response.')
    return items


def _spec(key) -> tuple[str, str, str]:
    if not isinstance(key, dict):
        raise ValueError('Missing consumer runtime spec.')
    variant, accelerator, shape = (key.get(field) for field in ('variant', 'accelerator', 'shape'))
    if not all(isinstance(value, str) and value for value in (variant, accelerator, shape)):
        raise ValueError('Invalid consumer runtime spec.')
    return variant, accelerator, shape


def _cpu_shape(spec: tuple[str, str, str]) -> str | None:
    variant, accelerator, shape = spec
    if variant == 'VARIANT_CPU' and accelerator == 'NONE':
        return CPU_SHAPES.get(shape)
    return None


def cpu_specs(raw: bytes) -> dict:
    eligible = set()
    seen = set()
    for item in _list(raw, 'runtimeSpecs'):
        if not isinstance(item, dict):
            raise ValueError('Invalid consumer eligibility entry.')
        if 'eligible' in item and type(item['eligible']) is not bool:
            raise ValueError('Invalid consumer eligibility flag.')
        key = _spec(item.get('key'))
        if key in seen:
            raise ValueError('Duplicate specification in consumer response.')
        seen.add(key)
        shape = _cpu_shape(key)
        if shape is not None and item.get('eligible') is True:
            eligible.add(shape)
    return {'eligible_shapes': [shape for shape in CPU_SHAPES.values() if shape in eligible]}


def _name(value) -> str:
    if not isinstance(value, str) or not RUNTIME_NAME.fullmatch(value):
        raise ValueError('Invalid consumer runtime resource identifier.')
    return value


def _runtime(item) -> tuple[str, str | None]:
    if not isinstance(item, dict):
        raise ValueError('Invalid consumer runtime entry.')
    return _name(item.get('name')), _cpu_shape(_spec(item.get('runtimeSpec')))


def _observed(name: str, shape: str) -> dict:
    return {'name': name, 'shape': shape, 'ownership': 'observed_only'}


def runtime_list(raw: bytes) -> dict:
    runtimes = []
    other_count = 0
    seen = set()
    for item in _list(raw, 'runtimes'):
        name, shape = _runtime(item)
        if name in seen:
            raise ValueError('Duplicate runtime in consumer response.')
        seen.add(name)
        if shape is None:
            other_count += 1
        else:
            runtimes.append(_observed(name, shape))
    return {'runtimes': runtimes, 'other_runtime_count': other_count}


def runtime_status(raw: bytes, requested_name: str) -> dict:
    expected = _name(requested_name)
    name, shape = _runtime(decode_object(raw, RESPONSE_LIMIT))
    if name != expected:
        raise ValueError('Consumer runtime response does not match the requested resource.')
    if shape is None:
        raise ValueError('The observed runtime is outside the supported CPU shapes.')
    return _observed(name, shape)
