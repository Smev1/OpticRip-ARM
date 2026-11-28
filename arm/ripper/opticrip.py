#!/usr/bin/env python3
"""Rip discs with the vendored OpticRip engine.

OpticRip replaces the ``makemkvcon`` wrapper: the engine runs inside the ARM
process, so titles and progress arrive as Python objects instead of robot-mode
stdout lines.  The progress log keeps the same PRGV/PRGC/BINF grammar because
the web UI parses it (see :mod:`arm.ui.json_api`).

Reference: ``opticrip/README.md`` and ``opticrip/opticrip/engine.py``.
"""

import logging
import os
import re
import sys
import time
from pathlib import Path

import arm.config.config as cfg
from arm.models.job import JobState
from arm.ripper import utils
from arm.ripper.utils import notify
from arm.ui import db

# OpticRip is vendored at the repository root; import it from there instead of
# requiring an install so a checkout and the Docker image behave the same.
OPTICRIP_PATH = Path(__file__).resolve().parents[2] / "opticrip"
if str(OPTICRIP_PATH) not in sys.path:
    sys.path.insert(0, str(OPTICRIP_PATH))

from opticrip import messages  # noqa: E402
from opticrip.engine import Engine  # noqa: E402
from opticrip.profiles import builtin_default  # noqa: E402
from opticrip.robot import NullWriter  # noqa: E402
from opticrip.settings import Settings  # noqa: E402

SOURCE = "OpticRip"
"""Used as input argument for put_track"""

PROGRESS_MAX = 65536
"""OpticRip's progress maximum; the web UI expects this value."""

MANUAL_WAIT_MINUTES = 30
"""How long manual mode waits for the user to tick tracks"""

DECRYPT_ENV = ("OPTICRIP_DVDCSS", "OPTICRIP_LIBAACS", "OPTICRIP_LIBBDPLUS", "OPTICRIP_AACS_KEYDB")
"""arm.yaml keys passed to OpticRip; empty values mean the system libraries."""


class OpticRipError(RuntimeError):
    """Raised when OpticRip cannot open, save or back up the disc."""


class ProgressLog:
    """Write PRGV/PRGC lines into the log the web UI polls.

    ``arm.ui.json_api`` matches ``PRGV:(\\d{3,}),(\\d+),(\\d{3,})``, so the
    values are zero padded to five digits (OpticRip reports 0 on the first
    update, which would not match an unpadded line).
    """

    def __init__(self, job):
        logfile = Path(job.config.LOGPATH) / "progress" / f"{job.job_id:d}.log"
        logfile.parent.mkdir(parents=True, exist_ok=True)
        logfile.write_text("", encoding="utf-8")
        self.path = logfile
        self.batch_path = Path(f"{logfile}.batchinfo")
        self.batch_path.unlink(missing_ok=True)
        self.handle = logfile.open("a", encoding="utf-8")

    def progress(self, current, total):
        self._write(f"PRGV:{current:05d},{total:05d},{PROGRESS_MAX}")

    def stage(self, index, total, name):
        """Announce a new title and start its ETA measurement."""
        self._write(f'PRGC:{index},0,"{name}"')
        line = f"BINF:{int(time.time()):10d},{index},{total},0000"
        existing = self.batch_path.read_text(encoding="utf-8") if self.batch_path.exists() else ""
        with self.batch_path.open("a", encoding="utf-8") as batch:
            batch.write(("\n" if existing else "") + line)

    def _write(self, line):
        self.handle.write(line + "\n")
        self.handle.flush()

    def close(self):
        self.handle.close()


def rip(job):
    """
    Rip Blu-rays/DVDs with OpticRip

    Parameters:
        job: arm.models.job.Job
    Returns:
        str: path to ripped files.
    """
    logging.info(f"Starting OpticRip rip. Method is {job.config.RIPMETHOD}")
    mount_disc(job)
    rawpath = setup_rawpath(job)
    progress = ProgressLog(job)
    engine = build_engine(progress)
    try:
        job.status = JobState.VIDEO_INFO.value
        db.session.commit()
        result = engine.open_source(f"dev:{job.devpath}", min_length=int(job.config.MINLENGTH))
        if result.disc is None:
            raise OpticRipError(f"OpticRip could not open disc in {job.devpath}")
        job.status = JobState.VIDEO_RIPPING.value
        db.session.commit()
        disc = result.disc
        select_all_tracks(disc)
        logging.info(f"OpticRip found {disc.title_count} titles on '{disc.label}'")
        utils.database_updater({"no_of_titles": disc.title_count}, job)
        if disc.uhd:
            raise OpticRipError("OpticRip does not rip UHD Blu-ray (AACS 2.x) discs")
        store_tracks(job, disc)
        if job.config.RIPMETHOD in ("backup", "backup_dvd") and job.disctype == "bluray":
            backup(engine, rawpath, disc)
        else:
            save(engine, job, rawpath, disc, progress)
    finally:
        engine.close_source()
        progress.close()
    job.eject()
    logging.info(f"Exiting OpticRip processing with return value of: {rawpath}")
    return rawpath


