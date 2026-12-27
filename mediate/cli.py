"""CLI entry point: argument parsing, logging setup, worker pool."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from typing import Optional

from . import __version__, photoslap
from .capabilities import check_media_capabilities
from .ffmpegcmd import (
    DEFAULT_ENCODE_PRESET,
    DEFAULT_PHOTO_EFFORT,
    PHOTO_EFFORTS,
    X264_PRESETS,
)
from .converters import (
    CONVERTED,
    FAILED,
    PLANNED,
    REPAIRED,
    REMUXED,
    SKIPPED,
    Options,
    Outcome,
    intended_output,
    process_job,
    unique_output_path,
)
from .disposal import GRAVEYARD, HARD, TRASH, make_disposer
from .journal import RunJournal
from .photoslap import PhotoSlapLibrary
from .progress import CANCELLATION, LIVE_PROGRESS, ConversionCancelled
from .safety import DiskSpaceReservations, SafetyError
from .scanner import (
    JPEG_EXTS, find_live_photo_companions, find_partial_downloads, iter_media,
)
from .transaction import recover_transactions

log = logging.getLogger("mediate")

STATUS_MARKS = {
    CONVERTED: "[ok]",
    REPAIRED: "[fix]",
    REMUXED: "[ok]",
    SKIPPED: "[skip]",
    FAILED: "[FAIL]",
    PLANNED: "[dry]",
}


class ProgressStreamHandler(logging.StreamHandler):
    """Keep ordinary log records from overwriting live progress lines."""

    def emit(self, record) -> None:
        with LIVE_PROGRESS.logging_context():
            super().emit(record)


def _resolve_future(future: Future, job) -> Outcome:
    """Turn an unexpected worker exception into one failed outcome.

    Without this boundary, a single unusual file aborts result collection for
    the entire scan. Remaining files then appear to have been "missed" when
    the command is run again, even though their worker futures were submitted.
    """
    try:
        return future.result()
    except ConversionCancelled:
        return Outcome(SKIPPED, job.path, "cancelled; partial output removed, original kept")
    except Exception as exc:  # process one bad media file without aborting the scan
        log.debug("unexpected worker failure for %s", job.path, exc_info=True)
        return Outcome(
                FAILED, job.path, f"unexpected processing error: {exc}",
                reason="unexpected processing error",
            )


def _classify_concurrently(jobs, status_fn, workers):
    """Classify every job, in order, without probing them one at a time.

    An uncached classification is one ffprobe, and a first pass over a large
    library used to run them serially before the pool existed at all:
    measured at 78s for 3,000 MP4s against 15s on 8 threads. The probe cache
    locks its own reads and writes, so the status function is safe to share.
    """
    if len(jobs) < 2 or workers < 2:
        return [status_fn(job.path) for job in jobs]
    pool = ThreadPoolExecutor(max_workers=min(workers, len(jobs)))
    try:
        return list(pool.map(status_fn, (job.path for job in jobs)))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _filter_standardized_mp4(
    jobs, status_fn, standard_status, health_fn=None, workers=2, validate_health=False
):
    """Separate completed MP4 outputs, optionally full-decoding their health."""
    if health_fn is None:
        from .probe import video_health

        health_fn = video_health

    accepted_statuses = (
        set(standard_status)
        if isinstance(standard_status, (set, frozenset, tuple, list))
        else {standard_status}
    )
    mp4_jobs = [job for job in jobs if job.kind == "mp4"]
    statuses = _classify_concurrently(mp4_jobs, status_fn, workers)
    possible = [
        job for job, status in zip(mp4_jobs, statuses)
        if status in accepted_statuses
    ]
    healthy = {job.path for job in possible} if not validate_health else set()
    if possible and validate_health:
        log.info("validating integrity: %d standardized MP4 file(s)", len(possible))
        pool = ThreadPoolExecutor(max_workers=min(max(1, workers), len(possible)))
        futures = {pool.submit(health_fn, job.path): job for job in possible}
        interrupted = False
        try:
            for future in as_completed(futures):
                try:
                    if future.result().get("ok"):
                        healthy.add(futures[future].path)
                except Exception:
                    log.debug(
                        "health check failed for %s", futures[future].path, exc_info=True
                    )
        except KeyboardInterrupt:
            interrupted = True
            CANCELLATION.request()
            for future in futures:
                future.cancel()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            if interrupted:
                LIVE_PROGRESS.clear()
    return [job for job in jobs if job.path not in healthy], len(healthy)


def _filter_completed_conversions(jobs, completed_fn):
    """Drop retained sources whose exact validated output is still intact."""
    completed = {
        job.path: output
        for job in jobs
        if (output := completed_fn(job.path)) is not None
    }
    return [job for job in jobs if job.path not in completed], completed


def _filter_known_not_smaller(jobs, opts):
    """Drop files a previous run already converted and found no smaller."""
    from .converters import size_guard_settings
    from .probe import known_not_smaller

    def known(job) -> bool:
        # The verdict is recorded under the kind process_job converted as,
        # and a .gif only turns out to be a static photo inside classify_job.
        # Checking the scan kind alone never matched a static GIF's verdict,
        # so every such file was re-encoded on every run to be discarded.
        kinds = ("gif", "photo") if job.kind == "gif" else (job.kind,)
        return any(
            known_not_smaller(job.path, size_guard_settings(kind, opts, job.path))
            for kind in kinds
        )

    remaining = [job for job in jobs if not known(job)]
    return remaining, len(jobs) - len(remaining)


def _existing_mp4_health(path: Path) -> dict:
    """Optional deep health check, including Apple's own playback stack."""
    from .probe import video_health
    from .validators import verify_apple_playback

    health = video_health(path)
    if not health.get("ok"):
        return health
    apple_ok, reason = verify_apple_playback(path)
    return {"ok": apple_ok, "reason": "ok" if apple_ok else f"Apple playback: {reason}"}


