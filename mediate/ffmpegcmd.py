"""Building the ffmpeg argv for one conversion.

FFmpeg's defaults are the hazard here: left to itself it picks a "best"
stream per type and drops the rest, re-derives metadata, and bakes rotation
into the pixels. So every command is written out explicitly — each stream
mapped by its absolute index, each track's identity and dispositions copied
across, rotation handled in a separate display-matrix pass.

Nothing in this module touches the filesystem or runs a process; it turns an
inventory into an argument list, which is what lets the stream-mapping rules
be tested without media.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from .inventory import (
    COLOR_FIELDS,
    audio_stream_label,
    inventory_streams,
    is_commentary_stream,
    preservable_artwork_streams,
    preservable_subtitle_streams,
    primary_video_streams,
)

# x264 speed/efficiency presets, slowest-compressing first. The default was
# "slow" until it was measured: on grainy 1080p it took 2.7x as long as
# "medium" and produced a *larger* file, because its psy settings spend bits
# preserving grain at crf 18. On clean footage the SSIM difference against
# the source was 0.000005. "medium" is x264's own default for the same
# reason.
X264_PRESETS = (
    "veryslow", "slower", "slow", "medium", "fast",
    "faster", "veryfast", "superfast", "ultrafast",
)
DEFAULT_ENCODE_PRESET = "medium"

# VideoToolbox is constant-quality on Apple silicon; 75 is the value that
# matched libx264 -crf 18's file size in testing (SSIM 0.925 vs 0.933) while
# encoding about five times faster. Quality per byte is genuinely lower,
# which is why hardware encoding is opt-in and never a default.
HARDWARE_VIDEO_ENCODER = "h264_videotoolbox"
HARDWARE_QUALITY = "75"

# libx264 constant quality. It was 18, which turned AV1/VP9 WebMs into MP4s
# 3-5x their size (32-144 MB -> 179-480 MB). Measured on 60s segments (M-series,
# preset medium, SSIM against the segment):
#
#   crf   640x480 kbps  SSIM      1080p kbps  SSIM
#   18        1054     0.9943       18157    0.9931
#   20         861     0.9924       14970    0.9901
#   22         686     0.9903       12011    0.9862
#   23         610     0.9892       10745    0.9840
#
# 22 is ~35% smaller than 18 for a loss well under one SSIM point, and still
# below x264's own default of 23. h264 cannot match AV1/VP9 at any sane crf;
# for those sources the size guard (and --dispose-larger) is the protection.
DEFAULT_CRF = "22"

# The 10-bit path, for sources an 8-bit h264 encode would downgrade (10-bit,
# HLG/PQ HDR). HEVC Main10 in an hvc1-tagged MP4 is what Apple devices play
# natively for HDR, so this keeps the bit depth and the transfer function
# instead of asking for --allow-video-downgrade. Measured on a 30s 1080p30
# HLG AV1 segment whose video averaged 4014 kbps (preset medium):
#
#   crf 20  9214 kbps  SSIM 0.9297      crf 26  5171 kbps  SSIM 0.9245
#   crf 22  7609 kbps  SSIM 0.9284      crf 28  4241 kbps  SSIM 0.9214
#   crf 24  6281 kbps  SSIM 0.9268      VideoToolbox q55  10949 kbps  0.9280
#
# 26 keeps the quality steps small while not doubling the file. Even 28 does
# not get under an AV1 source, so for AV1 the size guard decides; HEVC can
# match AV1's size only by giving up quality AV1 did not.
HEVC10_ENCODER = "libx265"
HEVC10_CRF = "26"
HEVC10_PIXEL_FORMAT = "yuv420p10le"
HARDWARE_HEVC10_ENCODER = "hevc_videotoolbox"
# Not size-matched: VideoToolbox's q55 was already 2.7x the source above,
# with no quality gained over libx265 crf 22. 50 is a lower starting point.
HARDWARE_HEVC10_QUALITY = "50"
# VideoToolbox takes 10-bit input as P010, not planar yuv420p10le.
HARDWARE_HEVC10_PIXEL_FORMAT = "p010le"

# AAC bitrate per channel. A flat 256k was more than the whole of some
# sources: a 640x480 WebM averaging ~300 kbps (Opus audio included) came
# out with 256k of AAC alone. 80k per channel is 160k for stereo — the
# range AAC-LC is generally transparent at — and gives surround the
# bitrate the old flat value starved it of (5.1 now gets 384k, not 256k).
# Surround channels share redundancy, so they get 64k each.
AAC_KBPS_PER_CHANNEL = 80
AAC_KBPS_PER_SURROUND_CHANNEL = 64
AAC_MIN_KBPS = 96
AAC_MAX_KBPS = 512

# How hard a still encoder should work, named by intent rather than by
# number because the two encoders' own scales run in opposite directions:
# cwebp's -z rises with effort, avifenc's --speed falls with it. One
# user-facing name mapped onto a raw number would invert between formats.
#
# Measured on 3024x4032 stills (M2, lossless):
#
#   cwebp      default (= -z 6)   3.97 MB  4.7s      detailed image
#              fast    (= -z 3)   4.09 MB  3.4s   -28% time, +3% size
#              max     (= -z 9)   3.93 MB 20.4s   +4.3x time, -1% size
#   avifenc    default (= sp 6)   5.24 MB  2.0s
#              fast    (= sp 10)  5.99 MB  0.6s   -70% time, +14% size
#              max     (= sp 0)   4.71 MB 60.8s  +30x time, -10% size
#
# So the shipped default stays put: `max` is never worth its time for WebP,
# and `fast` trades size for it. cwebp's -mt is deliberately absent — it
# made no measurable difference to a lossless encode at any size, which is
# also why the worker pool is left uncapped for photo-only runs.
PHOTO_EFFORTS = ("fast", "default", "max")
DEFAULT_PHOTO_EFFORT = "default"
_CWEBP_EFFORT = {"fast": ["-z", "3"], "max": ["-z", "9"]}
_AVIFENC_EFFORT = {"fast": ["--speed", "10"], "max": ["--speed", "0"]}
# cjxl repacking a JPEG (--lossless_jpeg) only re-does the entropy coding,
# so effort moves little. Measured on a 12 MP and a 25 MB JPEG: -e 3, 5 and
# 7 (the default) gave identical sizes in ~0.3s/0.6s; -e 9 was 0.3-0.5%
# smaller for 10x the time (3.1s/3.9s). -e 1 was 2-12% larger.
_CJXL_EFFORT = {"fast": ["-e", "3"], "max": ["-e", "9"]}

# ffprobe's chroma_location names, in the H.264 figure E-1 order that the
# h264_metadata bitstream filter's chroma_sample_loc_type uses.
CHROMA_SAMPLE_LOC_TYPES = {
    "left": 0,
    "center": 1,
    "topleft": 2,
    "top": 3,
    "bottomleft": 4,
    "bottom": 5,
}


def _hardware_metadata_args(inventory: Optional[dict], hevc10: bool = False) -> List[str]:
    """Rewrite the one declaration VideoToolbox refuses to write.

    h264_videotoolbox ignores -chroma_sample_location, so a hardware-encoded
    output loses the source's chroma siting and the strict validator rejects
    the conversion outright ("chroma_location changed: source left, output
    None") — which is the safety net working, but it made --hardware fail on
    any file that declared siting. The h264_metadata bitstream filter patches
    the VUI of the encoder's own output, in the same pass and without
    touching a pixel (verified SSIM 1.000000), so the declaration survives.
    """
    if not inventory:
        return []
    videos = primary_video_streams(inventory)
    if not videos:
        return []
    location = videos[0].get("color", {}).get("chroma_location")
    loc_type = CHROMA_SAMPLE_LOC_TYPES.get(location)
    if loc_type is None:
        return []
    bsf = "hevc_metadata" if hevc10 else "h264_metadata"
    return ["-bsf:v", f"{bsf}=chroma_sample_loc_type={loc_type}"]


def _video_encoder_args(preset: str, hardware: bool, hevc10: bool = False) -> List[str]:
    """How to encode the picture: hardware, or libx264/libx265 at `preset`.

    x264 and x265 share the preset names, so --encode-preset means the same
    thing on both paths.
    """
    if hevc10:
        if hardware:
            return [
                "-c:v:0", HARDWARE_HEVC10_ENCODER, "-profile:v:0", "main10",
                "-q:v", HARDWARE_HEVC10_QUALITY,
            ]
        return [
            "-c:v:0", HEVC10_ENCODER, "-preset", preset, "-crf", HEVC10_CRF,
            "-profile:v:0", "main10", "-x265-params", "log-level=error",
        ]
    if hardware:
        return ["-c:v:0", HARDWARE_VIDEO_ENCODER, "-q:v", HARDWARE_QUALITY]
    return ["-c:v:0", "libx264", "-preset", preset, "-crf", DEFAULT_CRF]


def _video_pixel_format(hardware: bool, hevc10: bool) -> str:
    if not hevc10:
        return "yuv420p"
    return HARDWARE_HEVC10_PIXEL_FORMAT if hardware else HEVC10_PIXEL_FORMAT


def aac_bitrate_kbps(stream: dict) -> int:
    """The AAC bitrate for one source audio track, from its channel count."""
    try:
        channels = int(stream.get("channels") or 2)
    except (TypeError, ValueError):
        channels = 2
    channels = max(1, channels)
    per_channel = AAC_KBPS_PER_CHANNEL if channels <= 2 else AAC_KBPS_PER_SURROUND_CHANNEL
    return max(AAC_MIN_KBPS, min(AAC_MAX_KBPS, per_channel * channels))


def _audio_encoder_args(inventory: dict) -> List[str]:
    args = ["-c:a", "aac"]
    for audio_index, stream in enumerate(inventory_streams(inventory, "audio")):
        args.extend([f"-b:a:{audio_index}", f"{aac_bitrate_kbps(stream)}k"])
    return args


def _video_mapping_args(inventory: dict) -> List[str]:
    """Map the primary picture and each preservable stream by absolute index."""
    primary = primary_video_streams(inventory)[0]
    primary_index = primary.get("index")
    args = ["-map", f"0:{primary_index}" if primary_index is not None else "0:v:0"]
    for audio_index, stream in enumerate(inventory_streams(inventory, "audio")):
        source_index = stream.get("index")
        args.extend(["-map", f"0:{source_index}" if source_index is not None else f"0:a:{audio_index}"])
        args.extend([
            f"-map_metadata:s:a:{audio_index}",
            f"0:s:a:{audio_index}",
        ])
        tags = stream.get("tags", {})
        language = tags.get("language")
        if language:
            args.extend([f"-metadata:s:a:{audio_index}", f"language={language}"])
        title = audio_stream_label(stream)
        if not title and is_commentary_stream(stream):
            title = "Commentary"
        if title:
            # MOV reports this field as `name` or `handler_name`; Matroska
            # generally reports `title`. Older FFmpeg MP4 muxers only retain
            # handler_name, so write both forms and validate them equivalently.
            args.extend([
                f"-metadata:s:a:{audio_index}", f"title={title}",
                f"-metadata:s:a:{audio_index}", f"handler_name={title}",
            ])
        dispositions = [
            name for name, enabled in stream.get("disposition", {}).items()
            if enabled
        ]
        args.extend([
            f"-disposition:a:{audio_index}",
            "+".join(dispositions) if dispositions else "0",
        ])
    for subtitle_index, stream in enumerate(preservable_subtitle_streams(inventory)):
        source_index = stream.get("index")
        args.extend(["-map", f"0:{source_index}"])
        tags = stream.get("tags", {})
        for name in ("language", "title"):
            if tags.get(name):
                args.extend([
                    f"-metadata:s:s:{subtitle_index}", f"{name}={tags[name]}"
                ])
        dispositions = [
            name for name, enabled in stream.get("disposition", {}).items()
            if enabled
        ]
        args.extend([
            f"-disposition:s:{subtitle_index}",
            "+".join(dispositions) if dispositions else "0",
        ])
    for artwork_index, stream in enumerate(preservable_artwork_streams(inventory), 1):
        source_index = stream.get("index")
        if source_index is None:
            continue
        args.extend(["-map", f"0:{source_index}"])
        args.extend([f"-disposition:v:{artwork_index}", "attached_pic"])
    return args


def _preserved_stream_codec_args(inventory: dict) -> List[str]:
    args: List[str] = []
    if preservable_subtitle_streams(inventory):
        args.extend(["-c:s", "mov_text"])
    for artwork_index, _stream in enumerate(preservable_artwork_streams(inventory), 1):
        args.extend([f"-c:v:{artwork_index}", "copy"])
    return args


def _video_metadata_args(inventory: dict) -> List[str]:
    """Carry source colour declarations onto the primary output video."""
    videos = primary_video_streams(inventory)
    if not videos:
        return []
    video = videos[0]
    args: List[str] = []
    option_names = {
        "color_range": "color_range",
        "color_space": "colorspace",
        "color_transfer": "color_trc",
        "color_primaries": "color_primaries",
        "chroma_location": "chroma_sample_location",
    }
    for field in COLOR_FIELDS:
        value = video.get("color", {}).get(field)
        if value and value != "unknown":
            args.extend([f"-{option_names[field]}:v:0", str(value)])
    return args


def _build_rotation_command(
    input_path: Path,
    output_path: Path,
    inventory: dict,
    copy_video: bool = False,
    hevc10: bool = False,
) -> List[str]:
    """Remux an encoded MP4 while writing an explicit display matrix.

    FFmpeg preserves a display matrix during stream copy, but does not carry
    it through video encoding. Its legacy output `rotate` metadata also has
    container/version-dependent behaviour, so a short second pass applies the
    documented input-side display override and copies the encoded streams.
    """
    rotation = primary_video_streams(inventory)[0].get("rotation")
    return [
        "ffmpeg", "-nostdin", "-y",
        "-display_rotation:v:0", str(rotation),
        "-i", str(input_path),
        "-map", "0:v?", "-map", "0:a?", "-map", "0:s?",
        "-map_metadata", "0", "-map_metadata:s:v:0", "0:s:v:0",
        "-map_chapters", "0",
        "-c", "copy",
        *_video_metadata_args(inventory),
        "-tag:v:0", _output_video_tag(inventory, copy_video, hevc10),
        "-tag:a", "mp4a",
        "-brand", "mp42", "-movflags", "+faststart",
        str(output_path),
    ]


def _build_command(
    kind: str,
    input_path: Path,
    output_path: Path,
    inventory: Optional[dict] = None,
    repair: bool = False,
    copy_video: bool = False,
    output_format: str = "webp",
    encode_preset: str = DEFAULT_ENCODE_PRESET,
    hardware: bool = False,
    photo_effort: str = DEFAULT_PHOTO_EFFORT,
    hevc10: bool = False,
) -> List[str]:
    if kind == "photo":
        if output_format == "jxl":
            # Only ever a JPEG source (photo_format in converters): repacked,
            # not re-encoded, so djxl can rebuild the original JPEG byte for
            # byte -- which verify_jxl_reconstructs_jpeg proves before the
            # original is disposed of. Explicit rather than cjxl's implicit
            # default for JPEG input, which is a default and could change.
            return [
                "cjxl", "--quiet", "--lossless_jpeg=1",
                *_CJXL_EFFORT.get(photo_effort, []),
                str(input_path), str(output_path),
            ]
        if output_format == "avif":
            return [
                "avifenc", "--lossless", "--jobs", "all",
                *_AVIFENC_EFFORT.get(photo_effort, []),
                str(input_path), str(output_path),
            ]
        # No -preset here, and never one after -lossless: cwebp's -preset
        # resets the whole parameter set, including the lossless flag, so
        # `-lossless ... -preset photo` silently produced a *lossy* file
        # whose originals were then disposed of. Measured on a PNG source:
        # with the preset the decode differed from the source at 31 dB PSNR;
        # without it the decode is pixel-identical. `-preset photo` placed
        # *before* -lossless is merely inert — it only tunes lossy
        # parameters — so dropping it is the honest fix, and
        # `verify_webp_is_lossless` now checks the claim rather than
        # trusting the argument list.
        return [
            "cwebp", "-lossless", "-metadata", "all",
            *_CWEBP_EFFORT.get(photo_effort, []),
            str(input_path), "-o", str(output_path),
        ]
    if kind == "video":
        if inventory is None:
            raise ValueError("video conversion requires a stream inventory")
        input_repair = [
            "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
        ] if repair else []
        return [
            "ffmpeg", "-nostdin", "-y", *input_repair,
            "-noautorotate", "-i", str(input_path),
            *_video_mapping_args(inventory),
            "-map_metadata", "0", "-map_metadata:s:v:0", "0:s:v:0",
            "-map_chapters", "0",
            *(
                ["-c:v:0", "copy"]
                if copy_video
                else _video_encoder_args(encode_preset, hardware, hevc10)
            ),
            *_audio_encoder_args(inventory),
            *_preserved_stream_codec_args(inventory),
            *([] if copy_video else [
                "-pix_fmt", _video_pixel_format(hardware, hevc10),
                "-vf", (
                    "setpts=N/FRAME_RATE/TB,pad=ceil(iw/2)*2:ceil(ih/2)*2"
                    if repair else "pad=ceil(iw/2)*2:ceil(ih/2)*2"
                ),
            ]),
            *(["-fps_mode", "passthrough"] if repair else []),
            *_video_metadata_args(inventory),
            *(
                _hardware_metadata_args(inventory, hevc10)
                if hardware and not copy_video
                else []
            ),
            "-tag:v:0", _output_video_tag(inventory, copy_video, hevc10),
            "-tag:a", "mp4a",
            "-brand", "mp42", "-movflags", "+faststart",
            str(output_path),
        ]
    if kind in ("gif", "webp"):
        return [
            "ffmpeg", "-nostdin", "-y", "-i", str(input_path),
            "-tag:v:0", "avc1", "-brand", "mp42", "-movflags", "+faststart",
            "-pix_fmt", "yuv420p",
            *_video_encoder_args(encode_preset, hardware),
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            str(output_path),
        ]
    raise ValueError(f"unknown job kind: {kind}")


def _build_remux_command(
    input_path: Path,
    output_path: Path,
    inventory: dict,
    repair: bool = False,
) -> List[str]:
    """Remux into MP4 with ``-c copy`` — no re-encoding."""
    input_repair = [
        "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err",
    ] if repair else []
    return [
        "ffmpeg", "-nostdin", "-y", *input_repair,
        "-noautorotate", "-i", str(input_path),
        *_video_mapping_args(inventory),
        "-map_metadata", "0", "-map_metadata:s:v:0", "0:s:v:0",
        "-map_chapters", "0",
        "-c", "copy",
        *_preserved_stream_codec_args(inventory),
        *_video_metadata_args(inventory),
        "-tag:v:0", _apple_video_tag(inventory), "-tag:a", "mp4a",
        "-brand", "mp42", "-movflags", "+faststart",
        str(output_path),
    ]


def _output_video_tag(inventory: dict, copy_video: bool, hevc10: bool) -> str:
    if copy_video:
        return _apple_video_tag(inventory)
    return "hvc1" if hevc10 else "avc1"


def _apple_video_tag(inventory: dict) -> str:
    videos = primary_video_streams(inventory)
    return "hvc1" if videos and videos[0].get("codec_name") == "hevc" else "avc1"
