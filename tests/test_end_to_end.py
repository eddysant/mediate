"""One real run of `cli.main()` over a real library, start to finish.

Everything else is tested in pieces: `test_cli_main.py` drives `main()` with
conversion stubbed out, and `test_ffmpeg_integration.py` calls `process_job`
directly on real media. Neither exercises the whole chain — scan, plan,
convert, validate, transact, dispose, journal — in one invocation, and that
chain is precisely the one whose failure mode is a lost file.

So these tests build a small library of genuine media, run the CLI over it
the way a person would, and then assert on the filesystem: the outputs are
real and playable, every original is accounted for in the graveyard, the
files that should have been left alone are byte-identical, and nothing
half-finished is left behind.

Disposal goes to a graveyard under the temporary directory, and `HOME` is
redirected regardless, so neither the developer's Trash nor their probe
cache is touched.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mediate import cli
from mediate.probe import video_health
from mediate.inventory import inventory_streams, primary_video_streams, video_inventory
from mediate.transaction import TRANSACTION_PREFIX
from mediate.validators import verify_avif_is_lossless, verify_mp4_layout


def _ffmpeg_has_encoder(name: str) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True
    )
    return proc.returncode == 0 and name in proc.stdout


@unittest.skipUnless(
    shutil.which("ffmpeg")
    and shutil.which("ffprobe")
    and shutil.which("cwebp")
    and _ffmpeg_has_encoder("libx264")
    and _ffmpeg_has_encoder("aac"),
    "FFmpeg, ffprobe, cwebp, libx264 and aac are required for end-to-end tests",
)
class EndToEndRunTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "library"
        self.graveyard = base / "graveyard"
        self.home = base / "home"
        self.log = base / "conversion.log"
        for directory in (self.root, self.root / "nested", self.home):
            directory.mkdir(parents=True)

        # Neither the real Trash nor the real probe cache may be involved:
        # both are reached through Path.home().
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.home / "data"),
                "XDG_CACHE_HOME": str(self.home / "cache"),
                "MEDIATE_CONFIG": "/nonexistent",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

        self.photo = self.root / "snapshot.jpg"
        self.legacy = self.root / "nested" / "camcorder.avi"
        self.ready = self.root / "nested" / "already-h264.mkv"
        self.standard = self.root / "standard.mp4"
        self.build_library()

    def ffmpeg(self, *args: str) -> None:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-y", "-v", "error", *map(str, args)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def require_encoders(self, *names: str) -> None:
        missing = [name for name in names if not _ffmpeg_has_encoder(name)]
        if missing:
            self.skipTest(f"FFmpeg encoder(s) unavailable: {', '.join(missing)}")

    def build_library(self):
        self.require_encoders("mpeg4", "ac3", "mjpeg")
        # A photo, in a nested-free spot, with a capture date to preserve.
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=1:duration=1",
            "-frames:v", "1", "-c:v", "mjpeg", self.photo,
        )
        if shutil.which("exiftool"):
            subprocess.run(
                ["exiftool", "-overwrite_original",
                 "-EXIF:DateTimeOriginal=2019:07:04 11:22:33", str(self.photo)],
                capture_output=True, text=True, check=True,
            )
        # A legacy container needing a real encode of both streams.
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-c:a", "ac3", self.legacy,
        )
        # Already h264/yuv420p + AAC, but in Matroska: a remux, not an encode.
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", self.ready,
        )
        # Already standard: must not be touched at all.
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=12:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", self.standard,
        )

    def run_cli(self, *extra: str) -> int:
        # --allow-larger: these fixtures are a second of test pattern, which
        # a lossless encode grows. The tests here are about the pipeline; the
        # size guard that is now the default has its own tests below.
        # --dispose-larger: the pipeline under test ends in disposal, which a
        # larger output alone no longer authorises.
        return self.run_cli_with_defaults("--allow-larger", "--dispose-larger", *extra)

    def run_cli_with_defaults(self, *extra: str) -> int:
        return cli.main([str(self.root), "--log-file", str(self.log), *extra])

    def assertNothingHalfFinished(self):
        """No temp outputs, and no transaction left pending anywhere."""
        partials = [p.name for p in self.root.rglob(".*.part.*")]
        self.assertEqual(partials, [], f"temp outputs left behind: {partials}")
        pending = [
            p.name for p in self.root.rglob(f"{TRANSACTION_PREFIX}*") if p.is_dir()
        ]
        self.assertEqual(pending, [], f"transactions left pending: {pending}")

    def photo_capture_dates(self, path: Path) -> set:
        from mediate.validators import _photo_capture_dates

        return _photo_capture_dates(path)

    def test_a_dry_run_changes_nothing_at_all(self):
        before = {p: p.stat().st_mtime_ns for p in sorted(self.root.rglob("*"))}

        self.assertEqual(self.run_cli("--dry-run", "--graveyard", str(self.graveyard)), 0)

        after = {p: p.stat().st_mtime_ns for p in sorted(self.root.rglob("*"))}
        self.assertEqual(after, before, "a dry run modified the library")
        self.assertFalse(self.graveyard.exists(), "a dry run created the graveyard")
        self.assertNothingHalfFinished()

    def test_a_real_run_converts_disposes_and_leaves_nothing_behind(self):
        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard), "--workers", "2"), 0)

        photo_out = self.root / "snapshot.webp"
        legacy_out = self.legacy.with_suffix(".mp4")
        ready_out = self.ready.with_suffix(".mp4")

        # Every conversion produced its intended output, and the originals
        # moved to the graveyard at their original relative paths.
        for source, output in (
            (self.photo, photo_out),
            (self.legacy, legacy_out),
            (self.ready, ready_out),
        ):
            with self.subTest(source=source.name):
                self.assertTrue(output.exists(), f"{output.name} was not produced")
                self.assertFalse(source.exists(), f"{source.name} was not disposed of")
                relative = source.relative_to(self.root)
                self.assertTrue(
                    (self.graveyard / relative).exists(),
                    f"{relative} is not in the graveyard",
                )

        # The videos are genuinely standard and genuinely decodable.
        for output in (legacy_out, ready_out):
            with self.subTest(output=output.name):
                self.assertTrue(video_health(output)["ok"])
                inventory = video_inventory(output)
                video = primary_video_streams(inventory)[0]
                self.assertEqual(video["codec_name"], "h264")
                self.assertEqual(video["pix_fmt"], "yuv420p")
                audio = inventory_streams(inventory, "audio")
                self.assertEqual(len(audio), 1)
                self.assertEqual(audio[0]["codec_name"], "aac")

        if shutil.which("exiftool"):
            self.assertIn(
                "2019-07-04 11:22:33",
                self.photo_capture_dates(photo_out),
                "the photo's capture date did not survive the conversion",
            )

        self.assertNothingHalfFinished()
        self.assertTrue(self.log.exists() and self.log.stat().st_size > 0)
        self.assertTrue((self.root / ".mediate-run.json").exists())

    def test_photo_slap_marks_follow_converted_files(self):
        sidecar = self.root / ".photo-slap.json"

        def marks():
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            return sorted(data["favorites"]), data["ratings"]

        sidecar.write_text(json.dumps({
            "version": 1,
            "favorites": ["nested/camcorder.avi", "standard.mp4"],
            "ratings": {"snapshot.jpg": 5, "nested/already-h264.mkv": 2},
        }), encoding="utf-8")
        with patch("mediate.photoslap.is_open", return_value=False):
            self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)
        self.assertEqual(marks(), (
            ["nested/camcorder.mp4", "standard.mp4"],
            {"snapshot.webp": 5, "nested/already-h264.mp4": 2},
        ))

    def test_photo_slap_marks_stay_on_an_original_that_is_kept(self):
        sidecar = self.root / ".photo-slap.json"
        sidecar.write_text(json.dumps({
            "version": 1, "ratings": {"nested/already-h264.mkv": 2},
        }), encoding="utf-8")
        with patch("mediate.photoslap.is_open", return_value=False):
            self.assertEqual(self.run_cli("--keep-originals"), 0)
        self.assertEqual(
            json.loads(sidecar.read_text(encoding="utf-8"))["ratings"],
            {"nested/already-h264.mkv": 2, "nested/already-h264.mp4": 2},
        )

    def test_a_converted_photo_is_pixel_identical_to_its_source(self):
        """Lossless must mean lossless, measured on the pixels themselves.

        mediate disposes of the original, so "lossless WebP" is a promise
        about the only remaining copy. It was once broken silently: cwebp's
        -preset resets the parameters it follows, so `-lossless ... -preset
        photo` wrote a lossy VP8 file that passed every check there was.
        This test decodes the output and compares it to the source, which is
        the one assertion that cannot be satisfied by a lossy encode.
        """
        if not shutil.which("dwebp"):
            self.skipTest("dwebp is required to decode the output for comparison")
        # A PNG source, so there is no JPEG decode to make the comparison
        # ambiguous: the bytes going in are the pixels to get back.
        source = self.root / "lossless-me.png"
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=1:duration=1",
            "-frames:v", "1", source,
        )

        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)

        output = source.with_suffix(".webp")
        self.assertTrue(output.exists(), "the photo was not converted")
        decoded = self.root / "decoded.png"
        subprocess.run(
            ["dwebp", "-quiet", str(output), "-o", str(decoded)],
            capture_output=True, text=True, check=True,
        )
        original = self.graveyard / "lossless-me.png"
        self.assertTrue(original.exists(), "the source was not disposed of")
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(original),
             "-i", str(decoded), "-lavfi", "[0:v][1:v]psnr=stats_file=-",
             "-f", "null", "-"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "psnr_avg:inf", proc.stdout,
            f"the conversion was not lossless: {proc.stdout.strip()}",
        )

    def test_every_converted_mp4_is_faststart_and_mp42_branded(self):
        """Both are in every mp4 command; neither was ever checked."""
        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)

        produced = [
            self.legacy.with_suffix(".mp4"),  # a full encode
            self.ready.with_suffix(".mp4"),   # a stream-copy remux
        ]
        for output in produced:
            with self.subTest(output=output.name):
                self.assertTrue(output.exists())
                ok, reason = verify_mp4_layout(output)
                self.assertTrue(ok, reason)

    def test_a_wide_gamut_photo_keeps_its_colour_profile(self):
        """A dropped ICC profile shifts colour and looks like nothing."""
        if not shutil.which("exiftool"):
            self.skipTest("exiftool is required to embed and read an ICC profile")
        profile = Path("/System/Library/ColorSync/Profiles/Display P3.icc")
        if not profile.exists():
            self.skipTest("no Display P3 profile available on this machine")
        source = self.root / "wide-gamut.png"
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=1:duration=1",
            "-frames:v", "1", source,
        )
        subprocess.run(
            ["exiftool", "-overwrite_original",
             f"-icc_profile<={profile}", str(source)],
            capture_output=True, text=True, check=True,
        )
        described = subprocess.run(
            ["exiftool", "-s", "-s", "-s", "-ICC_Profile:ProfileDescription",
             str(source)],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(described, "Display P3", "the fixture is not P3-tagged")

        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)

        output = source.with_suffix(".webp")
        self.assertTrue(output.exists(), "the photo was not converted")
        carried = subprocess.run(
            ["exiftool", "-s", "-s", "-s", "-ICC_Profile:ProfileDescription",
             str(output)],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(
            carried, "Display P3",
            "the output lost the source's colour profile",
        )

    def test_an_avif_conversion_is_lossless_and_keeps_its_profile(self):
        """The AVIF path, exercised for real rather than argued about."""
        if not (shutil.which("avifenc") and shutil.which("avifdec")):
            self.skipTest("libavif (avifenc/avifdec) is required")
        source = self.root / "to-avif.png"
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=1:duration=1",
            "-frames:v", "1", source,
        )

        self.assertEqual(
            self.run_cli(
                "--output-format", "avif", "--graveyard", str(self.graveyard)
            ),
            0,
        )

        output = source.with_suffix(".avif")
        self.assertTrue(output.exists(), "the photo was not converted to AVIF")
        ok, reason = verify_avif_is_lossless(output)
        self.assertTrue(ok, reason)
        # And prove it on the pixels, not just the colour box.
        decoded = self.root / "from-avif.png"
        subprocess.run(
            ["avifdec", str(output), str(decoded)],
            capture_output=True, text=True, check=True,
        )
        original = self.graveyard / "to-avif.png"
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(original),
             "-i", str(decoded), "-lavfi", "[0:v][1:v]psnr=stats_file=-",
             "-f", "null", "-"],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            "psnr_avg:inf", proc.stdout,
            f"the AVIF conversion was not lossless: {proc.stdout.strip()}",
        )

    def require_jpeg_xl(self):
        if not (shutil.which("cjxl") and shutil.which("djxl")):
            self.skipTest("jpeg-xl (cjxl/djxl) is required")

    def test_jpeg_xl_repacks_jpegs_and_leaves_other_photos_on_webp(self):
        self.require_jpeg_xl()
        png = self.root / "drawing.png"
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=1:duration=1",
            "-frames:v", "1", png,
        )
        original = self.photo.read_bytes()

        self.assertEqual(
            self.run_cli("--jpeg-xl", "--graveyard", str(self.graveyard)), 0
        )

        output = self.photo.with_suffix(".jxl")
        self.assertTrue(output.exists(), "the JPEG was not repacked as JPEG XL")
        self.assertFalse(self.photo.with_suffix(".webp").exists())
        self.assertEqual((self.graveyard / self.photo.name).read_bytes(), original)
        rebuilt = self.root.parent / "rebuilt.jpg"
        subprocess.run(
            ["djxl", "--quiet", str(output), str(rebuilt)],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(rebuilt.read_bytes(), original)
        if shutil.which("exiftool"):
            self.assertEqual(
                self.photo_capture_dates(output), {"2019-07-04 11:22:33"}
            )
        self.assertTrue(png.with_suffix(".webp").exists(), "the PNG left WebP")
        self.assertNothingHalfFinished()

    def test_jpeg_xl_passes_the_default_size_guard_on_a_real_sized_photo(self):
        # The fixtures elsewhere are too small to shrink, so this one is
        # photo-sized, and the run keeps every default: a repack that grew
        # would be refused here.
        self.require_jpeg_xl()
        self.photo.unlink()
        photo = self.root / "holiday.jpg"
        self.ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=1280x960:d=1,noise=alls=8:allf=t",
            "-frames:v", "1", "-q:v", "3", photo,
        )
        before = photo.stat().st_size

        self.assertEqual(
            self.run_cli_with_defaults("--jpeg-xl", "--graveyard", str(self.graveyard)), 0
        )

        output = photo.with_suffix(".jxl")
        self.assertTrue(output.exists())
        self.assertLess(output.stat().st_size, before)
        self.assertFalse(photo.exists())

    def test_an_already_standard_mp4_is_left_byte_identical(self):
        before = self.standard.read_bytes()
        before_mtime = self.standard.stat().st_mtime_ns

        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)

        self.assertTrue(self.standard.exists(), "a standard MP4 was disposed of")
        self.assertEqual(self.standard.read_bytes(), before)
        self.assertEqual(self.standard.stat().st_mtime_ns, before_mtime)
        self.assertFalse((self.graveyard / "standard.mp4").exists())

    def test_by_default_a_conversion_that_grows_the_file_is_not_kept(self):
        # A lossless WebP of a JPEG is larger than the JPEG. Keeping it would
        # trade a smaller original for a bigger copy, so the default is to
        # keep the original; the remux is not a re-encode and still happens.
        before = self.photo.read_bytes()

        self.assertEqual(self.run_cli_with_defaults("--graveyard", str(self.graveyard)), 0)

        self.assertEqual(self.photo.read_bytes(), before)
        self.assertFalse(self.photo.with_suffix(".webp").exists())
        self.assertFalse((self.graveyard / "snapshot.jpg").exists())
        self.assertTrue(self.ready.with_suffix(".mp4").exists(), "the remux was size-guarded")
        self.assertNothingHalfFinished()
        self.assertNotIn("kept as they are", self.log.read_text())

    def test_allow_larger_alone_keeps_the_original_beside_a_larger_output(self):
        # --allow-larger is consent to keep a bigger file, not to throw away
        # the smaller one: that took a second flag to stop five WebMs going
        # to the Trash for outputs three to five times their size.
        before = self.photo.read_bytes()

        self.assertEqual(
            self.run_cli_with_defaults(
                "--allow-larger", "--graveyard", str(self.graveyard)
            ),
            0,
        )

        self.assertEqual(self.photo.read_bytes(), before)
        self.assertTrue(self.photo.with_suffix(".webp").exists())
        self.assertFalse((self.graveyard / "snapshot.jpg").exists())
        self.assertIn("--dispose-larger", self.log.read_text())
        self.assertNothingHalfFinished()

        # The kept original is remembered as converted, not re-encoded.
        from mediate import photo
        with patch("mediate.photo._run", wraps=photo._run) as encoder:
            self.assertEqual(
                self.run_cli_with_defaults(
                    "--allow-larger", "--graveyard", str(self.graveyard)
                ),
                0,
            )
        encoder.assert_not_called()

    def test_dispose_larger_needs_allow_larger(self):
        with self.assertRaises(SystemExit):
            self.run_cli_with_defaults("--dispose-larger")

    def test_a_file_known_not_to_shrink_is_not_encoded_again(self):
        # Learning that a file grows costs a full encode. The second run must
        # know the answer already rather than pay for it on every pass.
        from mediate import photo

        self.assertEqual(self.run_cli_with_defaults("--graveyard", str(self.graveyard)), 0)
        with patch("mediate.photo._run", wraps=photo._run) as encoder:
            self.assertEqual(
                self.run_cli_with_defaults("--graveyard", str(self.graveyard)), 0
            )
        encoder.assert_not_called()
        self.assertRegex(self.log.read_text(), r"kept as they are: \d+ file")

        # The verdict belongs to the size guard, so opting out ignores it.
        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)
        self.assertTrue(self.photo.with_suffix(".webp").exists())
        self.assertTrue((self.graveyard / "snapshot.jpg").exists())

    def test_a_second_run_finds_no_work_and_touches_nothing(self):
        # The repeat-run gotcha: a converted library must look finished, not
        # like a library full of newly discovered candidates.
        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)
        state = {
            p.relative_to(self.root): p.stat().st_mtime_ns
            for p in sorted(self.root.rglob("*"))
            if p.name != ".mediate-run.json"
        }

        self.assertEqual(self.run_cli("--graveyard", str(self.graveyard)), 0)

        again = {
            p.relative_to(self.root): p.stat().st_mtime_ns
            for p in sorted(self.root.rglob("*"))
            if p.name != ".mediate-run.json"
        }
        self.assertEqual(again, state, "a second run altered an already-converted library")
        self.assertNothingHalfFinished()


if __name__ == "__main__":
    unittest.main()
