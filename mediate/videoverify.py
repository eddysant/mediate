"""What a converted video must still prove about the source it replaces.

An encode is free to change every byte of the picture; what it is not free
to change is the *inventory*. This module holds the checks that compare a
finished MP4 against the source it is about to replace — duration, every
audio track's identity and sync, subtitles, cover art, chapters and the
picture's own format — and that is the whole reason an original can be
disposed of at all.

`verify_video_streams` is the single entry point: it establishes the one
fact every other check assumes (exactly one picture stream on each side),
then dispatches to the named per-concern checks below. They are deliberately
lazy and ordered, so a rejected conversion never pays for probing the rest
of itself.

Split out of `validators.py`, which keeps the format-agnostic checklist
(exit code, existence, size, decode health, Apple playback) and the photo
metadata checks.
"""

from __future__ import annotations

import logging
from fractions import Fraction
from pathlib import Path
from typing import Tuple

from .inventory import (
    COLOR_FIELDS,
    DYNAMIC_RANGE_SIDE_DATA_MARKERS,
    audio_stream_label,
    inventory_streams,
    is_commentary_stream,
    preservable_artwork_streams,
    preservable_subtitle_streams,
    primary_video_streams,
    video_inventory,
)
from .probe import (
    STANDARD_H264_PIXEL_FORMATS,
    decoded_duration,
    decoded_stream_starts,
    media_duration,
    packet_stream_durations,
)

log = logging.getLogger("mediate")


# Whole-file durations tolerate a second; a single audio track is held to a
# quarter of that. A rescue must use the tolerance of the check it overrides,
# or it silently admits drift the check just rejected.
FILE_DURATION_FLOOR = 1.0
TRACK_DURATION_FLOOR = 0.25


def _durations_agree(
    src_dur: float, out_dur: float, floor: float = FILE_DURATION_FLOOR
) -> bool:
    return abs(src_dur - out_dur) <= max(floor, src_dur * 0.02)


def verify_video_duration(src: Path, output: Path) -> Tuple[bool, str]:
    """A structurally valid MP4 can still be truncated. If both durations are
    readable they must agree within 1s (or 2% for long videos).

    When the output is *longer* than the source claims, the source's declared
    duration is the suspect value: a conversion cannot invent content, but a
    container can understate its own length. Concatenated MPEG program
    streams do exactly that — joined VOB parts restart their timestamps, so
    ffprobe reports only the final segment. Re-measure the source by decoding
    before rejecting a conversion that may well be correct. The expensive
    decode runs only on this failing path, and only in that one direction, so
    a genuinely truncated output is still caught by the cheap comparison.
    """
    src_dur = media_duration(src)
    out_dur = media_duration(output)
    if src_dur is None or out_dur is None:
        return True, "ok"
    if _durations_agree(src_dur, out_dur):
        return True, "ok"
    if out_dur > src_dur:
        measured = decoded_duration(src)
        if measured is not None and _durations_agree(measured, out_dur):
            log.warning(
                "       %s: container declares %.1fs but decodes to %.1fs; "
                "trusting the decoded length",
                src.name, src_dur, measured,
            )
            return True, "ok"
    return False, f"duration mismatch: source {src_dur:.1f}s vs output {out_dur:.1f}s"


def _normalised_rotation(value):
    if value is None:
        return None
    return float(value) % 360


def _normalised_color(field: str, value):
    if field != "color_range":
        return value
    # H.264's unspecified range decodes as limited/TV range. Encoders commonly
    # omit that default even when the source declared it explicitly.
    if value in (None, "unknown", "tv", "mpeg", "limited"):
        return "limited"
    if value in ("pc", "jpeg", "full"):
        return "full"
    return value


def _stream_identity(stream: dict, ignored_dispositions=()) -> dict:
    """Metadata whose loss can change the meaning or selection of a track."""
    tags = stream.get("tags", {})
    title = audio_stream_label(stream)
    if not title and is_commentary_stream(stream):
        title = "Commentary"
    language = tags.get("language")
    if language in (None, "", "und"):
        language = None
    meaningful_dispositions = (
        "dub",
        "original",
        "forced",
        "hearing_impaired",
        "visual_impaired",
        "descriptions",
    )
    return {
        "language": language,
        "title": title,
        "commentary": is_commentary_stream(stream),
        "disposition": {
            name: stream.get("disposition", {}).get(name, 0)
            for name in meaningful_dispositions
            if name not in ignored_dispositions
        },
    }


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rate(value):
    try:
        rate = Fraction(str(value))
        return float(rate) if rate.denominator else None
    except (ValueError, ZeroDivisionError):
        return None


