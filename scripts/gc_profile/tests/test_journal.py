import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gcprofile import journal
from gcprofile.profiles import StateConflict
from gcprofile.winstate import StateIsolationError


class JournalMapping(unittest.TestCase):
    def failure(self, error):
        with patch.object(journal, 'run_profile_registry', side_effect=error):
            with self.assertRaises(journal.JournalFailure) as observed:
                journal.list_profiles(Path('C:/unused'))
        return observed.exception

    def test_each_refusal_maps_to_one_stable_code_and_exit(self):
        for reason, code, exit_code in (
                ('state_root_missing', 'profile_state_missing', 5),
                ('profile_state_missing', 'profile_state_missing', 5),
                ('image_missing_database', 'profile_state_incomplete', 5),
                ('image_invalid_database', 'profile_state_unsupported', 9),
                ('image_native_io', 'image_native_io', 9),
                ('windows_state_unavailable', 'windows_state_unavailable', 4)):
            with self.subTest(reason=reason):
                failure = self.failure(StateIsolationError(reason))
                self.assertEqual((failure.code, failure.exit_code), (code, exit_code))
                self.assertNotIn('C:/unused', str(failure))

    def test_a_losing_conflict_keeps_the_fixture_message_without_a_path(self):
        failure = self.failure(StateConflict('An alias is already claimed.'))
        self.assertEqual((failure.code, failure.exit_code),
                         ('profile_state_conflict', 5))
        self.assertEqual(str(failure), 'An alias is already claimed.')

    def test_the_incomplete_and_unsupported_messages_name_the_remedy(self):
        self.assertIn('did not finish', str(self.failure(StateIsolationError('image_missing_database'))))
        unsupported = str(self.failure(StateIsolationError('image_invalid_database')))
        self.assertIn('older build', unsupported)
        self.assertIn('setup', unsupported)


if __name__ == '__main__':
    unittest.main(verbosity=2)
