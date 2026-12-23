"""--repair-marks puts photo-slap's marks back after runs that lost them."""

import json
import os
import shutil
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mediate import markrepair
from mediate.photoslap import SIDECAR_NAME, Marks
from mediate.renamer import MANIFEST_NAME
from tests.test_photoslap import PhotoSlapTestCase

DAY = "2026-11-%02d 12:00:00"


class RepairTestCase(PhotoSlapTestCase):
    def saved(self, day, folder=None):
        """Date the marks as if photo-slap last wrote them that day."""
        stamp = datetime.strptime(DAY % day, "%Y-%m-%d %H:%M:%S").timestamp()
        os.utime((folder or self.root) / SIDECAR_NAME, (stamp, stamp))

    def history(self, *entries, base=None):
        """(day, line) pairs, as conversion.log has them."""
        with ((base or self.root) / "conversion.log").open("a", encoding="utf-8") as handle:
            for day, line in entries:
                handle.write(f"{DAY % day} INFO    {line}\n")

    def ratings(self, folder=None):
        return self.marks(folder).get("ratings", {})

    def repair(self, *argv, root=None, code=0):
        got, out = self.run_main("--repair-marks", *argv, root=root)
        self.assertEqual(got, code, out)
        return out


class RealRunTests(RepairTestCase):
    """Broken by the renamer itself, with the marks left behind as before."""

    def rename_without_marks(self, *argv):
        with patch.object(Marks, "move"), patch.object(Marks, "save"), \
                patch.object(Marks, "saved", False, create=True):
            self.assertEqual(self.run_main(*argv)[0], 0)
        # Marks.saved is set per instance, so say so where it is recorded.
        path = self.root / MANIFEST_NAME
        if path.exists():
            data = json.loads(path.read_text())
            for batch in data["batches"]:
                batch.pop("marks_followed", None)
            path.write_text(json.dumps(data))

    def files(self):
        return {p.read_bytes().decode(): p.relative_to(self.root).as_posix()
                for p in self.root.rglob("*.jpg")}

    def check(self, *argv):
        self.touch("Trip_One/Misty_Vale (2).jpg", "Trip_One/Misty_Vale (3).jpg",
                   "Trip_One/Misty_Vale (5).jpg", "beach_day.jpg", "plain.jpg")
        rated = {name: i for i, name in enumerate(sorted(self.files()), 1)}
        self.mark(ratings=rated, favorites=sorted(rated), tags={"beach_day.jpg": ["sea"]})
        old = time.time() - 60
        os.utime(self.root / SIDECAR_NAME, (old, old))
        self.rename_without_marks("--rename-only", "--rename-folders")
        # A picture goes and the gap closes: every name moves to a neighbour.
        now = self.files()
        (self.root / now["Trip_One/Misty_Vale (2).jpg"]).unlink()
        self.rename_without_marks("--rename-only")
        for step in argv:
            self.rename_without_marks(step)
        now = self.files()
        self.assertNotEqual(set(now), set(now.values()))
        self.repair()
        # Marks whose picture is gone stay under the name they had.
        want = {now.get(name, name): stars for name, stars in rated.items()}
        self.assertEqual(self.ratings(), want)
        self.assertEqual(set(self.marks()["favorites"]), set(want))
        self.assertEqual(self.marks()["tags"], {now["beach_day.jpg"]: ["sea"]})
        before = self.marks()
        self.assertIn("marks: 0 moved, 0 to check", self.repair())
        self.assertEqual(self.marks(), before)

    def test_files_folders_and_closed_gaps(self):
        self.check()

    def test_with_the_last_batch_undone(self):
        self.check("--undo-renames")

    def test_without_the_log(self):
        real = markrepair.repair_marks

        def deleted(root, log_path, dry_run):
            text = log_path.read_text()
            if markrepair.REPAIRED not in text:
                log_path.write_text("")
            return real(root, log_path, dry_run)

        with patch.object(markrepair, "repair_marks", deleted):
            self.check()

    def test_a_dry_run_changes_nothing(self):
        self.touch("a_b.jpg")
        self.mark(ratings={"a_b.jpg": 4})
        self.saved(1)
        self.rename_without_marks("--rename-only")
        before = (self.root / SIDECAR_NAME).read_bytes()
        out = self.repair("--dry-run")
        self.assertIn("a_b.jpg -> A B.jpg", out)
        self.assertIn("1 would move", out)
        self.assertEqual((self.root / SIDECAR_NAME).read_bytes(), before)
        self.assertEqual(self.ratings(), {"a_b.jpg": 4})
        self.repair()  # the dry run must not have counted as a repair
        self.assertEqual(self.ratings(), {"A B.jpg": 4})


