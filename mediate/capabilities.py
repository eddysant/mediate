"""Preflight checks for the external media toolchain mediate depends on."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .ffmpegcmd import HARDWARE_VIDEO_ENCODER

MINIMUM_FFMPEG = (6, 0)


@dataclass
class CapabilityReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def _run(args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _first_line(proc: subprocess.CompletedProcess) -> str:
    text = proc.stdout.strip() or proc.stderr.strip()
    return text.splitlines()[0] if text else "unknown version"


def _version_tuple(text: str) -> tuple[int, int] | None:
    match = re.search(r"\bversion\s+(\d+)\.(\d+)", text, re.IGNORECASE)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _install_hint() -> str:
    return "install/upgrade with `brew install ffmpeg webp` (or your system package manager)"


AVIF_INSTALL_HINT = "install with `brew install libavif` (or your system package manager)"
JXL_INSTALL_HINT = "install with `brew install jpeg-xl` (needed for --jpeg-xl)"


def _check_binary(name: str, report: CapabilityReport, hint: Optional[str] = None) -> bool:
    if shutil.which(name) is not None:
        return True
    report.errors.append(f"{name} is not on PATH; {hint or _install_hint()}")
    return False


def _check_cwebp(report: CapabilityReport) -> None:
    if not _check_binary("cwebp", report):
        return
    try:
        proc = _run(["cwebp", "-version"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"cwebp could not start: {exc}; {_install_hint()}")
        return
    if proc.returncode != 0:
        report.errors.append(f"cwebp self-check failed; {_install_hint()}")
        return
    report.versions["cwebp"] = _first_line(proc)


def _check_ffmpeg(
    report: CapabilityReport, *, require_animated_webp: bool = False
) -> None:
    have_ffmpeg = _check_binary("ffmpeg", report)
    have_ffprobe = _check_binary("ffprobe", report)
    if not (have_ffmpeg and have_ffprobe):
        return
    try:
        ffmpeg_version = _run(["ffmpeg", "-version"])
        ffprobe_version = _run(["ffprobe", "-version"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"FFmpeg toolchain could not start: {exc}; {_install_hint()}")
        return
    if ffmpeg_version.returncode != 0 or ffprobe_version.returncode != 0:
        report.errors.append(f"FFmpeg/ffprobe version check failed; {_install_hint()}")
        return
    ffmpeg_line = _first_line(ffmpeg_version)
    report.versions["ffmpeg"] = ffmpeg_line
    report.versions["ffprobe"] = _first_line(ffprobe_version)
    parsed = _version_tuple(ffmpeg_line)
    if parsed is None:
        report.warnings.append("could not parse FFmpeg version; capability smoke test will decide")
    elif parsed < MINIMUM_FFMPEG:
        report.warnings.append(
            f"FFmpeg {parsed[0]}.{parsed[1]} is older than the tested minimum "
            f"{MINIMUM_FFMPEG[0]}.{MINIMUM_FFMPEG[1]}; {_install_hint()}"
        )

    try:
        encoders = _run(["ffmpeg", "-hide_banner", "-encoders"])
        help_output = _run(["ffmpeg", "-hide_banner", "-h", "full"])
        demuxers = (
            _run(["ffmpeg", "-hide_banner", "-demuxers"])
            if require_animated_webp else None
        )
        decoders = (
            _run(["ffmpeg", "-hide_banner", "-decoders"])
            if require_animated_webp else None
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"FFmpeg capability listing failed: {exc}")
        return
    available = encoders.stdout + encoders.stderr
    for encoder in ("libx264", "aac"):
        if not re.search(rf"\b{re.escape(encoder)}\b", available):
            report.errors.append(
                f"FFmpeg is missing the {encoder} encoder; install a full FFmpeg build "
                "with GPL/libx264 support"
            )
    full_help = help_output.stdout + help_output.stderr
    if "-progress" not in full_help:
        report.errors.append("FFmpeg lacks -progress support required for conversion feedback")
    if "-display_rotation" not in full_help:
        report.warnings.append(
            "FFmpeg lacks -display_rotation; rotated re-encodes will fail safely. "
            "Upgrade FFmpeg to preserve rotation metadata"
        )
    if require_animated_webp:
        demuxer_output = demuxers.stdout + demuxers.stderr
        decoder_output = decoders.stdout + decoders.stderr
        has_demuxer = re.search(
            r"^\s*D\s+webp_anim\s", demuxer_output, re.MULTILINE
        )
        has_decoder = re.search(
            r"^\s*V\S*\s+webp_anim\s", decoder_output, re.MULTILINE
        )
        if not has_demuxer or not has_decoder:
            report.errors.append(
                "FFmpeg lacks native animated WebP decoding/demuxing; upgrade to "
                "FFmpeg 9 or newer to convert animated .webp files"
            )
    if report.errors:
        return

    try:
        with tempfile.TemporaryDirectory(prefix="mediate-preflight-") as temp:
            output = Path(temp) / "smoke.mp4"
            encode = _run([
                "ffmpeg", "-nostdin", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=size=16x16:rate=10:duration=0.2",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-t", "0.2", "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-movflags", "faststart", str(output),
            ])
            if encode.returncode != 0 or not output.is_file() or output.stat().st_size == 0:
                detail = (encode.stderr.strip().splitlines() or ["no diagnostic"])[-1]
                report.errors.append(
                    f"FFmpeg h264/AAC/MP4 smoke encode failed: {detail}; {_install_hint()}"
                )
                return
            probe = _run([
                "ffprobe", "-v", "error", "-of", "json", "-show_streams", str(output)
            ])
            try:
                streams = json.loads(probe.stdout).get("streams", [])
            except json.JSONDecodeError:
                streams = []
            codecs = {stream.get("codec_name") for stream in streams}
            if probe.returncode != 0 or not {"h264", "aac"}.issubset(codecs):
                report.errors.append(
                    "ffprobe JSON stream inventory failed on a generated MP4; "
                    "install matching ffmpeg and ffprobe builds"
                )
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"FFmpeg smoke test could not complete: {exc}; {_install_hint()}")


def _check_hardware_encoder(report: CapabilityReport) -> None:
    """--hardware is useless without the platform encoder actually built in.

    Checked up front rather than per file: discovering it at the first video
    would leave a long run failing one job at a time with an ffmpeg error
    that never names the flag that asked for it.
    """
    try:
        encoders = _run(["ffmpeg", "-hide_banner", "-encoders"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"could not list FFmpeg encoders: {exc}")
        return
    available = encoders.stdout + encoders.stderr
    if not re.search(rf"\b{re.escape(HARDWARE_VIDEO_ENCODER)}\b", available):
        report.errors.append(
            f"--hardware needs the {HARDWARE_VIDEO_ENCODER} encoder, which this "
            "FFmpeg build does not have"
            f". Drop --hardware (or {_install_hint()})"
        )
        return
    report.versions["hardware encoder"] = HARDWARE_VIDEO_ENCODER


def _check_avifenc(report: CapabilityReport) -> None:
    if not _check_binary("avifenc", report, AVIF_INSTALL_HINT):
        return
    try:
        proc = _run(["avifenc", "--version"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"avifenc could not start: {exc}; {AVIF_INSTALL_HINT}")
        return
    if proc.returncode not in (0, 1):  # avifenc --version exits 1 on some builds
        report.errors.append(f"avifenc self-check failed; {AVIF_INSTALL_HINT}")
        return
    report.versions["avifenc"] = _first_line(proc)


_heic_support: Optional[bool] = None
_heic_support_lock = threading.Lock()


def ffmpeg_heic_support() -> bool:
    """Whether FFmpeg can read HEIC stills, probed once per process.

    HEIC is ISOBMFF carrying HEVC, so the mov/mp4 demuxer plus an hevc
    decoder is what actually matters — there is no separate "heic" demuxer to
    look for.

    classify_job calls this from worker threads, so the probe is locked like
    ffprobe's in probe.py: unsynchronised, eight workers hitting their first
    HEIC together would each spawn both ffmpeg processes to compute one
    boolean.
    """
    global _heic_support
    with _heic_support_lock:
        if _heic_support is not None:
            return _heic_support
        try:
            demuxers = _run(["ffmpeg", "-hide_banner", "-demuxers"])
            decoders = _run(["ffmpeg", "-hide_banner", "-decoders"])
        except (OSError, subprocess.TimeoutExpired):
            _heic_support = False
            return _heic_support
        demuxer_output = demuxers.stdout + demuxers.stderr
        decoder_output = decoders.stdout + decoders.stderr
        _heic_support = ("mov,mp4" in demuxer_output or "mov " in demuxer_output) and (
            re.search(r"^\s*V\S*\s+hevc\s", decoder_output, re.MULTILINE) is not None
        )
        return _heic_support


def _check_heic(report: CapabilityReport) -> None:
    if shutil.which("sips"):
        return
    if ffmpeg_heic_support():
        report.versions["heic decoder"] = "ffmpeg (mov/mp4 demuxer + hevc)"
        return
    report.errors.append(
        "--convert-heic needs sips or an FFmpeg build that reads HEIC "
        "stills (mov/mp4 demuxer plus an hevc decoder); " + _install_hint()
    )


def _check_jxl(report: CapabilityReport) -> None:
    # djxl is required as much as cjxl: it is what proves each repacked JPEG
    # can be rebuilt before the original is disposed of.
    have_cjxl = _check_binary("cjxl", report, JXL_INSTALL_HINT)
    have_djxl = _check_binary("djxl", report, JXL_INSTALL_HINT)
    if not (have_cjxl and have_djxl):
        return
    try:
        proc = _run(["cjxl", "--version"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.errors.append(f"cjxl could not start: {exc}; {JXL_INSTALL_HINT}")
        return
    if proc.returncode != 0:
        report.errors.append(f"cjxl self-check failed; {JXL_INSTALL_HINT}")
        return
    report.versions["cjxl"] = _first_line(proc)


def check_media_capabilities(
    *, require_video: bool, require_photos: bool, require_animated_webp: bool = False,
    require_avif: bool = False, require_heic: bool = False,
    require_hardware: bool = False, require_jxl: bool = False,
) -> CapabilityReport:
    report = CapabilityReport()
    if require_video or require_animated_webp:
        _check_ffmpeg(report, require_animated_webp=require_animated_webp)
        if require_hardware and not report.errors:
            _check_hardware_encoder(report)
    if require_photos:
        _check_cwebp(report)
    if require_avif:
        _check_avifenc(report)
    if require_jxl:
        _check_jxl(report)
    if require_heic:
        _check_heic(report)
    return report
