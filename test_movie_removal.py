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


if __name__ == '__main__':
    unittest.main()
