import json


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field.')
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError('Non-JSON numeric constant.')


def decode_object(raw: bytes, limit: int) -> dict:
    if len(raw) > limit:
        raise ValueError('JSON exceeds the byte limit.')
    try:
        document = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                              parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ValueError('Invalid UTF-8 JSON object.') from None
    if not isinstance(document, dict):
        raise ValueError('Expected a JSON object.')
    return document
