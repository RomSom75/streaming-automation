import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from sync_lovemarcel import CatalogueParser, additions, list_item_tmdb_id, load_history, normalise, save, select_match, SyncError, catalogue_fingerprint, verification_needed, sync_target, read_sync_state


class LoveMarcelTests(unittest.TestCase):
    def test_requests_identify_streaming_automation(self):
        from sync_lovemarcel import mdb
        with patch('sync_lovemarcel.api') as api:
            mdb(object(), 'test-key', 'POST', '/lists/items/add', json={'movies': []})
        self.assertEqual(api.call_args.kwargs['headers']['User-Agent'], 'streamingAutomation')
        self.assertEqual(api.call_args.kwargs['params']['apikey'], 'test-key')
        self.assertEqual(api.call_args.kwargs['json'], {'movies': []})

    def test_mdblist_lightweight_and_full_identifiers(self):
        for item in [{"tmdb": 123}, {"id": "m123", "tmdb": 123},
                     {"id": 123}, {"id": "m123", "ids": {"tmdb": 123}}]:
            self.assertEqual(list_item_tmdb_id(item), 123)
        for item in [{"id": "m123"}, {"tmdb": None, "id": 123}, {"tmdb": True}]:
            with self.assertRaises(SyncError):
                list_item_tmdb_id(item)

    def test_movies_shows_and_collections_are_distinct(self):
        page = CatalogueParser()
        page.feed('''<article data-content-id="advert" data-item-type="program" title="Ad"></article>
          <p id="catalogue-movies-count">3 contenus</p><div id="inf-catalog-container">
          <article data-content-id="1" data-item-type="program" title="Film &amp; doc">
          <span data-metadata="date_aaaa">2024</span></article>
          <article data-content-id="2" data-item-type="serie" title="Série">
          <span data-metadata="date_aaaa">2020</span></article>
          <article data-content-id="3" data-item-type="collection" title="Collection"></article>
          <a class="pagination__next d-none" href="/content?page=2">Suivant</a></div>''')
        self.assertEqual(set(page.items), {"1", "2", "3"})
        self.assertEqual(page.items["1"]["title"], "Film & doc")
        self.assertEqual(page.items["1"]["year"], 2024)
        self.assertEqual(page.items["2"]["type"], "shows")
        self.assertEqual(page.items["3"]["type"], "collections")
        self.assertEqual(page.total, 3)

    def test_removed_source_titles_and_watched_titles_are_preserved(self):
        history = {"old": {"type": "movies", "tmdb_id": 10},
                   "new": {"type": "movies", "tmdb_id": 20},
                   "show": {"type": "shows", "tmdb_id": 10},
                   "unknown": {"type": "movies", "tmdb_id": None}}
        # Existing contents include an unrelated movie and a watched title.
        changes = additions(history, {"movies": {10, 99}, "shows": set()})
        self.assertEqual(changes, {"movies": {20}, "shows": {10}})
        self.assertEqual(additions(history, {"movies": {20}, "shows": set()})["movies"], {10})

    def test_duplicate_tmdb_ids_are_added_once(self):
        history = {"a": {"type": "movies", "tmdb_id": 10}, "b": {"type": "movies", "tmdb_id": 10}}
        self.assertEqual(additions(history, {"movies": set(), "shows": set()})["movies"], {10})

    def test_history_round_trip_and_invalid_id_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "history.json"
            data = {"1": {"source_id": "1", "type": "shows", "tmdb_id": 45}}
            save(path, data)
            self.assertEqual(load_history(path), data)
            data["1"]["tmdb_id"] = True
            save(path, data)
            with self.assertRaises(SyncError):
                load_history(path)

    def test_unknown_source_type_fails(self):
        page = CatalogueParser()
        with self.assertRaises(SyncError):
            page.feed('<div id="inf-catalog-container"><article data-content-id="1" data-item-type="unknown" title="X">')

    def test_short_film_category_takes_precedence_over_serie_container(self):
        page = CatalogueParser()
        page.feed('''<div id="inf-catalog-container"><article data-content-id="1"
          data-item-type="serie" title="Court"><span data-metadata="category">Courts métrages</span>
          <span data-metadata="date_aaaa">2021</span></article></div>''')
        self.assertEqual(page.items["1"]["type"], "movies")

    def test_accents_and_punctuation(self):
        self.assertEqual(normalise("L’Âme sœur"), normalise("L'ame soeur"))

    def test_lone_wrong_title_and_wrong_year_are_unresolved(self):
        item = {"title": "Jonas", "year": 2018}
        for result in [{"id": 1, "title": "Another film", "release_date": "2018-01-01"},
                       {"id": 2, "title": "Jonas", "release_date": "2024-01-01"}]:
            self.assertIsNone(select_match(item, {"results": [result]})[0])

    def test_ambiguous_matches_need_review(self):
        item = {"title": "Jonas", "year": 2018}
        result = {"id": 1, "title": "Jonas", "release_date": "2018-01-01"}
        self.assertEqual(select_match(item, {"results": [result]})[0], 1)
        self.assertIsNone(select_match(item, {"results": [result, dict(result, id=2)]})[0])


    def test_fingerprint_ignores_metadata_duplicates_and_unresolved_items(self):
        original = {"a": {"type": "movies", "tmdb_id": 10}}
        modified = {"a": {"type": "movies", "tmdb_id": 10, "title": "Updated"},
                    "b": {"type": "movies", "tmdb_id": 10},
                    "c": {"type": "shows", "tmdb_id": None}}
        self.assertEqual(catalogue_fingerprint(original), catalogue_fingerprint(modified))
        modified["c"]["tmdb_id"] = 10
        self.assertNotEqual(catalogue_fingerprint(original), catalogue_fingerprint(modified))

    def test_verification_needed_for_first_run_new_target_ids_retry_force_or_weekly(self):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        state = {"target": "user/love", "fingerprint": "same", "pending": False,
                 "verified_at": now.isoformat()}
        self.assertFalse(verification_needed(state, "user/love", "same", now))
        self.assertTrue(verification_needed({}, "user/love", "same", now))
        self.assertTrue(verification_needed(state, "user/other", "same", now))
        self.assertTrue(verification_needed(state, "user/love", "new", now))
        self.assertTrue(verification_needed(dict(state, pending=True), "user/love", "same", now))
        self.assertTrue(verification_needed(state, "user/love", "same", now, force=True))
        self.assertTrue(verification_needed(state, "user/love", "same", now + timedelta(days=7)))
        self.assertFalse(verification_needed(state, "user/love", "same", now + timedelta(days=6)))
        self.assertTrue(verification_needed(dict(state, verified_at="invalid"), "user/love", "same", now))

    @patch("sync_lovemarcel.read_list")
    @patch("sync_lovemarcel.mdb")
    def test_first_apply_confirms_state_and_second_apply_makes_no_api_calls(self, mdb, read):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        history = {"a": {"type": "movies", "tmdb_id": 10}}
        mdb.return_value.json.return_value = {"id": 123}
        read.side_effect = [{"movies": set(), "shows": set()},
                            {"movies": {10}, "shows": set()}]
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            reports = Path(folder) / "reports"
            sync_target(Mock(), "key", "user/love", history, state, reports, 0,
                        apply=True, now=now)
            self.assertFalse(read_sync_state(state)["pending"])
            self.assertEqual(mdb.call_count, 2)  # list info, then write
            self.assertEqual(read.call_count, 2)
            mdb.reset_mock()
            read.reset_mock()
            sync_target(Mock(), "key", "user/love", history, state, reports, 0,
                        apply=True, now=now + timedelta(days=1))
            mdb.assert_not_called()
            read.assert_not_called()

    @patch("sync_lovemarcel.read_list")
    @patch("sync_lovemarcel.mdb")
    def test_failed_apply_remains_pending_and_retry_checks_mdblist(self, mdb, read):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        history = {"a": {"type": "movies", "tmdb_id": 10}}
        mdb.return_value.json.return_value = {"id": 123}
        read.side_effect = [{"movies": set(), "shows": set()},
                            {"movies": set(), "shows": set()},
                            {"movies": {10}, "shows": set()}]
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            reports = Path(folder) / "reports"
            with self.assertRaises(SyncError):
                sync_target(Mock(), "key", "user/love", history, state, reports, 0,
                            apply=True, now=now)
            self.assertTrue(read_sync_state(state)["pending"])
            sync_target(Mock(), "key", "user/love", history, state, reports, 0,
                        apply=True, now=now + timedelta(days=1))
            self.assertFalse(read_sync_state(state)["pending"])
            self.assertEqual(read.call_count, 3)

    @patch("sync_lovemarcel.read_list")
    @patch("sync_lovemarcel.mdb")
    def test_simulation_never_confirms_state_or_writes(self, mdb, read):
        now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        history = {"a": {"type": "movies", "tmdb_id": 10}}
        mdb.return_value.json.return_value = {"id": 123}
        read.return_value = {"movies": set(), "shows": set()}
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "state.json"
            reports = Path(folder) / "reports"
            sync_target(Mock(), "key", "user/love", history, state, reports, 0,
                        apply=False, now=now)
            self.assertFalse(state.exists())
            self.assertEqual(mdb.call_count, 1)
            self.assertEqual(mdb.call_args.args[2], "GET")


if __name__ == "__main__":
    unittest.main()