def config_file_path() -> Path:
    override = os.environ.get("MEDIATE_CONFIG")
    if override:
        return Path(override)
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "mediate" / "config"


def load_config_args() -> list:
    """Default flags from the config file: one flag per line, # comments.
    They are prepended to the command line, so explicit arguments win where
    argparse takes the last value (note: a store_true flag from the config
    cannot be switched off per-run except with --no-config)."""
    path = config_file_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    args = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            args.extend(line.split(None, 1) if line.startswith("--") and " " in line else [line])
    return args


def parse_args(argv=None) -> argparse.Namespace:
    if argv is None:
        argv = sys.argv[1:]
    if "--no-config" not in argv:
        config_args = load_config_args()
        if config_args:
            argv = config_args + list(argv)
    parser = argparse.ArgumentParser(
        prog="mediate",
        description=(
            "Recursively standardize a media library: photos (JPEG/PNG/TIFF) to "
            "lossless WebP via cwebp, videos and GIF/WebP animations to "
            "h264/8-bit 4:2:0/AAC MP4 via ffmpeg. Originals are moved to the "
            "Trash only after the "
            "converted file passes a strict validation checklist."
        ),
    )
    parser.add_argument("directory", type=Path, help="target directory to scan recursively")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would happen without converting or deleting anything",
    )

    # argparse lists every flag in one block otherwise. At 25 options that
    # reads as a wall rather than a menu, and the safety overrides — the ones
    # that let mediate discard something — are the hardest to pick out.
    selection = parser.add_argument_group("what gets converted")
    selection.add_argument(
        "--reencode-hevc",
        action="store_true",
        help="re-encode HEVC MP4s to h264 (default: skip them — HEVC is smaller "
        "than h264 and plays natively on Apple devices)",
    )
    selection.add_argument(
        "--convert-heic",
        action="store_true",
        help="convert HEIC/HEIF photos to lossless WebP (macOS sips, or an "
        "FFmpeg build that reads HEIC stills elsewhere) "
        "(default: skip them; the lossless re-encode of an efficient lossy "
        "format usually grows the file, in which case the original is kept)",
    )
    selection.add_argument(
        "--convert-live-photos",
        action="store_true",
        help="convert .mov files even when a same-named still image sits next to "
        "them (default: skip such pairs, since converting the video half breaks "
        "Live Photo pairing in Apple Photos)",
    )
    selection.add_argument(
        "--skip-rejected",
        action="store_true",
        help="do not convert files marked as rejects in photo-slap (renaming "
        "still applies to them)",
    )
    selection.add_argument(
        "--output-format",
        choices=["webp", "avif"],
        default="webp",
        metavar="FORMAT",
        help="photo output format: webp (default, lossless via cwebp) or avif "
        "(lossless via avifenc — install with `brew install libavif`; "
        "note: lossless AVIF is often larger than lossless WebP for photos)",
    )
    selection.add_argument(
        "--jpeg-xl",
        action="store_true",
        help="repack JPEGs as JPEG XL instead of converting them to "
        "--output-format: typically ~20%% smaller, and the original JPEG can be "
        "rebuilt from it byte for byte, which mediate proves before disposing "
        "of it. Other photos still use --output-format. Needs `brew install "
        "jpeg-xl`; Apple apps open JPEG XL on macOS 14 and later",
    )

    speed = parser.add_argument_group("encoding speed")
    encoder = speed.add_mutually_exclusive_group()
    encoder.add_argument(
        "--encode-preset",
        choices=X264_PRESETS,
        default=DEFAULT_ENCODE_PRESET,
        metavar="PRESET",
        help=f"libx264 speed/efficiency preset (default: {DEFAULT_ENCODE_PRESET}). "
        "Slower presets spend more time for a smaller file — though on grainy "
        "footage at this quality level `slow` measured both slower and larger. "
        f"One of: {', '.join(X264_PRESETS)}",
    )
    encoder.add_argument(
        "--hardware",
        action="store_true",
        help="encode video with the platform hardware encoder (VideoToolbox on "
        "macOS): several times faster, but measurably lower quality for the "
        "same file size than libx264, so it is never the default. Outputs go "
        "through the same strict validation either way",
    )
    speed.add_argument(
        "--photo-effort",
        choices=PHOTO_EFFORTS,
        default=DEFAULT_PHOTO_EFFORT,
        metavar="LEVEL",
        help="how hard the still encoder works (default: "
        f"{DEFAULT_PHOTO_EFFORT}). Photos are always lossless, so this trades "
        "time against file size only, never quality: `fast` measured about "
        "30%% quicker for 3%% larger WebP, `max` about 4x slower for 1%% "
        "smaller. One of: " + ", ".join(PHOTO_EFFORTS),
    )

    overrides = parser.add_argument_group(
        "safety overrides",
        "Each one permits a conversion mediate would otherwise refuse.",
    )
    overrides.add_argument(
        "--allow-stream-removal",
        action="store_true",
        help="allow video conversion to discard streams MP4 standardisation cannot "
        "safely preserve; compatible text subtitles and JPEG/PNG cover streams "
        "are retained automatically",
    )
    overrides.add_argument(
        "--allow-video-downgrade",
        action="store_true",
        help="allow 8-bit h264 conversion of alpha, interlaced, variable/unusual-"
        "frame-rate, 12-bit, 4:2:2/4:4:4 or dynamic-HDR (Dolby Vision, HDR10+) "
        "video (default: warn and skip because picture semantics may change). "
        "10-bit and HLG/HDR10 sources need no flag: they are encoded as 10-bit "
        "HEVC, keeping their depth and colour signalling",
    )
    overrides.add_argument(
        "--validate-existing",
        action="store_true",
        help="fully decode already-standardized MP4 files and attempt repair when "
        "damage is found (default: trust their stream format and skip them)",
    )

    originals = parser.add_argument_group(
        "what happens to originals",
        "Originals are moved to the Trash after validation unless told otherwise.",
    )
    originals.add_argument(
        "--keep-originals",
        action="store_true",
        help="convert but never touch the original files",
    )
    originals.add_argument(
        "--allow-larger",
        action="store_true",
        help="keep a conversion even when it is larger than the original "
        "(default: discard it and keep the original — lossless WebP is usually "
        "bigger than a camera JPEG). The original is kept beside the larger "
        "output unless --dispose-larger is also given",
    )
    originals.add_argument(
        "--dispose-larger",
        action="store_true",
        help="with --allow-larger, also dispose of originals whose conversion "
        "came out larger (default: keep them beside the larger output)",
    )
    # The default since 0.19; still accepted so existing config files parse.
    originals.add_argument("--only-if-smaller", action="store_true", help=argparse.SUPPRESS)
    disposal = originals.add_mutually_exclusive_group()
    disposal.add_argument(
        "--graveyard",
        type=Path,
        default=None,
        metavar="DIR",
        help="move originals into DIR (mirroring the folder structure) instead of the Trash",
    )
    disposal.add_argument(
        "--hard-delete",
        action="store_true",
        help="permanently delete originals instead of moving them to the Trash",
    )

    renaming = parser.add_argument_group("renaming")
    renaming.add_argument(
        "--rename",
        action="store_true",
        help="after converting, standardize file names: cleanup with "
        "casing kept as typed, "
        "'(N)' -> '[N]' with gaps closed and zero-padding, GUID names replaced "
        "by the folder name + [guid]",
    )
    renaming.add_argument(
        "--rename-only",
        action="store_true",
        help="only standardize file names; no conversions",
    )
    renaming.add_argument(
        "--rename-folders",
        action="store_true",
        help="with --rename/--rename-only: also clean directory names",
    )
    renaming.add_argument(
        "--date-prefix",
        action="store_true",
        help="with --rename/--rename-only: prefix names with the capture date "
        "(YYYY-MM-DD, from EXIF via exiftool if installed, video metadata, or "
        "file modification time)",
    )
    renaming.add_argument(
        "--undo-renames",
        action="store_true",
        help="reverse the most recent rename batch recorded in the library's "
        ".mediate-renames.json, then exit",
    )
    renaming.add_argument(
        "--repair-marks",
        action="store_true",
        help="move photo-slap's favorites, tags, ratings and keep/reject marks back "
        "to files that mediate 0.26.0 or earlier renamed or converted, going by "
        "conversion.log, then exit; run it before anything else",
    )
    renaming.add_argument(
        "--plan-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="with --rename/--rename-only: write the proposed renames to PATH "
        "as editable JSON instead of applying them",
    )
    renaming.add_argument(
        "--apply-plan",
        type=Path,
        default=None,
        metavar="PATH",
        help="apply a (possibly hand-edited) plan written by --plan-file, then exit",
    )

    run = parser.add_argument_group("run control and output")
    run.add_argument(
        "--workers",
        type=_workers_arg,
        default="auto",
        metavar="N",
        help="concurrent conversions: an integer, or 'auto' to use the CPU count "
        "(default: auto — caps at 8 for video-heavy runs, uncapped for photos)",
    )
    run.add_argument(
        "--log-file",
        type=Path,
        default=None,
        metavar="PATH",
        help="detailed log file (default: conversion.log inside the target directory)",
    )
    run.add_argument(
        "--no-config",
        action="store_true",
        help="ignore the config file (~/.config/mediate/config)",
    )
    run.add_argument("--verbose", action="store_true", help="show debug output on the console")
    run.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    if args.dispose_larger and not args.allow_larger:
        # Without --allow-larger a larger output is discarded, so there is
        # never a larger conversion to dispose of an original for.
        parser.error("--dispose-larger only has an effect with --allow-larger")
    if args.repair_marks and (args.undo_renames or args.apply_plan):
        parser.error("--repair-marks cannot be combined with another rename mode")
    return args


