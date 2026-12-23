"""A stream that gives out mustn't be remembered as an episode watched to the end.

The position sequences are what mpv reports with keep-open, recorded off a
real player: a file that plays out runs into its end, while one whose stream
fails leaps there in a single report.
"""

import tempfile
import unittest
from pathlib import Path

from nab.history.database import HistoryDatabase
from nab.history.progress import PlaybackProgress
from nab.window import NabWindow

DURATION = 3108.855
RESUME = 912.829


def played(start: float, seconds: float, step: float = 0.04) -> list[float]:
    """The positions mpv reports while playing on from `start`."""
    return [start + step * n for n in range(1, int(seconds / step) + 1)]


def progress(*positions: float, start: float = 0.0) -> PlaybackProgress:
    tracker = PlaybackProgress(start=start)
    for index, position in enumerate(positions):
        tracker.report(position)
        if index == 0:
            # mpv sends the duration right behind a file's first position.
            tracker.duration = DURATION
    return tracker


class PlaybackProgressTests(unittest.TestCase):
    def test_nothing_is_known_before_mpv_reports(self):
        self.assertIsNone(PlaybackProgress(start=RESUME).position)

    def test_playback_is_followed(self):
        tracker = progress(RESUME, *played(RESUME, 30), start=RESUME)
        self.assertAlmostEqual(tracker.position, RESUME + 30, places=1)

    def test_a_failed_stream_keeps_the_resume_point(self):
        self.assertEqual(progress(RESUME, DURATION, start=RESUME).position, RESUME)
        # However often mpv repeats where it's parked.
        self.assertEqual(
            progress(RESUME, DURATION, DURATION, DURATION, start=RESUME).position, RESUME
        )

    def test_a_failure_on_a_fresh_file_starts_it_over(self):
        self.assertEqual(progress(0.0, DURATION).position, 0.0)

    def test_the_end_is_believed_once_playback_runs_into_it(self):
        tracker = progress(DURATION - 3, *played(DURATION - 3, 2.96), start=DURATION - 3)
        self.assertGreater(tracker.position, DURATION - 0.1)

    def test_seeking_ahead_and_watching_on_counts(self):
        # A skip to the last minutes, watched through to the end.
        tracker = progress(RESUME, 3000.0, *played(3000.0, DURATION - 3000.0), start=RESUME)
        self.assertGreater(tracker.position, DURATION - 0.1)

    def test_a_seek_ahead_is_saved_before_playback_resumes(self):
        self.assertEqual(progress(RESUME, 2000.0, start=RESUME).position, 2000.0)

    def test_coming_back_from_the_end_is_followed(self):
        tracker = progress(RESUME, DURATION, 1500.0, start=RESUME)
        self.assertEqual(tracker.position, 1500.0)

    def test_a_leap_from_a_leap_keeps_what_was_watched(self):
        # Skipped ahead, and the stream failed before playback got going.
        self.assertEqual(progress(RESUME, 2000.0, DURATION, start=RESUME).position, RESUME)

    def test_an_unknown_duration_has_no_end_to_distrust(self):
        tracker = PlaybackProgress()
        tracker.report(0.0)
        tracker.report(5000.0)
        self.assertEqual(tracker.position, 5000.0)
        self.assertFalse(tracker.played_out)

    def test_a_file_watched_to_its_end_played_out(self):
        tracker = progress(DURATION - 3, *played(DURATION - 3, 2.96), start=DURATION - 3)
        self.assertTrue(tracker.played_out)
        # mpv may say the file is over a moment before its last position.
        tracker = progress(DURATION - 3, *played(DURATION - 3, 2.5), start=DURATION - 3)
        self.assertTrue(tracker.played_out)
        tracker = progress(RESUME, 3000.0, *played(3000.0, DURATION - 3000.0), start=RESUME)
        self.assertTrue(tracker.played_out)

    def test_a_file_cut_short_did_not_play_out(self):
        self.assertFalse(PlaybackProgress(start=RESUME).played_out)
        self.assertFalse(progress(RESUME, *played(RESUME, 30), start=RESUME).played_out)
        # The stream gave out, and mpv leapt to the end to park there.
        self.assertFalse(progress(RESUME, DURATION, start=RESUME).played_out)
        # Nor does skipping to the end count as having watched to it.
        self.assertFalse(progress(RESUME, DURATION - 0.5, DURATION, start=RESUME).played_out)


class SavedPositionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = HistoryDatabase(Path(temporary.name) / "history.db")
        self.addCleanup(self.db._conn.close)
        self.entry_id = self.db.upsert_play(
            input="magnet:?xt=urn:btih:" + "a" * 40 + "#file=Probe.S03E01.mp4",
            source_type="magnet", title="Probe.S03E01.mp4", duration=None,
        )
        self.db.update_position(self.entry_id, RESUME, DURATION)
        self.window = NabWindow.__new__(NabWindow)
        self.window.history = self.db
        self.window._current_entry_id = self.entry_id

    def save(self, tracker: PlaybackProgress):
        self.window._progress = tracker
        self.window._save_position_now()
        return self.db.get(self.entry_id)

    def test_loading_leaves_the_resume_point_alone(self):
        entry = self.save(PlaybackProgress(start=RESUME))
        self.assertEqual(entry.last_position, RESUME)

    def test_a_failed_stream_stays_resumable(self):
        entry = self.save(progress(RESUME, DURATION, start=RESUME))
        self.assertEqual(entry.last_position, RESUME)
        self.assertFalse(entry.completed)
        self.assertTrue(entry.resumable)

    def test_playing_to_the_end_is_watched(self):
        entry = self.save(
            progress(DURATION - 3, *played(DURATION - 3, 2.96), start=DURATION - 3)
        )
        self.assertTrue(entry.completed)


if __name__ == "__main__":
    unittest.main()
