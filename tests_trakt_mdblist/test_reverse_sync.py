import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from sync_mdblist_trakt import (add_watches, confirm_account, make_plan,
                                refresh_trakt, synchronize, unconfirmed, decode_state, encode_state,
                                read_source, watched_journal, apply_journal, empty_source,
                                full_source, diagnose_pending, prepare_targets, history_present, resolve_alternate, tmdb_external_ids)
from sync_trakt_mdblist import SyncError


OLD = datetime(2026, 9, 20, tzinfo=timezone.utc)
DATE = datetime(2026, 9, 24, tzinfo=timezone.utc)
NEW = datetime(2026, 9, 25, tzinfo=timezone.utc)


class FakeAPI:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def call(self, path, params=None, body=None, **kwargs):
        self.calls.append((path, params, body, kwargs))
        return next(self.replies)


class DiagnosisTests(unittest.TestCase):
    def test_only_read_only_lookups_and_aggregated_counters(self):
        def match(tmdb, trakt, kind='movie', released=None):
            media = {'ids': {'trakt': trakt, 'tmdb': tmdb}}
            if released:
                media['released'] = released
            return {'type': kind, kind: media}
        def hist(trakt, tmdb, date, kind='movie'):
            return {kind: {'ids': {'trakt': trakt, 'tmdb': tmdb}}, 'watched_at': date.isoformat()}
        pending = empty_source()
        pending['movie'] = {key: {'last_watched_at': DATE} for key in range(1, 6)}
        pending['episode'] = {6: {'last_watched_at': DATE}}
        replies = [
            ({'user': {'username': 'expected'}}, {}),
            ([], {}),
            ([match(2, 20), match(2, 21)], {}),
            ([match(3, 30, released='2026-09-25')], {}), ([], {}),
            ([match(4, 40)], {}), ([hist(40, None, DATE)], {}),
            ([match(5, 50)], {}), ([hist(50, 5, OLD)], {}),
            ([match(6, 60, kind='episode')], {}), ([hist(60, 6, NEW, kind='episode')], {}),
        ]
        api = FakeAPI(replies)
        result = diagnose_pending(api, 'expected', (DATE.isoformat(), pending))
        self.assertEqual(result['movie']['not_found'], 1)
        self.assertEqual(result['movie']['ambiguous'], 1)
        self.assertEqual(result['movie']['mapped'], 3)
        self.assertEqual(result['movie']['history_absent'], 1)
        self.assertEqual(result['movie']['history_confirmed'], 1)
        self.assertEqual(result['movie']['history_older'], 1)
        self.assertEqual(result['movie']['before_release'], 1)
        self.assertEqual(result['movie']['history_without_tmdb'], 1)
        self.assertEqual(result['episode']['history_confirmed'], 1)
        self.assertTrue(all(call[2] is None for call in api.calls))
        self.assertIn(('/sync/history/episodes/60', {'limit': 1}, None, {}), api.calls)

    def test_missing_checkpoint_refuses_read(self):
        api = FakeAPI([])
        with self.assertRaises(SyncError):
            diagnose_pending(api, 'expected', None)
        self.assertEqual(api.calls, [])


