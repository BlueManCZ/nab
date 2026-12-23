"""History naming and the actual search/filter/activation flow (run under Xvfb)."""

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nab.history.database import HistoryDatabase
from nab.history.sidebar import (
    HistorySidebar,
    _date_group,
    _entry_title,
    _playback_label,
)


class HistorySidebarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = HistoryDatabase(Path(temporary.name) / "history.db")
        self.addCleanup(self.db._conn.close)
        self.played = []
        self.removed = []
        self.sidebar = HistorySidebar(
            self.db, on_activate=self.played.append, on_remove=self.removed.append
        )

    def add_entry(self, title, *, position=0, duration=3600):
        entry_id = self.db.upsert_play(
            input=f"/media/{title}", source_type="local_file", title=title, duration=duration
        )
        self.db.update_position(entry_id, position, duration)
        return self.db.get(entry_id)

    def rows(self):
        result = []
        index = 0
        while (row := self.sidebar._list.get_row_at_index(index)) is not None:
            result.append(row)
            index += 1
        return result

    def test_clean_titles_keep_episode_identity(self):
        episode = self.add_entry("Marvel's.The.Punisher.S01E05.Gunner.2160p.WEB-DL.mkv")
        self.assertEqual(_entry_title(episode), ("Marvel's The Punisher", "S01E05 · Gunner"))
        movie = self.add_entry("Before.Sunrise.1995.1080p.BluRay.x264.mkv")
        self.assertEqual(_entry_title(movie), ("Before Sunrise", "1995"))

    def test_labels_match_resume_behavior_including_unknown_duration(self):
        entry = self.add_entry("Movie.mkv", position=125, duration=None)
        self.assertEqual(_playback_label(entry), "Resume at 2:05")
        entry.completed = True
        self.assertEqual(_playback_label(entry), "Watched · Play again")
        entry.completed = False
        entry.last_position = 3
        self.assertEqual(_playback_label(entry), "Play from start")

    def test_search_filters_and_activation_use_original_input(self):
        ongoing = self.add_entry("Show.S01E02.1080p.mkv", position=120)
        self.add_entry("Film.2022.1080p.mkv", position=3500)
        self.sidebar.refresh()
        self.assertEqual(len(self.rows()), 2)
        self.sidebar._search.set_text("s01e02")
        self.sidebar._render()
        self.assertEqual([r.entry.input for r in self.rows()], [ongoing.input])
        self.sidebar._on_row_activated(self.sidebar._list, self.rows()[0])
        self.assertEqual(self.played, [ongoing.input])
        self.sidebar._filter = "Watched"
        self.sidebar._render()
        self.assertEqual(self.sidebar._stack.get_visible_child_name(), "empty")
        self.sidebar._search.set_text("")
        self.sidebar._render()
        self.assertTrue(self.rows()[0].entry.completed)
        self.sidebar._filter = "In progress"
        self.sidebar._render()
        self.assertEqual([r.entry.input for r in self.rows()], [ongoing.input])

    def test_refresh_preserves_search_filter_and_current_state(self):
        entry = self.add_entry("Show.S01E02.mkv", position=120)
        self.sidebar._search.set_text("show")
        self.sidebar._filter = "In progress"
        self.sidebar.set_current(entry.input)
        self.assertTrue(self.rows()[0].has_css_class("nab-playing"))
        self.db.update_position(entry.id, 3500, 3600)
        self.sidebar.refresh()
        self.assertEqual(self.sidebar._search.get_text(), "show")
        self.assertEqual(self.sidebar._stack.get_visible_child_name(), "empty")

    def test_empty_history(self):
        self.sidebar.refresh()
        self.assertEqual(self.sidebar._stack.get_visible_child_name(), "empty")
        self.assertIn("starts here", self.sidebar._empty.get_title())

    def test_search_can_reach_entries_older_than_first_hundred(self):
        for n in range(102):
            self.add_entry(f"Movie {n}.mkv")
        self.assertEqual(len(self.db.list_recent()), 50)
        self.assertEqual(len(self.db.list_recent(limit=None)), 102)
        self.sidebar.refresh()
        self.sidebar._search.set_text("Movie 101")
        self.sidebar._render()
        self.assertEqual(len(self.rows()), 1)

    def test_removing_a_row_hands_its_entry_over_unless_it_is_playing(self):
        gone = self.add_entry("Gone.2020.mkv")
        playing = self.add_entry("Playing.2021.mkv")
        self.sidebar.set_current(playing.input)
        self.sidebar._remove(playing.id)
        self.sidebar._remove(9999)
        self.assertEqual(self.removed, [])
        self.sidebar._remove(gone.id)
        self.assertEqual(self.removed, [gone])

    def test_removed_torrent_episode_leaves_the_list_but_keeps_its_progress(self):
        magnet = f"magnet:?xt=urn:btih:{'a' * 40}#file=Show.S01E01.mkv"
        entry_id = self.db.upsert_play(
            input=magnet, source_type="magnet", title="Show.S01E01.mkv", duration=3600
        )
        self.db.update_position(entry_id, 3500, 3600)
        entry = self.db.get(entry_id)

        self.db.remove(entry)
        self.sidebar.refresh()
        self.assertEqual(self.rows(), [])
        kept = self.db.find(magnet)
        self.assertTrue(kept.completed)
        self.assertEqual(kept.last_position, 3500)

        self.db.restore(entry)
        self.sidebar.refresh()
        self.assertEqual([r.entry for r in self.rows()], [entry])

    def test_date_groups_use_calendar_days(self):
        now = datetime.now(UTC)
        self.assertEqual(_date_group(now.strftime("%Y-%m-%d %H:%M:%S"), now), "Today")
        yesterday = now - timedelta(days=1)
        self.assertEqual(_date_group(yesterday.strftime("%Y-%m-%d %H:%M:%S"), now), "Yesterday")
        self.assertEqual(_date_group("invalid", now), "Earlier")


if __name__ == "__main__":
    unittest.main()
