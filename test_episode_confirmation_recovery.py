"""Run: python -m unittest test_episode_confirmation_recovery -v (requests required)."""
import threading
import unittest
from unittest.mock import Mock, patch

from bridge import BridgeCore


class Clock:
    def __init__(self):
        self.now = 0
        self.stopped = False

    def monotonic(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds
        return self.stopped

    def is_set(self):
        return self.stopped


class EpisodeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge.settings = {'plex_url': 'http://plex.invalid', 'plex_token': 'test-token'}
        self.bridge._episode_job_lock = threading.Lock()
        self.bridge._plex_scan_lock = threading.Lock()
        self.clock = Clock()
        self.bridge._episode_job_stop = self.clock
        self.bridge._log_event = Mock()
        self.bridge._log_diagnostic = Mock()
        self.bridge._clear_needs_attention = Mock()
        self.bridge.PLEX_CONFIRM_POLL_SECS = 1
        self.bridge.PLEX_CONFIRM_TIMEOUT_SECS = 20
        self.bridge.PLEX_EPISODE_RESCAN_INTERVAL_SECS = 3
        self.bridge.PLEX_EPISODE_RESCAN_MAX_ATTEMPTS = 2
        self.bridge._episodes_activated = {
            '1': {'series_id': '10', 'category_id': 7},
            '2': {'series_id': '10', 'category_id': 7},
            '3': {'series_id': '20', 'category_id': 7},
        }
        self.bridge._resolve_series_category = Mock(return_value={'plex_library_section': 5})

    def job(self):
        return {'activated': ['1', '2'], 'scan_attention_ids': ['old-warning']}

    def run_wait(self, job):
        with patch('bridge.time.monotonic', side_effect=self.clock.monotonic):
            self.bridge._wait_for_plex_episode_confirmation('test', job)

    def response(self, status=200, items=None):
        r = Mock(status_code=status)
        r.json.return_value = {'MediaContainer': {'Metadata': items or []}}
        return r

    def test_all_confirmed_needs_no_rescan(self):
        self.bridge._fetch_plex_episode_sizes = Mock(return_value={'1': (10, 1), '2': (20, 1)})
        self.bridge._request_plex_episode_scans = Mock()
        job = self.job(); self.run_wait(job)
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['plex_confirmed'], 2)
        self.bridge._request_plex_episode_scans.assert_not_called()
        self.bridge._clear_needs_attention.assert_called_once_with('old-warning')

    def test_stalled_partial_import_recovers_missing_episode(self):
        ready = {'value': False}
        self.bridge._fetch_plex_episode_sizes = Mock(side_effect=lambda ids: {'1': (10, 1), **({'2': (20, 1)} if ready['value'] else {})})
        self.bridge._request_plex_episode_scans = Mock(side_effect=lambda ids: ready.update(value=True))
        job = self.job(); self.run_wait(job)
        self.bridge._request_plex_episode_scans.assert_called_once_with({'2'})
        self.assertGreaterEqual(self.clock.now, 3)
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['plex_confirmed'], 2)

    def test_timeout_is_error_and_rescans_are_bounded(self):
        self.bridge._fetch_plex_episode_sizes = Mock(return_value={'1': (10, 1)})
        self.bridge._request_plex_episode_scans = Mock(return_value=True)
        job = self.job(); self.run_wait(job)
        self.assertEqual(job['status'], 'error')
        self.assertEqual(job['plex_confirmed'], 1)
        self.assertIn('1/2', job['error'])
        self.assertEqual(self.bridge._request_plex_episode_scans.call_count, 2)
        self.bridge._clear_needs_attention.assert_not_called()

    def test_stop_interrupts_without_scan(self):
        self.clock.stopped = True
        self.bridge._fetch_plex_episode_sizes = Mock()
        self.bridge._request_plex_episode_scans = Mock()
        job = self.job(); self.run_wait(job)
        self.assertEqual(job['status'], 'error')
        self.assertIn('interrupted', job['error'])
        self.bridge._request_plex_episode_scans.assert_not_called()

    def test_query_error_is_not_completion(self):
        self.bridge._fetch_plex_episode_sizes = Mock(side_effect=RuntimeError('failure'))
        self.bridge._request_plex_episode_scans = Mock(return_value=False)
        job = self.job(); self.run_wait(job)
        self.assertEqual(job['status'], 'error')
        self.assertEqual(job['plex_confirmed'], 0)

    def test_progress_defers_recovery_scan(self):
        def fetch(ids):
            if self.clock.now >= 5: return {'1': (10, 1), '2': (20, 1)}
            if self.clock.now >= 2: return {'1': (10, 1)}
            return {}
        self.bridge._fetch_plex_episode_sizes = Mock(side_effect=fetch)
        self.bridge._request_plex_episode_scans = Mock()
        job = self.job(); self.run_wait(job)
        self.bridge._request_plex_episode_scans.assert_not_called()
        self.assertEqual(job['status'], 'done')

    def test_target_path_comes_from_indexed_sibling(self):
        items = [{'Media': [{'Part': [{'file': "/custom mount/Show's Name/Season 01/Show S01E01 [1].mkv"}]}]}]
        with patch('bridge.requests.get', side_effect=[self.response(items=items), self.response(204)]) as get:
            self.assertTrue(self.bridge._request_plex_episode_scans(['2']))
        self.assertEqual(get.call_args_list[-1].kwargs['params'], {'path': "/custom mount/Show's Name"})

    def test_windows_plex_path_is_preserved(self):
        items = [{'Media': [{'Part': [{'file': r'Z:\TV\Show\Season 01\Show [1].mkv'}]}]}]
        with patch('bridge.requests.get', side_effect=[self.response(items=items), self.response(204)]) as get:
            self.assertTrue(self.bridge._request_plex_episode_scans(['2']))
        self.assertEqual(get.call_args_list[-1].kwargs['params'], {'path': r'Z:\TV\Show'})

    def test_unrelated_show_is_not_targeted(self):
        items = [{'Media': [{'Part': [{'file': '/TV/Other/Season 01/Other [3].mkv'}]}]}]
        with patch('bridge.requests.get', side_effect=[self.response(items=items), self.response(204)]) as get:
            self.assertTrue(self.bridge._request_plex_episode_scans(['2']))
        self.assertEqual(get.call_args_list[-1].kwargs['params'], {})

    def test_multiple_episodes_deduplicate_show_scan(self):
        items = [{'Media': [{'Part': [{'file': f'/TV/Show/Season 01/Show [{eid}].mkv'}]}]} for eid in ('1', '2')]
        with patch('bridge.requests.get', side_effect=[self.response(items=items), self.response(204)]) as get:
            self.assertTrue(self.bridge._request_plex_episode_scans(['1', '2']))
        self.assertEqual(get.call_count, 2)

    def test_no_indexed_sibling_uses_section_scan(self):
        with patch('bridge.requests.get', side_effect=[self.response(), self.response(204)]) as get:
            self.assertTrue(self.bridge._request_plex_episode_scans(['2']))
        self.assertEqual(get.call_args_list[-1].kwargs['params'], {})

    def test_query_rejection_does_not_send_refresh(self):
        with patch('bridge.requests.get', return_value=self.response(404)) as get:
            self.assertFalse(self.bridge._request_plex_episode_scans(['2']))
        self.assertEqual(get.call_count, 1)

    def test_refresh_rejection_is_not_accepted(self):
        with patch('bridge.requests.get', side_effect=[self.response(), self.response(503)]):
            self.assertFalse(self.bridge._request_plex_episode_scans(['2']))

    def test_removed_episode_does_not_trigger_scan(self):
        with patch('bridge.requests.get') as get:
            self.assertFalse(self.bridge._request_plex_episode_scans(['missing']))
        get.assert_not_called()


if __name__ == '__main__':
    unittest.main()
