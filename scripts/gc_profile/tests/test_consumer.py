import json
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def consumer():
    from gcprofile import consumer as projections
    return projections


def wire(value):
    return json.dumps(value).encode('utf-8')


def spec(variant='VARIANT_CPU', accelerator='NONE', shape='SHAPE_STANDARD'):
    return dict(variant=variant, accelerator=accelerator, shape=shape)


def runtime(name='runtimes/sample-a', runtime_spec=None):
    return dict(name=name, runtimeSpec=runtime_spec or spec(), connectionInfo={
        'token': 'fixture-credential', 'url': 'https://fixture.invalid/signed',
        'expireTime': '2025-01-01T12:00:00Z'})


class ConsumerReadProjections(unittest.TestCase):
    def test_subscription_tier_does_not_supply_a_balance_or_echo_fields(self):
        response = wire(dict(name='subscription', tier='SUBSCRIPTION_TIER_PRO',
                             remainingCcu=42, token='fixture-credential'))
        self.assertEqual(consumer().subscription(response), {
            'tier': 'pro', 'remaining_ccu': None, 'balance_reason': 'not_exposed_by_consumer_rest'})
        self.assertEqual(consumer().subscription(wire({'name': 'subscription',
                         'tier': 'SUBSCRIPTION_TIER_FREE'}))['tier'], 'free')

    def test_subscription_refuses_unknown_tier_or_resource(self):
        for data in [{'name': 'subscription', 'tier': 'COLAB_ULTRA'},
                     {'name': 'subscriptions/foo', 'tier': 'SUBSCRIPTION_TIER_PRO'},
                     {'name': 'subscription', 'tier': 'SUBSCRIPTION_TIER_UNSPECIFIED'}]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                consumer().subscription(wire(data))

    def test_cpu_list_only_projects_two_exact_eligible_shapes(self):
        response = wire({'runtimeSpecs': [
            {'key': spec(shape='SHAPE_HIGHMEM'), 'eligible': True},
            {'key': spec(variant='VARIANT_GPU', accelerator='T4'), 'eligible': True},
            {'key': spec(shape='SHAPE_STANDARD'), 'eligible': True},
            {'key': spec(shape='SHAPE_UNKNOWN'), 'eligible': True},
            {'key': spec(accelerator='GPU'), 'eligible': True},
        ]})
        self.assertEqual(consumer().cpu_specs(response), {'eligible_shapes': ['standard', 'highmem']})

    def test_missing_and_false_eligibility_do_not_establish_access(self):
        response = wire({'runtimeSpecs': [{'key': spec()},
                         {'key': spec(shape='SHAPE_HIGHMEM'), 'eligible': False}]})
        self.assertEqual(consumer().cpu_specs(response), {'eligible_shapes': []})

    def test_code_refuses_duplicate_specs_and_non_boolean_eligibility(self):
        for entries in [[{'key': spec(), 'eligible': 1}],
                        [{'key': spec(), 'eligible': 'true'}],
                        [{'key': spec(), 'eligible': True}, {'key': spec(), 'eligible': False}]]:
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                consumer().cpu_specs(wire({'runtimeSpecs': entries}))

    def test_runtime_list_never_labels_a_runtime_owned_or_copies_connection_fields(self):
        gpu = runtime('runtimes/sample-b', spec(variant='VARIANT_GPU', accelerator='T4'))
        self.assertEqual(consumer().runtime_list(wire({'runtimes': [runtime(), gpu]})), {
            'runtimes': [{'name': 'runtimes/sample-a', 'shape': 'standard', 'ownership': 'observed_only'}],
            'other_runtime_count': 1})

    def test_explicit_empty_list_differs_from_missing_or_paginated_list(self):
        self.assertEqual(consumer().runtime_list(b'{"runtimes":[]}'), {'runtimes': [], 'other_runtime_count': 0})
        for data in [b'{}', b'{"runtimes":null}', b'{"runtimes":[],"nextPageToken":"fixture-private"}']:
            with self.subTest(data=data), self.assertRaises(ValueError) as error:
                consumer().runtime_list(data)
            self.assertNotIn('fixture-private', str(error.exception))

    def test_runtime_id_is_one_rfc1034_segment_and_status_matches_request(self):
        for name in ['runtimes/../sample-a', 'runtimes/x%2fy', 'https://fixture.invalid/runtimes/sample-a',
                     'runtimes/name-', 'runtimes/Upper-Case', 'runtimes/1sample']:
            with self.subTest(name=name), self.assertRaises(ValueError):
                consumer().runtime_list(wire({'runtimes': [runtime(name)]}))
        self.assertEqual(consumer().runtime_status(wire(runtime()), 'runtimes/sample-a'), {
            'name': 'runtimes/sample-a', 'shape': 'standard', 'ownership': 'observed_only'})
        with self.assertRaises(ValueError):
            consumer().runtime_status(wire(runtime('runtimes/replacement')), 'runtimes/sample-a')

    def test_body_schema_errors_do_not_echo_the_provider_response(self):
        bodies = [b'\xfffixture-private', b'{"runtimes":[],"runtimes":["fixture-private"]}',
                  b'{"runtimes":[],"field":NaN}', b'{"runtimes":[]}' + b' ' * 1048576,
                  wire({'runtimes': [runtime(), runtime()]})]
        for data in bodies:
            with self.subTest(prefix=data[:80]), self.assertRaises(ValueError) as error:
                consumer().runtime_list(data)
            self.assertNotIn('fixture-private', str(error.exception))


if __name__ == '__main__':
    unittest.main(verbosity=2)