def _workers_arg(value: str) -> str:
    """Validate --workers at parse time.

    A silent fallback here would hand the user a pool size they did not ask
    for, so argparse rejects anything that is neither 'auto' nor a positive
    integer.
    """
    if str(value).lower() == "auto":
        return "auto"
    try:
        if int(value) < 1:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a positive integer or 'auto', got {value!r}"
        ) from None
    return str(value)


def _resolve_workers(workers_arg: str, has_video: bool) -> int:
    """Resolve a validated --workers value to a concrete integer."""
    if str(workers_arg).lower() != "auto":
        try:
            n = int(workers_arg)
            if n < 1:
                raise ValueError
            return n
        except ValueError:
            return 2  # defensive: direct callers bypass argparse validation
    cpus = os.cpu_count() or 2
    # ffmpeg is already multithreaded; high worker counts mostly help photo-heavy
    # libraries. Cap video-heavy runs to avoid thrashing on concurrent encodes.
    return min(cpus, 8) if has_video else cpus


def setup_logging(log_path: Path, verbose: bool) -> None:
    """Attach the console and file handlers for one run.

    Handlers installed by a previous run in the same process are closed and
    removed first: otherwise a second main() call duplicates every line and
    keeps the earlier run's conversion.log open.
    """
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()
    log.setLevel(logging.DEBUG)

    LIVE_PROGRESS.configure(sys.stdout, enabled=True)
    console = ProgressStreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(console)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    log.addHandler(file_handler)


