import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mediate.probe import webp_animation_info
from mediate.converters import photo_format
from mediate.scanner import find_live_photo_companions, iter_media


class JpegExtensionTests(unittest.TestCase):
    def test_an_aria2_download_in_progress_is_not_a_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.mp4", "a.mp4.aria2", "b.mp4"):
                (Path(tmp) / name).write_bytes(b"x")
            self.assertEqual([j.path.name for j in iter_media(Path(tmp))], ["b.mp4"])

    def test_every_jpeg_extension_is_a_photo_and_repacks_as_jpeg_xl(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.jpg", "b.jpeg", "c.jfif", "d.JPE"):
                (Path(tmp) / name).write_bytes(b"x")
            jobs = list(iter_media(Path(tmp)))
        self.assertEqual([(j.path.name, j.kind) for j in jobs],
                         [(n, "photo") for n in ("a.jpg", "b.jpeg", "c.jfif", "d.JPE")])
        for job in jobs:
            self.assertEqual(photo_format(job.path, "webp", jpeg_xl=True), "jxl")
            self.assertEqual(photo_format(job.path, "webp"), "webp")


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def webp(self, rel: str, flags: int) -> Path:
        path = self.root / rel
        chunk = b"VP8X" + (10).to_bytes(4, "little") + bytes([flags]) + b"\0" * 9
        data = b"WEBP" + chunk
        path.write_bytes(b"RIFF" + len(data).to_bytes(4, "little") + data)
        return path

    def scan(self):
        return {job.path.relative_to(self.root).as_posix(): job.kind for job in iter_media(self.root)}

    def test_classifies_by_extension(self):
        self.touch("a.jpg")
        self.touch("b.PNG")
        self.touch("c.gif")
        self.touch("d.mov")
        self.touch("e.mp4")
        self.touch("f.heic")
        self.webp("g.webp", 0x02)
        self.assertEqual(
            self.scan(),
            {
                "a.jpg": "photo", "b.PNG": "photo", "c.gif": "gif",
                "d.mov": "video", "e.mp4": "mp4", "f.heic": "heic",
                "g.webp": "webp",
            },
        )

    def test_classifies_legacy_video_containers(self):
        extensions = (
            "asf", "vob", "mov", "qt", "rm", "rmvb", "ogv", "ogm",
            "f4v", "ts", "mxf", "mod", "tod", "vro", "dv", "3g2",
            "dvr-ms", "wtv", "m1v", "m2v", "m2p", "mpv", "divx", "xvid",
        )
        for extension in extensions:
            self.touch(f"legacy-{extension}.{extension.upper()}")
        self.assertEqual(
            self.scan(),
            {f"legacy-{extension}.{extension.upper()}": "video" for extension in extensions},
        )

    def test_recurses_subdirectories(self):
        self.touch("sub/deep/x.tiff")
        self.assertEqual(self.scan(), {"sub/deep/x.tiff": "photo"})

    def test_skips_hidden_and_standardized(self):
        self.touch(".DS_Store")
        self.touch(".hidden.jpg")
        self.touch(".secret/inside.jpg")
        self.touch("already.webp")
        self.touch("already.avif")
        self.webp("static.webp", 0x00)
        self.touch("notes.txt")
        self.touch("conversion.log")
        self.assertEqual(self.scan(), {})

    def test_reads_animated_webp_safety_flags(self):
        path = self.webp("rich.webp", 0x3E)
        self.assertEqual(
            webp_animation_info(path),
            {
                "animated": True,
                "alpha": True,
                "icc": True,
                "exif": True,
                "xmp": True,
            },
        )

    def test_never_enters_application_bundles(self):
        self.touch("Photos Library.photoslibrary/originals/img.jpg")
        self.touch("Some.app/Contents/logo.png")
        self.touch("Cut.fcpbundle/clip.mov")
        self.touch("safe/img.jpg")
        self.assertEqual(self.scan(), {"safe/img.jpg": "photo"})


class GraveyardExclusionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def test_a_graveyard_inside_the_library_is_not_scanned(self):
        # Its contents are backups of originals: scanned as library media,
        # they were converted and disposed of on the next run.
        self.touch("photo.jpg")
        self.touch("originals/old.jpg")
        self.touch("originals/sub/older.mov")
        found = {
            job.path.relative_to(self.root).as_posix()
            for job in iter_media(self.root, exclude=[self.root / "originals"])
        }
        self.assertEqual(found, {"photo.jpg"})

    def test_an_excluded_path_given_relative_or_unresolved_still_matches(self):
        self.touch("originals/old.jpg")
        indirect = self.root / "originals" / ".." / "originals"
        self.assertEqual(list(iter_media(self.root, exclude=[indirect])), [])


class LivePhotoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def jobs(self):
        return list(iter_media(self.root))

    def test_pairs_mov_with_same_stem_still(self):
        heic = self.touch("IMG_0001.heic")
        mov = self.touch("IMG_0001.mov")
        self.touch("IMG_0002.mov")  # no still: not a pair
        with patch("mediate.scanner.exiftool_available", return_value=True), patch(
            "mediate.scanner._content_identifier", return_value="pair-id"
        ):
            companions = find_live_photo_companions(self.jobs())
        self.assertEqual(companions, {mov: heic})

    def test_pairing_is_per_directory_and_case_insensitive(self):
        jpg = self.touch("a/img_5.JPG")
        mov = self.touch("a/IMG_5.mov")
        self.touch("b/IMG_5.mov")  # same stem, different dir: not a pair
        with patch("mediate.scanner.exiftool_available", return_value=True), patch(
            "mediate.scanner._content_identifier", return_value="pair-id"
        ):
            companions = find_live_photo_companions(self.jobs())
        self.assertEqual(companions, {mov: jpg})

    def test_same_stem_without_apple_identifiers_is_not_a_live_photo(self):
        self.touch("ordinary.jpg")
        self.touch("ordinary.mov")
        with patch("mediate.scanner.exiftool_available", return_value=True), patch(
            "mediate.scanner._content_identifier", return_value=""
        ):
            self.assertEqual(find_live_photo_companions(self.jobs()), {})

    def test_missing_exiftool_keeps_conservative_filename_fallback(self):
        jpg = self.touch("IMG_0003.jpg")
        mov = self.touch("IMG_0003.mov")
        with patch("mediate.scanner.exiftool_available", return_value=False):
            self.assertEqual(find_live_photo_companions(self.jobs()), {mov: jpg})

    def test_only_mov_counts_as_companion(self):
        self.touch("clip.jpg")
        self.touch("clip.mkv")  # same stem but not .mov
        self.assertEqual(find_live_photo_companions(self.jobs()), {})


if __name__ == "__main__":
    unittest.main()