class StatusOnlyTests(unittest.TestCase):
    def test_existing_watch_any_date_never_creates_duplicate(self):
        source = {123: {'last_watched_at': NEW}}
        self.assertEqual(make_plan(source, {123: OLD}, NEW)[0], [])
        self.assertEqual(make_plan(source, {}, NEW)[0][0]['watched_at'], NEW.isoformat())
        self.assertEqual(unconfirmed([{'ids': {'tmdb': 123}, 'watched_at': NEW.isoformat()}], {123: OLD}), 0)

    def test_targeted_history_catches_existing_watch_even_if_bulk_missed_it(self):
        source = {1: {'last_watched_at': DATE}}
        items = make_plan(source, {}, NEW)[0]
        api = FakeAPI([([{'type': 'movie', 'movie': {'ids': {'tmdb': 1, 'trakt': 99}}}], {}),
                       ([{'movie': {'ids': {'trakt': 99}}, 'watched_at': OLD.isoformat()}], {})])
        plans, unresolved, already = prepare_targets(None, api, None, '', 'movie', source, items)
        self.assertEqual((plans, unresolved, already), ({}, {}, 1))
        self.assertTrue(all(call[2] is None for call in api.calls))

    @patch('sync_mdblist_trakt.watched_snapshot')
    def test_v1_pending_enriched_once_and_resolved_via_tvdb(self, snapshot):
        source = {123: {'last_watched_at': DATE}}
        items = make_plan(source, {}, NEW)[0]
        snapshot.return_value = {123: {'tvdb': 456, 'show': 100, 'season': 2, 'episode': 3}}
        api = FakeAPI([([], {}),
                       ([{'type': 'episode', 'episode': {'ids': {'tvdb': 456, 'trakt': 999}}}], {}),
                       ([{'episode': {'ids': {'trakt': 999}}, 'watched_at': OLD.isoformat()}], {})])
        plans, unresolved, already = prepare_targets(None, api, None, '', 'episode', source, items)
        self.assertEqual((plans, unresolved, already), ({}, {}, 1))
        snapshot.assert_called_once_with(None, 'episode', episode_details=True)

    @patch('sync_mdblist_trakt.watched_snapshot')
    def test_legacy_unmatched_context_retained_and_no_repeated_mdb_scan(self, snapshot):
        source = {123: {'last_watched_at': DATE}}
        items = make_plan(source, {}, NEW)[0]
        snapshot.return_value = {123: {'show': 100, 'season': 1, 'episode': 1}}
        first = FakeAPI([([], {})])
        _, unresolved, _ = prepare_targets(None, first, None, '', 'episode', source, items)
        self.assertTrue(unresolved[123]['context_checked'])
        checkpoint = empty_source()
        checkpoint['episode'] = unresolved
        _, recovered = decode_state(encode_state('acct', NEW.isoformat(), checkpoint), 'acct')
        second = FakeAPI([([], {})])
        self.assertEqual(prepare_targets(None, second, None, '', 'episode', recovered['episode'], items)[1], unresolved)
        self.assertEqual(snapshot.call_count, 1)

    def test_external_ids_require_exact_source_episode(self):
        state = {'show': 10, 'season': 2, 'episode': 3}
        api = FakeAPI([({'id': 42, 'external_ids': {'tvdb_id': 9, 'imdb_id': 'tt123'}}, {}),
                       ({'id': 999, 'external_ids': {'tvdb_id': 9}}, {})])
        self.assertEqual(tmdb_external_ids(api, 'token', 42, state), {'tvdb': 9, 'imdb': 'tt123'})
        self.assertEqual(tmdb_external_ids(api, 'token', 42, state), {})

    def test_conflicting_external_ids_do_not_map(self):
        api = FakeAPI([([{'type': 'episode', 'episode': {'ids': {'tvdb': 123, 'trakt': 100}}}], {}),
                       ([{'type': 'episode', 'episode': {'ids': {'imdb': 'tt456', 'trakt': 101}}}], {})])
        self.assertIsNone(resolve_alternate(api, None, '', 1, {'tvdb': 123, 'imdb': 'tt456'}))

    def test_backdated_series_keeps_real_watch_date_and_episode_metadata(self):
        rows = [{'category': 'watched', 'item_type': 'episode', 'ids': {'tmdb': 99},
                 'episode_tmdb_id': 123, 'episode_tvdb_id': 456, 'season': 1, 'episode': 2,
                 'status': 'added', 'action_at': NEW.isoformat(), 'value_at': OLD.isoformat()}]
        source = apply_journal(empty_source(), rows)
        self.assertEqual(source['episode'][123], {'last_watched_at': OLD, 'show': 99, 'tvdb': 456, 'season': 1, 'episode': 2})
        self.assertEqual(make_plan(source['episode'], {}, NEW)[0][0]['watched_at'], OLD.isoformat())

    def test_new_canonical_item_written_once_even_with_two_source_aliases(self):
        source = {1: {'last_watched_at': OLD}, 2: {'last_watched_at': DATE}}
        api = FakeAPI([([{'type': 'movie', 'movie': {'ids': {'tmdb': 1, 'trakt': 100}}}], {}),
                       ([{'type': 'movie', 'movie': {'ids': {'tmdb': 2, 'trakt': 100}}}], {}),
                       ([], {})])
        target, unresolved, already = prepare_targets(None, api, None, '', 'movie', source, make_plan(source, {}, NEW)[0])
        self.assertEqual(target, {100: {'source_ids': [1, 2], 'watched_at': DATE.isoformat()}})
        self.assertEqual((unresolved, already), ({}, 0))