def refuse_while_photo_slap_is_open(library: PhotoSlapLibrary, dry_run: bool) -> Optional[int]:
    """Stop before renaming or converting files photo-slap holds marks for.

    It would write its own copy of them back, under the old names. Returns an
    exit code, or None to go on; a dry run changes nothing, so it only warns.
    """
    if not library.in_the_way():
        return None
    if dry_run:
        log.warning(
            "photo-slap is open and has favorites, tags or ratings in this library; "
            "quit it before the real run"
        )
        return None
    log.error(
        "photo-slap is open and has favorites, tags or ratings in this library. "
        "Quit it and run this again: open, it would undo mediate's updates to them"
    )
    return 2


def run_mark_repair(root: Path, log_path: Path, dry_run: bool) -> int:
    """`--repair-marks`: see markrepair.py."""
    from .markrepair import repair_marks

    # Asked without looking for marks in this library first: the ones to be
    # repaired may be under a name that no longer leads here.
    if photoslap.is_open():
        if not dry_run:
            log.error("photo-slap is open and would undo the repair. Quit it and run this again")
            return 2
        log.warning("photo-slap is open; quit it before the real run")
    report = repair_marks(root, log_path, dry_run)
    if not report.sidecars:
        log.info("marks: photo-slap has none for this folder")
        return 0
    log.info(
        "marks: %d %s, %d to check by hand, %d of files that are gone%s",
        report.moved,
        "would move" if dry_run else "moved",
        report.doubtful,
        report.gone + report.removed,
        " (dry run)" if dry_run else "",
    )
    return 1 if report.failed else 0


def recover_pending_transactions(
    root: Path, dry_run: bool, on_replaced=None
) -> Optional[int]:
    """Resolve interrupted conversions. Returns an exit code, or None to go on."""
    recovery = recover_transactions(root, dry_run=dry_run, on_replaced=on_replaced)
    for message in recovery.messages:
        level = logging.ERROR if message.startswith("unresolved") else logging.WARNING
        log.log(level, "transaction recovery: %s", message)
    if recovery.completed or recovery.rolled_back:
        qualifier = "would handle" if dry_run else "handled"
        log.warning(
            "transaction recovery: %s %d installed and %d incomplete conversion(s)",
            qualifier,
            recovery.completed,
            recovery.rolled_back,
        )
    if recovery.unresolved and not dry_run:
        log.error(
            "refusing new work while %d transaction(s) require manual recovery",
            recovery.unresolved,
        )
        return 2
    return None


