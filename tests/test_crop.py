"""Black bars are cropped, and never any of the picture."""

import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from nab import crop
from nab.crop import (
    Area,
    BarCropper,
    Video,
    _Watch,
    choose_crop,
    picture_area,
    probe,
    sample_times,
)
from nab.player import Player, PlayerError
from nab.resolver.source import ResolvedSource, SourceType

UHD = Video(Path("probe.mkv"), 3840, 2160, 3600.0)
FULL = Area(0, 0, 3840, 2160)
WIDE = Area(0, 120, 3840, 2040)
DARK = Area(1406, 120, 2294, 1546)


def local(path: Path | str) -> ResolvedSource:
    return ResolvedSource(SourceType.LOCAL_FILE, str(path), Path(path).name, None, str(path))


class ChooseCropTests(unittest.TestCase):
    def test_bars_every_sample_has_are_cropped(self):
        self.assertEqual(str(choose_crop(UHD, [WIDE] * 3)), "3840x1920+0+120")

    def test_dark_scenes_do_not_narrow_it(self):
        self.assertEqual(choose_crop(UHD, [DARK, WIDE, WIDE, DARK, WIDE]), WIDE)

    def test_one_taller_scene_is_enough_to_keep_its_picture(self):
        self.assertIsNone(choose_crop(UHD, [WIDE] * 50 + [FULL]))
        taller = Area(0, 60, 3840, 2100)
        self.assertEqual(choose_crop(UHD, [WIDE] * 50 + [taller]), taller)

    def test_samples_that_disagree_settle_nothing(self):
        self.assertIsNone(choose_crop(UHD, []))
        self.assertIsNone(choose_crop(UHD, [DARK, WIDE, WIDE]))

    def test_slivers_and_misreadings_are_left(self):
        self.assertIsNone(choose_crop(UHD, [Area(0, 8, 3840, 2152)] * 5))
        self.assertIsNone(choose_crop(UHD, [DARK] * 5))

    def test_the_crop_keeps_to_even_pixels_without_losing_any(self):
        self.assertEqual(
            choose_crop(UHD, [Area(481, 121, 3359, 2039)] * 3), Area(480, 120, 3360, 2040)
        )


class SampleTimesTests(unittest.TestCase):
    def test_the_first_few_are_spread_over_the_file(self):
        times = sample_times(3600)
        self.assertEqual(len(times), len(set(times)))
        self.assertGreater(max(times[:8]) - min(times[:8]), 3600 * 0.6)
        self.assertGreater(min(times), 0)
        self.assertLess(max(times), 3600)

    def test_their_number_has_bounds(self):
        self.assertLessEqual(len(sample_times(10 * 3600)), 120)
        self.assertGreaterEqual(len(sample_times(5)), 3)


class _FakePlayer:
    """mpv, as far as options local to the file being played go."""

    def __init__(self, path: str, video_crop: str = "") -> None:
        self.path = path
        self.configured = self.video_crop = video_crop
        self.sets: list[str] = []

    def command(self, _name, prop):
        return {"path": self.path, "video-crop": self.video_crop}[prop]

    def set_property(self, name, value):
        assert name == "file-local-options/video-crop"
        if not self.path:
            raise PlayerError("no file")
        self.video_crop = value
        self.sets.append(value)

    def open(self, path: str) -> None:
        self.path, self.video_crop = path, self.configured