def _normalised_layout(value):
    if value in (None, "", "unknown"):
        return None
    val = str(value).lower().replace(" ", "")
    if val.startswith("5.1"):
        return "5.1"
    return val


def _av_offset_tolerance(video: dict) -> float:
    """Allow codec/container rounding up to roughly one low-rate frame.

    Legacy containers such as ASF quantise stream starts differently across
    FFmpeg versions. A frame-aware bound avoids false failures while still
    rejecting sync shifts large enough to be perceptible.
    """
    frame_rate = _rate(video.get("avg_frame_rate"))
    if not frame_rate or frame_rate <= 0:
        return 0.05
    return max(0.05, min(0.15, 1.5 / frame_rate))


def _subtitle_identity(stream: dict) -> dict:
    tags = stream.get("tags", {})
    title = tags.get("title") or tags.get("name") or tags.get("handler_name")
    if str(title or "").lower().replace(" ", "") in {
        "subtitlehandler", "texthandler", "subtitlemediahandler"
    }:
        title = None
    return {
        "language": None if tags.get("language") in (None, "", "und") else tags.get("language"),
        "title": title,
        "forced": bool(stream.get("disposition", {}).get("forced")),
    }


def _recover_damaged_source_duration(
    src: Path, output: Path, source, target, source_video, target_video, reason: str
) -> Tuple[bool, str]:
    """Accept a duration mismatch when packet spans prove nothing was lost.

    A damaged container can declare a length its own packets do not support.
    If every paired stream's readable span survived intact, the conversion
    recovered all there was to recover.
    """
    source_packets = packet_stream_durations(src)
    target_packets = packet_stream_durations(output)
    paired_streams = [
        *zip(source_video, target_video),
        *zip(inventory_streams(source, "audio"), inventory_streams(target, "audio")),
    ]
    recovered = []
    for before, after in paired_streams:
        before_duration = source_packets.get(str(before.get("index")))
        after_duration = target_packets.get(str(after.get("index")))
        if before_duration is None or after_duration is None:
            return False, reason
        if abs(before_duration - after_duration) > max(1.0, before_duration * 0.02):
            return False, reason
        recovered.append(before_duration)
    if not recovered:
        return False, reason
    duration_note = (
        f"recovered all {max(recovered):.1f}s of readable media; "
        f"the damaged source header claimed {media_duration(src):.1f}s"
    )
    return True, duration_note