def run_rename_shortcuts(
    root: Path, args: argparse.Namespace, library: PhotoSlapLibrary
) -> Optional[int]:
    """Handle the modes that finish without scanning for media."""
    if args.undo_renames:
        from .renamer import undo_last_batch

        marks = library.load()
        try:
            restored = undo_last_batch(root, args.dry_run, marks)
        finally:
            marks.save()
        log.info("names: %d rename(s) %srestored", restored, "would be " if args.dry_run else "")
        return 0

    if args.apply_plan:
        from .renamer import apply_renames, load_plan, record_batch

        try:
            plans = load_plan(root, args.apply_plan)
        except (OSError, ValueError, KeyError) as exc:
            print(f"error: cannot load plan {args.apply_plan}: {exc}", file=sys.stderr)
            return 2
        marks = library.load()
        try:
            renamed, skipped, applied = apply_renames(plans, root, args.dry_run, marks)
        finally:
            marks.save()
        if not args.dry_run:
            record_batch(root, applied, marks.saved)
        log.info(
            "plan applied: %d renamed, %d skipped%s",
            renamed, skipped, " (dry run)" if args.dry_run else " (undo with --undo-renames)",
        )
        return 0
    return None


def _excluded_dirs(args: argparse.Namespace) -> list:
    """Directories no walk may treat as library content: the graveyard.

    A --graveyard inside the library holds backups of originals. Scanned as
    media, they were converted and disposed of on the next run.
    """
    return [args.graveyard.expanduser()] if args.graveyard else []


def build_options(root: Path, args: argparse.Namespace):
    """Resolve the disposal policy into Options, or return an exit code."""
    mode = HARD if args.hard_delete else GRAVEYARD if args.graveyard else TRASH
    dispose, dispose_label = make_disposer(mode, root, args.graveyard)
    return Options(
        dry_run=args.dry_run,
        keep_originals=args.keep_originals,
        only_if_smaller=not args.allow_larger,
        dispose_larger=args.dispose_larger,
        reencode_hevc=args.reencode_hevc,
        convert_heic=args.convert_heic,
        allow_stream_removal=args.allow_stream_removal,
        allow_video_downgrade=args.allow_video_downgrade,
        validate_existing=args.validate_existing,
        output_format=args.output_format,
        jpeg_xl=args.jpeg_xl,
        encode_preset=args.encode_preset,
        hardware=args.hardware,
        photo_effort=args.photo_effort,
        dispose=dispose,
        dispose_label=dispose_label,
        transaction_root=root,
    ), dispose_label


def _claim_key(path: Path) -> str:
    return str(path).casefold()


def plan_jobs(
    jobs, output_format: str, convert_live_photos: bool, jpeg_xl: bool = False,
    left_out=(),
):
    """Resolve every skip and output name that must be settled before the pool.

    1. Live Photo pairs — converting either half breaks the pairing.
    2. Output collisions are assigned distinct GUID-suffixed names here, so
       concurrent workers can never target one path. Both would otherwise
       pass process_job's own final.exists() check and the second rename
       would clobber the first *after both originals were disposed*.

    `left_out` holds jobs that will not run but are still on disk: a video
    whose still is one of them is half of a Live Photo all the same.

    Returns (runnable jobs, planned skip outcomes).
    """
    companions = (
        {} if convert_live_photos else find_live_photo_companions([*jobs, *left_out])
    )
    # Both halves are protected: converting either breaks the
    # ContentIdentifier link Apple Photos uses to reunite them.
    protected = {}
    for mov, still in companions.items():
        protected[mov] = f"Live Photo video of {still.name} (--convert-live-photos to convert)"
        protected[still] = f"Live Photo still of {mov.name} (--convert-live-photos to convert)"
    live_photo_reason = "half of a Live Photo pair (--convert-live-photos to convert)"
    claimed = {}
    runnable = []
    planned_skips = []
    for job in jobs:
        if job.path in protected:
            planned_skips.append(
                Outcome(SKIPPED, job.path, protected[job.path], reason=live_photo_reason)
            )
            continue
        # The output format must match what process_job will actually produce:
        # a claimed name is stored on the job and used verbatim as the final
        # path, so computing it with the wrong extension would write (say)
        # AVIF bytes into a .webp name and stop real collisions being claimed.
        out = intended_output(job, output_format=output_format, jpeg_xl=jpeg_xl)
        # Claims are compared case-folded: on the default case-insensitive
        # APFS, A.png -> A.webp and a.jpg -> a.webp are one file, though the
        # two Paths compare unequal. (On a case-sensitive volume this only
        # costs a needlessly distinct name, never an overwrite.)
        if out != job.path and (_claim_key(out) in claimed or out.exists()):
            out = unique_output_path(out, claimed.values())
            job = replace(job, output=out)
        claimed[_claim_key(out)] = out
        runnable.append(job)
    return runnable, planned_skips