class WatchTests(unittest.TestCase):
    def watch(self, player: _FakePlayer) -> _Watch:
        return _Watch(player, local("/a.mkv"))

    def test_the_crop_waits_for_its_own_file(self):
        player = _FakePlayer("/other.mkv")
        watch = self.watch(player)
        watch._decide(UHD, [WIDE] * 3)
        self.assertEqual(player.sets, [])
        player.open("/a.mkv")
        watch.reopened()
        self.assertEqual(player.video_crop, "3840x1920+0+120")

    def test_a_crop_set_while_loading_is_still_recognised_as_nabs(self):
        player = _FakePlayer("/a.mkv")
        watch = self.watch(player)
        watch._decide(UHD, [WIDE] * 3)
        watch.reopened()
        watch._decide(UHD, [WIDE] * 3 + [FULL])
        self.assertEqual(player.sets, ["3840x1920+0+120", ""])

    def test_it_returns_when_the_file_is_opened_again(self):
        player = _FakePlayer("/a.mkv")
        watch = self.watch(player)
        watch._decide(UHD, [WIDE] * 3)
        player.open("/a.mkv")
        watch.reopened()
        self.assertEqual(player.video_crop, "3840x1920+0+120")

    def test_the_users_own_crop_is_left_alone(self):
        player = _FakePlayer("/a.mkv", video_crop="100x100+0+0")
        self.watch(player)._decide(UHD, [WIDE] * 3)
        self.assertEqual(player.sets, [])

    def test_a_crop_the_user_took_off_stays_off(self):
        player = _FakePlayer("/a.mkv")
        watch = self.watch(player)
        watch._decide(UHD, [WIDE] * 3)
        player.video_crop = ""
        watch._decide(UHD, [WIDE] * 3 + [Area(0, 60, 3840, 2100)])
        self.assertEqual(player.video_crop, "")

    def test_a_stopped_watch_says_nothing_more(self):
        player = _FakePlayer("/a.mkv")
        watch = self.watch(player)
        watch.stop()
        watch._decide(UHD, [WIDE] * 3)
        watch.reopened()
        self.assertEqual(player.sets, [])

    def test_a_download_is_only_read_where_it_has_landed(self):
        landed_up_to = 0.4
        read: list[float] = []

        def look(_video, when):
            read.append(when)
            return WIDE

        with tempfile.NamedTemporaryFile() as file:
            file.truncate(1_000_000)
            source = ResolvedSource(SourceType.MAGNET, "", "a", None, "magnet:?a#file=a.mkv")
            player = _FakePlayer("nab://torrent/a.mkv")
            watch = _Watch(player, source)
            # Later passes come after the rest has arrived.
            passes: list[int] = []

            def wait(_delay):
                nonlocal landed_up_to
                passes.append(len(read))
                self.assertEqual(player.video_crop, "3840x1920+0+120")
                self.assertLess(max(read), 0.4 * UHD.duration)
                landed_up_to = 1.0
                return False

            with patch.object(crop, "video_path", return_value=Path(file.name)), \
                    patch.object(crop, "probe", return_value=UHD), \
                    patch.object(crop, "picture_area", look), \
                    patch.object(crop, "_landed", return_value=(
                        lambda _start, end: end <= landed_up_to * 1_000_000)), \
                    patch.object(watch._stopped, "wait", wait):
                watch._sample()
        self.assertEqual(len(passes), 1)
        self.assertEqual(sorted(read), sorted(sample_times(UHD.duration)))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is needed")
class RealVideoTests(unittest.TestCase):
    """The readings, taken from encoded files."""

    LENGTH = 6

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        cls.barred = cls.encode("barred.mkv", "drawbox=y=0:h=20:t=fill:c=black,drawbox=y=160:h=20:t=fill:c=black")
        cls.mixed = cls.encode("mixed.mkv", (
            "drawbox=y=0:h=20:t=fill:c=black:enable='lt(t,4)',"
            "drawbox=y=160:h=20:t=fill:c=black:enable='lt(t,4)'"
        ))

    @classmethod
    def encode(cls, name: str, filters: str) -> Path:
        path = cls.directory / name
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
            f"testsrc=size=320x180:rate=10:duration={cls.LENGTH},format=yuv420p,{filters}",
            "-g", "5", str(path),
        ], check=True, capture_output=True, timeout=30)
        return path

    def test_the_picture_is_found_between_the_bars(self):
        video = probe(self.barred)
        self.assertEqual((video.width, video.height), (320, 180))
        self.assertAlmostEqual(video.duration, self.LENGTH, delta=0.5)
        self.assertTrue(picture_area(video, 3).matches(Area(0, 20, 320, 160)))

    def test_what_cannot_be_read_gives_no_answer(self):
        broken = self.directory / "broken.mkv"
        broken.write_bytes(bytes(100_000))
        self.assertIsNone(probe(broken))
        self.assertIsNone(picture_area(Video(broken, 320, 180, 6), 3))

    @unittest.skipUnless(shutil.which("mpv"), "mpv is needed")
    def test_mpv_crops_only_files_with_bars_throughout(self):
        from python_mpv_jsonipc import MPV

        player = Player.__new__(Player)
        player._disconnect_cb = None
        player._disconnected = threading.Event()
        player._mpv = MPV(
            start_mpv=True, ipc_socket=str(self.directory / "mpv.sock"),
            quit_callback=player._on_quit, config=False, vo="null", ao="null", keep_open="always",
        )
        self.addCleanup(player.close)
        cropper = BarCropper(True)
        self.addCleanup(cropper.stop)
        player.on_event("file-loaded", lambda _data: cropper.on_file_loaded())

        def read() -> str:
            return player.command("get_property", "video-crop") or ""

        def wait_for(wanted: bool) -> None:
            deadline = time.monotonic() + 10
            while bool(read()) != wanted:
                if time.monotonic() > deadline:
                    self.fail(f"video-crop stayed {read()!r}")
                time.sleep(0.02)

        def play(path: Path) -> None:
            player.loadfile(str(path))
            cropper.follow(player, local(path))

        play(self.barred)
        wait_for(True)
        self.assertRegex(read(), r"^320x1[34]\d\+0\+(18|20)$")
        cropper.configure(False)
        wait_for(False)
        cropper.configure(True)
        wait_for(True)

        done = threading.Event()
        sample = _Watch._sample

        def sampled(watch):
            sample(watch)
            done.set()

        with patch.object(_Watch, "_sample", sampled):
            play(self.mixed)
            self.assertTrue(done.wait(10))
        wait_for(False)


if __name__ == "__main__":
    unittest.main()