def _verify_audio_tracks(
    src: Path, output: Path, source, target, source_video, target_video,
    allow_stream_removal: bool,
) -> Tuple[bool, str]:
    """Every audio track's identity, duration, layout, profile and A/V sync."""
    source_audio = inventory_streams(source, "audio")
    target_audio = inventory_streams(target, "audio")
    if len(source_audio) != len(target_audio):
        return False, (
            f"audio track count changed: source {len(source_audio)}, "
            f"output {len(target_audio)}"
        )
    source_defaults = [
        index for index, stream in enumerate(source_audio)
        if stream.get("disposition", {}).get("default")
    ]
    target_defaults = [
        index for index, stream in enumerate(target_audio)
        if stream.get("disposition", {}).get("default")
    ]
    # MP4 muxers assign the first audio track as default when the source has
    # no default at all. That adds a deterministic selection without changing
    # track content; an explicit source default must remain on the same track.
    allowed_target_defaults = source_defaults if source_defaults else ([] if not source_audio else [0])
    if target_defaults not in (source_defaults, allowed_target_defaults):
        return False, (
            f"default audio selection changed: source {source_defaults}, "
            f"output {target_defaults}"
        )
    decoded_starts = None
    # A container that understates its own length understates its per-track
    # durations too, so the same decoded measurement settles both. Resolved
    # at most once, and only when a track would otherwise fail.
    measured_source: Optional[float] = None
    source_measured = False

    def source_understates(output_seconds: float) -> bool:
        nonlocal measured_source, source_measured
        if not source_measured:
            measured_source = decoded_duration(src)
            source_measured = True
        return measured_source is not None and _durations_agree(
            measured_source, output_seconds, floor=TRACK_DURATION_FLOOR
        )

    for index, (before, after) in enumerate(zip(source_audio, target_audio), 1):
        if after.get("codec_name") != "aac":
            return False, f"audio track {index} output codec is not AAC"
        ignored_dispositions = ("original",) if allow_stream_removal else ()
        if _stream_identity(before, ignored_dispositions) != _stream_identity(
            after, ignored_dispositions
        ):
            return False, f"audio track {index} language/title/disposition metadata changed"
        before_duration = before.get("duration")
        after_duration = after.get("duration")
        if before_duration is not None:
            try:
                before_seconds = float(before_duration)
                after_seconds = float(after_duration)
            except (TypeError, ValueError):
                return False, f"audio track {index} duration could not be verified"
            if not _durations_agree(
                before_seconds, after_seconds, floor=TRACK_DURATION_FLOOR
            ):
                if not (
                    after_seconds > before_seconds
                    and source_understates(after_seconds)
                ):
                    return False, (
                        f"audio track {index} duration changed: source "
                        f"{before_seconds:.2f}s, output {after_seconds:.2f}s"
                    )
        for field, label in (("channels", "channel count"), ("sample_rate", "sample rate")):
            before_value = before.get(field)
            after_value = after.get(field)
            if before_value is not None and str(before_value) != str(after_value):
                return False, (
                    f"audio track {index} {label} changed: "
                    f"source {before_value} vs output {after_value}"
                )
        before_layout = _normalised_layout(before.get("channel_layout"))
        after_layout = _normalised_layout(after.get("channel_layout"))
        # FFmpeg 8's AAC-in-MP4 probe can omit the textual layout even though
        # the AAC channel configuration and verified channel count are intact.
        # A reported, different layout still fails closed.
        if (
            before_layout is not None
            and after_layout is not None
            and before_layout != after_layout
        ):
            return False, (
                f"audio track {index} channel layout changed: "
                f"source {before.get('channel_layout')} vs output {after.get('channel_layout')}"
            )
        if before.get("codec_name") == after.get("codec_name"):
            before_profile = before.get("profile")
            after_profile = after.get("profile")
            if before_profile not in (None, "unknown") and before_profile != after_profile:
                return False, (
                    f"audio track {index} codec profile changed: "
                    f"source {before_profile} vs output {after_profile}"
                )
        source_video_start = _number(source_video[0].get("start_time"))
        before_start = _number(before.get("start_time"))
        target_video_start = _number(target_video[0].get("start_time"))
        after_start = _number(after.get("start_time"))
        if None not in (source_video_start, before_start, target_video_start, after_start):
            before_offset = before_start - source_video_start
            after_offset = after_start - target_video_start
            tolerance = _av_offset_tolerance(source_video[0])
            if abs(before_offset - after_offset) > tolerance:
                if decoded_starts is None:
                    decoded_starts = (
                        decoded_stream_starts(src),
                        decoded_stream_starts(output),
                    )
                source_starts, target_starts = decoded_starts
                decoded_values = (
                    source_starts.get(str(source_video[0].get("index"))),
                    source_starts.get(str(before.get("index"))),
                    target_starts.get(str(target_video[0].get("index"))),
                    target_starts.get(str(after.get("index"))),
                )
                if None not in decoded_values:
                    before_offset = decoded_values[1] - decoded_values[0]
                    after_offset = decoded_values[3] - decoded_values[2]
                if abs(before_offset - after_offset) > tolerance:
                    return False, (
                        f"audio track {index} A/V start offset changed: source "
                        f"{before_offset:+.3f}s vs output {after_offset:+.3f}s "
                        f"(tolerance {tolerance:.3f}s)"
                    )
    return True, "ok"


