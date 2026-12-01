"""Offline tests: python -m unittest test_multiple_profiles -v (requests required)."""
import json
import sys
import threading
import types
import unittest
from unittest.mock import Mock, patch

from bridge import BridgeCore


class Profiles(list):
    def order_by(self, *args):
        return Profiles(sorted(self, key=lambda p: (not p.is_default, p.id)))

    def first(self):
        return self[0] if self else None


class MultipleProfileTests(unittest.TestCase):
    def setUp(self):
        self.profiles = [self.profile(4, True), self.profile(5)]
        self.counts = {4: 1, 5: 0}
        self.redis = Mock()
        self.blocked = set()
        self.manager = Mock()
        self.manager.filter.side_effect = lambda **kw: Profiles(
            p for p in self.profiles if p.active and p.account == kw['m3u_account_id'])
        self.pool = types.ModuleType('apps.m3u.connection_pool')
        self.pool.get_profile_connection_count = Mock(side_effect=lambda p, r: self.counts[p.id])
        self.pool.pool_has_capacity_for_profile = Mock(side_effect=lambda p, r: p.id not in self.blocked and (p.max_streams == 0 or self.counts[p.id] < p.max_streams))
        models = types.ModuleType('apps.m3u.models')
        models.M3UAccountProfile = types.SimpleNamespace(objects=self.manager)
        utils = types.ModuleType('core.utils')
        self.redis_client = Mock(return_value=self.redis)
        utils.RedisClient = types.SimpleNamespace(get_client=self.redis_client)
        self.modules = {'apps': types.ModuleType('apps'), 'apps.m3u': types.ModuleType('apps.m3u'),
                        'apps.m3u.models': models, 'apps.m3u.connection_pool': self.pool,
                        'core': types.ModuleType('core'), 'core.utils': utils}
        self.patch_modules = patch.dict(sys.modules, self.modules)
        self.patch_modules.start(); self.addCleanup(self.patch_modules.stop)
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge.settings = {'dispatcharr_url': 'http://dispatcharr.invalid'}
        self.bridge._log_event = Mock()
        self.bridge._record_audio_probe_stats = Mock()
        self.bridge._log_audio_probe_result = Mock()

    @staticmethod
    def profile(pid, default=False, active=True, limit=1, account=1):
        return types.SimpleNamespace(id=pid, is_default=default, active=active,
                                     max_streams=limit, account=account)

    def test_second_profile_free_allows_account(self):
        self.assertTrue(self.bridge._account_has_capacity(1))
        self.manager.filter.assert_called_with(m3u_account_id=1, is_active=True)

    def test_both_full_reports_busy(self):
        self.counts[5] = 1
        self.assertEqual(self.bridge._account_profile_state(1)['status'], 'busy')

    def test_disabled_profile_not_used(self):
        self.profiles[1].active = False
        self.assertFalse(self.bridge._account_has_capacity(1))

    def test_no_default_matches_native_unavailable_policy(self):
        self.profiles[0].is_default = False
        self.assertEqual(self.bridge._account_profile_state(1)['status'], 'unavailable')

    def test_no_profiles_is_unavailable(self):
        self.profiles.clear()
        self.assertEqual(self.bridge._account_profile_state(1)['status'], 'unavailable')

    def test_unlimited_profile_remains_available(self):
        self.profiles[1].max_streams = 0
        self.counts[5] = 100
        self.assertTrue(self.bridge._account_has_capacity(1))

    def test_shared_credential_pool_limit_is_respected(self):
        self.blocked.add(5)
        self.assertEqual(self.bridge._account_profile_state(1)['status'], 'busy')

    def test_redis_unavailable_is_unknown_not_free(self):
        self.redis_client.return_value = None
        self.assertEqual(self.bridge._account_profile_state(1), {'status': 'unknown', 'connections': None})
        self.assertFalse(self.bridge._account_has_capacity(1))

    def test_counter_errors_are_unknown_not_zero(self):
        self.pool.get_profile_connection_count.side_effect = RuntimeError('private connection string')
        self.assertIsNone(self.bridge._get_provider_current_stream_count(1))
        self.bridge._log_event.assert_not_called()

    def test_count_includes_every_active_profile(self):
        self.counts[5] = 1
        self.assertEqual(self.bridge._get_provider_current_stream_count(1), 2)

    def test_single_profile_still_works(self):
        self.profiles.pop(); self.counts[4] = 0
        self.assertTrue(self.bridge._account_has_capacity(1))
        self.counts[4] = 1
        self.assertFalse(self.bridge._account_has_capacity(1))

    def test_account_load_order_puts_available_before_unknown(self):
        self.bridge._account_profile_state = Mock(side_effect=[{'status': 'available', 'connections': 1}, {'status': 'unknown', 'connections': None}])
        self.assertLess(self.bridge._provider_load_sort_key(1), self.bridge._provider_load_sort_key(2))

    def test_busy_is_not_counted_as_an_audio_test(self):
        self.bridge._probe_audio_for_relation = Mock(return_value={'status': 'provider_busy', 'message': 'busy'})
        relations = [types.SimpleNamespace(m3u_account_id=1, stream_id=i) for i in (1, 2)]
        chosen, checks = self.bridge._select_audio_relation(types.SimpleNamespace(name='Example'), relations)
        self.assertIsNone(chosen)
        self.bridge._probe_audio_for_relation.assert_called_once()
        self.bridge._record_audio_probe_stats.assert_not_called()
        self.assertIn('busy', self.bridge._audio_activation_failure(checks))

    def test_other_account_can_be_tried(self):
        self.bridge._probe_audio_for_relation = Mock(side_effect=[{'status': 'provider_busy', 'message': 'busy'}, {'status': 'ok'}])
        relations = [types.SimpleNamespace(m3u_account_id=i, stream_id=i) for i in (1, 2)]
        chosen, _ = self.bridge._select_audio_relation(types.SimpleNamespace(name='Example'), relations)
        self.assertIs(chosen, relations[1])
        self.assertEqual(self.bridge._record_audio_probe_stats.call_count, 1)

    def test_actual_missing_audio_is_distinct(self):
        self.assertEqual(self.bridge._audio_activation_failure({'1': {'status': 'missing'}}), 'No provider stream with detectable audio found')
        self.assertIn('probe failed', self.bridge._audio_activation_failure({'1': {'status': 'probe_failed'}}))
        self.assertIn('capacity', self.bridge._audio_activation_failure({'1': {'status': 'capacity_unknown'}}))

    def probe(self, returncode=0, stderr='', second_state=None, session_exists=False):
        self.bridge._account_name = Mock(return_value='Example provider')
        self.bridge._build_dispatcharr_proxy_url = Mock(return_value='http://dispatcharr.invalid/proxy/vod/movie/content?stream_id=123')
        if second_state:
            self.bridge._account_profile_state = Mock(side_effect=[{'status': 'available'}, {'status': second_state}])
        self.bridge._vod_session_exists = Mock(return_value=session_exists)
        response = Mock(status_code=301, headers={'Location': '/proxy/vod/movie/content/vod_probe?stream_id=123'})
        manager = Mock(); conn = Mock(); conn._get_connection_state.return_value = types.SimpleNamespace(active_streams=0)
        native = types.ModuleType('apps.proxy.vod_proxy.multi_worker_connection_manager')
        native.MultiWorkerVODConnectionManager = types.SimpleNamespace(get_instance=Mock(return_value=manager))
        native.RedisBackedVODConnection = Mock(return_value=conn)
        process = types.SimpleNamespace(returncode=returncode, stderr=stderr, stdout=json.dumps({'streams': [{'codec_type': 'audio', 'codec_name': 'aac'}]}))
        with patch.dict(sys.modules, {native.__name__: native}), patch('bridge.shutil.which', return_value='/ffprobe'), patch('bridge.requests.get', return_value=response), patch('bridge.subprocess.run', return_value=process) as run:
            result = self.bridge._probe_audio_for_relation(types.SimpleNamespace(), types.SimpleNamespace(stream_id=123, m3u_account_id=1))
        return result, manager, run

    def test_probe_with_busy_default_uses_unpinned_native_url(self):
        result, manager, run = self.probe()
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(run.call_args.args[0][-1], 'http://dispatcharr.invalid/proxy/vod/movie/content/vod_probe?stream_id=123')
        manager.cleanup_persistent_connection.assert_called_once_with('vod_probe')
        self.redis.incr.assert_not_called(); self.redis.decr.assert_not_called()

    def test_capacity_race_is_busy_not_missing_audio(self):
        result, manager, _ = self.probe(1, 'HTTP error 503 Service Unavailable', second_state='busy')
        self.assertEqual(result['status'], 'provider_busy')
        manager.cleanup_persistent_connection.assert_called_once_with('vod_probe')

    def test_upstream_503_on_existing_probe_is_not_capacity(self):
        result, _, _ = self.probe(1, 'HTTP error 503 Service Unavailable', session_exists=True)
        self.assertEqual(result['status'], 'probe_failed')

    def test_full_profiles_do_not_launch_ffprobe(self):
        self.counts[5] = 1
        self.bridge._account_name = Mock(return_value='Example')
        with patch('bridge.subprocess.run') as run:
            result = self.bridge._probe_audio_for_relation(types.SimpleNamespace(), types.SimpleNamespace(stream_id=123, m3u_account_id=1))
        self.assertEqual(result['status'], 'provider_busy'); run.assert_not_called()

    def test_unknown_capacity_does_not_launch_ffprobe(self):
        self.redis_client.return_value = None
        self.bridge._account_name = Mock(return_value='Example')
        with patch('bridge.subprocess.run') as run:
            result = self.bridge._probe_audio_for_relation(types.SimpleNamespace(), types.SimpleNamespace(stream_id=123, m3u_account_id=1))
        self.assertEqual(result['status'], 'capacity_unknown'); run.assert_not_called()

    def test_refresh_does_not_mark_busy_stream_bad(self):
        self.bridge._activated = {'1': {'stream_pick': '123'}}
        movie = types.SimpleNamespace(m3u_relations=types.SimpleNamespace(all=lambda: [object()]))
        models = types.ModuleType('apps.vod.models'); models.Movie = types.SimpleNamespace(objects=Mock())
        models.Movie.objects.get.return_value = movie
        self.bridge._resolve_relation = Mock(return_value=(movie, types.SimpleNamespace(stream_id=123), {}, None))
        self.bridge._probe_audio_for_relation = Mock(return_value={'status': 'provider_busy'})
        self.bridge.mark_stream_bad = Mock()
        with patch.dict(sys.modules, {'apps.vod.models': models}):
            result = self.bridge._refresh_stream_pick('1')
        self.assertEqual(result['audio_status'], 'provider_busy')
        self.bridge.mark_stream_bad.assert_not_called()
        self.bridge._record_audio_probe_stats.assert_not_called()