# Enough to show the long tail of a mixed library without burying the
# headline when a run finds something new in every directory.
MAX_REASON_LINES = 8


def _format_saved(bytes_saved: int) -> str:
    """Bytes as the largest unit that keeps the number readable."""
    megabytes = bytes_saved / (1024 * 1024)
    if abs(megabytes) >= 1024:
        return f"{megabytes / 1024:.1f} GB saved"
    return f"{megabytes:.1f} MB saved"


def _reason_lines(label: str, counts: "Counter[str]") -> list[str]:
    """One indented line per reason, most common first.

    The per-file records are in the log, but on a large library they scroll
    past by the thousand; the actionable part is which reasons account for
    the count and which flag would change them.
    """
    if not counts:
        return []
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    shown, hidden = ranked[:MAX_REASON_LINES], ranked[MAX_REASON_LINES:]
    width = max(len(f"{count}") for _reason, count in shown)
    lines = [f"  {label}:"]
    lines.extend(f"    {count:>{width}} x {reason}" for reason, count in shown)
    if hidden:
        lines.append(
            f"    {sum(count for _reason, count in hidden):>{width}} x "
            f"other ({len(hidden)} further reason(s); see the log)"
        )
    return lines


def summarize_run(
    tally: dict,
    bytes_saved: int,
    dry_run: bool,
    reasons: "dict[str, Counter[str]] | None" = None,
) -> str:
    """The closing summary: a headline, then why files were skipped/failed."""
    if dry_run:
        headline = (
            f"dry run complete: {tally[PLANNED]} would be converted, "
            f"{tally[SKIPPED]} skipped"
        )
        breakdown = (PLANNED, "planned"), (SKIPPED, "skipped")
    else:
        parts = []
        for status, label in (
            (CONVERTED, "converted"), (REMUXED, "remuxed"), (REPAIRED, "repaired"),
        ):
            if tally[status]:
                parts.append(f"{tally[status]} {label}")
        parts.append(f"{tally[SKIPPED]} skipped")
        parts.append(f"{tally[FAILED]} failed")
        parts.append(_format_saved(bytes_saved))
        headline = "done: " + ", ".join(parts)
        breakdown = (SKIPPED, "skipped"), (FAILED, "failed")
    if not reasons:
        return headline
    lines = [headline]
    for status, label in breakdown:
        lines.extend(_reason_lines(label, reasons.get(status, Counter())))
    return "\n".join(lines)


def require_macos() -> Optional[int]:
    """Refuse to run anywhere the pipeline's assumptions do not hold.

    mediate deletes originals, and the checks that make that safe are
    Apple's: AVFoundation playback validation, `sips` for HEIC stills,
    `setattrlist` for Finder's creation date, the per-volume `.Trashes`
    layout. Those used to have fallbacks for other platforms, which meant
    the destructive path ran with fewer guarantees than it was written
    for — and nothing tested them. Failing here is the honest alternative
    to pretending.
    """
    if sys.platform == "darwin":
        return None
    print(
        f"error: mediate is macOS-only (this is {sys.platform}). It relies on "
        "AVFoundation, sips, setattrlist and the macOS Trash layout to make "
        "deleting originals safe.",
        file=sys.stderr,
    )
    return 2


