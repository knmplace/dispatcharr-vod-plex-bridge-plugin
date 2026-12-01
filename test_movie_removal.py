"""Run with: python -m unittest test_movie_removal -v (requires requests)."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bridge import BridgeCore


class MovieRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge.settings = {'strm_output_dir': self.temp.name}
        self.bridge._activated = {}
        self.bridge._needs_attention = {}
        self.bridge._needs_attention_seq = 0
        self.bridge._needs_attention_lock = threading.Lock()
        self.bridge._save_state = Mock()
        self.bridge._append_history = Mock()
        self.bridge._log_event = Mock()
        self.bridge._movie_names = Mock(return_value=['Example Movie'])
        self.bridge._plex_delete_movies = Mock(return_value=0)
        self.folder = Path(self.temp.name) / 'Original Provider Title (2023)'

    def make_folder(self):
        self.folder.mkdir()
        (self.folder / 'movie.strm').write_text('http://example.invalid/vod/1.mkv')

    def activate(self):
        self.bridge._activated['1'] = {'strm_folder': self.folder.name}

    def add_removal_warning(self):
        return self.bridge._add_needs_attention(
            'removal', '1', 'Example Movie', 'removal failed',
            retry_context={'removal_kind': 'movie', 'folder_hint': self.folder.name,
                           'folder_path': None},
        )

    def test_deactivation_removes_folder_without_false_warning(self):
        self.make_folder()
        self.activate()
        self.bridge._plex_delete_movies.return_value = 1
        result = self.bridge.deactivate_movies({'movie_ids': ['1']})
        self.assertEqual(result['plex_removed'], 1)
        self.assertFalse(self.folder.exists())
        self.assertNotIn('1', self.bridge._activated)
        self.assertEqual(self.bridge._needs_attention, {})
        self.bridge._append_history.assert_called_once()

    def test_already_absent_plex_item_is_not_folder_failure(self):
        self.make_folder()
        self.activate()
        result = self.bridge.deactivate_movies({'movie_ids': ['1']})
        self.assertEqual(result['plex_removed'], 0)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.bridge._needs_attention, {})

    def test_plex_rejection_creates_real_failure_warning(self):
        self.make_folder()
        self.activate()
        self.bridge._plex_delete_movies.side_effect = RuntimeError('Plex delete returned HTTP 400')
        result = self.bridge.deactivate_movies({'movie_ids': ['1']})
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['cleanup_failed'], ['Example Movie'])
        self.assertFalse(self.folder.exists())
        self.assertTrue(any('HTTP 400' in e['message'] for e in self.bridge._needs_attention.values()))
        self.bridge._append_history.assert_not_called()

    def test_already_absent_known_folder_is_success(self):
        self.assertTrue(self.bridge._remove_strm_for_movies(
            ['1'], folder_hints={'1': self.folder.name}))

    def test_unknown_folder_is_failure(self):
        self.assertFalse(self.bridge._remove_strm_for_movies(['1']))

    def test_permission_error_keeps_real_failure_warning(self):
        self.make_folder()
        self.activate()
        with patch('shutil.rmtree', side_effect=PermissionError('denied')):
            self.bridge.deactivate_movies({'movie_ids': ['1']})
        self.assertTrue(self.folder.exists())
        self.assertTrue(any(e['kind'] == 'removal'
                            for e in self.bridge._needs_attention.values()))
        self.bridge._append_history.assert_not_called()

    def test_batch_failure_not_hidden_by_later_success(self):
        self.make_folder()
        with patch('shutil.rmtree', side_effect=PermissionError('denied')):
            result = self.bridge._remove_strm_for_movies(
                ['1', '2'], folder_hints={'1': self.folder.name, '2': 'Already Gone'})
        self.assertFalse(result)

    def test_retry_uses_saved_folder_hint_and_clears_warning(self):
        self.make_folder()
        warning = self.add_removal_warning()
        result = self.bridge.retry_needs_attention({'attn_ids': [warning]})
        self.assertEqual(result['results'][0]['status'], 'ok')
        self.assertFalse(self.folder.exists())
        self.assertNotIn(warning, self.bridge._needs_attention)

    def test_retry_does_not_clear_warning_when_folder_delete_fails(self):
        self.make_folder()
        warning = self.add_removal_warning()
        with patch('shutil.rmtree', side_effect=PermissionError('denied')):
            result = self.bridge.retry_needs_attention({'attn_ids': [warning]})
        self.assertEqual(result['results'][0]['status'], 'error')
        self.assertTrue(self.folder.exists())
        self.assertIn(warning, self.bridge._needs_attention)


class PlexMovieDeletionTests(unittest.TestCase):
    def setUp(self):
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge.settings = {'plex_url': 'http://plex.invalid',
                                'plex_token': 'test-token', 'plex_library_section': 4}
        self.bridge.PLEX_MOVIE_DELETE_RETRY_DELAYS_SECS = (0, 0, 0)

    def response(self, status, payload=None):
        r = Mock(status_code=status)
        r.json.return_value = payload
        return r

    def delete_entry(self):
        return self.bridge._plex_delete_movie_entry(
            'http://plex.invalid', 'test-token', '42', 'Example Movie')

    def test_absent_entry_needs_no_delete(self):
        with patch('bridge.requests.get', return_value=self.response(404)), patch('bridge.requests.delete') as delete:
            self.assertEqual(self.delete_entry(), 0)
        delete.assert_not_called()

    def test_success_requires_verified_absence(self):
        with patch('bridge.requests.get', side_effect=[self.response(200), self.response(404)]), patch('bridge.requests.delete', return_value=self.response(204)):
            self.assertEqual(self.delete_entry(), 1)

    def test_rejected_delete_retries_then_verifies(self):
        with patch('bridge.requests.get', side_effect=[self.response(200), self.response(200), self.response(200), self.response(404)]), patch('bridge.requests.delete', side_effect=[self.response(400), self.response(200)]) as delete:
            self.assertEqual(self.delete_entry(), 1)
        self.assertEqual(delete.call_count, 2)

    def test_persistent_rejection_raises_instead_of_returning_zero(self):
        with patch('bridge.requests.get', return_value=self.response(200)), patch('bridge.requests.delete', return_value=self.response(400)) as delete:
            with self.assertRaisesRegex(RuntimeError, 'HTTP 400'):
                self.delete_entry()
        self.assertEqual(delete.call_count, 3)

    def test_accepted_delete_with_entry_still_present_is_failure(self):
        with patch('bridge.requests.get', return_value=self.response(200)), patch('bridge.requests.delete', return_value=self.response(200)):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed'):
                self.delete_entry()

    def test_authorization_failure_does_not_retry_delete(self):
        with patch('bridge.requests.get', return_value=self.response(200)), patch('bridge.requests.delete', return_value=self.response(403)) as delete:
            with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                self.delete_entry()
        self.assertEqual(delete.call_count, 1)

    def test_request_exception_is_sanitized(self):
        import requests
        with patch('bridge.requests.get', side_effect=requests.ConnectionError('secret-url-token')):
            with self.assertRaises(RuntimeError) as error:
                self.delete_entry()
        self.assertNotIn('secret-url-token', str(error.exception))

    def test_backoff_is_bounded_and_used(self):
        self.bridge.PLEX_MOVIE_DELETE_RETRY_DELAYS_SECS = (0, 2, 5)
        with patch('bridge.requests.get', return_value=self.response(200)), patch('bridge.requests.delete', return_value=self.response(400)), patch('bridge.time.sleep') as sleep:
            with self.assertRaises(RuntimeError):
                self.delete_entry()
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 5])

    def test_library_query_failure_is_not_already_absent(self):
        with patch('bridge.requests.get', return_value=self.response(500)):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 500'):
                self.bridge._plex_delete_movies(['1'])

    def test_malformed_library_response_is_not_already_absent(self):
        for payload in ({}, {'MediaContainer': {'Metadata': None}}):
            with self.subTest(payload=payload), patch('bridge.requests.get', return_value=self.response(200, payload)):
                with self.assertRaisesRegex(RuntimeError, 'invalid JSON'):
                    self.bridge._plex_delete_movies(['1'])

    def test_already_absent_movie_returns_zero(self):
        payload = {'MediaContainer': {'Metadata': []}}
        with patch('bridge.requests.get', return_value=self.response(200, payload)), patch.object(self.bridge, '_plex_delete_movie_entry') as delete:
            self.assertEqual(self.bridge._plex_delete_movies(['1']), 0)
        delete.assert_not_called()

    def test_merged_local_copy_is_not_deleted(self):
        payload = {'MediaContainer': {'Metadata': [{'ratingKey': '42', 'Media': [
            {'Part': [{'file': '/mnt/vod-plugin/Example [1].mkv'}]},
            {'Part': [{'file': '/local/Example.mkv'}]},
        ]}]}}
        with patch('bridge.requests.get', return_value=self.response(200, payload)), patch.object(self.bridge, '_plex_delete_movie_entry') as delete:
            with self.assertRaisesRegex(RuntimeError, 'other media versions'):
                self.bridge._plex_delete_movies(['1'])
        delete.assert_not_called()

    def test_only_exact_movie_id_is_deleted(self):
        payload = {'MediaContainer': {'Metadata': [
            {'ratingKey': '42', 'title': 'Example', 'Media': [{'Part': [{'file': '/mnt/vod-plugin/Example [1].mkv'}]}]},
            {'ratingKey': '43', 'title': 'Other', 'Media': [{'Part': [{'file': '/mnt/vod-plugin/Other [11].mkv'}]}]},
        ]}}
        with patch('bridge.requests.get', return_value=self.response(200, payload)), patch.object(self.bridge, '_plex_delete_movie_entry', return_value=1) as delete:
            self.assertEqual(self.bridge._plex_delete_movies(['1']), 1)
        delete.assert_called_once_with('http://plex.invalid', 'test-token', '42', 'Example')


if __name__ == '__main__':
    unittest.main()