def mount_disc(job):
    """Mount the disc before ripping.

    OpticRip's Linux backend opens the disc through its mount point, but
    :func:`arm.ripper.identify.identify` unmounts it once identification is done.
    """
    from arm.ripper import identify as identify_module
    if not identify_module.check_mount(job):
        logging.warning("OpticRip needs the disc mounted, but ARM could not mount it. The rip will likely fail")


def build_engine(progress):
    """Build an engine whose progress and messages land in ARM's log."""
    os.environ.setdefault("OPTICRIP_DATA_DIR", str(Path.home() / ".opticrip"))
    for key in DECRYPT_ENV:
        value = str(cfg.arm_config.get(key) or "").strip()
        if value:
            os.environ[key] = value
    engine = Engine(NullWriter(), settings=Settings(), profile=builtin_default())
    engine.on_progress = progress.progress
    engine.event_sink = log_event
    return engine


def log_event(event):
    """Forward OpticRip's messages and failures into ARM's log."""
    kind = event.get("event")
    if kind == "message":
        # OpticRip explains refusals (copy protection, missing streams) only through these messages
        flags = int(event.get("flags", 0) or 0)
        if flags & messages.ERROR:
            level = logging.ERROR
        elif flags & (messages.DEBUG | messages.HIDDEN):
            level = logging.DEBUG
        else:
            level = logging.INFO
        logging.log(level, f"OpticRip: {event.get('text')}")
    elif kind == "failure":
        logging.error(f"OpticRip failed while {event.get('stage')}: "
                      f"{event.get('headline')}. {event.get('problem')} {event.get('advice')}")


FPS = re.compile(r"\d+(?:\.\d+)?")
"""ARM stores fps as a plain number, but OpticRip reports '29.97 (30000/1001)'."""


def frame_rate(stream) -> str:
    """The first video stream's frame rate as ARM stores it, or "0.0" when it has none."""
    match = FPS.search(str(getattr(stream, "fps", "") or ""))
    return match.group(0) if match else "0.0"


def select_all_tracks(disc):
    """Tick every audio, subtitle and video track OpticRip found on each title.

    OpticRip's stock rule (``-sel:all,+sel:(favlang|nolang|single),
    -sel:(havemulti|havecore)``) expects a preferred language to be configured: with
    none set it selects nothing, and ``havemulti`` then drops the 5.1 track as well,
    so a DVD is ripped with no audio at all. ARM keeps every track, like MakeMKV's
    ``-all``, so tick whatever the title declares. Streams the staged clip does not
    actually carry are still dropped before the mux.
    """
    audio = subtitles = 0
    for title in disc.titles:
        for stream in title.streams:
            stream.selected = True
        audio += len(title.audio_streams())
        subtitles += len(title.subtitle_streams())
    logging.info(f"OpticRip: ripping every track: {audio} audio and {subtitles} subtitle "
                 f"track(s) across {disc.title_count} title(s)")


def store_tracks(job, disc):
    """Store one Track row per title, using the first video stream's metadata."""
    for title in disc.titles:
        video = title.video_streams()
        stream = video[0] if video else None
        utils.put_track(
            job,
            title.index,
            int(title.duration),
            stream.aspect if stream else "",
            frame_rate(stream),
            False,
            SOURCE,
            title.output_name,
            title.chapter_count,
            title.size_bytes,
        )


def save(engine, job, rawpath, disc, progress):
    """Choose titles the way ARM expects, then save them."""
    mode = utils.get_drive_mode(job.devpath)
    logging.info(f"Job running in {mode} mode")
    if job.config.MAINFEATURE:
        logging.info("Trying to find mainfeature (sorting by chapters desc, filesize desc, track_number asc)")
        titles = [mainfeature(disc)]
    elif mode == "manual":
        job.status = JobState.VIDEO_WAITING.value
        db.session.commit()
        if not manual_wait(job):
            notify(job, "ARM is Sad - Job Abandoned",
                   "You left me alone in the cold and dark, I forgot who I was. "
                   "Your job has been abandoned.")
            raise OpticRipError("Manual mode: Timed out waiting for user input")
        job.status = JobState.VIDEO_RIPPING.value
        db.session.commit()
        titles = selected_titles(job, disc)
    else:
        titles = auto_titles(job, disc)
    if not titles:
        raise OpticRipError("OpticRip: no titles selected to rip")
    save_titles(engine, job, rawpath, titles, progress)


def mainfeature(disc):
    """The title ARM treats as the main feature."""
    return max(disc.titles, key=lambda title: (title.chapter_count, title.size_bytes, -title.index))


