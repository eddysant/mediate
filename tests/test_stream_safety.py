import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mediate.converters import (
    Options,
    SKIPPED,
    _explain_source_truncation,
    process_job,
)
from mediate.ffmpegcmd import (
    _build_command,
    _build_remux_command,
    _build_rotation_command,
    DEFAULT_PHOTO_EFFORT,
    PHOTO_EFFORTS,
    _hardware_metadata_args,
    aac_bitrate_kbps,
)
from mediate.inventory import (
    _video_inventory_uncached,
    advanced_video_features,
    hevc10_preserves,
    preservable_artwork_streams,
    preservable_subtitle_streams,
    preservation_summary,
    stream_removal_risks,
)
from mediate.scanner import MediaJob
from mediate.validators import (
    validate_output,
    verify_apple_playback,
    verify_mp4_layout,
)
from mediate.videoverify import verify_video_duration, verify_video_streams


def _stream(
    codec_type,
    codec_name,
    *,
    index=0,
    tags=None,
    disposition=None,
    rotation=None,
    color=None,
    attached_pic=False,
    duration=None,
):
    return {
        "index": index,
        "codec_type": codec_type,
        "codec_name": codec_name,
        "codec_tag_string": None,
        "tags": tags or {},
        "disposition": disposition or {},
        "rotation": rotation,
        "color": color or {},
        "attached_pic": attached_pic,
        "duration": duration,
    }


def _inventory(*streams, chapters=None, stream_groups=None):
    return {
        "streams": list(streams),
        "chapters": chapters or [],
        "stream_groups": stream_groups or [],
    }