def _verify_subtitle_tracks(source, target) -> Tuple[bool, str]:
    """Compatible text subtitles must survive as mov_text, with metadata."""
    source_subtitles = preservable_subtitle_streams(source)
    target_subtitles = inventory_streams(target, "subtitle")
    if len(source_subtitles) != len(target_subtitles):
        return False, (
            f"compatible subtitle track count changed: source {len(source_subtitles)}, "
            f"output {len(target_subtitles)}"
        )
    source_subtitle_defaults = [
        index for index, stream in enumerate(source_subtitles)
        if stream.get("disposition", {}).get("default")
    ]
    target_subtitle_defaults = [
        index for index, stream in enumerate(target_subtitles)
        if stream.get("disposition", {}).get("default")
    ]
    allowed_subtitle_defaults = (
        source_subtitle_defaults
        if source_subtitle_defaults
        else ([] if not source_subtitles else [0])
    )
    if target_subtitle_defaults not in (source_subtitle_defaults, allowed_subtitle_defaults):
        return False, "default subtitle selection changed"
    for index, (before, after) in enumerate(zip(source_subtitles, target_subtitles), 1):
        if after.get("codec_name") != "mov_text":
            return False, f"subtitle track {index} is not MP4 mov_text"
        if _subtitle_identity(before) != _subtitle_identity(after):
            return False, f"subtitle track {index} language/title/disposition metadata changed"
    return True, "ok"


def _verify_artwork_streams(source, target) -> Tuple[bool, str]:
    """Cover art that MP4 can retain must come through unchanged."""
    source_artwork = preservable_artwork_streams(source)
    target_artwork = preservable_artwork_streams(target)
    if len(source_artwork) != len(target_artwork):
        return False, (
            f"compatible artwork count changed: source {len(source_artwork)}, "
            f"output {len(target_artwork)}"
        )
    for index, (before, after) in enumerate(zip(source_artwork, target_artwork), 1):
        for field in ("codec_name", "width", "height"):
            before_value = before.get(field)
            if before_value is not None and before_value != after.get(field):
                return False, f"artwork stream {index} {field} changed"
    return True, "ok"


def _verify_chapters(source, target) -> Tuple[bool, str]:
    """Chapter count, titles and timings."""
    source_chapters = source.get("chapters", [])
    target_chapters = target.get("chapters", [])
    if len(source_chapters) != len(target_chapters):
        return False, (
            f"chapter count changed: source {len(source_chapters)}, "
            f"output {len(target_chapters)}"
        )
    for index, (before, after) in enumerate(zip(source_chapters, target_chapters), 1):
        before_title = (before.get("title") or "").strip()
        after_title = (after.get("title") or "").strip()
        if before_title != after_title:
            if not before_title or before_title.lower().startswith("chapter"):
                pass
            elif not after_title or after_title.lower().startswith("chapter"):
                pass
            else:
                return False, f"chapter {index} title changed"
        try:
            start_delta = abs(float(before["start_time"]) - float(after["start_time"]))
            end_delta = abs(float(before["end_time"]) - float(after["end_time"]))
        except (KeyError, TypeError, ValueError):
            return False, f"chapter {index} timing could not be verified"
        if start_delta > 0.5 or end_delta > 0.5:
            return False, f"chapter {index} timing changed"
    return True, "ok"


HEVC10_OUTPUT_PIXEL_FORMATS = frozenset({"yuv420p10le"})


