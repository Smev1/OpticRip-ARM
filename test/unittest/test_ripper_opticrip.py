"""arm/ripper/opticrip.py: title mapping, progress grammar and backup slot.

A fake Engine replaces OpticRip, so the tests need no disc or drive.
"""

import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from arm.ripper import opticrip  # noqa: E402

# Same expressions arm/ui/json_api.py uses to read the progress log.
PRGV = re.compile(r"PRGV:(\d{3,}),(\d+),(\d{3,})")
PRGC = re.compile(r'PRGC:(\d+),(\d+),"([\w -]{2,})"')
BINF = re.compile(r"BINF:(\d{10}),(\d+),(\d+),(\d+)")


def make_title(index, duration=600, chapters=1, size=1000, aspect="16:9", fps="23.976"):
    streams = [] if aspect is None else [SimpleNamespace(aspect=aspect, fps=fps)]
    return SimpleNamespace(
        index=index,
        duration=duration,
        chapter_count=chapters,
        size_bytes=size,
        output_name=f"title_t{index:02d}.mkv",
        video_streams=lambda: streams,
    )


def make_job(logpath, tracks=(), minimum="120", maximum="3600"):
    return SimpleNamespace(
        job_id=42,
        title="Movie",
        config=SimpleNamespace(LOGPATH=logpath, MINLENGTH=minimum, MAXLENGTH=maximum),
        tracks=list(tracks),
    )


class FakeEngine:
    """The Engine surface the adapter actually calls."""

    def __init__(self, backup_result=(True, 0)):
        self.saves = []
        self.backups = []
        self.backup_result = backup_result

    def save_title(self, title, destination, title_number=1, title_total=1):
        self.saves.append((title.index, str(destination), title_number, title_total))
        return Path(destination) / title.output_name

    def backup(self, spec, destination, decrypt=None):
        self.backups.append((spec, str(destination), decrypt))
        return self.backup_result


class TrackMappingTests(unittest.TestCase):
    def test_store_tracks_uses_the_title_index_and_first_video_stream(self):
        disc = SimpleNamespace(titles=[
            make_title(0, duration=600, chapters=5, size=1234),
            make_title(1, duration=60, chapters=1, size=99, aspect=None),
        ])
        with mock.patch.object(opticrip.utils, "put_track") as put_track:
            opticrip.store_tracks(make_job(tempfile.gettempdir()), disc)
        calls = [call.args for call in put_track.call_args_list]
        self.assertEqual([c[1] for c in calls], [0, 1])
        self.assertEqual([c[2] for c in calls], [600, 60])
        self.assertEqual([(c[3], c[4]) for c in calls], [("16:9", "23.976"), ("", "0.0")])
        self.assertEqual([c[6] for c in calls], ["OpticRip", "OpticRip"])
        self.assertEqual([c[7] for c in calls], ["title_t00.mkv", "title_t01.mkv"])
        self.assertEqual([c[8] for c in calls], [5, 1])
        self.assertEqual([c[9] for c in calls], [1234, 99])

    def test_dvd_frame_rate_loses_the_rational(self):
        disc = SimpleNamespace(titles=[make_title(0, fps="29.97 (30000/1001)")])
        with mock.patch.object(opticrip.utils, "put_track") as put_track:
            opticrip.store_tracks(make_job(tempfile.gettempdir()), disc)
        self.assertEqual(put_track.call_args.args[4], "29.97")

    def test_save_titles_records_the_real_output_name_on_its_track(self):
        tracks = [SimpleNamespace(track_number=0, filename=""), SimpleNamespace(track_number=1, filename="old.mkv")]
        engine = FakeEngine()
        progress = mock.Mock()
        with mock.patch.object(opticrip.db, "session"):
            opticrip.save_titles(engine, make_job(tempfile.gettempdir(), tracks), "/raw", [make_title(1)], progress)
        self.assertEqual(engine.saves, [(1, "/raw", 1, 1)])
        self.assertEqual(tracks[1].filename, "title_t01.mkv")
        self.assertEqual(tracks[0].filename, "")
        progress.stage.assert_called_once_with(1, 1, "Saving title 1 of 1")


