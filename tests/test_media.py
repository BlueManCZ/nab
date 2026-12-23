"""File metadata must stay distinct from release-name claims and display settings."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nab.history.database import HistoryDatabase
from nab.media import from_filename, from_mpv, group_quality, quality_tag, summary


def _capture(window, player):
    """Run a capture with its hand-off to the main loop delivered inline."""
    from nab.window import NabWindow
    window._save_media_info = lambda *args: NabWindow._save_media_info(window, *args)
    with patch('nab.window.GLib.idle_add', lambda func, *args: func(*args)):
        NabWindow._capture_media_info(window, player)


def _local(path):
    """A file on disk, as the window holds it once resolved."""
    from nab.resolver.source import ResolvedSource, SourceType
    return ResolvedSource(SourceType.LOCAL_FILE, path, Path(path).name, None, path)


class MediaTests(unittest.TestCase):
    def test_season_quality_is_not_repeated_when_playback_confirms_filename(self):
        files = [(f'Show.S01E{n:02d}.2160p.HEVC.10bit.mkv', None) for n in range(1, 14)]
        files[5] = (files[5][0], {'resolution': '3840 × 2160', 'video_codec': 'HEVC',
                                 'bit_depth': '10-bit', 'dynamic_range': 'SDR'})
        quality, differences = group_quality(files)
        self.assertEqual(quality, '2160p · HEVC · 10-bit')
        self.assertEqual(differences, [''] * 13)

    def test_quality_tag_names_the_tier_not_the_dimensions(self):
        self.assertEqual(quality_tag('Movie.2160p.HDR10.HEVC.mkv', None), '4K HDR')
        self.assertEqual(quality_tag('Movie.1080p.x264.mkv', None), '1080p')
        self.assertEqual(quality_tag('Movie.mkv', None), '')
        # Playback wins over the release name, and a cropped frame keeps its tier.
        measured = {'resolution': '3840 × 1600', 'dynamic_range': 'Dolby Vision'}
        self.assertEqual(quality_tag('Movie.1080p.mkv', measured), '4K HDR')
        cropped = {'resolution': '1916 × 796', 'dynamic_range': 'SDR'}
        self.assertEqual(quality_tag('Movie.mkv', cropped), '1080p')
        self.assertEqual(quality_tag('Movie.mkv', {'resolution': '720 × 576'}), 'SD')

    def test_season_quality_marks_only_real_exceptions(self):
        quality, differences = group_quality([
            ('Show.S01E01.2160p.HEVC.10bit.mkv', None),
            ('Show.S01E02.2160p.HEVC.10bit.mkv', None),
            ('Show.S01E03.1080p.x264.10bit.mkv', None),
            ('Show.S01E04.mkv', None),
        ])
        self.assertEqual(quality, '2160p · HEVC · 10-bit')
        self.assertEqual(differences, ['', '', '1080p · H.264', ''])

    def test_season_quality_uses_actual_properties_when_tags_disagree(self):
        quality, differences = group_quality([
            ('Show.S01E01.2160p.HEVC.10bit.mkv', None),
            ('Show.S01E02.2160p.HEVC.10bit.mkv', None),
            ('Show.S01E03.2160p.HEVC.10bit.mkv', {'resolution': '1920 × 1080',
                                              'video_codec': 'H.264', 'bit_depth': '8-bit'}),
        ])
        self.assertEqual(quality, '2160p · HEVC · 10-bit')
        self.assertEqual(differences, ['', '', '1080p · H.264 · 8-bit'])

    def test_quality_group_handles_empty_and_mixed_groups(self):
        self.assertEqual(group_quality([]), ('', []))
        quality, differences = group_quality([
            ('Show.S01E01.1080p.x264.mkv', None),
            ('Show.S01E02.2160p.HEVC.mkv', None),
        ])
        self.assertEqual(quality, '')
        self.assertEqual(differences, ['1080p · H.264', '2160p · HEVC'])

    def test_filename_hints_do_not_invent_tracks_or_sdr(self):
        info = from_filename('Movie.2024_2160p_HEVC_HDR10+_10bit.mkv')
        self.assertEqual(info, dict(resolution='2160p', video_codec='HEVC',
                                   dynamic_range='HDR10+', bit_depth='10-bit', container='MKV'))
        self.assertNotIn('dynamic_range', from_filename('Movie.1080p.mkv'))
        self.assertNotIn('audio', info)
        self.assertEqual(from_filename('Movie.mkv'), {'container': 'MKV'})

    def test_source_video_and_every_audio_track(self):
        info = from_mpv(
            {'w': 3840, 'h': 1608, 'pixelformat': 'cuda', 'hw-pixelformat': 'p010le',
             'gamma': 'pq', 'primaries': 'bt.2020'},
            [{'type': 'video', 'codec': 'hevc', 'selected': True, 'demux-fps': 23.976},
             {'type': 'audio', 'lang': 'eng', 'codec': 'eac3', 'demux-channels': '5.1',
              'demux-samplerate': 48000},
             {'type': 'audio', 'lang': 'ces', 'codec': 'aac', 'demux-channel-count': 2,
              'title': 'Commentary'},
             {'type': 'sub', 'lang': 'eng', 'codec': 'subrip'}],
            'matroska')
        self.assertEqual(info['resolution'], '3840 × 1608')
        self.assertEqual(info['bit_depth'], '10-bit')
        self.assertEqual(info['dynamic_range'], 'HDR (PQ)')
        self.assertEqual(info['frame_rate'], '23.976 fps')
        self.assertEqual(len(info['audio']), 2)
        self.assertIn('English · Dolby Digital Plus · 5.1 · 48 kHz', info['audio'])
        self.assertIn('Commentary', info['audio'][1])
        self.assertEqual(len(info['subtitles']), 1)

    def test_component_depth_is_not_average_bpp(self):
        info = from_mpv({'pixelformat': 'yuv420p', 'average-bpp': 12}, [], '')
        self.assertEqual(info['bit_depth'], '8-bit')
        self.assertNotIn('dynamic_range', info)
        info = from_mpv({'pixelformat': 'unknown', 'average-bpp': 30}, [], '')
        self.assertNotIn('bit_depth', info)

    def test_hdr_is_not_inferred_from_primaries_or_ten_bit(self):
        info = from_mpv({'primaries': 'bt.2020', 'pixelformat': 'yuv420p10le'}, [], '')
        self.assertNotIn('dynamic_range', info)
        self.assertEqual(info['bit_depth'], '10-bit')
        info = from_mpv({'gamma': 'hlg'}, [], '')
        self.assertEqual(info['dynamic_range'], 'HDR (HLG)')

    def test_selected_video_ignores_album_art(self):
        info = from_mpv({}, [{'type': 'video', 'codec': 'mjpeg', 'albumart': True},
                             {'type': 'video', 'codec': 'h264', 'selected': True}], '')
        self.assertEqual(info['video_codec'], 'H.264')
        self.assertEqual(summary(info), 'H.264')

    def test_existing_database_gets_metadata_without_losing_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.db'
            db = HistoryDatabase(path)
            entry = db.upsert_play(input='movie.mkv', title='Movie', source_type='local_file', duration=90)
            db.update_position(entry, 20, 90)
            db._conn.execute('DROP TABLE history_media')
            db._conn.close()
            db = HistoryDatabase(path)
            details = {'resolution': '1920 × 1080', 'audio': ['English · AAC']}
            self.assertTrue(db.update_media_info(entry, details))
            self.assertFalse(db.update_media_info(entry, details))
            db._conn.close()
            db = HistoryDatabase(path)
            self.assertEqual(db.get(entry).media_info, details)
            self.assertEqual(db.get(entry).last_position, 20)
            self.assertEqual(db.list_recent()[0].media_info, details)
            self.assertEqual(db.entries_of(['local_file'])[0].media_info, details)
            db._conn.close()

    def test_capture_rejects_stale_player_and_file(self):
        from nab.window import NabWindow
        player = Mock()
        window = SimpleNamespace(player=player, _current_source=_local('new.mkv'),
                                 _current_entry_id=1, history=Mock())
        _capture(window, Mock())
        player.command.assert_not_called()
        player.command.return_value = 'old.mkv'
        _capture(window, player)
        window.history.update_media_info.assert_not_called()

    def test_capture_knows_a_torrent_by_its_playlist_entry(self):
        from nab.playlist import source_entry
        from nab.resolver.source import ResolvedSource, SourceType
        source = ResolvedSource(
            SourceType.MAGNET, 'http://127.0.0.1:4000/Probe.S01E01.mkv', 'Probe.S01E01.mkv',
            None, 'magnet:?xt=urn:btih:' + 'a' * 40 + '#file=Probe.S01E01.mkv',
        )
        values = {'path': source.playable_url, 'track-list': [{'type': 'audio', 'codec': 'aac'}],
                  'video-dec-params': {}, 'file-format': 'mkv'}
        player = Mock()
        player.command.side_effect = lambda _command, name: values[name]
        window = SimpleNamespace(player=player, _current_source=source, _current_entry_id=1,
                                 history=Mock(), history_sidebar=Mock(), library=Mock())
        # mpv's path is the entry it was given, not the address the entry opened.
        _capture(window, player)
        window.history.update_media_info.assert_not_called()
        values['path'] = source_entry(source)
        _capture(window, player)
        window.history.update_media_info.assert_called_once()

    def test_capture_is_dropped_when_playback_moved_on_before_saving(self):
        from nab.window import NabWindow
        player = Mock()
        window = SimpleNamespace(player=player, _current_entry_id=2, history=Mock())
        NabWindow._save_media_info(window, player, 1, {'resolution': '1920 × 1080'})
        NabWindow._save_media_info(window, Mock(), 2, {'resolution': '1920 × 1080'})
        window.history.update_media_info.assert_not_called()

    def test_details_control_opens_without_starting_playback(self):
        import gi
        gi.require_version('Gtk', '4.0')
        from gi.repository import Gtk
        from nab.media_widgets import details_button, media_description
        info = from_filename('Movie.1080p.x264.mkv')
        button = details_button('Movie.1080p.x264.mkv', info)
        window = Gtk.Window(child=button)
        window.present()
        button.popup()
        self.assertIsNotNone(button.get_popover())
        self.assertIn('From filename', media_description('Movie.1080p.mkv', None))
        self.assertNotIn('From filename', media_description('Movie.2160p.HDR.mkv', info))
        button.popdown()
        window.close()

    def test_capture_waits_for_decoding_and_refreshes_only_changed_metadata(self):
        from nab.window import NabWindow
        values = {'path': 'movie.mkv', 'track-list': [{'type': 'video', 'codec': 'hevc'}],
                  'video-dec-params': {}, 'file-format': 'mkv'}
        player = Mock()
        player.command.side_effect = lambda _command, name: values[name]
        window = SimpleNamespace(player=player, _current_source=_local('movie.mkv'),
                                 _current_entry_id=1, history=Mock(), history_sidebar=Mock(), library=Mock())
        _capture(window, player)
        window.history.update_media_info.assert_not_called()
        values['video-dec-params'] = {'w': 1920, 'h': 1080, 'pixelformat': 'yuv420p10', 'gamma': 'pq'}
        window.history.update_media_info.return_value = True
        _capture(window, player)
        self.assertEqual(window.history.update_media_info.call_args.args[1]['dynamic_range'], 'HDR (PQ)')
        window.library.refresh.assert_called_once()
        window.history.update_media_info.return_value = False
        _capture(window, player)
        window.library.refresh.assert_called_once()


if __name__ == '__main__':
    unittest.main()