class HistoryTests(RepairTestCase):
    def test_a_conversion_and_a_later_rename(self):
        self.touch("a b.webp")
        self.mark(ratings={"a_b.png": 5})
        self.saved(1)
        self.history(
            (2, "[ok]   a_b.png -> a_b.webp (2.0 MB -> 900 B), original moved to Trash"),
            (3, "[ren]  a_b.webp -> a b.webp"),
        )
        self.repair()
        self.assertEqual(self.ratings(), {"a b.webp": 5})

    def test_a_kept_original_keeps_its_marks(self):
        line = (2, "[ok]   a.png -> a.webp (2.0 MB -> 1.0 MB)")
        self.touch("a.png", "a.webp")
        self.mark(ratings={"a.png": 5})
        self.history(line)
        for day in (1, 3):  # saved before it, or since
            self.saved(day)
            self.assertIn("0 moved, 0 to check", self.repair())
            self.assertEqual(self.ratings(), {"a.png": 5})

    def test_that_also_holds_when_photo_slap_saved_since(self):
        self.touch("a.webp")
        self.mark(ratings={"a.png": 5})
        self.saved(3)
        self.history((2, "[ok]   a.png -> a.webp (2.0 MB -> 1.0 MB)"))
        self.repair()
        self.assertEqual(self.ratings(), {"a.webp": 5})

    def test_a_kept_original_deleted_since_leaves_them_to_the_output(self):
        self.touch("a.webp")
        self.mark(ratings={"a.png": 5})
        self.saved(1)
        self.history((2, "[ok]   a.png -> a.webp (2.0 MB -> 1.0 MB)"))
        self.repair()
        self.assertEqual(self.ratings(), {"a.webp": 5})

    def test_marks_saved_after_the_rename_still_follow_a_name_used_once(self):
        # photo-slap was opened since, and wrote the old names back.
        self.touch("a b.jpg", "new.jpg")
        self.mark(ratings={"a_b.jpg": 5, "new.jpg": 1})
        self.saved(3)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"a b.jpg": 5, "new.jpg": 1})

    def test_marks_made_since_are_merged_when_they_agree(self):
        self.touch("a b.jpg")
        self.mark(ratings={"a_b.jpg": 5}, culling={"a b.jpg": "keep"},
                  tags={"a_b.jpg": ["sea", "sun"], "a b.jpg": ["sun", "sky"]})
        self.saved(3)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"a b.jpg": 5})
        self.assertEqual(self.marks()["culling"], {"a b.jpg": "keep"})
        self.assertEqual(self.marks()["tags"], {"a b.jpg": ["sun", "sky", "sea"]})

    def test_two_different_ratings_for_one_file_are_both_kept(self):
        self.touch("a b.jpg")
        self.mark(ratings={"a_b.jpg": 5, "a b.jpg": 2})
        self.saved(3)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))
        self.assertIn("a_b.jpg: became a b.jpg, which has other marks now", self.repair())
        self.assertEqual(self.ratings(), {"a_b.jpg": 5, "a b.jpg": 2})

    def test_a_reused_name_saved_since_is_reported_not_guessed(self):
        self.touch("x [1].jpg", "x [2].jpg")
        self.mark(ratings={"x [2].jpg": 5, "x [3].jpg": 3})
        self.saved(3)
        self.history((2, "[ren]  x [2].jpg -> x [1].jpg"), (2, "[ren]  x [3].jpg -> x [2].jpg"))
        self.repair("--dry-run")
        out = self.repair()
        self.assertIn("x [2].jpg: its marks may belong to x [1].jpg instead", out)
        # [3] was only ever one file, but that file's marks are in question.
        self.assertIn("x [3].jpg: became x [2].jpg, which has other marks now", out)
        self.assertEqual(self.ratings(), {"x [2].jpg": 5, "x [3].jpg": 3})
        # The user settles it in photo-slap; what is left can then move.
        self.mark(ratings={"x [1].jpg": 5, "x [3].jpg": 3})
        self.assertNotIn("[?]", self.repair())

    def test_an_earlier_owner_that_is_gone_is_doubt_too(self):
        self.touch("c.jpg")
        self.mark(ratings={"x.jpg": 5})
        self.saved(4)
        self.history(
            (1, "[ren]  x.jpg -> b.jpg"),  # b.jpg was deleted since
            (2, "[ren]  a.jpg -> x.jpg"), (3, "[ren]  x.jpg -> c.jpg"),
        )
        self.assertIn("1 to check by hand", self.repair())
        self.assertEqual(self.ratings(), {"x.jpg": 5})

    def test_a_name_taken_twice_had_an_owner_that_was_deleted(self):
        self.touch("X [1].jpg")
        self.mark(ratings={"X [1].jpg": 5})
        self.saved(3)
        self.history((1, "[ren]  a.jpg -> X [1].jpg"), (2, "[ren]  X [2].jpg -> X [1].jpg"))
        self.assertIn("may belong to a file that is gone instead", self.repair())

    def test_a_doubtful_mark_is_not_dropped_by_a_second_repair(self):
        self.touch("x.jpg", "a.jpg", "b.jpg")
        self.mark(ratings={"x.jpg": 5})
        self.saved(3)
        self.history(
            (1, "[ren]  x.jpg -> a.jpg"), (2, "[ren]  y.jpg -> x.jpg"),
            (4, "[ren]  x.jpg -> c.jpg"), (5, "[ren]  z.jpg -> x.jpg"),
        )
        for _ in range(2):
            self.repair()
            self.assertEqual(self.ratings(), {"x.jpg": 5})

    def test_two_files_of_one_name_the_second_never_logged_as_new(self):
        self.touch("a.jpg", "b.jpg")
        self.mark(ratings={"x.jpg": 5})
        self.saved(3)
        self.history((1, "[ren]  x.jpg -> a.jpg"), (2, "[ren]  x.jpg -> b.jpg"))
        self.assertIn("a.jpg or b.jpg; not moved", self.repair())

    def test_every_owner_gone_and_the_name_taken(self):
        self.touch("x.jpg")
        self.mark(ratings={"x.jpg": 5})
        self.saved(2)
        self.history((1, "[ren]  x.jpg -> a.jpg"), (3, "[ren]  z.jpg -> x.jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {})

    def test_a_doubtful_mark_still_follows_what_came_after(self):
        self.touch("x [1].jpg", "b.jpg")
        self.mark(ratings={"x [2].jpg": 5})
        self.saved(3)
        self.history(
            (2, "[ren]  x [2].jpg -> x [1].jpg"), (2, "[ren]  x [3].jpg -> x [2].jpg"),
            (4, "[ren]  x [2].jpg -> b.jpg"),
        )
        self.assertIn("b.jpg: its marks may belong to x [1].jpg", self.repair())
        self.assertEqual(self.ratings(), {"b.jpg": 5})

    def test_a_name_that_is_a_third_files_now_is_not_moved(self):
        # Marked as x.jpg: what became a.jpg, or a later x.jpg, since deleted.
        self.touch("a.jpg", "x.jpg")
        self.mark(ratings={"x.jpg": 5})
        self.saved(2)
        self.history((1, "[ren]  x.jpg -> a.jpg"), (3, "[ren]  z.jpg -> x.jpg"))
        self.assertIn("x.jpg: its marks may belong to a.jpg; not moved", self.repair())
        self.assertEqual(self.ratings(), {"x.jpg": 5})

    def test_a_doubtful_mark_does_not_push_out_a_certain_one(self):
        # A batch, a save, and the batch undone: [4] is [4] again.
        self.touch("X [2].webp", "X [4].jpg")
        self.mark(ratings={"X [2].jpg": 5, "X [4].jpg": 3})
        self.saved(3)
        self.history(
            (1, "[ok]   X [2].jpg -> X [2].webp (2.0 MB -> 1.0 MB), original deleted"),
            (2, "[ren]  X [4].jpg -> X [2].jpg"),
            (4, "[ren]  X [2].jpg -> X [4].jpg (restored)"),
        )
        self.assertIn("[?]", self.repair())
        self.assertEqual(self.ratings(), {"X [2].jpg": 5, "X [4].jpg": 3})

    def test_tags_are_not_merged_into_doubtful_ones(self):
        self.touch("x [1].jpg", "x [2].jpg")
        tags = {"x [2].jpg": ["sea"], "x [3].jpg": ["sun"]}
        self.mark(tags=tags)
        self.saved(3)
        self.history((2, "[ren]  x [2].jpg -> x [1].jpg"), (2, "[ren]  x [3].jpg -> x [2].jpg"))
        self.repair()
        self.assertEqual(self.marks()["tags"], tags)

    def test_the_last_to_have_a_name_was_deleted(self):
        # [3] became [2] and was marked, then deleted; [2] had become [1].
        self.touch("X [1].jpg")
        self.mark(ratings={"X [2].jpg": 5})
        self.saved(3)
        self.history((2, "[ren]  X [2].jpg -> X [1].jpg"), (2, "[ren]  X [3].jpg -> X [2].jpg"))
        self.assertIn("X [1].jpg or a file that is gone; not moved", self.repair())
        self.assertEqual(self.ratings(), {"X [2].jpg": 5})

    def test_a_name_given_up_and_taken_again_was_not_deleted(self):
        self.touch("X [1].jpg")
        self.mark(ratings={"X [1].jpg": 5})
        self.saved(4)
        self.history(
            (1, "[ren]  a.jpg -> X [1].jpg"),
            (2, "[ren]  X [1].jpg -> a.jpg (restored)"),
            (3, "[ren]  a.jpg -> X [1].jpg"),
        )
        self.assertNotIn("[?]", self.repair())

    def test_marks_of_a_deleted_file_do_not_pass_to_the_next_of_that_name(self):
        self.touch("x [1].jpg")
        self.mark(ratings={"x [1].jpg": 5, "x [2].jpg": 3})
        self.saved(1)
        self.history((2, "[ren]  x [2].jpg -> x [1].jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"x [1].jpg": 3})

    def test_marks_of_a_deleted_file_go_when_the_name_is_taken(self):
        self.touch("x [1].jpg")
        self.mark(ratings={"x [1].jpg": 5})
        self.saved(1)
        self.history((2, "[ren]  x [2].jpg -> x [1].jpg"))
        self.assertIn("another file's now", self.repair())
        self.assertEqual(self.ratings(), {})

    def test_a_new_file_named_like_a_converted_one_gets_nothing(self):
        self.touch("a.png", "a.webp")
        self.mark(ratings={"a.png": 5})
        self.saved(1)
        self.history((2, "[ok]   a.png -> a.webp (2.0 MB -> 1.0 MB), original deleted"))
        self.repair()
        self.assertEqual(self.ratings(), {"a.webp": 5})

    def test_a_conversion_logged_just_after_its_marks_moved(self):
        # 0.27.0 saves the marks first and writes the log line second.
        self.touch("a.webp")
        self.mark(ratings={"a.webp": 5})
        self.saved(1)
        with (self.root / "conversion.log").open("a") as handle:
            handle.write("2026-11-01 12:00:03 INFO    [ok]   a.png -> a.webp "
                         "(2.0 MB -> 1.0 MB), original deleted\n")
        self.repair()
        self.assertEqual(self.ratings(), {"a.webp": 5})

    def test_a_name_taken_by_a_conversion(self):
        # Both became a.webp, one after the other: the first was deleted.
        self.touch("a.webp")
        self.mark(ratings={"a.jpg": 5, "a.png": 2, "a.webp": 1})
        self.saved(1)
        self.history(
            (2, "[ok]   a.jpg -> a.webp (2.0 MB -> 1.0 MB), original deleted"),
            (3, "[ok]   a.png -> a.webp (2.0 MB -> 1.0 MB), original deleted"),
        )
        self.repair()
        self.assertEqual(self.ratings(), {"a.webp": 2, "a.jpg": 5})

    def test_a_name_taken_by_one_that_differs_only_in_case(self):
        self.touch("X [2].jpg")
        self.mark(ratings={"X [2].jpg": 5, "x [2].jpg": 2})
        self.saved(1)
        self.history((2, "[ren]  x [2].jpg -> X [2].jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"X [2].jpg": 2})

    def test_a_second_repair_does_not_hand_out_the_marks_of_a_gone_file(self):
        self.touch("X [2].jpg")
        self.mark(ratings={"X [1].jpg": 3}, tags={"X [2].jpg": ["sea"]})
        self.saved(1)
        self.history(  # [1] had been deleted; then the batch was undone
            (2, "[ren]  X [2].jpg -> X [1].jpg"),
            (3, "[ren]  X [1].jpg -> X [2].jpg (restored)"),
        )
        for _ in range(2):
            self.repair()
            self.assertEqual(self.ratings(), {"X [1].jpg": 3})
            self.assertEqual(self.marks()["tags"], {"X [2].jpg": ["sea"]})

    def test_marks_with_no_file_are_kept(self):
        self.mark(ratings={"offline.jpg": 5})
        self.assertIn("offline.jpg: not in the library", self.repair())
        self.assertEqual(self.ratings(), {"offline.jpg": 5})

    def test_renames_the_marks_did_follow_raise_no_doubt(self):
        self.touch("x (2).jpg", "x (3).jpg", "x (4).jpg")
        self.mark(ratings={"x (2).jpg": 2, "x (3).jpg": 3, "x (4).jpg": 4})
        self.assertEqual(self.run_main("--rename-only")[0], 0)
        (self.root / "X [1].jpg").unlink()
        self.assertEqual(self.run_main("--rename-only")[0], 0)
        before = self.marks()
        self.assertEqual(before["ratings"], {"X [1].jpg": 3, "X [2].jpg": 4})
        self.assertIn("0 moved, 0 to check", self.repair())
        self.assertEqual(self.marks(), before)

    def test_log_lines_keep_their_order_when_the_clock_goes_back(self):
        self.touch("c.jpg")
        self.mark(ratings={"a.jpg": 5})
        self.saved(1)
        self.history((5, "[ren]  a.jpg -> b.jpg"), (4, "[ren]  b.jpg -> c.jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"c.jpg": 5})

    def test_a_hand_edited_plan_moved_it_to_another_folder(self):
        self.touch("best/b.jpg", "b.jpg")
        self.mark(ratings={"a.jpg": 5, "b.jpg": 1})
        self.saved(1)
        self.history((2, "[ren]  a.jpg -> b.jpg"))
        (self.root / MANIFEST_NAME).write_text(json.dumps({"batches": [
            {"time": "2026-11-02T12:00:00", "renames": [{"from": "a.jpg", "to": "best/b.jpg"}]}
        ]}))
        self.repair()
        self.assertEqual(self.ratings(), {"best/b.jpg": 5, "b.jpg": 1})


class PlaceTests(RepairTestCase):
    def test_marks_kept_above_the_library(self):
        self.touch("a b.jpg")
        self.touch("other.jpg", base=self.top)
        self.mark(self.top, ratings={"library/a_b.jpg": 5, "gone.jpg": 1, "other.jpg": 2})
        self.saved(1, self.top)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))
        self.assertIn("1 moved, 0 to check by hand, 0 of files that are gone", self.repair())
        self.assertEqual(self.ratings(self.top),
                         {"library/a b.jpg": 5, "gone.jpg": 1, "other.jpg": 2})

    def test_the_library_itself_was_renamed_by_a_run_above_it(self):
        self.touch("a b.jpg")
        self.mark(self.top, ratings={"lib_rary/a_b.jpg": 5})
        self.saved(1, self.top)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))
        self.history((3, "[ren]  lib_rary -> library"), base=self.top)
        self.repair()
        self.assertEqual(self.ratings(self.top), {"library/a b.jpg": 5})

    def test_a_folder_renamed_after_the_file_in_it(self):
        self.touch("Trip One/a b.jpg")
        self.mark(ratings={"Trip_One/a_b.jpg": 5})
        self.saved(3)  # photo-slap has saved since
        self.history((2, "[ren]  Trip_One/a_b.jpg -> a b.jpg"), (2, "[ren]  Trip_One -> Trip One"))
        self.assertNotIn("[?]", self.repair())
        self.assertEqual(self.ratings(), {"Trip One/a b.jpg": 5})

    def test_a_new_file_took_the_name_before_its_folder_was_renamed(self):
        self.touch("Trip One/b.jpg", "Trip One/a.jpg")
        self.mark(ratings={"Trip_One/a.jpg": 5})
        self.saved(3)
        self.history(
            (1, "[ren]  Trip_One/a.jpg -> b.jpg"), (2, "[ren]  Trip_One/c.jpg -> a.jpg"),
            (2, "[ren]  Trip_One -> Trip One"),
        )
        self.assertIn("Trip One/a.jpg or Trip One/b.jpg; not moved", self.repair())

    def test_a_sidecar_and_a_log_inside_a_renamed_folder(self):
        folder = self.root / "Trip One"
        self.touch("a b.jpg", base=folder)
        self.mark(folder, ratings={"a_b.jpg": 5, "z.jpg": 1})
        self.saved(1, folder)
        self.history((2, "[ren]  a_b.jpg -> a-b.jpg"), base=folder)
        self.history((3, "[ren]  Trip_One/a-b.jpg -> a b.jpg"), (3, "[ren]  Trip_One -> Trip One"))
        self.repair()
        self.assertEqual(self.ratings(folder), {"a b.jpg": 5, "z.jpg": 1})

    def test_names_are_compared_in_one_unicode_form(self):
        self.touch("cafe\u0301 a.jpg")
        self.mark(ratings={"cafe\u0301_a.jpg": 5})
        self.saved(1)
        self.history((2, "[ren]  caf\u00e9_a.jpg -> caf\u00e9 a.jpg"))
        self.repair()
        self.assertEqual(self.ratings(), {"cafe\u0301 a.jpg": 5})


    def test_a_repair_settles_the_runs_inside_and_not_those_outside(self):
        inside, beside = self.root / "in", self.root / "out"
        for folder in (inside, beside):
            self.touch("x [1].jpg", "x [2].jpg", base=folder)
            self.mark(folder, ratings={"x [2].jpg": 5})
            self.saved(3, folder)
            self.history((2, "[ren]  x [2].jpg -> x [1].jpg"),
                         (2, "[ren]  x [3].jpg -> x [2].jpg"), base=folder)
        self.assertIn("1 to check", self.repair(root=inside))
        self.assertIn("1 to check", self.repair())  # the other one
        self.assertIn("0 to check", self.repair())
        self.assertIn("0 to check", self.repair(root=beside))


    def test_a_repair_also_settles_a_log_above_and_one_further_in(self):
        deep = self.root / "in" / "deep"
        lines = ("x [2].jpg -> x [1].jpg", "x [3].jpg -> x [2].jpg")
        self.touch("x [1].jpg", "x [2].jpg")
        self.touch("x [1].jpg", "x [2].jpg", base=deep)
        for folder in (self.root, deep):
            self.mark(folder, ratings={"x [2].jpg": 5})
            self.saved(3, folder)
        self.history(*((2, f"[ren]  library/{line}") for line in lines), base=self.top)
        self.history(*((2, f"[ren]  {line}") for line in lines), base=deep)
        self.assertIn("1 to check", self.repair(root=self.root / "in"))
        self.assertIn("1 to check", self.repair())
        self.assertIn("0 to check", self.repair())


class SafetyTests(RepairTestCase):
    def broken(self):
        self.touch("a b.jpg")
        self.mark(ratings={"a_b.jpg": 5}, tagNames=["x"], later={"y": 1})
        self.saved(1)
        self.history((2, "[ren]  a_b.jpg -> a b.jpg"))

    def test_the_old_marks_are_backed_up_and_can_be_repaired_again(self):
        self.broken()
        old = (self.root / SIDECAR_NAME).read_bytes()
        self.repair()
        self.assertEqual(self.marks()["later"], {"y": 1})
        backup, = self.root.glob(f"{SIDECAR_NAME}.before-repair-*")
        self.assertEqual(backup.read_bytes(), old)
        self.saved(1)
        self.assertEqual(backup.stat().st_mtime, (self.root / SIDECAR_NAME).stat().st_mtime)
        shutil.copy2(backup, self.root / SIDECAR_NAME)
        self.repair()
        self.assertEqual(self.ratings(), {"a b.jpg": 5})

    def test_a_failed_write_is_reported_and_leaves_the_marks(self):
        self.broken()
        with patch("mediate.photoslap.os.replace", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.repair(code=1))
        self.assertEqual(self.ratings(), {"a_b.jpg": 5})
        self.assertNotIn(markrepair.REPAIRED, (self.root / "conversion.log").read_text())

    def test_it_will_not_run_while_photo_slap_is_open(self):
        self.broken()
        self.set_open(True)
        self.assertIn("Quit it", self.repair(code=2))
        self.assertEqual(self.ratings(), {"a_b.jpg": 5})
        self.assertIn("1 would move", self.repair("--dry-run"))

    def test_it_runs_before_crash_recovery(self):
        self.broken()
        with patch("mediate.cli.recover_transactions") as recover:
            self.repair()
        recover.assert_not_called()

    def test_a_folder_with_no_marks(self):
        self.assertIn("photo-slap has none", self.repair())


if __name__ == "__main__":
    unittest.main()