def main(argv=None) -> int:
    # Arguments are parsed first so --version and --help answer anywhere,
    # which packaging and the release job both rely on; parse_args reads the
    # config file and nothing else. The guard then runs before any work.
    args = parse_args(argv)
    unsupported = require_macos()
    if unsupported is not None:
        return unsupported
    CANCELLATION.reset()

    root = args.directory.expanduser().resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    log_path = args.log_file or (root / "conversion.log")
    setup_logging(log_path, args.verbose)

    if args.repair_marks:
        # Before crash recovery, which may rewrite the marks: the repair
        # goes by the date they were last saved.
        return run_mark_repair(root, log_path, args.dry_run)

    library = PhotoSlapLibrary(root)
    blocked = refuse_while_photo_slap_is_open(library, args.dry_run)
    if blocked is None:
        blocked = recover_pending_transactions(root, args.dry_run, library.recovered)
    if blocked is not None:
        return blocked

    shortcut = run_rename_shortcuts(root, args, library)
    if shortcut is not None:
        return shortcut

    built = build_options(root, args)
    if isinstance(built, int):
        return built
    opts, dispose_label = built
    opts = replace(opts, on_replaced=library.converted)

    if args.rename_only:
        code = run_rename_phase(root, args, library)
        report_partial_downloads(root, args)
        return code

    from .probe import (
        MP4_HEVC,
        MP4_STANDARD,
        completed_conversion_output,
        mp4_status,
    )
    from .probecache import load_probe_cache, save_probe_cache

    load_probe_cache()
    recognized = list(iter_media(root, exclude=_excluded_dirs(args)))
    # Before every other filter, so that no time goes into probing or, with
    # --validate-existing, decoding a file the user means to throw away.
    rejected_jobs = []
    if args.skip_rejected:
        rejected = library.rejected(job.path for job in recognized)
        rejected_jobs = [job for job in recognized if job.path in rejected]
        recognized = [job for job in recognized if job.path not in rejected]
    recognized, previously_converted = _filter_completed_conversions(
        recognized, completed_conversion_output
    )
    # Like completed conversions, these are settled, not pending: counting
    # them as candidates would re-encode each one only to discard it again.
    not_smaller_count = 0
    if opts.only_if_smaller:
        recognized, not_smaller_count = _filter_known_not_smaller(recognized, opts)
    has_video = any(job.kind in {"video", "mp4", "gif", "webp"} for job in recognized)
    has_photos = any(
        job.kind == "photo" or (job.kind == "heic" and args.convert_heic)
        for job in recognized
    )
    workers = _resolve_workers(args.workers, has_video=has_video)
    capability_report = check_media_capabilities(
        require_video=has_video,
        require_photos=has_photos,
        require_animated_webp=any(job.kind == "webp" for job in recognized),
        require_avif=has_photos and args.output_format == "avif",
        require_heic=args.convert_heic and any(job.kind == "heic" for job in recognized),
        require_hardware=args.hardware,
        require_jxl=args.jpeg_xl and any(
            job.kind == "photo" and job.path.suffix.lower() in JPEG_EXTS
            for job in recognized
        ),
    )
    for name, version in capability_report.versions.items():
        log.debug("toolchain: %s: %s", name, version)
    for warning in capability_report.warnings:
        log.warning("toolchain warning: %s", warning)
    if capability_report.errors:
        for error in capability_report.errors:
            log.error("toolchain error: %s", error)
        if not args.dry_run:
            return 2
        log.warning("dry run continuing despite toolchain errors; probe results may be incomplete")
    # Already-standardized MP4 outputs are recognized media, not unfinished
    # work. Filtering them before the headline count stops repeat runs over a
    # completed library from looking as though files were missed previously.
    try:
        jobs, standardized_count = _filter_standardized_mp4(
            recognized,
            mp4_status,
            {MP4_STANDARD} if args.reencode_hevc else {MP4_STANDARD, MP4_HEVC},
            health_fn=_existing_mp4_health,
            workers=workers,
            validate_health=args.validate_existing,
        )
    except KeyboardInterrupt:
        log.error("interrupted while checking existing MP4s; originals untouched")
        save_probe_cache()
        return 130
    # Preserve expensive integrity results even if a later conversion is
    # interrupted; newly produced outputs are saved again at the end.
    save_probe_cache()
    run_mode = " (dry run)" if args.dry_run else ""
    log.info("scanning %s%s: %d candidate file(s), log: %s", root, run_mode, len(jobs), log_path)
    if standardized_count:
        log.info("already standardized: %d MP4 file(s)", standardized_count)
    if rejected_jobs:
        log.info("rejected in photo-slap, not converted: %d file(s)", len(rejected_jobs))
        for job in rejected_jobs:
            log.debug("  %s", job.path.relative_to(root))
    if previously_converted:
        log.info(
            "already converted with originals retained: %d unchanged source file(s)",
            len(previously_converted),
        )
    if not_smaller_count:
        log.info(
            "kept as they are: %d file(s) whose conversion was not smaller "
            "(--allow-larger to convert them anyway)",
            not_smaller_count,
        )
    if not args.keep_originals and not args.dry_run:
        log.info("originals: %s after validation", dispose_label)
    if not jobs:
        log.info("nothing to convert")
        save_probe_cache()
        code = run_rename_phase(root, args, library) if args.rename else 0
        report_partial_downloads(root, args)
        return code

    runnable, planned_skips = plan_jobs(
        jobs,
        output_format=args.output_format,
        convert_live_photos=args.convert_live_photos,
        jpeg_xl=args.jpeg_xl,
        left_out=rejected_jobs,
    )

    journal = RunJournal(root, enabled=not args.dry_run)
    runnable, resumed_count = journal.prepare(runnable)
    if resumed_count:
        log.info("resume journal: prioritizing %d interrupted/unfinished file(s)", resumed_count)

    space_reservations = DiskSpaceReservations()

    def process_journaled(job):
        # Opened since the run began. Only the files it has marks for wait.
        if not args.dry_run and library.holds(job.path):
            return Outcome(
                SKIPPED, job.path,
                "marked in photo-slap, which is open; quit it and run again",
            )
        journal.mark(job, "running")
        try:
            source_size = job.path.stat().st_size
            with space_reservations.acquire(
                job.path.parent,
                source_size,
                cancelled=CANCELLATION.requested,
            ):
                outcome = process_job(job, opts)
        except ConversionCancelled:
            journal.mark(job, "interrupted", "cancelled; original kept")
            raise
        except (OSError, SafetyError) as exc:
            outcome = Outcome(
                FAILED, job.path, f"filesystem safety check failed: {exc}",
                reason="filesystem safety check failed",
            )
        except Exception as exc:
            journal.mark(job, "failed", f"unexpected processing error: {exc}")
            raise
        journal.mark(job, outcome.status, outcome.detail)
        return outcome

    tally = {
        CONVERTED: 0,
        REMUXED: 0,
        REPAIRED: 0,
        SKIPPED: 0,
        FAILED: 0,
        PLANNED: 0,
    }
    bytes_saved = 0
    reasons: dict[str, Counter[str]] = {status: Counter() for status in tally}

    def record(outcome) -> None:
        tally[outcome.status] += 1
        reasons[outcome.status][outcome.reason or outcome.detail] += 1

    for outcome in planned_skips:
        record(outcome)
        log.info("%-6s %s %s", STATUS_MARKS[outcome.status], outcome.path.relative_to(root), outcome.detail)
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {pool.submit(process_journaled, job): job for job in runnable}
    interrupted = False
    try:
        for future in as_completed(futures):
            outcome = _resolve_future(future, futures[future])
            record(outcome)
            bytes_saved += outcome.bytes_saved
            rel = outcome.path.relative_to(root)
            level = logging.ERROR if outcome.status == FAILED else logging.INFO
            log.log(level, "%-6s %s %s", STATUS_MARKS[outcome.status], rel, outcome.detail)
    except KeyboardInterrupt:
        interrupted = True
        CANCELLATION.request()
        for future in futures:
            future.cancel()
        log.error("interrupted; conversions already validated are kept, others untouched")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        LIVE_PROGRESS.clear()
    if interrupted:
        journal.finish(interrupted=True)
        save_probe_cache()
        return 130
    journal.finish(interrupted=False)

    log.info("%s", summarize_run(tally, bytes_saved, args.dry_run, reasons))
    save_probe_cache()
    rename_code = 0
    if args.rename:
        # Rename runs after conversion so freshly produced .webp/.mp4 files
        # get their names standardized in the same pass.
        rename_code = run_rename_phase(root, args, library)
    report_partial_downloads(root, args)
    return 1 if tally[FAILED] else rename_code


