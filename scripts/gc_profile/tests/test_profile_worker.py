import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile import profile_worker as worker
from gcprofile.winimage import IMAGE_LIMIT
from gcprofile.winstate import StateIsolationError


PIN = 'a' * 64
INTERPRETER = 'tools/python/3.15.2/windows-amd64/python.exe'
RECEIPT = {'archive_sha256': PIN, 'manifest_sha256': 'b' * 64, 'interpreter': INTERPRETER}


def request(operation, arguments=None, image=b'', projection=b''):
    header = {'schema_version': 1, 'operation': operation, 'arguments': arguments or {},
              'image_bytes': len(image), 'projection_bytes': len(projection)}
    return frame(json.dumps(header).encode('utf-8'), image + projection)


def frame(header, payload=b''):
    return len(header).to_bytes(4, 'big') + header + payload


def response(blob):
    size = int.from_bytes(blob[:4], 'big')
    data = json.loads(blob[4:4 + size])
    tail = blob[4 + size:]
    if len(tail) != data['image_bytes']:
        raise AssertionError('Short, oversized, or unframed response body.')
    return data, tail


class ProfileWorker(unittest.TestCase):
    def run_request(self, payload, *, error=None):
        code, raw = worker.process(payload)
        header, image = response(raw)
        self.assertEqual(header['schema_version'], 1)
        self.assertEqual(set(header), {'schema_version', 'ok', 'result', 'error', 'image_bytes'})
        if error is None:
            self.assertEqual((code, header['ok'], header['error']), (0, True, None))
        else:
            self.assertEqual((header['ok'], header['error'], header['result'], image), (False, error, None, b''))
            self.assertNotEqual(code, 0)
        return header['result'], image

    def create(self):
        result, image = self.run_request(request('initialize', RECEIPT))
        self.assertEqual(result, {'changed': True})
        self.assertTrue(image.startswith(b'SQLite format 3\x00'))
        return image

    def test_fixed_profile_actions_and_no_image_on_reads_or_idempotent_operations(self):
        original = self.create()
        result, tail = self.run_request(request('list', image=original))
        self.assertEqual((result, tail), ({'default': 'acct1-pro', 'profiles': [{'name': 'acct1-pro', 'aliases': []}]}, b''))
        registered, tail = self.run_request(request('resolve', {'alias': None}, original))
        self.assertEqual((registered['name'], tail), ('acct1-pro', b''))
        self.assertEqual(len(registered['instance_id']), 36)
        self.assertEqual(self.run_request(request('initialize', RECEIPT, original)),
                         ({'changed': False}, b''))
        _, added = self.run_request(request('add', {'alias': 'work'}, original))
        _, switched = self.run_request(request('use', {'alias': 'work'}, added))
        self.assertEqual(self.run_request(request('use', {'alias': 'work'}, switched)), ({'changed': False}, b''))
        result, _ = self.run_request(request('list', image=switched))
        self.assertEqual(result['default'], 'work')
        self.assertEqual(self.run_request(request('resolve', {'alias': 'acct1-pro'}, switched)), (registered, b''))

    def test_projection_bytes_use_same_decoder_without_path_or_hint_in_json_result(self):
        image = self.create()
        projection = b'{"schema_version":1,"name":"OWNER","aliases":["acct1-pro","Dev"],"email_hint":"private@example.invalid"}'
        result, changed = self.run_request(request('import', {'alias': 'acct1-pro'}, image, projection))
        self.assertEqual(result, {'changed': True})
        output, _ = self.run_request(request('list', image=changed))
        self.assertNotIn('private', str(output))
        self.assertEqual(output['profiles'], [{'name': 'acct1-pro', 'aliases': ['dev', 'owner']}])
        self.assertEqual(self.run_request(request('import', {'alias': 'acct1-pro'}, changed, projection)),
                         ({'changed': False}, b''))
        self.run_request(request('import', {'alias': 'acct1-pro'}, image, b'{"password":"ignored"}'), error='invalid_projection')
        self.run_request(request('import', {'alias': 'acct1-pro', 'source': 'X:/other'}, image, projection),
                         error='invalid_worker_request')

    def test_unknown_conflicting_and_bad_images_do_not_return_any_image(self):
        image = self.create()
        self.run_request(request('list'), error='profile_state_missing')
        self.run_request(request('initialize', RECEIPT | {'archive_sha256': 'c' * 64}, image), error='profile_state_conflict')
        self.run_request(request('resolve', {'alias': 'unknown'}, image), error='profile_state_conflict')
        self.run_request(request('list', image=b'X' + image[1:]), error='image_invalid_database')

    def test_rejects_noncanonical_framing_actions_and_types_before_sqlite(self):
        original = request('list', image=b'untrusted')
        duplicate = b'{"schema_version":1,"schema_version":1,"operation":"list","arguments":{},"image_bytes":0,"projection_bytes":0}'
        cases = [b'', b'\xff\xff\xff\xff', original[:-1], original + b'x', frame(duplicate),
                 request('sql', {'query': 'SELECT 1'}), request('add', {'alias': True}),
                 request('list', {'extra': False}), request('list', image=b'x' * (IMAGE_LIMIT + 1)),
                 request('initialize', {'archive_sha256': 'A' * 64}), request('list', projection=b'x'),
                 frame(b'{"schema_version":true}'), frame(b'\xff')]
        for index, payload in enumerate(cases):
            with self.subTest(index=index):
                self.run_request(payload, error='invalid_worker_request')

    def test_parent_accepts_only_exact_response_framing_status_and_image_policy(self):
        code, payload = worker.process(worker.make_request('initialize', RECEIPT))
        result, error, image = worker.accept_response(payload, 'initialize', code)
        self.assertEqual((result, error, bool(image)), ({'changed': True}, None, True))
        for raw, action, status in ((payload, 'list', 0), (payload, 'initialize', 9),
                                    (payload + b'\n', 'initialize', 0), (payload[:-1], 'initialize', 0),
                                    (payload[:-len(image)] + b'X' + image[1:], 'initialize', 0)):
            with self.assertRaisesRegex(StateIsolationError, '^invalid_worker_response$'):
                worker.accept_response(raw, action, status)
        code, payload = worker.process(b'')
        self.assertEqual(worker.accept_response(payload, 'list', code), (None, 'invalid_worker_request', b''))
        with self.assertRaisesRegex(StateIsolationError, '^invalid_worker_response$'):
            worker.accept_response(payload, 'list', 0)

    def test_one_shot_binary_stdio_process_accepts_and_refuses_without_traceback(self):
        argv = [sys.executable, '-I', '-B', '-X', 'utf8', '-c', worker.BOOTSTRAP, str(ROOT)]
        for payload, expected in ((request('initialize', RECEIPT), 0), (b'', 2)):
            child = subprocess.run(argv, input=payload, capture_output=True, timeout=6, check=False)
            self.assertEqual((child.returncode, child.stderr), (expected, b''))
            header, tail = response(child.stdout)
            self.assertEqual(header['ok'], expected == 0)
            self.assertEqual(bool(tail), expected == 0)


    def test_setup_receipt_is_readable_and_completed_once_without_replaying_a_read(self):
        image = self.create()
        result, tail = self.run_request(request('setup_receipt', image=image))
        self.assertEqual(tail, b'')
        self.assertEqual(result['state'], 'pending')
        self.assertEqual(set(result), {'archive_sha256', 'manifest_sha256', 'profile_name',
                                       'profile_instance_id', 'interpreter', 'state', 'default_alias'})
        self.assertEqual(worker.accept_response(worker.process(request('setup_receipt', image=image))[1],
                                                'setup_receipt', 0)[0], result)
        completed, updated = self.run_request(request('complete_setup', image=image))
        self.assertEqual(completed, {'changed': True})
        self.assertTrue(updated.startswith(image[:16]))
        again, tail = self.run_request(request('complete_setup', image=updated))
        self.assertEqual((again, tail), ({'changed': False}, b''))
        self.assertEqual(self.run_request(request('setup_receipt', image=updated))[0]['state'], 'complete')
        self.run_request(request('complete_setup'), error='profile_state_missing')

    def test_receipt_response_is_validated_before_the_caller_trusts_it(self):
        image = self.create()
        _, raw = worker.process(request('setup_receipt', image=image))
        length = int.from_bytes(raw[:4], 'big')
        valid = json.loads(raw[4:4 + length])['result']
        self.assertEqual(set(valid), {'archive_sha256', 'manifest_sha256', 'profile_name',
                                      'profile_instance_id', 'interpreter', 'state', 'default_alias'})
        for edit in ({'state': 'unknown'}, {'manifest_sha256': 'A' * 64}, {'interpreter': 'C:/abs/python.exe'},
                     {'profile_instance_id': 'not-a-uuid'}, {'profile_name': '../../escape'}, {'extra': 1}):
            frame = json.dumps({'schema_version': 1, 'ok': True, 'result': valid | edit, 'error': None,
                                'image_bytes': 0}, separators=(',', ':')).encode()
            with self.subTest(edit=edit), self.assertRaises(StateIsolationError):
                worker.accept_response(len(frame).to_bytes(4, 'big') + frame, 'setup_receipt', 0)
        frame = json.dumps({'schema_version': 1, 'ok': True, 'result': valid, 'error': None,
                            'image_bytes': 0}, separators=(',', ':')).encode()
        self.assertEqual(worker.accept_response(len(frame).to_bytes(4, 'big') + frame, 'setup_receipt', 0)[0], valid)


if __name__ == '__main__':
    unittest.main(verbosity=2)