class ActivationPathTests(unittest.TestCase):
    def setUp(self):
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge._activated = {}
        self.bridge._save_state = Mock()
        self.bridge._log_event = Mock()
        self.bridge._log_diagnostic = Mock()
        self.bridge._add_needs_attention = Mock()
        self.bridge._resolve_estimated_size = Mock(return_value=100)
        self.bridge._generate_strm_for_movies = Mock(return_value=1)
        self.bridge._fetch_plex_movie_sizes = Mock(return_value={'1': 100})
        self.bridge._trigger_plex_scan = Mock(return_value=True)
        self.relation = types.SimpleNamespace(stream_id=123, m3u_account_id=1)
        self.movie = types.SimpleNamespace(id=1, name='Example', m3u_relations=types.SimpleNamespace(all=lambda: [self.relation]))
        models = types.ModuleType('apps.vod.models')
        models.Movie = types.SimpleNamespace(objects=Mock(), DoesNotExist=type('NotFound', (Exception,), {}))
        models.Movie.objects.get.return_value = self.movie
        self.modules = patch.dict(sys.modules, {'apps': types.ModuleType('apps'), 'apps.vod.models': models})
        self.modules.start(); self.addCleanup(self.modules.stop)

    def test_synchronous_path_uses_shared_selector(self):
        self.bridge._select_audio_relation = Mock(return_value=(self.relation, {'123': {'status': 'ok'}}))
        result = self.bridge.activate_movies({'movie_ids': ['1']})
        self.assertEqual(result['activated'], 1)
        self.bridge._select_audio_relation.assert_called_once_with(self.movie, [self.relation])

    def test_background_batch_uses_shared_selector(self):
        self.bridge._select_audio_relation = Mock(return_value=(self.relation, {'123': {'status': 'ok'}}))
        job = {'job_id': 'test', 'activated': [], 'activated_names': [], 'movie_names': [], 'failed': [], 'failed_names': [], 'strm_generated': 0}
        self.bridge._activate_movie_batch(['1'], job)
        self.assertEqual(job['activated'], ['1'])
        self.bridge._select_audio_relation.assert_called_once_with(self.movie, [self.relation])

    def test_synchronous_busy_failure_does_not_create_activation(self):
        self.bridge._select_audio_relation = Mock(return_value=(None, {'123': {'status': 'provider_busy'}}))
        result = self.bridge.activate_movies({'movie_ids': ['1']})
        self.assertEqual(result['status'], 'error')
        self.assertIn('busy', result['message'])
        self.assertEqual(self.bridge._activated, {})

    def test_background_busy_failure_does_not_create_activation(self):
        self.bridge._select_audio_relation = Mock(return_value=(None, {'123': {'status': 'provider_busy'}}))
        job = {'job_id': 'test', 'activated': [], 'activated_names': [], 'movie_names': [], 'failed': [], 'failed_names': [], 'strm_generated': 0}
        self.bridge._activate_movie_batch(['1'], job)
        self.assertIn('busy', job['failed'][0]['message'])
        self.assertEqual(self.bridge._activated, {})