class SelectAllTracksTests(unittest.TestCase):
    def test_every_declared_track_is_ripped(self):
        video = SimpleNamespace(kind="video", selected=True)
        audio = SimpleNamespace(kind="audio", selected=False)
        subtitle = SimpleNamespace(kind="subtitle", selected=False)
        title = SimpleNamespace(
            index=0,
            streams=[video, audio, subtitle],
            audio_streams=lambda: [audio],
            subtitle_streams=lambda: [subtitle],
        )
        disc = SimpleNamespace(title_count=1, titles=[title])
        with self.assertLogs(level="INFO") as logs:
            opticrip.select_all_tracks(disc)
        self.assertTrue(all(stream.selected for stream in title.streams))
        self.assertEqual(logs.records[0].getMessage(),
                         "OpticRip: ripping every track: 1 audio and 1 subtitle track(s) across 1 title(s)")


class EventLoggingTests(unittest.TestCase):
    def test_engine_messages_keep_their_severity(self):
        with self.assertLogs(level="DEBUG") as logs:
            opticrip.log_event({"event": "message", "id": 9020, "flags": 16777216,
                                "text": "Media is copy protected"})
            opticrip.log_event({"event": "message", "id": 1005, "flags": 0, "text": "started"})
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records], [
            ("ERROR", "OpticRip: Media is copy protected"),
            ("INFO", "OpticRip: started"),
        ])


class ProgressLogTests(unittest.TestCase):
    def test_progress_and_stage_lines_match_the_web_ui_grammar(self):
        with tempfile.TemporaryDirectory() as tmp:
            logfile = Path(tmp) / "progress" / "42.log"
            logfile.parent.mkdir()
            logfile.write_text("PRGV:99999,99999,65536\n", encoding="utf-8")
            progress = opticrip.ProgressLog(make_job(tmp))
            progress.progress(0, opticrip.PROGRESS_MAX)
            progress.stage(2, 3, "Saving title 2 of 3")
            progress.close()
            lines = Path(progress.path).read_text().splitlines()
            batch = Path(progress.batch_path).read_text()

        self.assertTrue(PRGV.fullmatch(lines[0]), lines[0])
        self.assertEqual(PRGV.fullmatch(lines[0]).groups(), ("00000", "65536", "65536"))
        self.assertTrue(PRGC.fullmatch(lines[1]), lines[1])
        self.assertEqual(PRGC.fullmatch(lines[1]).groups(), ("2", "0", "Saving title 2 of 3"))
        # the log is truncated on open, so a restart cannot replay stale lines
        self.assertEqual(len(lines), 2)
        self.assertTrue(BINF.fullmatch(batch), batch)


class TitleSelectionTests(unittest.TestCase):
    def test_auto_titles_keeps_only_titles_inside_min_and_max_length(self):
        disc = SimpleNamespace(title_count=3, titles=[
            make_title(0, duration=60),
            make_title(1, duration=600),
            make_title(2, duration=4000),
        ])
        rows = [SimpleNamespace(track_number=i, process=False) for i in range(3)]
        with mock.patch.object(opticrip.db, "session"):
            chosen = opticrip.auto_titles(make_job(tempfile.gettempdir(), rows), disc)
        self.assertEqual([title.index for title in chosen], [1])
        self.assertEqual([row.process for row in rows], [False, True, False])

    def test_mainfeature_prefers_chapters_then_size_then_lowest_index(self):
        disc = SimpleNamespace(titles=[
            make_title(0, chapters=12, size=100),
            make_title(1, chapters=12, size=500),
            make_title(2, chapters=3, size=9999),
        ])
        self.assertEqual(opticrip.mainfeature(disc).index, 1)
        tied = SimpleNamespace(titles=[make_title(0, chapters=12, size=500), make_title(3, chapters=12, size=500)])
        self.assertEqual(opticrip.mainfeature(tied).index, 0)


class BackupTests(unittest.TestCase):
    def test_backup_uses_the_disc_drive_slot(self):
        engine = FakeEngine()
        opticrip.backup(engine, "/raw", SimpleNamespace(drive_index=3))
        self.assertEqual(engine.backups, [("disc:3", "/raw", True)])

    def test_failed_backup_raises(self):
        engine = FakeEngine(backup_result=(False, 11))
        with self.assertRaises(opticrip.OpticRipError):
            opticrip.backup(engine, "/raw", SimpleNamespace(drive_index=0))


if __name__ == "__main__":
    unittest.main()