class StreamPreflightTests(unittest.TestCase):
    def test_inventory_reads_and_normalises_stream_groups_when_supported(self):
        data = {
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}],
            "stream_groups": [{"index": 2, "id": "0x10", "type": "LCEVC"}],
        }
        with patch("mediate.inventory._ffprobe_supports_stream_groups", return_value=True), patch(
            "mediate.inventory._ffprobe_json", return_value=data
        ) as probe:
            inventory = _video_inventory_uncached(Path("enhanced.mp4"))
        probe.assert_called_once_with([
            "-show_streams",
            "-show_chapters",
            "-show_stream_groups",
            "enhanced.mp4",
        ])
        self.assertEqual(
            inventory["stream_groups"],
            [{"index": 2, "id": "0x10", "type": "LCEVC"}],
        )

    def test_detects_every_stream_that_requires_removal_opt_in(self):
        inventory = _inventory(
            _stream("video", "h264"),
            _stream("video", "h264", index=1),
            _stream("video", "mjpeg", index=2, attached_pic=True),
            _stream("subtitle", "ass", index=3),
            _stream("data", "bin_data", index=4),
        )
        risks = stream_removal_risks(inventory)
        self.assertEqual(
            risks,
            [
                "1 additional video track(s)",
                "1 subtitle track(s) (ass)",
                "1 unsupported data stream(s)",
            ],
        )

    def test_audio_commentary_chapters_rotation_and_colour_are_preservable(self):
        inventory = _inventory(
            _stream(
                "video",
                "h264",
                rotation=90,
                color={"color_primaries": "bt709", "color_space": "bt709"},
            ),
            _stream("audio", "aac", index=1, tags={"language": "jpn"}),
            _stream(
                "audio",
                "aac",
                index=2,
                tags={"language": "eng", "title": "Director Commentary"},
                disposition={"comment": 1},
            ),
            chapters=[{"start_time": "0.0", "end_time": "1.0", "title": "Opening"}],
        )
        self.assertEqual(stream_removal_risks(inventory), [])
        self.assertEqual(
            preservation_summary(inventory),
            "2 audio tracks (1 commentary), 1 chapter(s), rotation 90 degrees, colour metadata",
        )

    def test_original_audio_disposition_requires_explicit_removal(self):
        inventory = _inventory(
            _stream("video", "h264"),
            _stream("audio", "aac", index=1, disposition={"original": 1}),
        )
        self.assertEqual(
            stream_removal_risks(inventory),
            ["1 audio track original-language disposition(s)"],
        )

    def test_mov_chapter_carrier_is_not_treated_as_removable_data(self):
        carrier = _stream("data", "bin_data", index=3)
        carrier["codec_tag_string"] = "text"
        inventory = _inventory(
            _stream("video", "h264"),
            carrier,
            chapters=[{"start_time": "0.0", "end_time": "1.0", "title": "Opening"}],
        )
        self.assertEqual(stream_removal_risks(inventory), [])

    def test_dvd_navigation_packets_are_not_removable_content(self):
        # A ripped DVD VOB always carries a navigation packet stream. It is
        # container plumbing with no MP4 representation, so counting it as a
        # removable stream made every such file unconvertible without
        # --allow-stream-removal.
        inventory = _inventory(
            _stream("video", "mpeg2video"),
            _stream("audio", "ac3", index=1, tags={"language": "eng"}),
            _stream("audio", "ac3", index=2, tags={"language": "fra"}),
            _stream("data", "dvd_nav_packet", index=3),
        )
        self.assertEqual(stream_removal_risks(inventory), [])

    def test_broadcast_signalling_streams_are_not_removable_content(self):
        for codec in ("epg", "scte_35"):
            with self.subTest(codec=codec):
                inventory = _inventory(
                    _stream("video", "h264"),
                    _stream("audio", "aac", index=1),
                    _stream("data", codec, index=2),
                )
                self.assertEqual(stream_removal_risks(inventory), [])

    def test_dvd_bitmap_subtitles_are_still_blocked(self):
        # MP4 genuinely cannot carry VOBSUB, so this must keep warning even
        # though the navigation stream beside it is now exempt.
        inventory = _inventory(
            _stream("video", "mpeg2video"),
            _stream("audio", "ac3", index=1),
            _stream("subtitle", "dvd_subtitle", index=2, tags={"language": "eng"}),
            _stream("subtitle", "dvd_subtitle", index=3, tags={"language": "fra"}),
            _stream("data", "dvd_nav_packet", index=4),
        )
        risks = stream_removal_risks(inventory)
        self.assertEqual(len(risks), 1, risks)
        self.assertIn("2 subtitle track(s) (dvd_subtitle)", risks[0])

    def test_an_unrecognized_data_stream_still_fails_closed(self):
        inventory = _inventory(
            _stream("video", "mpeg2video"),
            _stream("audio", "ac3", index=1),
            _stream("data", "klv", index=2),
        )
        self.assertEqual(stream_removal_risks(inventory), ["1 unsupported data stream(s)"])

    def test_matroska_image_attachment_is_reported_as_artwork(self):
        artwork = _stream(
            "attachment",
            "mjpeg",
            index=2,
            tags={"filename": "cover.jpg", "mimetype": "image/jpeg"},
        )
        inventory = _inventory(_stream("video", "h264"), artwork)
        self.assertEqual(
            stream_removal_risks(inventory),
            ["1 attached artwork stream(s)"],
        )

    def test_stream_groups_fail_closed_including_lcevc(self):
        inventory = _inventory(
            _stream("video", "h264"),
            stream_groups=[{"index": 0, "type": "LCEVC"}],
        )
        self.assertEqual(
            stream_removal_risks(inventory),
            ["1 unsupported stream group(s) (LCEVC)"],
        )
        self.assertIn("LCEVC enhancement layer", advanced_video_features(inventory))

    def test_process_job_warns_and_skips_without_opt_in(self):
        inventory = _inventory(
            _stream("video", "vp9"),
            _stream("subtitle", "webvtt", index=1),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mkv"
            path.write_bytes(b"fixture")
            with patch("mediate.converters.video_inventory", return_value=inventory):
                result = process_job(MediaJob(path, "video"), Options(dry_run=True))
        self.assertEqual(result.status, "planned")
        self.assertIn("compatible subtitle track", result.detail)

    def test_process_job_fails_closed_when_stream_preflight_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.asf"
            path.write_bytes(b"not media")
            with patch("mediate.converters.video_inventory", return_value=None):
                result = process_job(MediaJob(path, "video"), Options(dry_run=True))
        self.assertEqual(result.status, SKIPPED)
        self.assertIn("stream preflight failed", result.detail)

    def test_process_job_blocks_high_bit_depth_reencode_without_permission(self):
        video = _stream("video", "prores", index=0)
        video.update({
            "pix_fmt": "yuv422p10le",
            "bits_per_raw_sample": "10",
            "field_order": "progressive",
        })
        inventory = _inventory(video)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hdr.mov"
            path.write_bytes(b"fixture")
            with patch("mediate.converters.video_inventory", return_value=inventory), patch(
                "mediate.converters.video_stream_status", return_value="convert"
            ):
                blocked = process_job(MediaJob(path, "video"), Options(dry_run=True))
                allowed = process_job(
                    MediaJob(path, "video"),
                    Options(dry_run=True, allow_video_downgrade=True),
                )
        self.assertEqual(blocked.status, SKIPPED)
        self.assertIn("10-bit video", blocked.detail)
        self.assertIn("--allow-video-downgrade", blocked.detail)
        self.assertEqual(allowed.status, "planned")

    def test_animated_webp_requires_explicit_metadata_and_alpha_downgrades(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "animated.webp"
            chunk = b"VP8X" + (10).to_bytes(4, "little") + b"\x3e" + b"\0" * 9
            data = b"WEBP" + chunk
            path.write_bytes(b"RIFF" + len(data).to_bytes(4, "little") + data)
            metadata_blocked = process_job(MediaJob(path, "webp"), Options(dry_run=True))
            alpha_blocked = process_job(
                MediaJob(path, "webp"),
                Options(dry_run=True, allow_stream_removal=True),
            )
            allowed = process_job(
                MediaJob(path, "webp"),
                Options(
                    dry_run=True,
                    allow_stream_removal=True,
                    allow_video_downgrade=True,
                ),
            )
        self.assertEqual(metadata_blocked.status, SKIPPED)
        self.assertIn("ICC/EXIF/XMP", metadata_blocked.detail)
        self.assertEqual(alpha_blocked.status, SKIPPED)
        self.assertIn("alpha transparency", alpha_blocked.detail)
        self.assertEqual(allowed.status, "planned")


def _ten_bit_video(pix_fmt="yuv420p10le", side_data=(), **color):
    video = _stream(
        "video", "av1",
        color=color or {
            "color_transfer": "arib-std-b67",
            "color_primaries": "bt2020",
            "color_space": "bt2020nc",
        },
    )
    video.update({
        "pix_fmt": pix_fmt,
        "side_data_types": list(side_data),
        "avg_frame_rate": "30/1",
        "r_frame_rate": "30/1",
    })
    return video


class Hevc10EligibilityTests(unittest.TestCase):
    """Which sources HEVC Main10 keeps intact, instead of skipping them."""

    def test_ten_bit_hlg_is_preserved(self):
        self.assertTrue(hevc10_preserves(_inventory(_ten_bit_video())))

    def test_static_hdr10_metadata_is_preserved(self):
        video = _ten_bit_video(
            side_data=["Mastering display metadata", "Content light level metadata"],
            color_transfer="smpte2084",
        )
        self.assertTrue(hevc10_preserves(_inventory(video)))

    def test_dynamic_hdr_metadata_is_not(self):
        for side_data in (
            "DOVI configuration record",
            "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)",
        ):
            with self.subTest(side_data=side_data):
                video = _ten_bit_video(side_data=[side_data])
                self.assertFalse(hevc10_preserves(_inventory(video)))

    def test_depth_and_chroma_main10_cannot_hold_are_not(self):
        for pix_fmt in ("yuv420p12le", "yuv422p10le", "yuv444p10le", "yuva420p10le"):
            with self.subTest(pix_fmt=pix_fmt):
                self.assertFalse(hevc10_preserves(_inventory(_ten_bit_video(pix_fmt))))

    def test_other_advanced_features_still_need_the_downgrade_flag(self):
        video = _ten_bit_video()
        video["field_order"] = "tt"
        self.assertFalse(hevc10_preserves(_inventory(video)))

    def test_ordinary_eight_bit_video_stays_on_h264(self):
        video = _ten_bit_video("yuv420p", color_transfer="bt709")
        self.assertFalse(hevc10_preserves(_inventory(video)))


class AudioBitrateTests(unittest.TestCase):
    def test_bitrate_follows_channel_count(self):
        self.assertEqual(aac_bitrate_kbps({"channels": 1}), 96)
        self.assertEqual(aac_bitrate_kbps({"channels": 2}), 160)
        self.assertEqual(aac_bitrate_kbps({"channels": 6}), 384)
        self.assertEqual(aac_bitrate_kbps({"channels": 8}), 512)
        self.assertEqual(aac_bitrate_kbps({}), 160)


class StreamCommandTests(unittest.TestCase):
    def setUp(self):
        self.inventory = _inventory(
            _stream(
                "video",
                "vp9",
                rotation=-90,
                color={
                    "color_range": "tv",
                    "color_space": "bt709",
                    "color_transfer": "bt709",
                    "color_primaries": "bt709",
                    "chroma_location": "left",
                },
            ),
            _stream("audio", "opus", index=1, tags={"language": "jpn"}),
            _stream("audio", "opus", index=2, tags={"title": "Commentary"}),
        )

    def test_encode_explicitly_maps_primary_video_and_all_audio(self):
        command = _build_command("video", Path("in.mkv"), Path("out.mp4"), self.inventory)
        joined = " ".join(command)
        self.assertIn("-noautorotate -i in.mkv", joined)
        self.assertIn("-map 0:0 -map 0:1", joined)
        self.assertIn("-map 0:2", joined)
        self.assertIn("-map_metadata:s:a:0 0:s:a:0", joined)
        self.assertIn("-map_metadata:s:a:1 0:s:a:1", joined)
        self.assertIn("-metadata:s:a:0 language=jpn", joined)
        self.assertIn("-metadata:s:a:1 title=Commentary", joined)
        self.assertIn("-metadata:s:a:1 handler_name=Commentary", joined)
        self.assertIn("-map_chapters 0", joined)
        self.assertIn("-color_primaries:v:0 bt709", joined)
        self.assertIn("-vf pad=ceil(iw/2)*2:ceil(ih/2)*2", joined)
        self.assertNotIn("0:s?", joined)

    def test_each_audio_track_gets_a_bitrate_for_its_channels(self):
        self.inventory["streams"][1]["channels"] = 6
        self.inventory["streams"][2]["channels"] = 2
        joined = " ".join(
            _build_command("video", Path("in.mkv"), Path("out.mp4"), self.inventory)
        )
        self.assertIn("-b:a:0 384k", joined)
        self.assertIn("-b:a:1 160k", joined)
        self.assertNotIn("256k", joined)

    def test_hevc10_encode_is_main10_hvc1_at_ten_bits(self):
        joined = " ".join(_build_command(
            "video", Path("in.mkv"), Path("out.mp4"), self.inventory, hevc10=True,
        ))
        self.assertIn("-c:v:0 libx265", joined)
        self.assertIn("-profile:v:0 main10", joined)
        self.assertIn("-pix_fmt yuv420p10le", joined)
        self.assertIn("-tag:v:0 hvc1", joined)
        self.assertNotIn("avc1", joined)

    def test_hardware_hevc10_encode_uses_videotoolbox_main10(self):
        joined = " ".join(_build_command(
            "video", Path("in.mkv"), Path("out.mp4"), self.inventory,
            hevc10=True, hardware=True,
        ))
        self.assertIn("-c:v:0 hevc_videotoolbox -profile:v:0 main10", joined)
        self.assertIn("-pix_fmt p010le", joined)
        self.assertIn("hevc_metadata=chroma_sample_loc_type=0", joined)
        self.assertIn("-tag:v:0 hvc1", joined)

    def test_rotation_pass_keeps_the_hevc_tag(self):
        joined = " ".join(_build_rotation_command(
            Path("enc.mp4"), Path("out.mp4"), self.inventory, hevc10=True,
        ))
        self.assertIn("-tag:v:0 hvc1", joined)

    def test_language_and_colour_come_only_from_the_source(self):
        # Nothing is invented: a track without a language gets none written,
        # and a picture without colour tags gets no bt709 assumed.
        bare = _inventory(
            _stream("video", "vp9"),
            _stream("audio", "opus", index=1),
        )
        joined = " ".join(_build_command("video", Path("in.webm"), Path("out.mp4"), bare))
        self.assertNotIn("language=", joined)
        self.assertNotIn("bt709", joined)
        self.assertNotIn("-color_", joined)
        tagged = _inventory(
            _stream("video", "vp9", color={"color_primaries": "smpte170m"}),
            _stream("audio", "opus", index=1, tags={"language": "por"}),
        )
        joined = " ".join(_build_command("video", Path("in.webm"), Path("out.mp4"), tagged))
        self.assertIn("language=por", joined)
        self.assertIn("-color_primaries:v:0 smpte170m", joined)

    def test_audio_only_conversion_copies_h264_and_writes_apple_tags(self):
        command = _build_command(
            "video",
            Path("in.mp4"),
            Path("out.mp4"),
            self.inventory,
            copy_video=True,
        )
        joined = " ".join(command)
        self.assertIn("-c:v:0 copy", joined)
        self.assertIn("-c:a aac", joined)
        self.assertNotIn("-vf", command)
        self.assertIn("-tag:v:0 avc1", joined)
        self.assertIn("-tag:a mp4a", joined)
        self.assertIn("-brand mp42", joined)

    def test_audio_only_conversion_keeps_hevc_and_writes_hvc1_tag(self):
        inventory = _inventory(
            _stream("video", "hevc"),
            _stream("audio", "ac3", index=1),
        )
        command = _build_command(
            "video", Path("in.mp4"), Path("out.mp4"), inventory,
            copy_video=True,
        )
        joined = " ".join(command)
        self.assertIn("-c:v:0 copy", joined)
        self.assertIn("-c:a aac", joined)
        self.assertIn("-tag:v:0 hvc1", joined)

    def test_animated_webp_uses_the_timing_safe_animation_command(self):
        command = _build_command("webp", Path("in.webp"), Path("out.mp4"))
        joined = " ".join(command)
        self.assertIn("-i in.webp", joined)
        # Stream-qualified (-c:v:0) since the encoder choice is shared with
        # the video path; equivalent here, where there is one video stream.
        self.assertIn("-c:v:0 libx264", joined)
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", joined)

    def test_the_default_preset_is_medium_not_slow(self):
        # "slow" was the default until it was measured: on grainy 1080p it
        # took 2.7x as long as "medium" for a *larger* file, and on clean
        # footage the SSIM difference against the source was 0.000005.
        command = _build_command("video", Path("in.mkv"), Path("out.mp4"), self.inventory)
        joined = " ".join(command)
        self.assertIn("-c:v:0 libx264 -preset medium -crf 22", joined)
        self.assertNotIn("-preset slow", joined)

    def test_an_explicit_preset_reaches_the_encoder(self):
        for preset in ("veryslow", "fast", "ultrafast"):
            with self.subTest(preset=preset):
                command = _build_command(
                    "video", Path("in.mkv"), Path("out.mp4"), self.inventory,
                    encode_preset=preset,
                )
                self.assertIn(f"-preset {preset} -crf 22", " ".join(command))

    def test_hardware_swaps_the_encoder_and_its_quality_control(self):
        # VideoToolbox has no -crf; passing one is an error, not a no-op.
        command = _build_command(
            "video", Path("in.mkv"), Path("out.mp4"), self.inventory, hardware=True,
        )
        joined = " ".join(command)
        self.assertIn("-c:v:0 h264_videotoolbox -q:v 75", joined)
        self.assertNotIn("-crf", joined)
        self.assertNotIn("libx264", joined)
        self.assertNotIn("-preset", joined)

    def test_hardware_rewrites_the_chroma_siting_videotoolbox_drops(self):
        # h264_videotoolbox ignores -chroma_sample_location, so without this
        # the strict validator rejects every source that declares siting.
        command = _build_command(
            "video", Path("in.mkv"), Path("out.mp4"), self.inventory, hardware=True,
        )
        self.assertIn(
            "-bsf:v h264_metadata=chroma_sample_loc_type=0", " ".join(command)
        )

    def test_each_chroma_location_maps_to_its_figure_e1_type(self):
        for location, loc_type in (
            ("left", 0), ("center", 1), ("topleft", 2),
            ("top", 3), ("bottomleft", 4), ("bottom", 5),
        ):
            with self.subTest(location=location):
                inventory = _inventory(
                    _stream("video", "vp9", color={"chroma_location": location})
                )
                self.assertEqual(
                    _hardware_metadata_args(inventory),
                    ["-bsf:v", f"h264_metadata=chroma_sample_loc_type={loc_type}"],
                )

    def test_no_bitstream_filter_without_a_siting_to_restore(self):
        # Nothing to preserve, so nothing should be rewritten.
        for color in ({}, {"chroma_location": "unknown"}, {"chroma_location": None}):
            with self.subTest(color=color):
                inventory = _inventory(_stream("video", "vp9", color=color))
                self.assertEqual(_hardware_metadata_args(inventory), [])
        self.assertEqual(_hardware_metadata_args(None), [])
        self.assertEqual(_hardware_metadata_args(_inventory()), [])

    def test_a_copied_video_stream_is_untouched_by_hardware(self):
        # -c copy keeps the original bitstream, so neither the hardware
        # encoder nor a VUI rewrite applies.
        command = _build_command(
            "video", Path("in.mov"), Path("out.mp4"), self.inventory,
            hardware=True, copy_video=True,
        )
        joined = " ".join(command)
        self.assertIn("-c:v:0 copy", joined)
        self.assertNotIn("h264_videotoolbox", joined)
        self.assertNotIn("-bsf:v", joined)

    def test_the_animation_path_honours_the_preset_and_hardware(self):
        self.assertIn(
            "-c:v:0 libx264 -preset fast",
            " ".join(_build_command(
                "gif", Path("in.gif"), Path("out.mp4"), encode_preset="fast",
            )),
        )
        self.assertIn(
            "-c:v:0 h264_videotoolbox",
            " ".join(_build_command(
                "gif", Path("in.gif"), Path("out.mp4"), hardware=True,
            )),
        )

    def test_repair_command_enables_tolerant_timestamp_and_packet_handling(self):
        command = _build_command(
            "video", Path("broken.mp4"), Path("repaired.mp4"), self.inventory,
            repair=True,
        )
        joined = " ".join(command)
        self.assertIn("-fflags +genpts+discardcorrupt", joined)
        self.assertIn("-err_detect ignore_err", joined)
        self.assertIn(
            "-vf setpts=N/FRAME_RATE/TB,pad=ceil(iw/2)*2:ceil(ih/2)*2",
            joined,
        )
        self.assertIn("-fps_mode passthrough", joined)

    def test_remux_uses_the_same_explicit_mapping(self):
        command = _build_remux_command(Path("in.mov"), Path("out.mp4"), self.inventory)
        joined = " ".join(command)
        self.assertIn("-map 0:0 -map 0:1", joined)
        self.assertIn("-map 0:2", joined)
        self.assertIn("-map_chapters 0", joined)
        self.assertIn("-c copy", joined)

    def test_tolerant_repair_remux_regenerates_timestamps_before_reencoding(self):
        command = _build_remux_command(
            Path("broken.mp4"), Path("repaired.mp4"), self.inventory, repair=True
        )
        joined = " ".join(command)
        self.assertIn("-fflags +genpts+discardcorrupt", joined)
        self.assertIn("-err_detect ignore_err", joined)
        self.assertIn("-c copy", joined)

    def test_compatible_subtitles_and_cover_art_are_explicitly_mapped(self):
        artwork = _stream("video", "mjpeg", index=4, attached_pic=True)
        subtitle = _stream(
            "subtitle",
            "subrip",
            index=3,
            tags={"language": "eng", "title": "English"},
            disposition={"forced": 1},
        )
        inventory = _inventory(
            _stream("video", "h264", index=0),
            _stream("audio", "aac", index=1),
            subtitle,
            artwork,
        )
        command = _build_command("video", Path("in.mkv"), Path("out.mp4"), inventory)
        joined = " ".join(command)
        self.assertEqual(preservable_subtitle_streams(inventory), [subtitle])
        self.assertEqual(preservable_artwork_streams(inventory), [artwork])
        self.assertIn("-map 0:3", joined)
        self.assertIn("-c:s mov_text", joined)
        self.assertIn("-map 0:4", joined)
        self.assertIn("-c:v:1 copy", joined)
        self.assertIn("-disposition:v:1 attached_pic", joined)

    def test_rotation_finalizer_writes_display_matrix_without_reencoding(self):
        command = _build_rotation_command(
            Path("encoded.mp4"), Path("out.mp4"), self.inventory
        )
        joined = " ".join(command)
        self.assertIn("-display_rotation:v:0 -90 -i encoded.mp4", joined)
        self.assertIn("-c copy", joined)


class PhotoCommandTests(unittest.TestCase):
    """cwebp/avifenc argument construction, where ordering is load-bearing."""

    def photo_command(self, **kwargs) -> list:
        return _build_command("photo", Path("in.png"), Path("out.x"), **kwargs)

    def test_the_cwebp_command_never_carries_a_preset(self):
        # This is the regression guard for a silent data-loss bug: cwebp's
        # -preset resets every parameter it follows, so `-lossless ...
        # -preset photo` wrote a lossy VP8 file, and the original was then
        # disposed of. The flag has no lossless use, so it must not appear
        # at all rather than merely appear earlier.
        for effort in PHOTO_EFFORTS:
            with self.subTest(effort=effort):
                command = self.photo_command(photo_effort=effort)
                self.assertNotIn("-preset", command)
                self.assertIn("-lossless", command)

    def test_the_avifenc_command_asks_for_lossless(self):
        for effort in PHOTO_EFFORTS:
            with self.subTest(effort=effort):
                command = self.photo_command(
                    output_format="avif", photo_effort=effort
                )
                self.assertEqual(command[0], "avifenc")
                self.assertIn("--lossless", command)

    def test_the_cjxl_command_repacks_the_jpeg_rather_than_re_encoding_it(self):
        # --lossless_jpeg=1 is cjxl's implicit default for JPEG input, but a
        # default can change; the repack is the promise, so it is explicit.
        for effort in PHOTO_EFFORTS:
            with self.subTest(effort=effort):
                command = self.photo_command(output_format="jxl", photo_effort=effort)
                self.assertEqual(command[0], "cjxl")
                self.assertIn("--lossless_jpeg=1", command)
                for lossy in ("-d", "--distance", "-q", "--quality"):
                    self.assertNotIn(lossy, command)
        self.assertNotIn("-e", self.photo_command(output_format="jxl"))
        self.assertEqual(
            self.photo_command(output_format="jxl", photo_effort="max")[-3:-2], ["9"]
        )

    def test_the_default_effort_adds_no_encoder_arguments(self):
        # The shipped default must be each encoder's own default, so that
        # "default" cannot drift away from what was measured.
        for output_format, flag in (("webp", "-z"), ("avif", "--speed")):
            with self.subTest(output_format=output_format):
                command = self.photo_command(
                    output_format=output_format, photo_effort=DEFAULT_PHOTO_EFFORT
                )
                self.assertNotIn(flag, command)

    def test_the_effort_levels_move_each_encoder_its_own_way(self):
        # cwebp's -z rises with effort and avifenc's --speed falls with it,
        # so one shared level name must not map to one shared number.
        webp = {
            effort: self.photo_command(photo_effort=effort)
            for effort in ("fast", "max")
        }
        self.assertEqual(webp["fast"][webp["fast"].index("-z") + 1], "3")
        self.assertEqual(webp["max"][webp["max"].index("-z") + 1], "9")
        avif = {
            effort: self.photo_command(output_format="avif", photo_effort=effort)
            for effort in ("fast", "max")
        }
        self.assertEqual(avif["fast"][avif["fast"].index("--speed") + 1], "10")
        self.assertEqual(avif["max"][avif["max"].index("--speed") + 1], "0")


class StreamValidationTests(unittest.TestCase):
    def setUp(self):
        self.video = _stream(
            "video",
            "h264",
            rotation=90,
            color={"color_primaries": "bt709", "color_space": "bt709"},
        )
        self.video["pix_fmt"] = "yuv420p"
        self.japanese = _stream(
            "audio",
            "aac",
            index=1,
            tags={"language": "jpn", "title": "Japanese"},
            disposition={"default": 1},
        )
        self.commentary = _stream(
            "audio",
            "aac",
            index=2,
            tags={"language": "eng", "title": "Commentary"},
            disposition={"comment": 1},
        )
        self.chapter = {"start_time": "0.000", "end_time": "2.000", "title": "Opening"}

    def _verify(self, source, output, **kwargs):
        with patch("mediate.videoverify.verify_video_duration", return_value=(True, "ok")), patch(
            "mediate.videoverify.video_inventory", return_value=output
        ):
            return verify_video_streams(
                Path("source.mkv"), Path("output.mp4"), source, **kwargs
            )

    def test_accepts_preserved_tracks_and_metadata(self):
        inventory = _inventory(self.video, self.japanese, self.commentary, chapters=[self.chapter])
        self.assertEqual(self._verify(inventory, inventory), (True, "ok"))

    def test_accepts_mp4_handler_name_as_the_preserved_track_title(self):
        output_audio = dict(self.japanese)
        output_audio["tags"] = {"language": "jpn", "handler_name": "Japanese"}
        source = _inventory(self.video, self.japanese)
        output = _inventory(self.video, output_audio)
        self.assertEqual(self._verify(source, output), (True, "ok"))

    def test_ignores_a_generic_mp4_audio_handler_name(self):
        source_audio = dict(self.japanese)
        source_audio["tags"] = {"language": "jpn"}
        output_audio = dict(source_audio)
        output_audio["tags"] = {"language": "jpn", "handler_name": "SoundHandler"}
        source = _inventory(self.video, source_audio)
        output = _inventory(self.video, output_audio)
        self.assertEqual(self._verify(source, output), (True, "ok"))

    def test_rejects_a_quietly_dropped_japanese_track(self):
        source = _inventory(self.video, self.japanese, self.commentary)
        output = _inventory(self.video, self.commentary)
        ok, reason = self._verify(source, output)
        self.assertFalse(ok)
        self.assertIn("audio track count changed", reason)

    def test_rejects_a_truncated_secondary_audio_track(self):
        japanese = dict(self.japanese)
        japanese["duration"] = "10.0"
        commentary = dict(self.commentary)
        commentary["duration"] = "10.0"
        source = _inventory(self.video, japanese, commentary)
        truncated = dict(commentary)
        truncated["duration"] = "4.0"
        output = _inventory(self.video, japanese, truncated)
        ok, reason = self._verify(source, output)
        self.assertFalse(ok)
        self.assertIn("audio track 2 duration changed", reason)

    def test_rejects_audio_channel_layout_sample_rate_or_profile_changes(self):
        source_audio = dict(self.japanese)
        source_audio.update({
            "channels": 6,
            "channel_layout": "5.1(side)",
            "sample_rate": "48000",
            "profile": "LC",
        })
        source = _inventory(self.video, source_audio)
        changes = (
            ("channels", 2, "channel count"),
            ("channel_layout", "stereo", "channel layout"),
            ("sample_rate", "44100", "sample rate"),
            ("profile", "HE-AAC", "codec profile"),
        )
        for field, value, message in changes:
            with self.subTest(field=field):
                changed = dict(source_audio)
                changed[field] = value
                ok, reason = self._verify(source, _inventory(self.video, changed))
                self.assertFalse(ok)
                self.assertIn(message, reason)

    def test_accepts_missing_aac_layout_label_when_channel_count_matches(self):
        source_audio = dict(self.japanese)
        source_audio.update({"channels": 6, "channel_layout": "5.1(side)"})
        output_audio = dict(source_audio)
        output_audio["channel_layout"] = None
        self.assertEqual(
            self._verify(
                _inventory(self.video, source_audio),
                _inventory(self.video, output_audio),
            ),
            (True, "ok"),
        )

    def test_original_disposition_loss_needs_stream_removal_opt_in(self):
        source_audio = dict(self.japanese)
        source_audio["disposition"] = {"default": 1, "original": 1}
        output_audio = dict(self.japanese)
        output_audio["disposition"] = {"default": 1}
        source = _inventory(self.video, source_audio)
        output = _inventory(self.video, output_audio)

        ok, reason = self._verify(source, output)
        self.assertFalse(ok)
        self.assertIn("language/title/disposition metadata changed", reason)
        self.assertEqual(
            self._verify(source, output, allow_stream_removal=True),
            (True, "ok"),
        )

    def test_audio_sync_tolerance_is_frame_aware_but_still_rejects_drift(self):
        source_video = dict(self.video)
        source_video.update({"start_time": "0.080", "avg_frame_rate": "12/1"})
        source_audio = dict(self.japanese)
        source_audio["start_time"] = "0.000"
        output_video = dict(self.video)
        output_video.update({"start_time": "0.000", "avg_frame_rate": "12/1"})
        rounded_audio = dict(self.japanese)
        rounded_audio["start_time"] = "0.000"

        source = _inventory(source_video, source_audio)
        rounded = _inventory(output_video, rounded_audio)
        self.assertEqual(self._verify(source, rounded), (True, "ok"))

        drifted_audio = dict(rounded_audio)
        drifted_audio["start_time"] = "0.200"
        ok, reason = self._verify(source, _inventory(output_video, drifted_audio))
        self.assertFalse(ok)
        self.assertIn("A/V start offset changed", reason)

    def test_audio_sync_uses_first_decoded_frames_when_container_starts_lie(self):
        source_video = dict(self.video)
        source_video.update({"start_time": "0.000", "avg_frame_rate": "30/1"})
        source_audio = dict(self.japanese)
        source_audio["start_time"] = "0.000"
        output_video = dict(source_video)
        output_audio = dict(source_audio)
        output_audio["start_time"] = "0.063"

        source = _inventory(source_video, source_audio)
        output = _inventory(output_video, output_audio)
        with patch(
            "mediate.videoverify.decoded_stream_starts",
            side_effect=[{"0": 0.0, "1": 0.085}, {"0": 0.0, "1": 0.063}],
        ):
            self.assertEqual(self._verify(source, output), (True, "ok"))

    def test_detects_advanced_video_that_needs_explicit_downgrade_permission(self):
        advanced = _stream(
            "video",
            "prores",
            index=0,
            color={"color_transfer": "smpte2084"},
        )
        advanced.update({
            "pix_fmt": "yuva444p10le",
            "bits_per_raw_sample": "10",
            "field_order": "tt",
            "side_data_types": ["Mastering display metadata"],
            "avg_frame_rate": "24000/1001",
            "r_frame_rate": "30/1",
        })
        features = advanced_video_features(_inventory(advanced))
        self.assertIn("10-bit video", features)
        self.assertIn("HDR/dynamic-range metadata", features)
        self.assertIn("alpha channel", features)
        self.assertIn("interlaced video (tt)", features)
        self.assertIn("variable frame rate", features)

    def test_detects_smpte_2094_50_dynamic_range_metadata(self):
        video = _stream("video", "hevc")
        video["side_data_types"] = ["SMPTE 2094-50 metadata"]
        self.assertIn(
            "HDR/dynamic-range metadata",
            advanced_video_features(_inventory(video)),
        )

    def test_rejects_changed_commentary_identity(self):
        source = _inventory(self.video, self.japanese, self.commentary)
        changed = dict(self.commentary)
        changed["disposition"] = {}
        changed["tags"] = {"language": "eng", "title": "Stereo Mix"}
        output = _inventory(self.video, self.japanese, changed)
        ok, reason = self._verify(source, output)
        self.assertFalse(ok)
        self.assertIn("audio track 2", reason)

    def test_allows_mp4_to_default_first_track_when_source_has_no_default(self):
        source_audio = dict(self.japanese)
        source_audio["disposition"] = {}
        output_audio = dict(source_audio)
        output_audio["disposition"] = {"default": 1}
        source = _inventory(self.video, source_audio)
        output = _inventory(self.video, output_audio)
        self.assertEqual(self._verify(source, output), (True, "ok"))

    def test_rejects_moving_an_explicit_default_to_another_track(self):
        source = _inventory(self.video, self.japanese, self.commentary)
        japanese = dict(self.japanese)
        japanese["disposition"] = {}
        commentary = dict(self.commentary)
        commentary["disposition"] = {"default": 1, "comment": 1}
        output = _inventory(self.video, japanese, commentary)
        ok, reason = self._verify(source, output)
        self.assertFalse(ok)
        self.assertIn("default audio selection changed", reason)

    def test_rejects_lost_chapters_rotation_or_colour(self):
        source = _inventory(self.video, self.japanese, chapters=[self.chapter])

        ok, reason = self._verify(source, _inventory(self.video, self.japanese))
        self.assertFalse(ok)
        self.assertIn("chapter count changed", reason)

        rotated = dict(self.video)
        rotated["rotation"] = None
        ok, reason = self._verify(source, _inventory(rotated, self.japanese, chapters=[self.chapter]))
        self.assertFalse(ok)
        self.assertIn("rotation", reason)

        recoloured = dict(self.video)
        recoloured["color"] = {"color_primaries": "bt709"}
        ok, reason = self._verify(source, _inventory(recoloured, self.japanese, chapters=[self.chapter]))
        self.assertFalse(ok)
        self.assertIn("color_space", reason)

    def test_rejects_a_primary_output_that_is_not_the_target_codec(self):
        source = _inventory(self.video, self.japanese)
        wrong_video = dict(self.video)
        wrong_video["codec_name"] = "hevc"
        wrong_video["pix_fmt"] = "yuv420p10le"
        ok, reason = self._verify(source, _inventory(wrong_video, self.japanese))
        self.assertFalse(ok)
        self.assertIn("not h264/8-bit 4:2:0", reason)

    def test_accepts_implicit_h264_limited_range(self):
        source_video = dict(self.video)
        source_video["color"] = {"color_range": "tv"}
        output_video = dict(source_video)
        output_video["color"] = {}
        source = _inventory(source_video, self.japanese)
        output = _inventory(output_video, self.japanese)
        self.assertEqual(self._verify(source, output), (True, "ok"))

    def test_accepts_full_range_h264_pixel_format_alias(self):
        full_range = dict(self.video)
        full_range["pix_fmt"] = "yuvj420p"
        full_range["color"] = {"color_range": "pc"}
        inventory = _inventory(full_range, self.japanese)
        self.assertEqual(self._verify(inventory, inventory), (True, "ok"))

    def test_truncated_source_duration_failure_explains_missing_media(self):
        reason = _explain_source_truncation(
            "duration mismatch: source 34.7s vs output 21.5s",
            "[matroska,webm] File ended prematurely",
        )
        self.assertIn("source file is truncated", reason)
        self.assertIn("cannot be reconstructed", reason)
        self.assertEqual(
            _explain_source_truncation(
                "duration mismatch: source 10.0s vs output 5.0s", ""
            ),
            "duration mismatch: source 10.0s vs output 5.0s",
        )

    def test_accepts_a_complete_salvage_of_every_readable_packet(self):
        source = _inventory(self.video, self.japanese)
        output = _inventory(self.video, self.japanese)
        with patch(
            "mediate.videoverify.verify_video_duration",
            return_value=(False, "duration mismatch: source 34.7s vs output 21.5s"),
        ), patch(
            "mediate.videoverify.video_inventory", return_value=output
        ), patch(
            "mediate.videoverify.packet_stream_durations",
            side_effect=[{"0": 21.46, "1": 21.48}, {"0": 21.47, "1": 21.49}],
        ), patch("mediate.videoverify.media_duration", return_value=34.688):
            ok, reason = verify_video_streams(
                Path("source.webm"), Path("output.mp4"), source,
                allow_truncated_source=True,
            )
        self.assertTrue(ok, reason)
        self.assertIn("recovered all 21.5s", reason)

    def test_rejects_salvage_when_a_readable_stream_was_cut_short(self):
        source = _inventory(self.video, self.japanese)
        output = _inventory(self.video, self.japanese)
        mismatch = "duration mismatch: source 34.7s vs output 15.0s"
        with patch(
            "mediate.videoverify.verify_video_duration", return_value=(False, mismatch)
        ), patch(
            "mediate.videoverify.video_inventory", return_value=output
        ), patch(
            "mediate.videoverify.packet_stream_durations",
            side_effect=[{"0": 21.46, "1": 21.48}, {"0": 15.0, "1": 15.0}],
        ):
            self.assertEqual(
                verify_video_streams(
                    Path("source.webm"), Path("output.mp4"), source,
                    allow_truncated_source=True,
                ),
                (False, mismatch),
            )

    def test_copy_validation_accepts_preserved_hevc_video(self):
        before_video = dict(self.video)
        before_video.update({"codec_name": "hevc", "pix_fmt": "yuv420p"})
        source = _inventory(before_video, self.japanese)
        output = _inventory(dict(before_video), self.japanese)
        self.assertEqual(
            self._verify(source, output, preserve_video_codec=True),
            (True, "ok"),
        )

    def test_allows_explicit_removal_of_an_extra_video_track(self):
        source = _inventory(
            self.video,
            _stream("video", "h264", index=3),
            self.japanese,
        )
        output = _inventory(self.video, self.japanese)
        with patch("mediate.videoverify.verify_video_duration", return_value=(True, "ok")), patch(
            "mediate.videoverify.video_inventory", return_value=output
        ):
            result = verify_video_streams(
                Path("source.mkv"),
                Path("output.mp4"),
                source,
                allow_stream_removal=True,
            )
        self.assertEqual(result, (True, "ok"))


class DurationFallbackTests(unittest.TestCase):
    """A container may understate its own length; truncation must still fail."""

    def _verify(self, declared_src, out_dur, decoded):
        src, out = Path("/src.vob"), Path("/out.mp4")
        with patch(
            "mediate.videoverify.media_duration",
            side_effect=lambda p: declared_src if p == src else out_dur,
        ), patch("mediate.videoverify.decoded_duration", return_value=decoded):
            return verify_video_duration(src, out)

    def test_understated_source_is_rescued_by_decoding(self):
        # Concatenated VOB parts restart their timestamps, so the container
        # reports only the final segment. The conversion was correct.
        ok, reason = self._verify(4.0, 10.0, 10.0)
        self.assertTrue(ok, reason)

    def test_a_truncated_output_still_fails(self):
        ok, reason = self._verify(10.0, 4.0, 10.0)
        self.assertFalse(ok)
        self.assertIn("duration mismatch", reason)

    def test_a_longer_output_the_decode_does_not_corroborate_fails(self):
        ok, reason = self._verify(4.0, 10.0, 4.0)
        self.assertFalse(ok)

    def test_an_unavailable_decode_fails_closed(self):
        ok, reason = self._verify(4.0, 10.0, None)
        self.assertFalse(ok)

    def test_the_rescue_uses_the_track_tolerance_not_the_file_one(self):
        # The per-track check allows 0.25s; the rescue used to allow 1.0s, so
        # a track failing by 0.5s was rejected and then quietly readmitted.
        from mediate.videoverify import (
            FILE_DURATION_FLOOR, TRACK_DURATION_FLOOR, _durations_agree,
        )

        self.assertGreater(FILE_DURATION_FLOOR, TRACK_DURATION_FLOOR)
        self.assertTrue(_durations_agree(10.0, 10.5))  # whole-file: fine
        self.assertFalse(
            _durations_agree(10.0, 10.5, floor=TRACK_DURATION_FLOOR),
            "a 0.5s track drift must not pass the track tolerance",
        )
        self.assertTrue(_durations_agree(10.0, 10.2, floor=TRACK_DURATION_FLOOR))
        # The 2% rule still dominates for long media.
        self.assertTrue(_durations_agree(600.0, 610.0, floor=TRACK_DURATION_FLOOR))

    def test_durations_within_tolerance_never_decode(self):
        with patch("mediate.videoverify.decoded_duration") as decode:
            ok, _ = self._verify(10.0, 10.4, None)
        self.assertTrue(ok)
        decode.assert_not_called()

    def test_a_truncated_output_never_pays_for_a_decode(self):
        with patch("mediate.videoverify.decoded_duration") as decode:
            ok, _ = self._verify(10.0, 4.0, None)
        self.assertFalse(ok)
        decode.assert_not_called()


class DecodeIntegrityTests(unittest.TestCase):
    def test_integrity_check_maps_every_video_and_audio_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.mp4"
            output.write_bytes(b"not-empty")
            with patch(
                "mediate.validators.check_video_integrity",
                return_value={"ok": True, "reason": "ok"},
            ) as check, patch(
                # b"not-empty" is not an MP4; this test is about which
                # streams the integrity decode maps.
                "mediate.validators.verify_mp4_layout", return_value=(True, "ok")
            ), patch(
                "mediate.validators.verify_apple_playback",
                return_value=(True, "ok"),
            ) as apple:
                result = validate_output(0, "", output, is_video=True)
        self.assertEqual(result, (True, "ok"))
        check.assert_called_once_with(output, progress_path=None)
        apple.assert_called_once_with(output)

    def test_apple_playback_rejection_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output.mp4"
            output.write_bytes(b"not-empty")
            with patch(
                "mediate.validators.check_video_integrity",
                return_value={"ok": True, "reason": "ok"},
            ), patch(
                "mediate.validators.verify_mp4_layout", return_value=(True, "ok")
            ), patch(
                "mediate.validators.verify_apple_playback",
                return_value=(False, "AVFoundation could not open the MP4"),
            ):
                result = validate_output(0, "", output, is_video=True)
        self.assertEqual(
            result,
            (False, "Apple playback check failed: AVFoundation could not open the MP4"),
        )


def _mp4(*kinds: bytes, brands: bytes = b"mp42mp42isomavc1") -> bytes:
    """A synthetic MP4 with the given top-level boxes, in order."""
    out = b""
    for kind in kinds:
        payload = brands if kind == b"ftyp" else b"\0" * 8
        out += (8 + len(payload)).to_bytes(4, "big") + kind + payload
    return out


class Mp4LayoutTests(unittest.TestCase):
    """The container promises every mp4-producing command makes."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, data: bytes) -> Path:
        path = self.root / "out.mp4"
        path.write_bytes(data)
        return path

    def test_a_faststart_mp4_is_accepted(self):
        path = self.write(_mp4(b"ftyp", b"moov", b"free", b"mdat"))
        ok, reason = verify_mp4_layout(path)
        self.assertTrue(ok, reason)

    def test_an_mp4_whose_index_follows_the_media_is_rejected(self):
        # This is what dropping -movflags +faststart produces: playable, but
        # a player streaming it must fetch the whole file before it starts.
        path = self.write(_mp4(b"ftyp", b"free", b"mdat", b"moov"))
        ok, reason = verify_mp4_layout(path)
        self.assertFalse(ok)
        self.assertIn("faststart", reason)

    def test_a_missing_index_is_rejected(self):
        ok, reason = verify_mp4_layout(self.write(_mp4(b"ftyp", b"mdat")))
        self.assertFalse(ok)
        self.assertIn("no moov index", reason)

    def test_a_foreign_brand_is_rejected(self):
        path = self.write(_mp4(b"ftyp", b"moov", b"mdat", brands=b"isomisom"))
        ok, reason = verify_mp4_layout(path)
        self.assertFalse(ok)
        self.assertIn("mp42", reason)

    def test_the_walk_does_not_read_the_media_payload(self):
        # mdat is the entire video. The walk must seek past it by its header
        # size, never read it, or validating a 4 GB file would load 4 GB.
        payload = b"\0" * (4 * 1024 * 1024)
        data = (
            _mp4(b"ftyp", b"moov")
            + (8 + len(payload)).to_bytes(4, "big") + b"mdat" + payload
        )
        path = self.write(data)
        reads = []
        real_open = Path.open

        def counting_open(self_path, *args, **kwargs):
            handle = real_open(self_path, *args, **kwargs)
            real_read = handle.read

            def read(size=-1):
                reads.append(size)
                return real_read(size)

            handle.read = read
            return handle

        with patch.object(Path, "open", counting_open):
            ok, reason = verify_mp4_layout(path)
        self.assertTrue(ok, reason)
        self.assertTrue(
            all(size is not None and 0 <= size <= 64 for size in reads),
            f"a read asked for more than a box header: {reads}",
        )

    def test_an_unreadable_output_fails_closed(self):
        ok, reason = verify_mp4_layout(self.root / "missing.mp4")
        self.assertFalse(ok)
        self.assertIn("could not read", reason)


class ApplePlaybackTests(unittest.TestCase):
    def test_without_the_swift_frontend_quick_look_is_used(self):
        # The Swift command-line frontend ships with Xcode, not with macOS,
        # so a Mac with only the Command Line Tools falls back to qlmanage
        # rather than skipping the check.
        with patch("mediate.validators.shutil.which", return_value=None), patch(
            "mediate.validators._verify_quicklook_playback",
            return_value=(True, "ok"),
        ) as quicklook:
            self.assertEqual(verify_apple_playback(Path("output.mp4")), (True, "ok"))
        quicklook.assert_called_once()

    def test_avfoundation_timeout_fails_closed(self):
        import subprocess

        with patch(
            "mediate.validators.shutil.which", return_value="/usr/bin/swift"
        ), patch(
            "mediate.validators.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["swift"], 30),
        ):
            ok, reason = verify_apple_playback(Path("output.mp4"))
        self.assertFalse(ok)
        self.assertIn("timed out", reason)


class CompiledCheckerTests(unittest.TestCase):
    """The checker is compiled once and cached; a bad cache is never a verdict."""

    def setUp(self):
        from mediate import validators

        self.validators = validators
        self.home = Path(tempfile.mkdtemp(prefix="mediate-checker-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        environment = patch.dict(os.environ, {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self._reset()
        self.addCleanup(self._reset)

    def _reset(self):
        self.validators._checker = None
        self.validators._checker_unavailable = False

    def _plant(self, script: str) -> Path:
        """Stand a shell script in for the cached binary."""
        target = self.validators._checker_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(script)
        target.chmod(0o755)
        return target

    def test_the_cached_checker_lives_under_the_users_own_cache(self):
        # It is executed, so it must not sit in a shared temp directory.
        target = self.validators._checker_path()
        self.assertEqual(target.parent, self.home / "Library" / "Caches" / "mediate")

    def test_a_cached_checker_is_used_without_compiling_or_interpreting(self):
        self._plant("#!/bin/sh\nexit 0\n")
        with patch("mediate.validators._compile_checker") as compiler, patch(
            "mediate.validators._apple_check_lock"
        ) as interpreter_lock:
            self.assertEqual(verify_apple_playback(Path("output.mp4")), (True, "ok"))
        compiler.assert_not_called()
        interpreter_lock.__enter__.assert_not_called()

    def test_a_not_playable_verdict_fails_without_a_second_opinion(self):
        self._plant("#!/bin/sh\necho 'playable=false' >&2\nexit 1\n")
        with patch("mediate.validators._apple_check_lock") as interpreter_lock:
            ok, reason = verify_apple_playback(Path("output.mp4"))
        self.assertFalse(ok)
        self.assertEqual(reason, "playable=false")
        interpreter_lock.__enter__.assert_not_called()

    def test_a_checker_that_dies_without_a_verdict_is_discarded(self):
        # Exit 3 is not one of the script's verdicts: the binary itself is
        # broken (a dyld abort after an OS upgrade looks like this), which
        # says nothing about the video. It must neither pass nor fail it.
        target = self._plant("#!/bin/sh\nexit 3\n")
        interpreted = subprocess.CompletedProcess([], 0, "", "")
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] == str(target):
                return real_run(argv, **kwargs)
            return interpreted

        with patch("mediate.validators.subprocess.run", side_effect=run) as runner:
            self.assertEqual(verify_apple_playback(Path("output.mp4")), (True, "ok"))
        self.assertFalse(target.exists())
        self.assertIn("-e", runner.call_args_list[-1].args[0])

    def test_a_checker_that_cannot_start_falls_back_to_the_interpreter(self):
        target = self._plant("not an executable format")
        target.chmod(0o644)
        interpreted = subprocess.CompletedProcess([], 0, "", "")
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] == str(target):
                return real_run(argv, **kwargs)
            return interpreted

        with patch("mediate.validators.subprocess.run", side_effect=run):
            self.assertEqual(verify_apple_playback(Path("output.mp4")), (True, "ok"))
        self.assertFalse(target.exists())

    def test_a_failed_compile_is_not_retried_for_every_video(self):
        with patch(
            "mediate.validators._compile_checker", return_value=False
        ) as compiler, patch(
            "mediate.validators.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            verify_apple_playback(Path("a.mp4"))
            verify_apple_playback(Path("b.mp4"))
        self.assertEqual(compiler.call_count, 1)

    @unittest.skipUnless(
        shutil.which("swiftc") and shutil.which("ffmpeg"), "needs swiftc and ffmpeg"
    )
    def test_a_real_compile_judges_real_media(self):
        clip = self.home / "clip.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip),
            ],
            check=True,
        )
        garbage = self.home / "garbage.mp4"
        garbage.write_bytes(b"this is not a movie" * 64)

        self.assertEqual(verify_apple_playback(clip), (True, "ok"))
        self.assertTrue(self.validators._checker_path().exists())
        self.assertFalse(verify_apple_playback(garbage)[0])
        # The verdict on garbage was the script's own, so the binary stays.
        self.assertTrue(self.validators._checker_path().exists())


if __name__ == "__main__":
    unittest.main()