class ReverseTests(unittest.TestCase):
    def test_only_missing_source_watches_are_added(self):
        src = {i: {'last_watched_at': date} for i, date in
               [(1, DATE), (2, DATE), (3, DATE), (4, DATE), (5, None), (6, NEW)]}
        pending, missing, more_recent = make_plan(src, {2: OLD, 3: DATE, 4: NEW}, DATE)
        self.assertEqual([x['ids']['tmdb'] for x in pending], [1])
        self.assertEqual((missing, more_recent), (2, 3))

    def test_rounding_does_not_duplicate_a_watch(self):
        self.assertEqual(make_plan({1: {'last_watched_at': DATE.replace(microsecond=100)}},
                                   {1: DATE}, NEW)[0], [])

    def test_episode_id_not_show_id_and_no_deletion(self):
        api = FakeAPI([({'added': {'episodes': 1}, 'not_found': {}}, {})])
        item = {'ids': {'tmdb': 123}, 'watched_at': DATE.isoformat()}
        add_watches(api, 'episode', [item])
        self.assertEqual(api.calls, [('/sync/history', None, {'episodes': [item]}, {'retry_safe': False})])
        self.assertEqual(unconfirmed([item], {123: DATE}), 0)
        self.assertEqual(unconfirmed([item], {}), 1)

    def test_account_mismatch_prevents_write(self):
        api = FakeAPI([({'user': {'username': 'someone-else'}}, {})])
        with self.assertRaises(SyncError):
            confirm_account(api, 'expected')

    @patch('sync_mdblist_trakt.save_secret')
    @patch('sync_mdblist_trakt.API')
    @patch.dict(os.environ, {'GH_TOKEN': 'fake'})
    def test_refresh_is_saved_before_and_after_exchange(self, client, save):
        client.return_value.call.return_value = ({'access_token': 'access', 'refresh_token': 'next'}, {})
        refresh_trakt('example/repo', 'client', 'old')
        self.assertEqual([call.args for call in save.call_args_list],
                         [('example/repo', 'TRAKT_SECRETS_WRITE_PROBE', 'ok'),
                          ('example/repo', 'TRAKT_REFRESH_TOKEN', 'next')])
        client.return_value.call.assert_called_once_with('/oauth/token',
            body={'client_id': 'client', 'refresh_token': 'old', 'grant_type': 'refresh_token'},
            retry_safe=False)

    @patch('sync_mdblist_trakt.save_secret', side_effect=SyncError('no permission'))
    @patch('sync_mdblist_trakt.API')
    @patch.dict(os.environ, {'GH_TOKEN': 'fake'})
    def test_failed_permissions_do_not_spend_token(self, client, save):
        with self.assertRaises(SyncError):
            refresh_trakt('example/repo', 'client', 'old')
        client.assert_not_called()

    @patch('sync_mdblist_trakt.save_secret')
    @patch('sync_mdblist_trakt.API')
    @patch.dict(os.environ, {'GH_TOKEN': 'fake'})
    def test_expired_queued_token_does_not_overwrite_new_token(self, client, save):
        client.return_value.call.side_effect = SyncError('invalid grant')
        with self.assertRaises(SyncError):
            refresh_trakt('example/repo', 'client', 'obsolete')
        save.assert_called_once_with('example/repo', 'TRAKT_SECRETS_WRITE_PROBE', 'ok')

    @patch('sync_mdblist_trakt.prepare_targets', return_value=({10: {'source_ids': [1], 'watched_at': DATE.isoformat()}}, {}, 0))
    @patch('sync_mdblist_trakt.read_source', return_value=({'movie': {1: {'last_watched_at': DATE}}, 'episode': {1: {'last_watched_at': DATE}}}, DATE.isoformat()))
    @patch('sync_mdblist_trakt.confirm_account')
    @patch('sync_mdblist_trakt.add_watches')
    def test_dry_run_never_writes_history(self, add, account, snap, hist):
        self.assertEqual(len(synchronize(None, None, 'expected')['episode']), 1)
        add.assert_not_called()

    @patch('sync_mdblist_trakt.prepare_targets', side_effect=[({10: {'source_ids': [1], 'watched_at': DATE.isoformat()}}, {}, 0), SyncError('bad page')])
    @patch('sync_mdblist_trakt.read_source', return_value=({'movie': {1: {'last_watched_at': DATE}}, 'episode': {1: {'last_watched_at': DATE}}}, DATE.isoformat()))
    @patch('sync_mdblist_trakt.confirm_account')
    @patch('sync_mdblist_trakt.add_watches')
    def test_incomplete_read_never_writes_history(self, add, account, snap, hist):
        with self.assertRaises(SyncError):
            synchronize(None, None, 'expected', apply=True)
        add.assert_not_called()


    def test_journal_uses_episode_id_not_parent_and_value_date(self):
        rows = [{'category': 'watched', 'item_type': 'episode', 'ids': {'tmdb': 99},
                 'episode_tmdb_id': 123, 'status': 'added',
                 'action_at': NEW.isoformat(), 'value_at': DATE.isoformat()}]
        result = apply_journal(empty_source(), rows)
        self.assertEqual(result['episode'], {123: {'last_watched_at': DATE, 'show': 99}})
        rows[0]['status'] = 'removed'
        self.assertEqual(apply_journal(result, rows), empty_source())

    def test_unknown_episode_id_requests_safe_fallback(self):
        row = {'category': 'watched', 'item_type': 'episode', 'ids': {'tmdb': 99},
               'status': 'added', 'action_at': NEW.isoformat(), 'value_at': DATE.isoformat()}
        self.assertIsNone(apply_journal(empty_source(), [row]))

    def test_journal_paginates_and_uses_first_server_time(self):
        def page(time, more, cursor, journal):
            return ({'server_time': time.isoformat(), 'journal': journal,
                     'pagination': {'has_more': more, 'next_cursor': cursor}}, {})
        api = FakeAPI([page(DATE, True, 'next', [{'row': 1}]), page(NEW, False, None, [])])
        rows, since = watched_journal(api, OLD.isoformat())
        self.assertEqual(rows, [{'row': 1}])
        self.assertEqual(since, DATE.isoformat())
        self.assertEqual(api.calls[0][1], {'since': OLD.isoformat(), 'limit': 1000})
        self.assertEqual(api.calls[1][1], {'cursor': 'next', 'limit': 1000})

    def test_expired_journal_returns_full_sync_signal(self):
        api = FakeAPI([({'requires_full_sync': True, 'reason': 'sync_window_expired',
                         'server_time': NEW.isoformat()}, {})])
        self.assertEqual(watched_journal(api, OLD.isoformat()), (None, NEW.isoformat()))

    def test_incremental_no_changes_is_exactly_one_mdblist_call(self):
        api = FakeAPI([({'server_time': NEW.isoformat(), 'journal': [],
                         'pagination': {'has_more': False, 'next_cursor': None}}, {})])
        source, since = read_source(api, (DATE.isoformat(), empty_source()))
        self.assertEqual(source, empty_source())
        self.assertEqual(since, NEW.isoformat())
        self.assertEqual(len(api.calls), 1)

    @patch('sync_mdblist_trakt.watched_snapshot', return_value={1: {'last_watched_at': DATE}})
    def test_initial_sync_anchors_before_snapshot_then_reconciles(self, snap):
        api = FakeAPI([({'server_time': DATE.isoformat()}, {}),
                       ({'server_time': NEW.isoformat(), 'journal': [
                         {'category': 'watched', 'item_type': 'movie', 'ids': {'tmdb': 1},
                          'status': 'removed', 'action_at': NEW.isoformat()}],
                         'pagination': {'has_more': False, 'next_cursor': None}}, {})])
        source, since = full_source(api)
        self.assertEqual(source['movie'], {})
        self.assertEqual(source['episode'], {1: {'last_watched_at': DATE}})
        self.assertEqual(api.calls[0][0], '/sync/last_activities')
        self.assertEqual(api.calls[1][1]['since'], DATE.isoformat())
        self.assertEqual(since, NEW.isoformat())

    def test_checkpoint_round_trip_account_validation(self):
        state = empty_source()
        state['movie'][1] = {'last_watched_at': DATE}
        raw = encode_state('account', NEW.isoformat(), state)
        self.assertEqual(decode_state(raw, 'account'), (NEW.isoformat(), state))
        self.assertIsNone(decode_state(raw, 'changed'))
        self.assertIsNone(decode_state('', 'account'))
        self.assertIsNone(decode_state('broken', 'account'))

    @patch('sync_mdblist_trakt.read_source')
    @patch('sync_mdblist_trakt.prepare_targets', side_effect=[({}, {}, 0), ({10: {'source_ids': [123], 'watched_at': DATE.isoformat()}}, {}, 0)])
    @patch('sync_mdblist_trakt.confirm_account')
    @patch('sync_mdblist_trakt.history_present', return_value=False)
    @patch('sync_mdblist_trakt.add_watches')
    def test_partial_confirmation_persists_retry_items(self, add, present, account, hist, read):
        source = empty_source()
        source['episode'][123] = {'last_watched_at': DATE}
        read.return_value = (source, NEW.isoformat())
        saved = []
        with self.assertRaises(SyncError):
            synchronize(None, None, 'expected', apply=True,
                        persist=lambda since, pending: saved.append((since, pending)))
        self.assertEqual(saved, [(NEW.isoformat(), source)])

    @patch('sync_mdblist_trakt.read_source')
    @patch('sync_mdblist_trakt.confirm_account')
    @patch('sync_mdblist_trakt.latest_history')
    def test_empty_incremental_source_skips_trakt_history(self, hist, account, read):
        read.return_value = (empty_source(), NEW.isoformat())
        saved = []
        synchronize(None, None, 'expected', apply=True,
                    persist=lambda since, pending: saved.append((since, pending)))
        hist.assert_not_called()
        self.assertEqual(saved, [(NEW.isoformat(), empty_source())])


if __name__ == '__main__':
    unittest.main()