def _verify_video_format(
    source_video,
    target_video,
    preserve_video_codec: bool,
    allow_video_downgrade: bool,
    hevc10: bool = False,
) -> Tuple[bool, str]:
    """Codec/pixel format, rotation, colour, and the downgrade-guarded fields."""
    before_video = source_video[0]
    after_video = target_video[0]
    if preserve_video_codec and (
        before_video.get("codec_name") != after_video.get("codec_name")
        or before_video.get("pix_fmt") != after_video.get("pix_fmt")
    ):
        return False, (
            "copied video format changed: source "
            f"{before_video.get('codec_name')}/{before_video.get('pix_fmt')} vs output "
            f"{after_video.get('codec_name')}/{after_video.get('pix_fmt')}"
        )
    if not preserve_video_codec and hevc10 and (
        after_video.get("codec_name") != "hevc"
        or after_video.get("pix_fmt") not in HEVC10_OUTPUT_PIXEL_FORMATS
        or after_video.get("codec_tag_string") not in (None, "hvc1")
    ):
        return False, (
            "primary output is not hvc1 HEVC 10-bit 4:2:0: "
            f"{after_video.get('codec_name')}/{after_video.get('pix_fmt')}/"
            f"{after_video.get('codec_tag_string')}"
        )
    if not preserve_video_codec and not hevc10 and (
        after_video.get("codec_name") != "h264"
        or after_video.get("pix_fmt") not in STANDARD_H264_PIXEL_FORMATS
    ):
        return False, (
            "primary output is not h264/8-bit 4:2:0: "
            f"{after_video.get('codec_name')}/{after_video.get('pix_fmt')}"
        )
    if _normalised_rotation(before_video.get("rotation")) != _normalised_rotation(
        after_video.get("rotation")
    ):
        return False, "video rotation metadata changed"
    for field in COLOR_FIELDS:
        before = before_video.get("color", {}).get(field)
        after = after_video.get("color", {}).get(field)
        if before is not None and _normalised_color(field, before) != _normalised_color(
            field, after
        ):
            return False, f"video {field} metadata changed: source {before}, output {after}"

    if not allow_video_downgrade:
        for field, label in (
            ("field_order", "field order"),
            ("sample_aspect_ratio", "sample aspect ratio"),
        ):
            before = before_video.get(field)
            after = after_video.get(field)
            if before not in (None, "", "unknown", "0:1") and before != after:
                return False, f"video {label} changed: source {before} vs output {after}"
        before_rate = _rate(before_video.get("avg_frame_rate"))
        after_rate = _rate(after_video.get("avg_frame_rate"))
        if before_rate and after_rate and abs(before_rate - after_rate) > max(0.5, before_rate * 0.005):
            return False, (
                f"video average frame rate changed: source {before_rate:.3f} "
                f"vs output {after_rate:.3f} (--allow-video-downgrade to permit)"
            )
        before_side_data = set(before_video.get("side_data_types", []))
        after_side_data = set(after_video.get("side_data_types", []))
        important = {
            value for value in before_side_data
            if any(
                marker in value.lower() for marker in DYNAMIC_RANGE_SIDE_DATA_MARKERS
            )
        }
        if not important.issubset(after_side_data):
            return False, "video HDR/dynamic-range side data changed"
    return True, "ok"


def verify_video_streams(
    src: Path,
    output: Path,
    source_inventory: "dict | None" = None,
    allow_stream_removal: bool = False,
    allow_video_downgrade: bool = False,
    allow_truncated_source: bool = False,
    preserve_video_codec: bool = False,
    hevc10: bool = False,
) -> Tuple[bool, str]:
    """Verify duration plus all stream/metadata promises made by conversion.

    Each stage is a named check returning (ok, reason) and the first failure
    is returned as-is. The checks are deliberately lazy: a later stage may
    assume what an earlier one established, and none should pay for probing a
    conversion that has already been rejected. Order matters only in that the
    primary video count comes first — every later stage assumes exactly one
    picture stream on each side.
    """
    ok, reason = verify_video_duration(src, output)
    duration_note = "ok"

    source = source_inventory if source_inventory is not None else video_inventory(src)
    target = video_inventory(output)
    if source is None or target is None:
        return False, "could not inventory source and output streams"

    source_video = primary_video_streams(source)
    target_video = primary_video_streams(target)
    expected_source_videos = 1 if allow_stream_removal and source_video else len(source_video)
    if expected_source_videos != 1 or len(target_video) != 1:
        return False, (
            f"primary video stream count changed: source {len(source_video)}, "
            f"output {len(target_video)}"
        )

    if not ok:
        recovered_ok, note = _recover_damaged_source_duration(
            src, output, source, target, source_video, target_video, reason
        )
        if not recovered_ok:
            return False, note
        duration_note = note

    for check in (
        lambda: _verify_audio_tracks(
            src, output, source, target, source_video, target_video,
            allow_stream_removal,
        ),
        lambda: _verify_subtitle_tracks(source, target),
        lambda: _verify_artwork_streams(source, target),
        lambda: _verify_chapters(source, target),
        lambda: _verify_video_format(
            source_video, target_video, preserve_video_codec, allow_video_downgrade,
            hevc10,
        ),
    ):
        check_ok, check_reason = check()
        if not check_ok:
            return False, check_reason

    return True, duration_note