def auto_titles(job, disc):
    """Apply ARM's minimum/maximum length filter to the disc's titles."""
    minimum = int(job.config.MINLENGTH)
    maximum = int(job.config.MAXLENGTH)
    tracks = track_map(job)
    chosen = []
    changed = False
    for title in disc.titles:
        length = int(title.duration)
        keep = minimum <= length <= maximum
        if length < minimum:
            logging.info(f"Title #{title.index} of {disc.title_count}. Length ({length}) "
                         f"is less than minimum length ({minimum}).  Skipping")
        elif length > maximum:
            logging.info(f"Title #{title.index} of {disc.title_count}. Length ({length}) "
                         f"is greater than maximum length ({maximum}).  Skipping")
        if keep:
            chosen.append(title)
        if title.index in tracks and tracks[title.index].process != keep:
            tracks[title.index].process = keep
            changed = True
    if changed:
        db.session.commit()
    return chosen


def selected_titles(job, disc):
    """Manual mode: honour the tracks the user ticked in the UI."""
    tracks = track_map(job)
    return [title for title in disc.titles
            if title.index in tracks and tracks[title.index].process]


def save_titles(engine, job, rawpath, titles, progress):
    """Save each title, keeping Track filenames in step with the real output."""
    saved = 0
    total = len(titles)
    tracks = track_map(job)
    for number, title in enumerate(titles, 1):
        progress.stage(number, total, f"Saving title {number} of {total}")
        logging.info(f"Processing title {number} of {total}. Length is {int(title.duration)} seconds.")
        output = engine.save_title(title, rawpath, title_number=number, title_total=total)
        if output is None:
            logging.error(f"OpticRip failed to save title #{title.index}")
            continue
        saved += 1
        if title.index in tracks:
            tracks[title.index].filename = output.name
    if saved:
        db.session.commit()
    if saved == 0:
        raise OpticRipError("OpticRip did not save any titles")
    if saved < total:
        logging.warning(f"OpticRip saved {saved} of {total} selected titles")


def backup(engine, rawpath, disc):
    """Copy the whole Blu-ray, decrypted, with the drive's OpticRip slot."""
    logging.info(f"Backing up disc with OpticRip (slot {disc.drive_index})")
    success, code = engine.backup(f"disc:{disc.drive_index}", rawpath, decrypt=True)
    if not success:
        raise OpticRipError(f"OpticRip backup failed with code {code}")


def track_map(job):
    """Track rows keyed by title number, so a rip never queries per title."""
    return {track.track_number: track for track in job.tracks}


def setup_rawpath(job):
    """
    Checks if we need to create path and does so if needed

    Parameters:
        job: arm.models.job.Job
    Returns:
        str: modified path
    """
    raw_path = os.path.join(str(job.config.RAW_PATH), str(job.title))
    logging.info(f"Destination is {raw_path}")
    if not os.path.exists(raw_path):
        try:
            os.makedirs(raw_path)
        except OSError:
            err = f"Couldn't create the base file path: {raw_path}. Probably a permissions error"
            logging.error(err)
    else:
        logging.info(f"{raw_path} exists.  Adding timestamp.")
        raw_path = os.path.join(str(job.config.RAW_PATH), f"{job.title}_{job.stage}")
        logging.info(f"raw_path is {raw_path}")
        try:
            os.makedirs(raw_path)
        except OSError:
            err = f"Couldn't create the base file path: {raw_path}. Probably a permissions error"
            raise OSError(err) from OSError
    return raw_path


def manual_wait(job) -> bool:
    """
    Pause execution to allow for user interaction and monitor job readiness.

    This function initiates a manual wait mode for a specified job, notifying the user
    to configure job parameters within a set time limit. The function sends periodic
    reminders and checks the job's readiness state. If the job is set to `manual_start`
    before the timeout, it exits early; otherwise, it continues until time expires.

    Parameters:
        job (Job): An instance of the job to monitor, which includes attributes
                   such as `job_id` and `manual_start` indicating job readiness.

    Returns:
        bool: `True` if the user sets the job to ready (`manual_start` is enabled)
              within the wait time, otherwise `False`.

    Notes:
        - The function checks in one minute intervals for state changes
        - A reminder is sent every 5 minutes.
        - A final notification is sent when one minute is left, warning of potential
          cancellation.
    """
    user_ready = False

    title = "Manual Mode Activated!"
    message = f"ARM has taken it's hands off the wheels. You have {MANUAL_WAIT_MINUTES} minutes to set the job."
    notify(job, title, message)

    # Wait for the user to set the files and then start
    title = "Waiting for input on job!"
    for i in range(MANUAL_WAIT_MINUTES, 0, -1):
        # Wait for a minute
        time.sleep(60)

        # Refresh job data
        db.session.refresh(job)
        logging.debug(f"Wait time logging: [{i}] mins - Ready: [{job.manual_start}]")

        # Check the job state (true once ready)
        if job.manual_start:
            user_ready = True
            title = "The Wait is Over"
            message = "Thanks for not forgetting me, I am now processing your job."
            notify(job, title, message)
            break
        else:
            # If nothing has happened, remind the user every 5 minutes
            if i % 5 == 0 and i != MANUAL_WAIT_MINUTES:
                body = f"Don't forget me, I need your help to continue doing ARM things!. You have {i} minutes."
                notify(job, title, body)

            if i == 1:
                body = "ARM is about to cancel this job!!! You have less than 1 minute left!"
                notify(job, title, body)

    return user_ready