class RoutingCacheTests(unittest.TestCase):
    def setUp(self):
        self.bridge = BridgeCore.__new__(BridgeCore)
        self.bridge.settings = {'dispatcharr_url': 'http://dispatcharr.invalid'}
        self.bridge._recent_redirects = {}; self.bridge._recent_episode_redirects = {}
        self.bridge._get_redirect_lock = lambda _: threading.Lock()
        self.bridge._get_episode_redirect_lock = lambda _: threading.Lock()
        self.bridge._enforce_max_concurrent_for_content = Mock()
        self.bridge._account_has_capacity = Mock(side_effect=AssertionError('Do not infer session liveness from capacity'))
        self.bridge._save_state = Mock()
        self.relation = types.SimpleNamespace(stream_id=123, m3u_account_id=1)
        self.movie = types.SimpleNamespace(uuid='movie-uuid')
        self.bridge._resolve_relation = Mock(return_value=(self.movie, self.relation, {}, None))

    def test_movie_routing_cache_does_not_probe_account_or_pin_profile(self):
        with patch('bridge.time.sleep'):
            first = self.bridge.get_redirect_url('1'); second = self.bridge.get_redirect_url('1')
        self.assertEqual(first, second)
        self.assertEqual(first[0], 'http://dispatcharr.invalid/proxy/vod/movie/movie-uuid?stream_id=123')
        self.bridge._resolve_relation.assert_called_once()
        self.bridge._account_has_capacity.assert_not_called()

    def test_expired_routing_cache_is_resolved_again(self):
        with patch('bridge.time.time', side_effect=[0, 100, 100]):
            self.bridge.get_redirect_url('1'); self.bridge.get_redirect_url('1')
        self.assertEqual(self.bridge._resolve_relation.call_count, 2)

    def test_cached_error_does_not_hide_new_capacity(self):
        self.bridge._resolve_relation.side_effect = [(None, None, None, 'busy'), (self.movie, self.relation, {}, None)]
        self.assertEqual(self.bridge.get_redirect_url('1')[1], 'busy')
        self.assertIsNone(self.bridge.get_redirect_url('1')[1])

    def test_episode_routing_cache_delegates_session_to_dispatcharr(self):
        episode = types.SimpleNamespace(uuid='episode-uuid', m3u_relations=types.SimpleNamespace(all=lambda: [self.relation]))
        models = types.ModuleType('apps.vod.models'); models.Episode = types.SimpleNamespace(objects=Mock())
        models.Episode.objects.get.return_value = episode
        self.bridge._episodes_activated = {'1': {}}
        self.bridge._pick_relation_with_capacity = Mock(return_value=self.relation)
        with patch.dict(sys.modules, {'apps.vod.models': models}), patch('bridge.time.sleep'):
            first = self.bridge.get_episode_redirect_url('1'); second = self.bridge.get_episode_redirect_url('1')
        self.assertEqual(first, second)
        self.assertEqual(first[0], 'http://dispatcharr.invalid/proxy/vod/episode/episode-uuid?stream_id=123')
        self.bridge._pick_relation_with_capacity.assert_called_once()
        self.bridge._account_has_capacity.assert_not_called()


if __name__ == '__main__':
    unittest.main()