# Enough to recognise what stalled without a dead queue filling the screen.
MAX_PARTIALS_SHOWN = 20


def report_partial_downloads(root: Path, args: argparse.Namespace) -> None:
    """List unfinished downloads, which are otherwise passed over silently."""
    partials = find_partial_downloads(root, exclude=_excluded_dirs(args))
    if not partials:
        return
    log.info("unfinished downloads, left alone: %d", len(partials))
    for path in partials[:MAX_PARTIALS_SHOWN]:
        log.info("  %s", path.relative_to(root))
    for path in partials[MAX_PARTIALS_SHOWN:]:
        log.debug("  %s", path.relative_to(root))
    if len(partials) > MAX_PARTIALS_SHOWN:
        log.info("  … and %d more", len(partials) - MAX_PARTIALS_SHOWN)


def run_rename_phase(root: Path, args: argparse.Namespace, library: PhotoSlapLibrary) -> int:
    from .renamer import apply_renames, plan_folder_renames, plan_renames, record_batch, write_plan

    dry_run = args.dry_run
    excluded = _excluded_dirs(args)
    plans = plan_renames(root, date_prefix=args.date_prefix, exclude=excluded)
    folder_plans = (
        plan_folder_renames(root, exclude=excluded) if args.rename_folders else []
    )
    if args.plan_file:
        # Files before folders: the same order apply uses, so an edited plan
        # replayed via --apply-plan keeps paths valid.
        write_plan(root, plans + folder_plans, args.plan_file)
        log.info(
            "names: plan with %d rename(s) written to %s — review/edit, then run "
            "mediate %s --apply-plan %s",
            len(plans) + len(folder_plans), args.plan_file, root, args.plan_file,
        )
        return 0
    if not plans and not folder_plans:
        log.info("names: nothing to rename")
        return 0
    if not dry_run:
        # Asked again: this may follow hours of conversion.
        blocked = refuse_while_photo_slap_is_open(library, dry_run)
        if blocked is not None:
            return blocked
    marks = library.load()
    try:
        renamed, skipped, applied = apply_renames(plans, root, dry_run, marks)
        # Folders move only after every file rename has resolved, so file plan
        # paths stay valid; the manifest keeps that order for a correct undo.
        f_renamed, f_skipped, f_applied = apply_renames(folder_plans, root, dry_run, marks)
    finally:
        marks.save()
    if not dry_run:
        record_batch(root, applied + f_applied, marks.saved)
    if dry_run:
        log.info("names: %d file(s) and %d folder(s) would be renamed", renamed, f_renamed)
    else:
        log.info(
            "names: %d file(s) and %d folder(s) renamed, %d skipped (undo with --undo-renames)",
            renamed, f_renamed, skipped + f_skipped,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
