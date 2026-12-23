"""photo-slap's favorites, tags and ratings follow the files they describe."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mediate import cli, photoslap
from mediate.converters import CONVERTED, Outcome
from mediate.disposal import HARD, DisposalPolicy
from mediate.photoslap import SIDECAR_NAME, PhotoSlapLibrary
from mediate.transaction import ReplacementTransaction, recover_transactions


class PhotoSlapTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.root = self.top / "library"
        self.root.mkdir()
        for patcher in (
            patch.dict("os.environ", {"MEDIATE_CONFIG": "/nonexistent", "HOME": str(self.top)}),
            patch("sys.platform", "darwin"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.set_open(False)

    def set_open(self, value):
        patcher = patch("mediate.photoslap.is_open", return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def touch(self, *names, base=None):
        for name in names:
            path = (base or self.root) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())

    def mark(self, folder=None, **sections):
        path = (folder or self.root) / SIDECAR_NAME
        path.write_text(json.dumps({"version": 1, **sections}), encoding="utf-8")

    def marks(self, folder=None):
        return json.loads(((folder or self.root) / SIDECAR_NAME).read_text(encoding="utf-8"))

    def run_main(self, *argv, root=None):
        out = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(out):
                code = cli.main([str(root or self.root), *argv])
        finally:
            for handler in list(cli.log.handlers):
                cli.log.removeHandler(handler)
                handler.close()
        return code, out.getvalue()


class RenameTests(PhotoSlapTestCase):
    def test_every_kind_of_mark_follows_a_rename(self):
        self.touch("Misty_Vale (1).jpg", "Misty_Vale (2).jpg")
        self.mark(
            favorites=["Misty_Vale (1).jpg"],
            tags={"Misty_Vale (1).jpg": ["beach"]},
            ratings={"Misty_Vale (2).jpg": 5},
            culling={"Misty_Vale (2).jpg": "keep"},
            tagNames=["beach", "unused"],
            somethingNewer={"a": 1},
        )
        self.assertEqual(self.run_main("--rename-only")[0], 0)
        self.assertEqual(self.marks(), {
            "version": 1,
            "favorites": ["Misty Vale [1].jpg"],
            "tags": {"Misty Vale [1].jpg": ["beach"]},
            "ratings": {"Misty Vale [2].jpg": 5},
            "culling": {"Misty Vale [2].jpg": "keep"},
            "tagNames": ["beach", "unused"],
            "somethingNewer": {"a": 1},
        })

    def test_closing_a_gap_never_leaves_a_mark_on_another_picture(self):
        # [1] was deleted, so [2] and [3] each take the name before theirs.
        # The deleted picture's five stars must not land on what was [2].
        self.touch("Misty Vale [2].jpg", "Misty Vale [3].jpg")
        self.mark(ratings={
            "Misty Vale [1].jpg": 5, "Misty Vale [3].jpg": 3,
        })
        self.run_main("--rename-only")
        self.assertEqual((self.root / "Misty Vale [2].jpg").read_bytes(), b"Misty Vale [3].jpg")
        self.assertEqual(self.marks()["ratings"], {"Misty Vale [2].jpg": 3})

    def test_a_change_of_case_only_keeps_the_marks(self):
        self.touch("Beach.JPG")
        self.mark(favorites=["Beach.JPG"])
        self.run_main("--rename-only")
        self.assertEqual(self.marks()["favorites"], ["Beach.jpg"])

    def test_marks_already_under_the_corrected_case_are_that_same_file(self):
        self.touch("Beach.JPG")
        self.mark(favorites=["Beach.jpg"], ratings={"Beach.JPG": 4})
        self.run_main("--rename-only")
        self.assertEqual(self.marks()["favorites"], ["Beach.jpg"])
        self.assertEqual(self.marks()["ratings"], {"Beach.jpg": 4})

    def test_a_folder_rename_moves_marks_above_and_leaves_marks_inside(self):
        self.touch("Beach_Trip/Day_One/A Photo.jpg")
        self.mark(favorites=["Beach_Trip/Day_One/A Photo.jpg"])
        self.mark(self.root / "Beach_Trip", ratings={"Day_One/A Photo.jpg": 4})
        self.run_main("--rename-only", "--rename-folders")
        self.assertTrue((self.root / "Beach Trip/Day One/A Photo.jpg").is_file())
        self.assertEqual(self.marks()["favorites"], ["Beach Trip/Day One/A Photo.jpg"])
        self.assertEqual(
            self.marks(self.root / "Beach Trip")["ratings"], {"Day One/A Photo.jpg": 4}
        )

    def test_files_and_folders_renamed_together_and_undone(self):
        self.touch("Beach_Trip/Misty_Vale (1).jpg", "Beach_Trip/Misty_Vale (2).jpg")
        above = ["Beach_Trip/Misty_Vale (1).jpg", "Beach_Trip/Misty_Vale (2).jpg"]
        self.mark(favorites=above)
        self.mark(self.root / "Beach_Trip", ratings={"Misty_Vale (2).jpg": 2})
        self.run_main("--rename-only", "--rename-folders")
        self.assertEqual(self.marks()["favorites"], [
            "Beach Trip/Misty Vale [1].jpg", "Beach Trip/Misty Vale [2].jpg",
        ])
        self.assertEqual(
            self.marks(self.root / "Beach Trip")["ratings"], {"Misty Vale [2].jpg": 2}
        )
        self.run_main("--undo-renames")
        self.assertEqual(sorted(self.marks()["favorites"]), above)
        self.assertEqual(
            self.marks(self.root / "Beach_Trip")["ratings"], {"Misty_Vale (2).jpg": 2}
        )

    def test_undoing_a_batch_from_before_marks_were_followed_leaves_them(self):
        # That batch left the marks under the old names, which undo restores.
        self.touch("Misty Vale [1].jpg")
        self.mark(ratings={"Misty_Vale (1).jpg": 5})
        (self.root / ".mediate-renames.json").write_text(json.dumps({"batches": [
            {"time": "x", "renames": [
                {"from": "Misty_Vale (1).jpg", "to": "Misty Vale [1].jpg"},
            ]},
        ]}))
        self.run_main("--undo-renames")
        self.assertTrue((self.root / "Misty_Vale (1).jpg").is_file())
        self.assertEqual(self.marks()["ratings"], {"Misty_Vale (1).jpg": 5})

    def test_marks_kept_by_a_folder_above_the_library_follow(self):
        self.touch("2023/Misty_Vale (1).jpg", "2023/Other.jpg")
        self.mark(favorites=["2023/Misty_Vale (1).jpg", "elsewhere.jpg"])
        self.run_main("--rename-only", root=self.root / "2023")
        self.assertEqual(self.marks()["favorites"], ["elsewhere.jpg", "2023/Misty Vale [1].jpg"])

    def test_the_library_may_be_typed_in_another_case(self):
        # ~/pictures opens ~/Pictures, but the marks say "Pictures/...".
        with patch("mediate.photoslap._name_on_disk", side_effect=lambda p: p.name.title()):
            library = PhotoSlapLibrary(self.root)
        self.touch("a.jpg")
        self.mark(self.top, favorites=["Library/a.jpg"])
        marks = library.load()
        marks.move(self.root / "a.jpg", self.root / "b.jpg")
        marks.save()
        self.assertEqual(self.marks(self.top)["favorites"], ["Library/b.jpg"])

    def test_an_edited_plan_hands_marks_to_the_folder_that_now_holds_the_file(self):
        self.touch("in/a.jpg", "out/other.jpg")
        self.mark(self.root / "in", ratings={"a.jpg": 4})
        self.mark(self.root / "out", ratings={"other.jpg": 1})
        plan = self.top / "plan.json"
        plan.write_text(json.dumps({"renames": [{"from": "in/a.jpg", "to": "out/a.jpg"}]}))
        self.run_main("--apply-plan", str(plan))
        self.assertEqual(self.marks(self.root / "in")["ratings"], {})
        self.assertEqual(
            self.marks(self.root / "out")["ratings"], {"other.jpg": 1, "a.jpg": 4}
        )

    def test_an_edited_plan_can_move_a_file_and_then_the_folder_it_went_to(self):
        self.touch("in/a.jpg", "out/other.jpg")
        self.mark(ratings={"in/a.jpg": 4})
        plan = self.top / "plan.json"
        plan.write_text(json.dumps({"renames": [
            {"from": "in/a.jpg", "to": "out/a.jpg"}, {"from": "out", "to": "Kept"},
        ]}))
        self.run_main("--apply-plan", str(plan))
        self.assertEqual(self.marks()["ratings"], {"Kept/a.jpg": 4})
        self.run_main("--undo-renames")
        self.assertEqual(self.marks()["ratings"], {"in/a.jpg": 4})

    def test_an_edited_plan_with_nowhere_else_to_keep_marks(self):
        self.touch("in/a.jpg", "out/other.jpg")
        self.mark(self.root / "in", ratings={"a.jpg": 4})
        plan = self.top / "plan.json"
        plan.write_text(json.dumps({"renames": [{"from": "in/a.jpg", "to": "out/a.jpg"}]}))
        self.run_main("--apply-plan", str(plan))
        self.assertEqual(self.marks(self.root / "in")["ratings"], {"../out/a.jpg": 4})

    def test_a_dry_run_writes_nothing(self):
        self.touch("Misty_Vale (1).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg"])
        before = (self.root / SIDECAR_NAME).read_bytes()
        self.run_main("--rename-only", "--dry-run")
        self.assertEqual((self.root / SIDECAR_NAME).read_bytes(), before)

    def test_a_rename_stopped_halfway_still_moves_the_marks_done_so_far(self):
        self.touch("Misty_Vale (1).jpg", "Misty_Vale (2).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg", "Misty_Vale (2).jpg"])
        real, calls = os.rename, []

        def rename(src, dst):
            if calls:
                raise KeyboardInterrupt
            calls.append(src)
            real(src, dst)

        with patch("mediate.renamer.os.rename", rename), self.assertRaises(KeyboardInterrupt):
            self.run_main("--rename-only")
        for name in self.marks()["favorites"]:
            self.assertTrue((self.root / name).is_file(), name)

    def test_files_that_cannot_be_understood_are_left_exactly_alone(self):
        for text in (
            "{not json", "[]", '{"version": 2, "favorites": ["Misty_Vale (1).jpg"]}',
            '{"version": 1, "favorites": {"a": 1}}', '{"version": 1, "ratings": []}',
        ):
            with self.subTest(text):
                self.touch("Misty_Vale (1).jpg")
                (self.root / SIDECAR_NAME).write_text(text)
                code, out = self.run_main("--rename-only")
                self.assertEqual(code, 0)
                self.assertIn("leaving", out)
                self.assertEqual((self.root / SIDECAR_NAME).read_text(), text)
                (self.root / "Misty Vale [1].jpg").unlink()

    def test_a_failed_write_is_reported_and_undo_does_not_move_the_marks(self):
        self.touch("Misty_Vale (1).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg"])
        with patch("mediate.photoslap.os.replace", side_effect=OSError("disk full")):
            # The rename manifest is written with the same call.
            with patch("mediate.renamer._write_manifest") as manifest:
                _, out = self.run_main("--rename-only")
        self.assertIn("could not update", out)
        self.assertFalse(manifest.call_args.args[1]["batches"][-1]["marks_followed"])
        self.assertEqual(self.marks()["favorites"], ["Misty_Vale (1).jpg"])
        self.assertEqual([p.name for p in self.root.glob("*.tmp")], [])
        self.assertEqual([p.name for p in self.root.glob(".*.tmp")], [])


class OpenAppTests(PhotoSlapTestCase):
    def test_a_marked_library_is_refused_while_the_app_is_open(self):
        self.set_open(True)
        self.touch("Misty_Vale (1).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg"])
        for argv in (["--rename-only"], ["--undo-renames"], []):
            with self.subTest(argv):
                code, out = self.run_main(*argv)
                self.assertEqual(code, 2)
                self.assertIn("photo-slap is open", out)
        self.assertTrue((self.root / "Misty_Vale (1).jpg").is_file())

    def test_a_dry_run_only_warns(self):
        self.set_open(True)
        self.touch("Misty_Vale (1).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg"])
        code, out = self.run_main("--rename-only", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("quit it before the real run", out)

    def test_marks_on_other_libraries_do_not_matter(self):
        self.set_open(True)
        self.touch("2023/Misty_Vale (1).jpg")
        self.mark(favorites=["2022/x.jpg", "2023b/y.jpg"])
        self.assertEqual(self.run_main("--rename-only", root=self.root / "2023")[0], 0)
        self.mark(favorites=["2023/z.jpg"])
        self.assertEqual(self.run_main("--rename-only", root=self.root / "2023")[0], 2)

    def test_marks_below_the_library_count(self):
        self.set_open(True)
        self.touch("sub/Misty_Vale (1).jpg")
        self.mark(self.root / "sub", favorites=["Misty_Vale (1).jpg"])
        self.assertEqual(self.run_main("--rename-only")[0], 2)

    def test_opened_during_a_run_only_marked_files_wait(self):
        self.touch("marked.png", "plain.png")
        self.mark(ratings={"marked.png": 5})
        converted = []

        def convert(job, _opts):
            converted.append(job.path.name)
            return Outcome(CONVERTED, job.path, "done")

        with patch("mediate.photoslap.is_open", side_effect=[False, True, True, True]), \
                patch("mediate.cli.process_job", convert), \
                patch("mediate.cli.check_media_capabilities") as capabilities:
            capabilities.return_value.versions = {}
            capabilities.return_value.warnings = capabilities.return_value.errors = []
            code, out = self.run_main("--rename", "--workers", "1")
        self.assertEqual(converted, ["plain.png"])
        self.assertIn("marked in photo-slap, which is open", out)
        self.assertEqual(code, 2)  # and the names, which are marked too, wait

    def test_opened_before_the_rename_phase_stops_it(self):
        self.touch("Misty_Vale (1).jpg")
        self.mark(favorites=["Misty_Vale (1).jpg"])
        with patch("mediate.photoslap.is_open", side_effect=[False, True]):
            code, _ = self.run_main("--rename-only")
        self.assertEqual(code, 2)
        self.assertTrue((self.root / "Misty_Vale (1).jpg").is_file())


class RunningProcessTests(unittest.TestCase):
    def test_a_real_process_of_that_name_is_seen_and_its_helper_is_not(self):
        if photoslap.is_open():
            self.skipTest("photo-slap itself is open on this machine")
        with tempfile.TemporaryDirectory() as tmp:
            for name, expected in (("photo-slap Help", False), ("photo-slap", True)):
                program = Path(tmp) / name
                shutil.copy(shutil.which("sleep"), program)
                process = subprocess.Popen([str(program), "30"])
                try:
                    self.assertEqual(photoslap.is_open(), expected, name)
                    self.assertIsNone(process.poll(), "the stand-in did not stay running")
                finally:
                    process.kill()
                    process.wait()

    def test_no_pgrep_is_not_an_open_app(self):
        with patch("mediate.photoslap.subprocess.run", side_effect=FileNotFoundError):
            self.assertFalse(photoslap.is_open())


class ConversionTests(PhotoSlapTestCase):
    def transaction(self):
        source, final = self.root / "a.png", self.root / "a.webp"
        source.write_bytes(b"original")
        temporary = self.root / ".a.part.webp"
        temporary.write_bytes(b"output")
        return ReplacementTransaction.prepare(
            self.root, source, final, temporary, DisposalPolicy(HARD, self.root)
        )

    def test_marks_move_to_the_output_and_stale_ones_do_not_survive(self):
        self.mark(ratings={"a.png": 5}, favorites=["a.webp"])
        self.transaction().commit(on_replaced=PhotoSlapLibrary(self.root).converted)
        self.assertEqual(self.marks()["ratings"], {"a.webp": 5})
        self.assertEqual(self.marks()["favorites"], [])

    def test_a_kept_original_and_its_output_both_carry_the_marks(self):
        self.touch("a.png", "a.webp")
        self.mark(ratings={"a.png": 5})
        PhotoSlapLibrary(self.root).converted(self.root / "a.png", self.root / "a.webp")
        self.assertEqual(self.marks()["ratings"], {"a.png": 5, "a.webp": 5})

    def test_marks_saved_during_the_run_are_not_overwritten(self):
        library = PhotoSlapLibrary(self.root)
        self.mark(ratings={"a.png": 5})
        library.load()
        self.mark(ratings={"a.png": 5, "b.png": 1})
        library.converted(self.root / "a.png", self.root / "a.webp")
        self.assertEqual(self.marks()["ratings"], {"b.png": 1, "a.webp": 5})

    def crash_then_recover(self, on_replaced):
        library = PhotoSlapLibrary(self.root)

        def crash(src, dst):
            on_replaced(library, src, dst)
            raise RuntimeError("power cut")

        with self.assertRaises(RuntimeError):
            self.transaction().commit(on_replaced=crash)
        report = recover_transactions(self.root, on_replaced=library.recovered)
        self.assertEqual(report.completed, 1)
        self.assertEqual(self.marks()["ratings"], {"a.webp": 5})

    def test_recovery_moves_marks_the_interrupted_run_did_not(self):
        self.mark(ratings={"a.png": 5})
        self.crash_then_recover(lambda library, src, dst: None)

    def test_recovery_keeps_marks_the_interrupted_run_already_moved(self):
        self.mark(ratings={"a.png": 5})
        self.crash_then_recover(lambda library, src, dst: library.converted(src, dst))

    def test_main_recovers_marks_from_an_interrupted_run(self):
        self.mark(ratings={"a.png": 5})

        def crash(_src, _dst):
            raise RuntimeError("power cut")

        with self.assertRaises(RuntimeError):
            self.transaction().commit(on_replaced=crash)
        self.run_main("--undo-renames")  # any mode: recovery comes first
        self.assertEqual(self.marks()["ratings"], {"a.webp": 5})

    def test_main_does_not_drop_marks_an_interrupted_run_already_moved(self):
        self.mark(ratings={"a.png": 5})
        library = PhotoSlapLibrary(self.root)

        def crash(src, dst):
            library.converted(src, dst)
            raise RuntimeError("power cut")

        with self.assertRaises(RuntimeError):
            self.transaction().commit(on_replaced=crash)
        self.run_main("--undo-renames")
        self.assertEqual(self.marks()["ratings"], {"a.webp": 5})

    def test_a_failed_conversion_moves_nothing(self):
        self.mark(ratings={"a.png": 5})
        with patch("mediate.disposal.DisposalPolicy.__call__", side_effect=OSError("no")):
            with self.assertRaises(Exception):
                self.transaction().commit(on_replaced=PhotoSlapLibrary(self.root).converted)
        self.assertTrue((self.root / "a.png").is_file())
        self.assertEqual(self.marks()["ratings"], {"a.png": 5})


class SkipRejectedTests(PhotoSlapTestCase):
    def converted(self, *argv, root=None):
        """The files a run with these flags would work on, and what it said."""
        seen = []

        def process(job, _opts):
            seen.append(job.path.relative_to(self.root).as_posix())
            return Outcome(CONVERTED, job.path, "")

        with patch("mediate.cli.process_job", side_effect=process), \
                patch("mediate.cli.check_media_capabilities") as tools:
            tools.return_value.errors = tools.return_value.warnings = []
            tools.return_value.versions = {}
            code, out = self.run_main(*argv, root=root)
        self.assertEqual(code, 0, out)
        return sorted(seen), out

    def test_only_rejects_are_left_out_and_only_when_asked(self):
        self.touch("a.png", "b.png", "sub/c.png", "sub/d.png")
        self.mark(
            culling={"a.png": "reject", "b.png": "keep", "sub/c.png": "reject"},
            ratings={"sub/d.png": 1},
        )
        seen, out = self.converted("--skip-rejected")
        self.assertEqual(seen, ["b.png", "sub/d.png"])
        self.assertIn("rejected in photo-slap, not converted: 2 file(s)", out)
        self.assertIn("  sub/c.png", (self.root / "conversion.log").read_text())
        self.assertEqual(self.converted()[0], ["a.png", "b.png", "sub/c.png", "sub/d.png"])

    def test_without_rejects_nothing_is_said(self):
        self.touch("a.png")
        seen, out = self.converted("--skip-rejected")
        self.assertEqual(seen, ["a.png"])
        self.assertNotIn("rejected", out)

    def test_a_library_of_rejects_leaves_nothing_to_convert(self):
        self.touch("a.png")
        self.mark(culling={"a.png": "reject"})
        seen, out = self.converted("--skip-rejected")
        self.assertEqual(seen, [])
        self.assertIn("not converted: 1 file(s)", out)
        self.assertIn("nothing to convert", out)

    def test_marks_kept_above_the_library_count(self):
        self.touch("a.png", "b.png")
        self.mark(folder=self.top, culling={"library/a.png": "reject", "b.png": "reject"})
        self.assertEqual(self.converted("--skip-rejected")[0], ["b.png"])

    def test_the_shallower_folder_decides_as_it_does_in_photo_slap(self):
        self.touch("sub/a.png", "sub/b.png", "sub/c.png")
        self.mark(culling={"sub/a.png": "keep", "sub/b.png": "reject", "sub/c.png": "?"})
        self.mark(folder=self.root / "sub", culling={
            "a.png": "reject", "b.png": "keep", "c.png": "reject",
        })
        self.assertEqual(self.converted("--skip-rejected")[0], ["sub/a.png"])

    def test_a_video_is_not_converted_because_its_live_photo_still_was_rejected(self):
        self.touch("IMG_1.jpg", "IMG_1.mov", "clip.mov")
        self.mark(culling={"IMG_1.jpg": "reject"})
        with patch("mediate.scanner.exiftool_available", return_value=False):
            seen, out = self.converted("--skip-rejected")
            self.assertEqual(seen, ["clip.mov"])
            self.assertIn("Live Photo video of IMG_1.jpg", out)
            self.assertEqual(
                self.converted("--skip-rejected", "--convert-live-photos")[0],
                ["IMG_1.mov", "clip.mov"],
            )

    def test_rejected_mp4s_are_not_probed(self):
        self.touch("a.mp4")
        self.mark(culling={"a.mp4": "reject"})
        with patch("mediate.probe.mp4_status", side_effect=AssertionError("probed")):
            self.assertEqual(self.converted("--skip-rejected", "--validate-existing")[0], [])

    def test_rejects_are_still_renamed_and_stay_rejects(self):
        self.touch("Misty_Vale (1).png", "Misty_Vale (2).png")
        self.mark(culling={"Misty_Vale (1).png": "reject"})
        seen, _ = self.converted("--skip-rejected", "--rename")
        self.assertEqual(seen, ["Misty_Vale (2).png"])
        self.assertEqual(self.marks()["culling"], {"Misty Vale [1].png": "reject"})


if __name__ == "__main__":
    unittest.main()
