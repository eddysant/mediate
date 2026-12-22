import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import struct

from mediate.renamer import (
    Rename,
    apply_renames,
    clean_base,
    is_word_id,
    looks_random,
    media_dimensions,
    parse_stem,
    plan_folder_renames,
    plan_renames,
    record_batch,
    sniff_media_ext,
    split_trailing_id,
    strip_download_junk,
    strip_release_tags,
    undo_last_batch,
)


class ParseStemTests(unittest.TestCase):
    def test_paren_number(self):
        p = parse_stem("misty vale (1)")
        self.assertEqual((p.base, p.number, p.is_dup), ("misty vale", 1, False))

    def test_bracket_number(self):
        p = parse_stem("misty vale [03]")
        self.assertEqual((p.base, p.number, p.is_dup), ("misty vale", 3, False))

    def test_copy_markers(self):
        self.assertEqual(parse_stem("Copy of party").is_dup, True)
        self.assertEqual(parse_stem("party - copy").is_dup, True)
        p = parse_stem("party copy 2")
        self.assertEqual((p.base, p.number, p.is_dup), ("party", 2, True))

    def test_photocopy_is_not_a_copy_marker(self):
        p = parse_stem("photocopy")
        self.assertEqual((p.base, p.is_dup), ("photocopy", False))

    def test_plain(self):
        p = parse_stem("Terminator 2")
        self.assertEqual((p.base, p.number, p.is_dup), ("Terminator 2", None, False))

    def test_dash_number(self):
        p = parse_stem("Wren Tally - 2")
        self.assertEqual((p.base, p.number), ("Wren Tally", 2))
        p = parse_stem("Tilly-Marsh-001")
        self.assertEqual((p.base, p.number), ("Tilly-Marsh", 1))

    def test_date_stem_is_not_dash_numbered(self):
        p = parse_stem("2023-01-05")
        self.assertEqual((p.base, p.number), ("2023-01-05", None))

    def test_site_extraction(self):
        p = parse_stem("Nova-Quinn-Example.com-4")
        self.assertEqual((p.base, p.number, p.site), ("Nova-Quinn-", 4, "Example.com"))

    def test_existing_tag_roundtrip(self):
        p = parse_stem("Nova Quinn [Example.com 04]")
        self.assertEqual((p.base, p.number, p.site), ("Nova Quinn", 4, "Example.com"))
        p = parse_stem("Misty Vale [01]")
        self.assertEqual((p.base, p.number, p.site), ("Misty Vale", 1, None))

    def test_unknown_bracket_tag_is_opaque(self):
        self.assertTrue(parse_stem("Nova [ue73up]").opaque)
        self.assertTrue(
            parse_stem("Vacation [550e8400-e29b-41d4-a716-446655440000]").opaque
        )


class LooksRandomTests(unittest.TestCase):
    def test_random_tokens(self):
        self.assertTrue(looks_random("ue73up"))
        self.assertTrue(looks_random("x9k2mq31"))

    def test_meaningful_names_are_not_random(self):
        for stem in ("photo2023", "party2023", "4kvideo", "IMG1234", "misty vale", "holiday"):
            self.assertFalse(looks_random(stem), stem)


class PlusNameTests(unittest.TestCase):
    """URL-encoded downloads, end to end through parse_stem and the planner."""

    def test_numbered_and_parenthesised_names_parse_through_plus(self):
        p = parse_stem("Miami+Tv+Ppv+Events-5")
        self.assertEqual((p.base, p.number), ("Miami+Tv+Ppv+Events", 5))
        p = parse_stem("Xibal+Bar+Tulum+#+02+Ppv+In+Miami+Tv+Ppv+Events+(1)-8")
        self.assertEqual(p.number, 8)
        self.assertEqual(clean_base(p.base), "Xibal Bar Tulum # 02 Ppv in Miami Tv Ppv Events (1)")

    def test_a_site_joined_by_plus_is_still_recognised(self):
        p = parse_stem("holiday+clip+example.com")
        self.assertEqual(p.site, "example.com")

    def test_planner_renames_a_plus_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Miami+TV.mp4").write_bytes(b"x")
            plans = plan_renames(root)
            self.assertEqual([p.dst.name for p in plans], ["Miami TV.mp4"])


class CleanBaseTests(unittest.TestCase):
    def test_title_case_and_separators(self):
        # Casing is kept exactly as typed; only separators change.
        self.assertEqual(clean_base("misty vale"), "misty vale")
        self.assertEqual(clean_base("misty_vale"), "misty vale")
        self.assertEqual(clean_base("misty.vale"), "misty vale")
        self.assertEqual(clean_base("  misty   vale  "), "misty vale")
        self.assertEqual(
            clean_base("Veteran+destroys+rookie+ruthless+submission+holds"),
            "Veteran destroys rookie ruthless submission holds",
        )
        # Words typed with capitals keep them: a title stays a title.
        self.assertEqual(clean_base("Misty Vale"), "Misty Vale")

    def test_url_encoded_plus_becomes_a_space(self):
        self.assertEqual(clean_base("Miami+Tv+Ppv+Events"), "Miami Tv Ppv Events")
        self.assertEqual(
            clean_base("Jenny+Scordamaglia+-+Punta+Allen+Tour+2019+-+Thothub"),
            "Jenny Scordamaglia - Punta Allen Tour 2019 - Thothub",
        )
        self.assertEqual(clean_base("Xibal+Bar+Tulum+#+01+Ppv"), "Xibal Bar Tulum # 01 Ppv")
        self.assertEqual(
            clean_base("Body+Painted+04+08+17"), "Body Painted 04 08 17"
        )

    def test_meaningful_plus_is_kept(self):
        self.assertEqual(clean_base("C++ notes"), "C++ notes")
        self.assertEqual(clean_base("learning+C++"), "learning C++")
        self.assertEqual(clean_base("Disney+"), "Disney+")
        self.assertEqual(clean_base("1+1"), "1+1")
        # A name that already has spaces typed its "+" on purpose.
        self.assertEqual(clean_base("Romeo + Juliet"), "Romeo + Juliet")
        # ...but a "+" glued between two letters is a stray separator.
        self.assertEqual(clean_base("rock+roll live"), "rock roll live")
        self.assertEqual(clean_base("Veteran+destroys rookie"), "Veteran destroys rookie")

    def test_small_words_stay_lower_unless_leading(self):
        self.assertEqual(clean_base("day of the tentacle"), "day of the tentacle")
        self.assertEqual(clean_base("the beach"), "the beach")

    def test_title_cased_small_words_are_lowered(self):
        # "Of" in a dotted title is mechanical capitalisation, not intent.
        self.assertEqual(clean_base("Belladonna.Of.Sadness"), "Belladonna of Sadness")
        self.assertEqual(clean_base("Back To The Future"), "Back to the Future")
        # Leading, or in capitals, a small word is left as typed.
        self.assertEqual(clean_base("The Beach"), "The Beach")
        self.assertEqual(clean_base("Plan A"), "Plan A")
        self.assertEqual(clean_base("WAR OF THE WORLDS"), "WAR OF THE WORLDS")

    def test_codes_with_digits_are_never_capitalised(self):
        self.assertEqual(
            clean_base("31-r51com-day-9-new-member-health-check"),
            "31 r51com day 9 new member health check",
        )

    def test_no_padding_just_inside_brackets(self):
        self.assertEqual(clean_base("Grabbing ( o s  o)"), "Grabbing (o s o)")
        self.assertEqual(clean_base("Clip [ extra ]"), "Clip [extra]")

    def test_a_leading_small_word_is_not_lowered(self):
        self.assertEqual(clean_base("2023-01-05 The party"), "2023-01-05 The party")

    def test_existing_capitalization_is_respected(self):
        self.assertEqual(clean_base("USA trip"), "USA trip")
        self.assertEqual(clean_base("McDonald visit"), "McDonald visit")
        self.assertEqual(clean_base("trip to USA"), "trip to USA")
        self.assertEqual(clean_base("IS TROPICAL Lovers"), "IS TROPICAL Lovers")

    def test_protected_names_untouched(self):
        self.assertEqual(clean_base("IMG_1234"), "IMG_1234")
        self.assertEqual(clean_base("PXL_20230101_123456"), "PXL_20230101_123456")
        self.assertEqual(
            clean_base("Screenshot 2023-01-05 at 10.15.30"),
            "Screenshot 2023-01-05 at 10.15.30",
        )


class StripReleaseTagsTests(unittest.TestCase):
    def test_bracketed_encode_groups_and_glued_encoder_go(self):
        self.assertEqual(
            strip_release_tags(
                "Some Show (BDRip 1440x1076p x265 HEVC FLACx2 2.0x2)(Dual Audio)sxales"
            ),
            "Some Show",
        )

    def test_scene_name_is_cut_at_the_first_source_or_codec(self):
        self.assertEqual(
            strip_release_tags("Movie.Name.2019.1080p.BluRay.x264-YTS.LT"),
            "Movie.Name.2019",
        )
        self.assertEqual(
            strip_release_tags("Show.S01E02.720p.HDTV.x264-GRP"), "Show.S01E02"
        )

    def test_dimensions_go_in_every_spelling(self):
        for stem in (
            "Clip-1920x1080", "Clip 1920 x 1080", "Clip 1920×1080",
            "Clip (1920 × 1080)", "Clip_960x540",
        ):
            self.assertEqual(strip_release_tags(stem), "Clip", stem)

    def test_resolutions_and_subtitle_labels_are_dropped(self):
        self.assertEqual(strip_release_tags("Clip Title 720p Eng Sub"), "Clip Title")
        self.assertEqual(strip_release_tags("My 4K Trip"), "My Trip")
        self.assertEqual(strip_release_tags("Show [1080p] - GRP"), "Show")

    def test_an_xxx_website_is_not_cut_as_a_scene_tag(self):
        self.assertEqual(
            strip_release_tags("hot scene - brazzers.xxx-3"), "hot scene - brazzers.xxx-3"
        )
        self.assertEqual(strip_release_tags("Title.XXX.1080p.MP4-KTR"), "Title")

    def test_content_flags_and_quality_labels_go(self):
        self.assertEqual(strip_release_tags("Beach party NSFW"), "Beach party")
        self.assertEqual(strip_release_tags("[NSFW] Beach party (18+)"), "Beach party")
        self.assertEqual(strip_release_tags("Concert HD"), "Concert")
        self.assertEqual(strip_release_tags("Concert (FHD) HQ"), "Concert")
        # Only whole words: "HDR" and "Shdw" are not "HD".
        self.assertEqual(strip_release_tags("Shdw HDRI pack"), "Shdw HDRI pack")

    def test_xxx_scene_tag_is_cut(self):
        self.assertEqual(strip_release_tags("Scene Title - xXx.KTR.ss"), "Scene Title")
        # Leading, it is dropped rather than cut at, so the title survives.
        self.assertEqual(
            strip_release_tags("xXx Return of Xander Cage"), "Return of Xander Cage"
        )

    def test_a_name_that_is_only_a_tag_is_kept(self):
        self.assertEqual(strip_release_tags("XXX"), "XXX")

    def test_ordinary_names_are_untouched_byte_for_byte(self):
        # The tidy-up after a removal collapses dots; it must not run when
        # nothing was removed, or initialisms and clocks would lose theirs.
        for stem in (
            "e.e. cummings", "R.E.M. Live", "The Matrix (1999)", "4kvideo",
            "Hevcraft", "2023-01-05 12.30.45", "Nova Quinn [Example.com 4]",
            "IMG_1234", "Book Club",
        ):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_a_dashed_frame_size_is_dropped_but_a_year_range_is_not(self):
        self.assertEqual(
            strip_release_tags("Olga Kurylenko - The Assassin Next Door 1920-1080"),
            "Olga Kurylenko - The Assassin Next Door",
        )
        self.assertEqual(strip_release_tags("Clip 1080-1920"), "Clip")
        for stem in ("Wars 1999-2005", "Range 1920-1980", "Show 2023-01"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_a_height_glued_to_its_quality_label_is_dropped(self):
        self.assertEqual(strip_release_tags("Clip 2024-1080HD-1"), "Clip 2024-1")
        self.assertEqual(strip_release_tags("Clip 720p HQ"), "Clip")

    def test_google_photos_original_suffix_is_dropped(self):
        self.assertEqual(strip_release_tags("IMG_1234_Original"), "IMG_1234")
        self.assertEqual(strip_release_tags("Beach day_original (1)"), "Beach day (1)")
        self.assertEqual(strip_release_tags("e.e. cummings_Original"), "e.e. cummings")
        for stem in ("The Original", "Original_Sin", "my_originals"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_an_image_host_size_label_is_dropped(self):
        for stem, want in (("262303.xx_large", "262303"), ("262303.large", "262303"),
                           ("Beach x-large", "Beach"), ("262303_thumb", "262303"),
                           ("262303.xx_large_Original", "262303"),
                           ("Marisa-Papen-36-scaled", "Marisa-Papen-36")):
            self.assertEqual(strip_release_tags(stem), want, stem)
        for stem in ("Living.Large", "Small", "Think Big Not Small", "Medium",
                     "Fish Scaled"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_platform_names_are_dropped(self):
        for stem, want in (("Jane Doe Patreon 2", "Jane Doe 2"),
                           ("Jane_Doe_OnlyFans_beach", "Jane_Doe beach"),
                           ("Jane Doe - Only Fans", "Jane Doe"),
                           ("[Fansly] Jane Doe", "Jane Doe"),
                           ("ManyVids Jane Doe", "Jane Doe")):
            self.assertEqual(strip_release_tags(stem), want, stem)
        self.assertEqual(strip_release_tags("Jane Doe onlyfans.com"), "Jane Doe onlyfans.com")

    def test_compressor_retina_and_format_suffixes_are_dropped(self):
        for stem, want in (("Jane beach-min", "Jane beach"), ("Jane beach-optimized", "Jane beach"),
                           ("Jane beach_compressed", "Jane beach"), ("Jane beach@2x", "Jane beach"),
                           ("Jane beach-f137", "Jane beach"), ("Jane beach 4K60", "Jane beach"),
                           ("Jane beach 1080p60", "Jane beach"), ("Jane beach [SPOILER]", "Jane beach")):
            self.assertEqual(strip_release_tags(stem), want, stem)
        for stem in ("Abs 5-min", "Ferrari-F430", "Ferrari-f40", "Living.Large", "Admin"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_scene_labels_before_the_codec_go_with_it(self):
        # "DANISH" and "WEB" sit between the title and the H264 marker.
        self.assertEqual(
            strip_release_tags("Date.Mig.Noegen.S03E06.DANISH.720p.WEB.H264-BALLIN"),
            "Date.Mig.Noegen.S03E06",
        )
        self.assertEqual(
            strip_release_tags("Show.S01E01.REPACK.PROPER.1080p.WEB.H264-X"), "Show.S01E01"
        )

    def test_scene_label_words_stay_in_a_title_with_no_cut(self):
        self.assertEqual(strip_release_tags("Charlotte's Web"), "Charlotte's Web")
        self.assertEqual(
            strip_release_tags("The.Danish.Girl.2015.1080p.BluRay.x264"),
            "The.Danish.Girl.2015",
        )
        # A label is never stripped down to nothing.
        self.assertEqual(strip_release_tags("Web.x264"), "Web")

    def test_a_year_outside_the_release_group_survives(self):
        self.assertEqual(strip_release_tags("Movie (1999) [1080p]"), "Movie (1999)")


class TrailingIdTests(unittest.TestCase):
    def test_ids_are_recognised(self):
        self.assertEqual(
            split_trailing_id("Keep Cool 7onH1yCeTak"), ("Keep Cool", "7onH1yCeTak")
        )
        self.assertEqual(split_trailing_id("hay-u9kbMXCkgyg"), ("hay", "u9kbMXCkgyg"))
        # All lowercase plus digits still reads as an ID.
        self.assertEqual(split_trailing_id("clip a1b2c3d4e5f"), ("clip", "a1b2c3d4e5f"))

    def test_words_and_numbers_are_not_ids(self):
        for stem in (
            "Masterpiece Collection-Masterpiece",  # an 11-letter word
            "Highlights Episode2023",              # one letter/digit switch
            "call 12345678901",                    # no letters
            "7onH1yCeTak",                         # nothing readable before it
        ):
            self.assertIsNone(split_trailing_id(stem), stem)


class DownloadJunkTests(unittest.TestCase):
    """What bulk downloads put around a name."""

    def test_words_of_eleven_characters_are_not_video_ids(self):
        for stem in ("Jane Doe Beach_1080p", "jane-doe-150x150", "Jane_Doe_Beach_01_HQ",
                     "Jane Doe Beach_v720P", "Jane Doe 01-May-2023", "Jane Set_12_pic3"):
            self.assertIsNone(split_trailing_id(stem), stem)
        # Real IDs may contain "_" and "-" too.
        for video_id in ("a_bC3dE5fGh", "xQ-7w9Wg_cQ", "dQw4w9WgXcQ"):
            self.assertEqual(split_trailing_id(f"Song {video_id}"), ("Song", video_id))
        # The leading-ID rule drops what it matches, so it matters there too.
        self.assertEqual(parse_stem("Set_12_pic3 Jane").base, "Set_12_pic3 Jane")

    def test_scene_names_ending_in_xxx_are_not_sites(self):
        for stem, want in (
            ("Site.23.05.01.Jane.Doe.XXX-KTR", "Site.2023-05-01.Jane.Doe"),
            ("Jane.Doe.Beach.1080p.XXX-KTR", "Jane.Doe.Beach"),
            ("Jane.Doe.XXX", "Jane.Doe"),
            ("Jane 1080p.XXX", "Jane"),
            ("brazzers.xxx-3", None),
            ("www.brazzers.xxx-3", None),
            ("Scene (brazzers.xxx)", None),
        ):
            self.assertEqual(strip_release_tags(stem), want or stem, stem)

    def test_camel_case_words_are_not_ids(self):
        for stem in ("janeDoe-BeachDay-02", "Jane BeachDayFun"):
            self.assertIsNone(split_trailing_id(stem), stem)
        for video_id in ("BaDcFeHgJiK", "CneMuBeTaLo"):
            self.assertEqual(split_trailing_id(f"Song {video_id}"), ("Song", video_id))

    def test_bracketed_and_url_sites(self):
        for stem, base, site in (
            ("[Site.com] Jane Doe - Beach", "Jane Doe - Beach", "Site.com"),
            ("Jane Doe (my-site.com) Beach", "Jane Doe Beach", "my-site.com"),
            ("Jane Doe (site.com)", "Jane Doe", "site.com"),
            ("https___www.site.com_jane", "_jane", "site.com"),
            ("http_jane", "http_jane", None),
            ("www.tv", "", "www.tv"),
            ("(site.com)", "(site.com)", None),  # nothing else to be named by
        ):
            p = parse_stem(stem)
            self.assertEqual((p.base, p.site), (base, site), stem)

    def test_reddit_image_ids(self):
        self.assertEqual(strip_download_junk("jane-doe-v0-ab1cd2ef3gh4a"), "jane-doe")
        self.assertEqual(strip_download_junk("jane-doe-v0-ab1cd2ef3gh4a (1)"), "jane-doe (1)")
        for stem in ("app-v0-beta", "jane-v0-abcdefghijklm", "v0-ab1cd2ef3gh4a"):
            self.assertEqual(strip_download_junk(stem), stem)

    def test_copies_of_copies(self):
        for stem in ("X - Copy - Copy", "X - Copy - Copy (2)", "X copy copy 2"):
            p = parse_stem(stem)
            self.assertEqual((p.base, p.is_dup), ("X", True), stem)
        self.assertEqual(parse_stem("photocopy (2)").base, "photocopy")

    def test_camera_and_recording_names(self):
        for stem in ("_MG_1234", "_DSC1234", "Screen Recording 2023-05-01 at 12.30.45"):
            self.assertEqual(clean_base(parse_stem(stem, still=True).base, still=True), stem)

    def test_stand_in_characters_and_fancy_letters(self):
        for stem, want in (
            ("Jane ｜ Beach？", "Jane - Beach"),
            ("Jane： Beach", "Jane - Beach"),
            ("at 12：30", "at 12-30"),
            ("AC⧸DC ＂Live＂", "AC DC Live"),
            ("\U0001d4d9\U0001d4ea\U0001d4f7\U0001d4ee", "Jane"),
            ("Ｊａｎｅ ２", "Jane 2"),
            ("ℋ𝑒𝓁𝓁𝑜", "Hello"),
            ("何？｜歌：夏", None),
            ("Jane™ 🔥 №5", None),
        ):
            self.assertEqual(strip_release_tags(stem), want or stem, stem)

    def test_html_entities(self):
        for stem, want in (
            ("Jane &amp; Mary", "Jane & Mary"),
            ("Jane &amp;amp; Mary", "Jane & Mary"),
            ("Jane&#39;s day", "Jane's day"),
            ("a &#47; b", "a   b"),
            ("a &#0;&#7; b", None),
            ("AT&T; live", None),
            ("Q&A session", None),
        ):
            self.assertEqual(strip_download_junk(stem), want or stem, stem)
        self.assertEqual(strip_release_tags("Jane &amp; Mary"), "Jane & Mary")

    def test_frame_rate_and_bitrate(self):
        for stem in ("Clip_30fps", "Clip 23.976fps", "Clip 60 fps", "Clip 8000kbps",
                     "Clip_720p_30fps_H264-128kbit_AAC", "Clip (60fps 128kbit)"):
            self.assertEqual(strip_release_tags(stem), "Clip", stem)

    def test_upscaler_suffixes(self):
        for stem in ("jane_doe_enhanced", "jane_doe_topaz_upscaled", "jane_doe-ai-upscaled-4x",
                     "jane_doe_remini-enhanced"):
            self.assertEqual(strip_release_tags(stem), "jane_doe", stem)
        for stem in ("Jane_Topaz", "Living Enhanced", "jane_ai"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_downloader_prefixes(self):
        self.assertEqual(strip_download_junk("reddit_jane_doe"), "jane_doe")
        self.assertEqual(strip_download_junk("RDT_20230501_123456"), "20230501_123456")
        self.assertEqual(strip_download_junk("snaptik_7123456789012345678"), "7123456789012345678")
        for stem in ("Reddit stories", "reddit", "reddit_"):
            self.assertEqual(strip_download_junk(stem), stem)
        # A folder's name was given by a person.
        self.assertEqual(strip_release_tags("reddit_pics"), "reddit_pics")

    def test_post_numbers(self):
        for stem, want in (
            ("@jane_beach_7123456789012345678", "@jane_beach"),
            ("Beach day [7123456789012345678]", "Beach day"),
            ("beach_7123456789012345678 (1)", "beach (1)"),
            # The number keeps one post's pictures together.
            ("jane - 1654321098765432109 - 01", None),
            ("7123456789012345678", None),
            ("VID_712345678901234567", None),
            ("beach 20230501123456789", None),  # 17 digits: a timestamp
        ):
            self.assertEqual(strip_download_junk(stem), want or stem, stem)

    def test_closing_hashtags(self):
        for stem, want in (
            ("Jane Doe #beach #summer #fyp", "Jane Doe"),
            ("Jane_Doe_#beach_#summer", "Jane_Doe"),
            ("Jane Doe #beach#summer", "Jane Doe"),
            ("Jane Doe #fyp", "Jane Doe"),
            ("Jane Doe #a #b (2)", "Jane Doe (2)"),
            ("Support #MeToo", None),
            ("Track #5", None),
            ("Tracks #5 #6", None),
            ("#beach #summer", None),
            ("#beach #summer #sun", None),
            ("#beach #summer in Rio", None),
        ):
            self.assertEqual(strip_download_junk(stem), want or stem, stem)

    def test_counter_with_a_total(self):
        for stem, base, number in (
            ("jane-doe-photo-3-of-12", "jane-doe-photo", 3),
            ("Jane Doe (3 of 12)", "Jane Doe", 3),
            ("Jane Doe [03_of_12]", "Jane Doe", 3),
            ("Jane Doe (7 of 9)", "Jane Doe", 7),
        ):
            for still in (True, False):
                p = parse_stem(stem, still=still)
                self.assertEqual((p.base, p.number), (base, number), stem)
        # Volume labels keep their number in the title.
        p = parse_stem("Movie Part 1 of 2")
        self.assertEqual((p.base, p.number), ("Movie Part 1", None))
        for stem in ("Jeri Ryan 7 of 9", "jeri-ryan-7-of-9"):
            p = parse_stem(stem, still=True)
            self.assertEqual((p.base, p.number), (stem, None))
        self.assertIsNone(parse_stem("Class 12 of 3").number)

    def test_scene_dates(self):
        for stem, want in (
            ("Site.23.05.01.Jane.Doe.XXX.1080p.MP4-KTR", "Site.2023-05-01.Jane.Doe"),
            ("Site.2023.05.01.Jane.1080p", "Site.2023-05-01.Jane"),
            ("Site.23.13.01.Jane.XXX.1080p", "Site.23.13.01.Jane"),  # no month 13
            ("Site.23.02.30.Jane.XXX.1080p", "Site.23.02.30.Jane"),
            ("Jane.01.05.23", "Jane.01.05.23"),  # no scene tag: day first?
            ("Jane.01.05.23.HQ", "Jane.01.05.23"),
        ):
            self.assertEqual(strip_release_tags(stem), want, stem)


class LibraryFixture(unittest.TestCase):
    JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 60
    MP4 = b"\0\0\0\x20ftypisom" + b"\0" * 52

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "Folder"
        self.root.mkdir()

    def plans(self):
        return {p.src.name: p.dst.name for p in plan_renames(self.root)}

    def write(self, name, data):
        (self.root / name).write_bytes(data)


class MediaExtensionTests(LibraryFixture):
    def test_sniffed_formats(self):
        for data, want in (
            (self.JPEG, ".jpg"),
            (b"\x89PNG\r\n\x1a\n", ".png"),
            (b"GIF89a", ".gif"),
            (b"RIFF\0\0\0\0WEBPVP8 ", ".webp"),
            (b"RIFF\0\0\0\0AVI LIST", ".avi"),
            (b"RIFF\0\0\0\0WAVEfmt ", None),
            (b"\x1a\x45\xdf\xa3\x01B\x82\x84webm", ".webm"),
            (b"\x1a\x45\xdf\xa3\x01B\x82\x88matroska", ".mkv"),
            (self.MP4, ".mp4"),
            (b"\0\0\0\x18ftypheic", ".heic"),
            (b"\0\0\0\x18ftypavif", ".avif"),
            (b"\0\0\0\x18ftypqt  ", ".mov"),
            (b"\0\0\0\x18ftypM4A ", None),
            (b"plain text", None),
            (b"", None),
        ):
            self.write("probe", data)
            self.assertEqual(sniff_media_ext(self.root / "probe"), want, data[:16])

    def test_other_jpeg_extensions_become_jpg(self):
        self.write("Misty Vale (1).jfif", b"x")
        self.write("Misty Vale (2).JPE", b"x")
        self.write("Misty Vale (3).jpg", b"x")
        self.assertEqual(self.plans(), {
            "Misty Vale (1).jfif": "Misty Vale [1].jpg",
            "Misty Vale (2).JPE": "Misty Vale [2].jpg",
            "Misty Vale (3).jpg": "Misty Vale [3].jpg",
        })

    def test_url_leftovers_and_missing_extensions_are_read_from_the_contents(self):
        self.write("Misty One.jpg!d", self.JPEG)
        self.write("Misty Two.jpg?w=1024&url=a.com", self.JPEG)
        self.write("Misty Three.jpg:large", self.JPEG)
        self.write("Misty Four", self.MP4)
        self.write("Misty Five.png?x=1", self.JPEG)  # the contents win
        self.assertEqual(self.plans(), {
            "Misty One.jpg!d": "Misty One.jpg",
            "Misty Two.jpg?w=1024&url=a.com": "Misty Two.jpg",
            "Misty Three.jpg:large": "Misty Three.jpg",
            "Misty Four": "Misty Four.mp4",
            "Misty Five.png?x=1": "Misty Five.jpg",
        })

    def test_other_files_are_left_alone(self):
        self.write("README", b"plain text")
        self.write("notes.txt", self.JPEG)
        self.write("page.jpg?w=1", b"<html>expired link</html>")
        self.write("0a1b2c3d4e5f60718293a4b5c6d7e8f901234567", self.JPEG)  # iPhone backup
        for name in ("a.jpg.crdownload", "b.mp4.part", "c.jpg?x.part"):
            self.write(name, self.JPEG)
        self.assertEqual(self.plans(), {})

    def test_a_random_name_gets_the_corrected_extension_too(self):
        self.write("ue73up.jpg_large", b"x")
        self.write("ab12cd3.jfif", b"x")
        self.assertEqual(self.plans(), {
            "ue73up.jpg_large": "Folder [ue73up].jpg",
            "ab12cd3.jfif": "Folder [ab12cd3].jpg",
        })


class RerunTests(LibraryFixture):
    """What one run writes, the next must leave alone."""

    def test_finished_names_do_not_change_again(self):
        for name in (
            "tumblr_nk92gedlwl1rrq7ino1_1280.webp",
            "tumblr_oq99t9VSva1u8gax7o1_r1_1280_Original.webp",
            "Brazzers.xxx - Hot scene.mp4",
            "hot scene - brazzers.xxx-3.mp4",
            "Jane_Doe_Beach_01_HQ.jpg",
            "jane-doe-150x150.jpg",
            "jane-doe-photo-3-of-12.jpg",
            "Site.23.05.01.Jane.Doe.XXX.1080p.mp4",
            "Jane Doe #beach #fyp.mp4",
            "@jane_beach_7123456789012345678.mp4",
            "[Site.com] Jane Doe - Beach.mp4",
            "https___www.site.com_jane-doe.jpg",
            "Jane ｜ Beach？ [dQw4w9WgXcQ].mp4",
            "janeDoe-BeachDay-02.jpg",
        ):
            with self.subTest(name):
                self.write(name, b"x")
                apply_renames(plan_renames(self.root), self.root, dry_run=False)
                self.assertEqual(self.plans(), {})
                for path in self.root.iterdir():
                    path.unlink()

    def test_a_tumblr_id_and_a_site_tag_survive(self):
        self.write("tumblr nk92gedlwl1rrq7ino1.webp", b"x")
        self.write("Hot scene [Brazzers.xxx].mp4", b"x")
        self.assertEqual(self.plans(), {})


class CompanionFileTests(LibraryFixture):
    """Subtitles and metadata files follow their media file."""

    def check(self, renames):
        for name in renames:
            self.write(name, b"x")
        self.assertEqual(self.plans(), {k: v for k, v in renames.items() if k != v})

    def test_subtitles_and_metadata_follow_the_video(self):
        self.check({
            "Jane_Doe.mp4": "Jane Doe.mp4",
            "Jane_Doe.srt": "Jane Doe.srt",
            "Jane_Doe.en.srt": "Jane Doe.en.srt",
            "Jane_Doe.pt-BR.forced.vtt": "Jane Doe.pt-BR.forced.vtt",
            "Jane_Doe.info.json": "Jane Doe.info.json",
            "Jane_Doe.mp4.json": "Jane Doe.mp4.json",
        })

    def test_they_follow_every_kind_of_rename(self):
        self.check({
            "Song 7onH1yCeTak.mp4": "Song [7onH1yCeTak].mp4",
            "Song 7onH1yCeTak.en.vtt": "Song [7onH1yCeTak].en.vtt",
            "ue73up.mp4": "Folder [ue73up].mp4",
            "ue73up.srt": "Folder [ue73up].srt",
            "ue73up.xmp": "Folder [ue73up].xmp",
            "clip (4).mov": "clip [4].mov",
            "clip (4).srt": "clip [4].srt",
        })

    def test_the_video_wins_over_a_thumbnail(self):
        # The stills close their gap, the lone video keeps its number.
        self.check({
            "clip (3).avi": "Clip [3].avi",
            "clip (3).srt": "Clip [3].srt",
            "clip (3).webp": "Clip [1].webp",
            "clip (4).webp": "Clip [2].webp",
        })

    def test_another_files_companion_is_left_alone(self):
        self.check({
            "Show_One.mp4": "Show One.mp4",
            "Show_One.S01E02.srt": "Show_One.S01E02.srt",
            "Show_One_More.srt": "Show_One_More.srt",
            "package.json": "package.json",
        })
        # A dotted name belongs to the longest match.
        for old in self.root.iterdir():
            old.unlink()
        self.check({
            "Show.mp4": "Show.mp4",
            "Show.Ep.mp4": "Show Ep.mp4",
            "Show.Ep.srt": "Show Ep.srt",
        })


class PlanRenamesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def plan(self, **kwargs):
        return {
            p.src.name: p.dst.name for p in plan_renames(self.root, **kwargs)
        }

    def test_basic_example(self):
        self.touch("misty vale (1).jpg")
        self.assertEqual(self.plan(), {"misty vale (1).jpg": "Misty Vale [1].jpg"})

    def test_release_tagged_episodes_become_a_numbered_series(self):
        tags = "(DVDRip 720x480p x265 HEVC AC3x2 2.0x2)(Dual Audio)sxales"
        self.touch(f"La Blue Girl/La Blue Girl - 01 {tags}.mp4")
        self.touch(f"La Blue Girl/La Blue Girl - 02 {tags}.mp4")
        self.assertEqual(
            self.plan(),
            {
                f"La Blue Girl - 01 {tags}.mp4": "La Blue Girl [1].mp4",
                f"La Blue Girl - 02 {tags}.mp4": "La Blue Girl [2].mp4",
            },
        )

    def test_lone_release_tagged_episode_keeps_its_number(self):
        self.touch("La Blue Girl - 01 (DVDRip 720x480p x265 HEVC)(Dual Audio)sxales.mp4")
        self.assertEqual(list(self.plan().values()), ["La Blue Girl [1].mp4"])

    def test_scene_and_resolution_names_are_cleaned(self):
        self.touch("Movie.Name.2019.1080p.BluRay.x264-YTS.LT.mp4")
        self.touch("Scene Title - xXx.KTR.ss.mp4")
        self.touch("Clip Title 720p Eng Sub.mp4")
        self.assertEqual(
            self.plan(),
            {
                "Movie.Name.2019.1080p.BluRay.x264-YTS.LT.mp4": "Movie Name 2019.mp4",
                "Scene Title - xXx.KTR.ss.mp4": "Scene Title.mp4",
                "Clip Title 720p Eng Sub.mp4": "Clip Title.mp4",
            },
        )

    def test_websites_with_unusual_endings_move_into_the_tag(self):
        self.touch("hot scene - brazzers.xxx-3.mp4")
        self.touch("other/Brazzers.xxx - Hot scene.mp4")
        self.touch("clip from site.porn.mp4")
        self.assertEqual(
            self.plan(),
            {
                "hot scene - brazzers.xxx-3.mp4": "hot scene [brazzers.xxx 3].mp4",
                "Brazzers.xxx - Hot scene.mp4": "Hot scene [Brazzers.xxx].mp4",
                "clip from site.porn.mp4": "clip from [site.porn].mp4",
            },
        )

    def test_dotted_names_are_not_websites(self):
        for stem in ("Movie.Name", "holiday.photo", "Back.To.The.Future"):
            self.assertIsNone(parse_stem(stem).site, stem)

    def test_trailing_video_id_goes_into_brackets(self):
        self.touch("Jada - Keep Cool (Explicit video) 7onH1yCeTak.mp4")
        self.touch("nhac thoa than cuc hay-u9kbMXCkgyg.mp4")
        self.assertEqual(
            self.plan(),
            {
                "Jada - Keep Cool (Explicit video) 7onH1yCeTak.mp4":
                    "Jada - Keep Cool (Explicit video) [7onH1yCeTak].mp4",
                "nhac thoa than cuc hay-u9kbMXCkgyg.mp4":
                    "nhac thoa than cuc hay [u9kbMXCkgyg].mp4",
            },
        )

    def test_leading_video_id_and_bare_height_go_and_site_moves_to_tag(self):
        self.touch("EPORNER.COM - BgIJOG366Cz Your dolls hardcore 41121 (1080).mp4")
        self.assertEqual(
            list(self.plan().values()), ["Your dolls hardcore 41121 [EPORNER.COM].mp4"]
        )

    def test_names_differing_only_by_a_leading_id_are_numbered_not_merged(self):
        self.touch("BgIJOG366Cz Party night.mp4")
        self.touch("7onH1yCeTak Party night.mp4")
        self.assertEqual(
            sorted(self.plan().values()),
            ["Party night [1].mp4", "Party night.mp4"],
        )

    def test_scrambled_token_and_repeated_counter_go(self):
        self.touch("web cam Bamboo_Swetie (5) q3NUmJOI-5.mp4")
        self.assertEqual(list(self.plan().values()), ["web cam Bamboo Swetie [5].mp4"])

    def test_lowercase_scrambled_token_goes(self):
        self.touch(
            "KBJ pandalive paendeokeulraeseu pandaclass grabbing ( o s  o)  - 20240910"
            " 3rn56xm0q6od1.mp4"
        )
        self.assertEqual(
            list(self.plan().values()),
            ["KBJ pandalive paendeokeulraeseu pandaclass grabbing (o s o) - 20240910.mp4"],
        )

    def test_names_with_digits_are_not_scrambled_tokens(self):
        for stem in ("Shot on iPhone12", "31 r51com day", "Show S01E02", "Show S01E02E03",
                     "Clip 2024a0910", "Track mp3x264"):
            self.assertEqual(parse_stem(stem).base, stem)
        # A bracketed number that differs from the counter is kept.
        p = parse_stem("Ppv Events (3)-10")
        self.assertEqual((p.base, p.number), ("Ppv Events (3)", 10))

    def test_a_bracketed_counter_that_is_not_a_height_still_counts(self):
        self.assertEqual(parse_stem("photo (12)").number, 12)
        self.assertIsNone(parse_stem("Clip (720)").number)

    def test_a_repeated_token_is_kept_once_in_brackets(self):
        self.touch("Bluesky video #3ltc5rczrk22x 3ltc5rczrk22x.mp4")
        self.assertEqual(
            list(self.plan().values()), ["Bluesky video [3ltc5rczrk22x].mp4"]
        )
        # A repeated plain word is not an ID.
        self.assertIsNone(split_trailing_id("Say bye bye"))

    def test_bracketed_video_id_is_stable_on_a_second_run(self):
        self.touch("Nhac thoa than cuc hay [u9kbMXCkgyg].mp4")
        self.assertEqual(self.plan(), {})

    def test_same_title_different_ids_do_not_collide(self):
        self.touch("Keep Cool 7onH1yCeTak.mp4")
        self.touch("Keep Cool u9kbMXCkgyg.mp4")
        self.assertEqual(
            sorted(self.plan().values()),
            ["Keep Cool [7onH1yCeTak].mp4", "Keep Cool [u9kbMXCkgyg].mp4"],
        )

    def test_resolutions_in_brackets_go(self):
        self.touch("IS TROPICAL- Lovers Cave (2013) (270p).mp4")
        self.touch("Clip (2880p).mp4")
        self.assertEqual(
            self.plan(),
            {
                "IS TROPICAL- Lovers Cave (2013) (270p).mp4":
                    "IS TROPICAL Lovers Cave (2013).mp4",
                "Clip (2880p).mp4": "Clip.mp4",
            },
        )

    def test_part_number_stays_in_the_name_and_dimensions_go(self):
        self.touch("fantasy-8-part-4-960x540.mp4")
        self.assertEqual(
            self.plan(), {"fantasy-8-part-4-960x540.mp4": "fantasy 8 part 4.mp4"}
        )

    def test_volume_labels_keep_their_casing(self):
        p = parse_stem("saga vol-1")
        self.assertEqual((p.base, p.number), ("saga vol 1", None))
        self.assertEqual(parse_stem("Party - 2").number, 2)  # "Party" is not "Part"

    def test_dash_counter_after_a_letter_digit_code(self):
        self.touch("16_CF3-1.mp4")
        self.assertEqual(self.plan(), {"16_CF3-1.mp4": "16 CF3 [1].mp4"})

    def test_digit_runs_before_a_dash_are_still_not_counters(self):
        for stem in ("2023-01-05", "IMG_1234-1", "Terminator 2-3"):
            self.assertIsNone(parse_stem(stem).number, stem)

    def test_volume_and_book_numbers_stay_in_the_name(self):
        self.touch("Saga Vol-1.mp4")
        self.touch("Saga Volume (2).mp4")
        self.touch("Saga Book - 3.mp4")
        self.touch("Saga Vol.5.mp4")
        self.touch("Saga Vol 4.mp4")
        self.assertEqual(
            self.plan(),
            {
                "Saga Vol-1.mp4": "Saga Vol 1.mp4",
                "Saga Volume (2).mp4": "Saga Volume 2.mp4",
                "Saga Book - 3.mp4": "Saga Book 3.mp4",
                "Saga Vol.5.mp4": "Saga Vol 5.mp4",
            },
        )

    def test_a_counter_after_a_volume_is_still_a_counter(self):
        p = parse_stem("Saga Vol 1 (2)")
        self.assertEqual((p.base, p.number), ("Saga Vol 1", 2))
        self.assertEqual(parse_stem("Facebook - 2").number, 2)

    def test_gap_closing_and_padding(self):
        for n in [1, 2, 4, 5, 6, 7, 8, 9, 10, 11]:
            self.touch(f"misty vale ({n}).jpg")
        plan = self.plan()
        self.assertEqual(plan["misty vale (1).jpg"], "Misty Vale [01].jpg")
        self.assertEqual(plan["misty vale (4).jpg"], "Misty Vale [03].jpg")
        self.assertEqual(plan["misty vale (11).jpg"], "Misty Vale [10].jpg")

    def test_no_padding_under_ten(self):
        self.touch("trip (1).jpg")
        self.touch("trip (3).jpg")
        plan = self.plan()
        self.assertEqual(plan["trip (1).jpg"], "Trip [1].jpg")
        self.assertEqual(plan["trip (3).jpg"], "Trip [2].jpg")

    def test_guid_takes_folder_name(self):
        self.touch("Vacation 2019/550E8400-E29B-41D4-A716-446655440000.jpg")
        self.assertEqual(
            self.plan(),
            {
                "550E8400-E29B-41D4-A716-446655440000.jpg":
                "Vacation 2019 [550e8400e29b].jpg"
            },
        )

    def test_camera_names_only_get_extension_lowered(self):
        self.touch("IMG_1234.JPG")
        self.touch("IMG_5678.jpg")
        self.assertEqual(self.plan(), {"IMG_1234.JPG": "IMG_1234.jpg"})

    def test_copy_of_joins_numbering(self):
        self.touch("party.jpg")
        self.touch("Copy of party.jpg")
        plan = self.plan()
        plan.pop("Party.jpg", None)  # already clean: no rename planned
        self.assertEqual(plan["Copy of party.jpg"], "Party [1].jpg")

    def test_lone_copy_becomes_plain(self):
        self.touch("Copy of party.jpg")
        self.assertEqual(self.plan(), {"Copy of party.jpg": "Party.jpg"})

    def test_live_photo_mov_mirrors_still(self):
        self.touch("beach day (1).heic")
        self.touch("beach day (1).mov")
        plan = self.plan()
        self.assertEqual(plan["beach day (1).heic"], "Beach Day [1].heic")
        self.assertEqual(plan["beach day (1).mov"], "Beach Day [1].mov")

    def test_sidecar_follows_media(self):
        self.touch("misty vale (1).jpg")
        self.touch("misty vale (1).AAE")
        plan = self.plan()
        self.assertEqual(plan["misty vale (1).AAE"], "Misty Vale [1].aae")

    def test_stills_share_a_series_and_videos_have_their_own(self):
        # A run leaves the JPEGs that would not shrink beside new WebPs:
        # numbered apart, photo 3 became a second "[2]".
        self.touch("trip (1).webp")
        self.touch("trip (2).jpg")
        self.touch("trip (4).png")
        self.touch("trip (3).mp4")
        plan = self.plan()
        self.assertEqual(plan["trip (1).webp"], "Trip [1].webp")
        self.assertEqual(plan["trip (2).jpg"], "Trip [2].jpg")
        self.assertEqual(plan["trip (4).png"], "Trip [3].png")
        self.assertEqual(plan["trip (3).mp4"], "Trip [3].mp4")

    def test_one_picture_in_two_formats_keeps_one_number(self):
        for name in ("trip (1).jpg", "trip (1).webp", "trip (3).jpg", "trip (3).webp",
                     "beach_day.jpg", "beach_day.webp", "IMG_1234.heic", "IMG_1234.jpg"):
            self.touch(name)
        # Only the first pair is a conversion, which copies the time.
        for n, name in enumerate(("trip (1).jpg", "trip (1).webp", "trip (3).jpg", "trip (3).webp",
                                  "beach_day.jpg", "beach_day.webp")):
            stamp = 1_600_000_000 + (0 if n < 2 else n * 100)
            os.utime(self.root / name, (stamp, stamp))
        plan = self.plan()
        self.assertEqual(plan["trip (1).jpg"], "Trip [1].jpg")
        self.assertEqual(plan["trip (1).webp"], "Trip [1].webp")
        self.assertEqual(plan["trip (3).jpg"], "Trip [2].jpg")
        self.assertEqual(plan["trip (3).webp"], "Trip [3].webp")
        self.assertEqual(plan["beach_day.jpg"], "Beach Day.jpg")
        self.assertEqual(plan["beach_day.webp"], "Beach Day.webp")
        self.assertNotIn("IMG_1234.heic", plan)
        self.assertNotIn("IMG_1234.jpg", plan)

    def test_two_spellings_of_jpeg_do_not_collide(self):
        self.touch("beach_day.jpg")
        self.touch("beach_day.jfif")
        self.assertEqual(sorted(self.plan().values()), ["Beach Day [1].jpg", "Beach Day.jpg"])
        self.touch("beach_day.avif")
        self.assertEqual(sorted(self.plan().values()),
                         ["Beach Day [1].jpg", "Beach Day.avif", "Beach Day.jpg"])

    def test_disc_folders_are_left_alone(self):
        self.touch("My_Film/VIDEO_TS/VTS_01_1.VOB")
        self.touch("My_Film/BDMV/STREAM_X/a_b.m2ts")
        self.touch("My_Film/bonus_clip.mp4")
        self.assertEqual(self.plan(), {"bonus_clip.mp4": "bonus clip.mp4"})
        self.assertEqual([p.dst.name for p in plan_folder_renames(self.root)], ["My Film"])
        self.assertEqual(plan_renames(self.root / "My_Film/VIDEO_TS"), [])

    def test_an_aria2_download_in_progress_is_left_alone(self):
        self.touch("Jane_Doe.mp4")
        self.touch("Jane_Doe.mp4.aria2")
        self.touch("Jane_Two.mp4")
        self.assertEqual(self.plan(), {"Jane_Two.mp4": "Jane Two.mp4"})

    def test_a_finished_name_still_loses_stand_in_characters(self):
        self.touch("Jane ｜ Beach？ [dQw4w9WgXcQ].mp4")
        self.touch("Jane_Doe [dQw4w9WgXcQ].mp4")
        self.assertEqual(self.plan(), {
            "Jane ｜ Beach？ [dQw4w9WgXcQ].mp4": "Jane - Beach [dQw4w9WgXcQ].mp4"})

    def test_dashed_name_with_dash_numbering(self):
        self.touch("Tilly-Marsh-001.jpg")
        self.touch("Tilly-Marsh-003.jpg")
        plan = self.plan()
        self.assertEqual(plan["Tilly-Marsh-001.jpg"], "Tilly Marsh [1].jpg")
        self.assertEqual(plan["Tilly-Marsh-003.jpg"], "Tilly Marsh [2].jpg")

    def test_a_lone_number_keeps_its_value(self):
        # A series of one has no gap to close: compacting it to [1] would
        # only throw the number away ("Events-5" is download 5).
        self.touch("Wren Tally - 2.jpg")
        self.assertEqual(self.plan(), {"Wren Tally - 2.jpg": "Wren Tally [2].jpg"})

    def test_a_spaced_three_digit_number_on_a_video_is_a_title(self):
        # "300" is the film; a counter is small or padded ("- 01").
        self.touch("Nova Quinn - 300.mp4")
        self.touch("Nova Quinn - 1917.mp4")
        self.touch("Nova Quinn - 01.mp4")
        self.touch("Nova Quinn - 02.mp4")
        self.touch("Nova Quinn-300.mp4")
        self.assertEqual(self.plan(), {
            "Nova Quinn - 01.mp4": "Nova Quinn [1].mp4",
            "Nova Quinn - 02.mp4": "Nova Quinn [2].mp4",
            "Nova Quinn-300.mp4": "Nova Quinn [3].mp4",
        })

    def test_a_spaced_three_digit_number_on_a_still_is_a_counter(self):
        self.touch("Wren Tally - 150.jpg")
        self.assertEqual(self.plan(), {"Wren Tally - 150.jpg": "Wren Tally [150].jpg"})

    def test_videos_borrow_the_casing_of_stills_in_their_folder(self):
        self.touch("eva green (1).mp4")
        self.touch("eva green (2).mp4")
        self.touch("eva green - 300.mp4")
        self.touch("eva green - sin city.webp")
        self.touch("veteran destroys rookie.mp4")
        self.touch("other/eva green live.mp4")
        self.assertEqual(self.plan(), {
            "eva green (1).mp4": "Eva Green [1].mp4",
            "eva green (2).mp4": "Eva Green [2].mp4",
            "eva green - 300.mp4": "Eva Green - 300.mp4",
            "eva green - sin city.webp": "Eva Green - Sin City.webp",
        })

    def test_borrowed_casing_needs_two_shared_words_or_the_whole_name(self):
        self.touch("Madonna [3].jpg")
        self.touch("madonna live.mp4")
        self.touch("Eva Sun.jpg")
        self.touch("eva moon.mp4")
        self.touch("Eva Green.jpg")
        self.assertEqual(self.plan(), {"madonna live.mp4": "Madonna live.mp4"})

    def test_underscored_fields_joined_by_dashes(self):
        for n in ("004", "005"):
            self.touch(f"Demi_Moore-Margaret_Qualley-The_Substance-2024-1080HD-1 (1)-{n}.mp4")
        self.touch("Anne-Marie_Photos.mp4")
        self.assertEqual(self.plan(), {
            "Demi_Moore-Margaret_Qualley-The_Substance-2024-1080HD-1 (1)-004.mp4":
                "Demi Moore - Margaret Qualley - The Substance 2024 [1].mp4",
            "Demi_Moore-Margaret_Qualley-The_Substance-2024-1080HD-1 (1)-005.mp4":
                "Demi Moore - Margaret Qualley - The Substance 2024 [2].mp4",
            "Anne-Marie_Photos.mp4": "Anne Marie Photos.mp4",
        })

    def test_a_small_word_after_a_spaced_dash_starts_a_title(self):
        self.assertEqual(clean_base("Olga Kurylenko - The Assassin"), "Olga Kurylenko - The Assassin")
        self.assertEqual(clean_base("Belladonna.Of.Sadness"), "Belladonna of Sadness")

    def test_a_repeated_duplicate_marker_before_the_counter_goes(self):
        p = parse_stem("Clip-1 (1)-005")
        self.assertEqual((p.base, p.number), ("Clip", 5))
        p = parse_stem("Clip-2 (1)-005")
        self.assertEqual((p.base, p.number), ("Clip-2 (1)", 5))

    def test_google_photos_original_is_renamed_without_the_suffix(self):
        self.touch("IMG_1234_Original.JPG")
        self.touch("venus williams 2_Original.jpg")
        self.assertEqual(self.plan(), {
            "IMG_1234_Original.JPG": "IMG_1234.jpg",
            "venus williams 2_Original.jpg": "Venus Williams [2].jpg",
        })

    def test_an_original_beside_its_edit_is_numbered_not_merged(self):
        self.touch("IMG_1234.jpg")
        self.touch("IMG_1234_Original.jpg")
        self.assertEqual(self.plan(), {"IMG_1234_Original.jpg": "IMG_1234 [1].jpg"})

    def test_pixiv_names_are_kept_whole(self):
        # "98393712_p0" is 11 characters, the length of a video ID; dropped
        # as one, "98393712_p0_Original" left only "Original".
        self.touch("98393712_p0_Original.webp")
        self.touch("98393713_p0_Original.webp")
        self.touch("98393713_p1.webp")
        self.assertEqual(self.plan(), {
            "98393712_p0_Original.webp": "98393712_p0.webp",
            "98393713_p0_Original.webp": "98393713_p0.webp",
        })
        self.assertEqual(parse_stem("98393712_p0 edit", still=True).base, "98393712_p0 edit")

    def test_a_wordpress_scaled_upload_is_numbered(self):
        self.touch("Marisa-Papen-36-scaled.webp")
        self.assertEqual(self.plan(), {"Marisa-Papen-36-scaled.webp": "Marisa Papen [36].webp"})

    def test_gfycat_word_ids_are_recognised(self):
        for tok in ("legalobedienttadpole", "soulfulpleasingbubblefish",
                    "DarkVioletInfamousTiger", "differentboldgyrfalcon"):
            self.assertTrue(is_word_id(tok), tok)
        for tok in ("hummingbird", "grasshopper", "Jane", "legalobedient2tadpole",
                    "parkinglotcat", "bighippopotamus",
                    "supercalifragilistic"):
            self.assertFalse(is_word_id(tok), tok)

    def test_gfycat_word_ids_are_removed(self):
        self.touch("Jane Doe/Jane Doe [3].mp4")
        self.touch("Jane Doe/legalobedienttadpole.mp4")
        self.touch("Jane Doe/SoulfulPleasingBubblefish.mp4")
        self.touch("Jane Doe/Jane Doe beach darkvioletinfamoustiger.mp4")
        self.touch("Jane Doe/differentboldgyrfalcon - Jane Doe shower.mp4")
        self.touch("Jane Doe/hummingbird.mp4")
        self.assertEqual(self.plan(), {
            "Jane Doe [3].mp4": "Jane Doe [1].mp4",
            "SoulfulPleasingBubblefish.mp4": "Jane Doe [2].mp4",
            "legalobedienttadpole.mp4": "Jane Doe [3].mp4",
            "Jane Doe beach darkvioletinfamoustiger.mp4": "Jane Doe beach.mp4",
            "differentboldgyrfalcon - Jane Doe shower.mp4": "Jane Doe shower.mp4",
        })

    def test_a_lone_gfycat_word_id_takes_the_folder_name(self):
        self.touch("Jane Doe/legalobedienttadpole.mp4")
        self.assertEqual(self.plan(), {"legalobedienttadpole.mp4": "Jane Doe.mp4"})

    def test_tumblr_revision_and_original_around_a_size(self):
        self.touch("tumblr_oq99t9VSva1u8gax7o1_r1_1280_Original.webp")
        self.touch("tumblr_oq99t9VSva1u8gax7o2_500.webp")
        self.assertEqual(self.plan(), {
            "tumblr_oq99t9VSva1u8gax7o1_r1_1280_Original.webp": "tumblr oq99t9VSva1u8gax7o1 r1.webp",
            "tumblr_oq99t9VSva1u8gax7o2_500.webp": "tumblr oq99t9VSva1u8gax7o2.webp",
        })

    def test_own_size_is_found_behind_original(self):
        self.touch("Beach 853_Original.webp").write_bytes(webp_vp8x(853, 640))
        self.assertEqual(self.plan(), {"Beach 853_Original.webp": "Beach.webp"})

    def test_a_cache_hash_after_original_goes_with_it(self):
        self.touch("tharja p (4)_Original.958f336e.webp")
        self.assertEqual(self.plan(), {"tharja p (4)_Original.958f336e.webp": "Tharja P [4].webp"})
        for stem in ("Party.20240910", "Clip.deadbeef", "Clip.958f336e1"):
            self.assertEqual(strip_release_tags(stem), stem)

    def test_a_source_extension_and_long_hash_are_dropped(self):
        self.touch("Holiday/CD8B3329.JPG.da8539b6248e95fbc17323b3f94b1596.webp")
        self.touch("Holiday/beach day.jpg.webp")
        self.touch("Holiday/clip.MOV.mp4")
        self.touch("Holiday/Mr.Smith.webp")
        self.assertEqual(self.plan(), {
            "CD8B3329.JPG.da8539b6248e95fbc17323b3f94b1596.webp": "Holiday [CD8B3329].webp",
            "beach day.jpg.webp": "Beach Day.webp",
            "clip.MOV.mp4": "clip.mp4",
            "Mr.Smith.webp": "Mr Smith.webp",
        })
        self.assertEqual(strip_release_tags("holiday.photo"), "holiday.photo")
        # Stacked in an order one pass cannot peel.
        self.assertEqual(strip_release_tags("tharja.jpg.958f336e_Original"), "tharja")

    def test_a_counter_before_the_title_moves_to_the_end(self):
        self.touch("Elena Di Cioccio (48) - 'Piove' (2022).mp4")
        self.assertEqual(self.plan(), {
            "Elena Di Cioccio (48) - 'Piove' (2022).mp4": "Elena di Cioccio - Piove (2022) [48].mp4",
        })
        p = parse_stem("Route (1999) - Ride")
        self.assertEqual((p.base, p.number), ("Route (1999) - Ride", None))

    def test_quotes_go_but_apostrophes_stay(self):
        for raw, want in (("“Hi” there", "Hi there"), ('Say "cheese"', "Say cheese"),
                          ("Charlotte's Web", "Charlotte's Web"), ("90's hits", "90's hits"),
                          ("don’t stop", "don’t stop"), ("Jones' house", "Jones house"),
                          ("She is 5'11", "She is 5'11"), ("'Piove'", "Piove")):
            self.assertEqual(clean_base(raw), want, raw)

    def test_a_dash_counter_after_a_year_on_a_still(self):
        self.touch("stephanie-corneliussen-tony-kelly-treats-magazine-2-october-2011-1.webp")
        self.assertEqual(self.plan(), {
            "stephanie-corneliussen-tony-kelly-treats-magazine-2-october-2011-1.webp":
                "Stephanie Corneliussen Tony Kelly Treats Magazine 2 October 2011 [1].webp",
        })
        for stem in ("Party 2023-01", "Party 2023-01-05", "2011-1"):
            self.assertIsNone(parse_stem(stem, still=True).number, stem)
        self.assertIsNone(parse_stem("Clip 2011-1").number)  # videos: unchanged

    def test_windows_copies_join_the_series(self):
        self.touch("Jane beach.jpg")
        self.touch("Jane beach - Copy (2).jpg")
        self.touch("Copy (3) of Jane beach.jpg")
        self.touch("Jane beach (1) (1).jpg")
        plan = self.plan()
        self.assertEqual(sorted(plan.values()),
                         ["Jane beach [1].jpg", "Jane beach [2].jpg", "Jane beach [3].jpg"])
        self.assertNotIn("Jane beach.jpg", plan)

    def test_a_paren_pair_is_still_a_set_after_a_dash(self):
        p = parse_stem("pamela anderson - 123 (1)", still=True)
        self.assertEqual((p.base, p.site, p.number), ("pamela anderson", "123", 1))

    def test_instagram_downloads_take_the_folder_name(self):
        self.touch("Jane/123456789_1234567890123456_1234567890123456789_n.jpg")
        self.assertEqual(self.plan(), {
            "123456789_1234567890123456_1234567890123456789_n.jpg": "Jane.jpg"})

    def test_twitter_size_extensions_are_fixed(self):
        self.touch("jane beach.jpg_large")
        self.touch("jane sun.PNG_orig")
        self.touch("Jane moon.JPG-orig.jpg")
        self.touch("notes.txt_large")
        self.assertEqual(self.plan(), {
            "jane beach.jpg_large": "Jane Beach.jpg",
            "jane sun.PNG_orig": "Jane Sun.png",
            "Jane moon.JPG-orig.jpg": "Jane moon.jpg",
        })

    def test_url_encoded_names_are_decoded(self):
        self.touch("Jane%20beach%20day.jpg")
        self.touch("Jane beach 100%25.jpg")
        self.assertEqual(self.plan(), {"Jane%20beach%20day.jpg": "Jane beach day.jpg"})

    def test_a_kept_lone_number_is_stable_on_a_rerun(self):
        self.touch("Miami Tv Ppv Events [5].mp4")
        self.assertEqual(self.plan(), {})

    def test_a_lone_number_beside_an_unnumbered_twin_still_compacts(self):
        # With "Events.mp4" present it is a real series of two, numbered as
        # before: the plain file keeps its name and the other becomes [1].
        self.touch("Events.mp4")
        self.touch("Events-5.mp4")
        self.assertEqual(self.plan(), {"Events-5.mp4": "Events [1].mp4"})

    def test_lone_numbers_from_a_download_batch_keep_their_values(self):
        self.touch("Miami Tv Ppv Events-5.mp4")
        self.touch("Xibal Bar Tulum # 01 Ppv-7.mp4")
        self.touch("Xibal Bar Tulum # 02 Ppv In Miami Tv Ppv Events (3)-10.mp4")
        plan = self.plan()
        self.assertEqual(plan["Miami Tv Ppv Events-5.mp4"], "Miami Tv Ppv Events [5].mp4")
        self.assertEqual(plan["Xibal Bar Tulum # 01 Ppv-7.mp4"], "Xibal Bar Tulum # 01 Ppv [7].mp4")
        self.assertEqual(
            plan["Xibal Bar Tulum # 02 Ppv In Miami Tv Ppv Events (3)-10.mp4"],
            "Xibal Bar Tulum # 02 Ppv in Miami Tv Ppv Events (3) [10].mp4",
        )

    def test_website_moves_into_tag(self):
        self.touch("Nova-Quinn-Example.com-4.jpg")
        self.assertEqual(
            self.plan(),
            {"Nova-Quinn-Example.com-4.jpg": "Nova Quinn [Example.com 4].jpg"},
        )

    def test_site_series_are_separate(self):
        self.touch("Nova-Quinn-Example.com-4.jpg")
        self.touch("Nova-Quinn-Example.com-7.jpg")
        self.touch("Nova-Quinn-2.jpg")
        plan = self.plan()
        self.assertEqual(plan["Nova-Quinn-Example.com-4.jpg"], "Nova Quinn [Example.com 1].jpg")
        self.assertEqual(plan["Nova-Quinn-Example.com-7.jpg"], "Nova Quinn [Example.com 2].jpg")
        # Alone in the site-less series, so it keeps its own number.
        self.assertEqual(plan["Nova-Quinn-2.jpg"], "Nova Quinn [2].jpg")

    def test_nested_copy_markers_are_all_stripped(self):
        for stem, expected in (
            ("Copy of a", "a"),
            ("Copy of Copy of a", "a"),
            ("Copy of Copy of Copy of a", "a"),
        ):
            with self.subTest(stem=stem):
                parsed = parse_stem(stem)
                self.assertEqual(parsed.base, expected)
                self.assertTrue(parsed.is_dup)

    def test_random_token_takes_folder_name(self):
        self.touch("Nova/ue73up.jpg")
        self.assertEqual(self.plan(), {"ue73up.jpg": "Nova [ue73up].jpg"})

    def test_long_random_tokens_are_cut_to_twelve_characters(self):
        self.touch("Folder/mxookmlf40d61.webp")
        self.touch(
            "Folder/15bf4a6e135d4494e3a05a761da93524fee87226eee7f593d78222a1539fc685"
            "_watermarked.mp4"
        )
        self.assertEqual(
            sorted(self.plan().values()),
            ["Folder [15bf4a6e135d].mp4", "Folder [mxookmlf40d6].webp"],
        )

    def test_tokens_sharing_twelve_characters_are_lengthened_until_they_differ(self):
        self.touch("Folder/15bf4a6e135d4494e3a05a.mp4")
        self.touch("Folder/15bf4a6e135d0000aaaa.mp4")
        self.touch("Folder/a1b2c3d4e5f6a7b8c9.mp4")  # unaffected by the clash
        self.assertEqual(
            sorted(self.plan().values()),
            [
                "Folder [15bf4a6e135d0].mp4",
                "Folder [15bf4a6e135d4].mp4",
                "Folder [a1b2c3d4e5f6].mp4",
            ],
        )

    def test_shortened_token_is_stable_on_a_second_run(self):
        self.touch("Folder/Folder [15bf4a6e135d].mp4")
        self.assertEqual(self.plan(), {})

    def test_watermarked_is_stripped_as_noise(self):
        self.touch("Beach day watermarked.mp4")
        self.touch("trip_Watermark.jpg")
        self.assertEqual(
            self.plan(),
            {"Beach day watermarked.mp4": "Beach day.mp4", "trip_Watermark.jpg": "Trip.jpg"},
        )

    def test_guid_folder_name_is_cleaned_like_any_other_base(self):
        # Otherwise --rename-folders tidies the directory to "My Holiday
        # Photos" while the files inside still read "my_holiday_photos".
        self.touch("my_holiday_photos/550E8400-E29B-41D4-A716-446655440000.jpg")
        self.touch("my_holiday_photos/ue73up.jpg")
        self.assertEqual(
            self.plan(),
            {
                "550E8400-E29B-41D4-A716-446655440000.jpg":
                "my holiday photos [550e8400e29b].jpg",
                "ue73up.jpg": "my holiday photos [ue73up].jpg",
            },
        )

    def test_standardized_names_are_idempotent(self):
        self.touch("Misty Vale [1].jpg")
        self.touch("Misty Vale [2].jpg")
        self.touch("Nova [ue73up].jpg")
        self.touch("Vacation [550e8400-e29b-41d4-a716-446655440000].jpg")
        self.touch("Nova Quinn [Example.com 1].jpg")
        self.assertEqual(self.plan(), {})

    def test_symlinked_directories_are_not_renamed(self):
        # Same reasoning as symlinked files: renaming one moves a pointer
        # whose target may live outside the library.
        (self.root / "real_folder").mkdir()
        self.touch("real_folder/a.jpg")
        os.symlink(self.root / "real_folder", self.root / "linked_folder")
        self.assertEqual(
            [(p.src.name, p.dst.name) for p in plan_folder_renames(self.root)],
            [("real_folder", "real folder")],
        )

    def test_symlinks_are_not_renamed(self):
        # The converter refuses symlinked media; the renamer now agrees.
        self.touch("real_photo.jpg")
        os.symlink(self.root / "real_photo.jpg", self.root / "link_photo.jpg")
        os.symlink(self.root / "nowhere.jpg", self.root / "broken link.jpg")
        self.assertEqual(self.plan(), {"real_photo.jpg": "Real Photo.jpg"})

    def test_an_over_long_name_is_trimmed_to_fit(self):
        self.touch("a" * 245 + ".jpg")
        plan = self.plan(date_prefix=True)
        (produced,) = plan.values()
        self.assertLessEqual(len(produced.encode("utf-8")), 255)
        self.assertTrue(produced.startswith("20"), produced[:12])  # date kept

    def test_truncation_keeps_the_series_tag_distinct(self):
        # Trimming the middle must not collapse two members onto one name.
        for i in (1, 2):
            self.touch("b" * 245 + f" ({i}).jpg")
        produced = set(self.plan(date_prefix=True).values())
        self.assertEqual(len(produced), 2, produced)
        for name in produced:
            self.assertLessEqual(len(name.encode("utf-8")), 255)
            self.assertRegex(name, r" \[\d+\]\.jpg$")

    def test_invisible_formatting_is_stripped(self):
        self.touch("photo\u200bshoot.jpg")
        self.touch("\u202ereversed.jpg")
        plan = self.plan()
        self.assertEqual(plan["photo\u200bshoot.jpg"], "Photoshoot.jpg")
        self.assertEqual(plan["\u202ereversed.jpg"], "Reversed.jpg")

    def test_emoji_joiners_are_preserved(self):
        # U+200D joins a family emoji into one glyph; stripping it would
        # silently split it into three separate people.
        name = "family_\U0001F468\u200d\U0001F469\u200d\U0001F467.jpg"
        self.touch(name)
        self.assertEqual(
            self.plan()[name],
            "Family \U0001F468\u200d\U0001F469\u200d\U0001F467.jpg",
        )

    def test_padding_widens_past_ninety_nine(self):
        # A flat width of 2 put "[100]" lexically between "[09]" and "[10]",
        # defeating the only reason padding exists.
        for i in range(1, 106):
            self.touch(f"shot ({i}).jpg")
        plan = self.plan()
        numeric = [plan[f"shot ({i}).jpg"] for i in range(1, 106)]
        self.assertEqual(numeric[0], "Shot [001].jpg")
        self.assertEqual(numeric[-1], "Shot [105].jpg")
        self.assertEqual(sorted(numeric), numeric, "lexical order != numeric order")

    def test_padding_tracks_the_series_size(self):
        for i in range(1, 13):
            self.touch(f"a ({i}).jpg")
        plan = self.plan()
        self.assertEqual(plan["a (1).jpg"], "A [01].jpg")
        self.assertEqual(plan["a (12).jpg"], "A [12].jpg")

    def test_a_short_series_is_not_padded(self):
        for i in range(1, 4):
            self.touch(f"b ({i}).jpg")
        self.assertEqual(self.plan()["b (1).jpg"], "B [1].jpg")

    def test_a_parenthesised_year_is_not_a_duplicate_counter(self):
        # "The Matrix (1999)" became "The Matrix [1]" — the year was read as
        # Finder's duplicate marker and destroyed.
        self.touch("The Matrix (1999).mp4")
        self.touch("Blade Runner (2049).mkv")
        self.assertEqual(self.plan(), {})

    def test_ordinary_duplicate_counters_still_fold(self):
        self.touch("photo (1).jpg")
        self.touch("photo (2).jpg")
        plan = self.plan()
        self.assertEqual(plan["photo (1).jpg"], "Photo [1].jpg")
        self.assertEqual(plan["photo (2).jpg"], "Photo [2].jpg")

    def test_a_large_non_year_number_is_still_a_counter(self):
        self.touch("photo (3000).jpg")
        self.assertEqual(self.plan(), {"photo (3000).jpg": "Photo [3000].jpg"})

    def test_a_bare_space_number_counts_on_a_still_image(self):
        # "rosie huntington whiteley 2" is the second photo of a set.
        self.touch("rosie huntington whiteley 2.webp")
        self.assertEqual(
            self.plan(),
            {"rosie huntington whiteley 2.webp": "Rosie Huntington Whiteley [2].webp"},
        )

    def test_an_underscore_number_counts_on_a_still_image(self):
        self.touch("Mascha_035.webp")
        self.touch("IMG_1234.jpg")
        self.touch("Screenshot_20230101_1234.png")
        self.assertEqual(self.plan(), {"Mascha_035.webp": "Mascha [35].webp"})

    def test_a_counter_after_a_year_counts_on_a_still_image(self):
        self.touch("sasha grey playboy 2009 10.webp")
        self.touch("party 2023 01 05.jpg")
        plan = self.plan()
        self.assertEqual(plan["sasha grey playboy 2009 10.webp"],
                         "Sasha Grey Playboy 2009 [10].webp")
        # Not after a year: a date's month and day stay put.
        self.assertNotIn("[", plan.get("party 2023 01 05.jpg", ""))

    def test_a_bare_space_number_stays_in_a_video_title_or_a_year(self):
        self.touch("Terminator 2.mp4")
        self.touch("Trip 2019.jpg")
        self.touch("Saga Vol 2.jpg")
        self.assertEqual(self.plan(), {})

    def test_digits_glued_to_a_word_count_on_a_still_image(self):
        self.touch("pam34.webp")
        self.touch("pam35.webp")
        plan = self.plan()
        self.assertEqual(plan["pam34.webp"], "Pam [1].webp")
        self.assertEqual(plan["pam35.webp"], "Pam [2].webp")

    def test_glued_digits_leave_brands_codes_years_and_videos_alone(self):
        for name in ("iPhone12.jpg", "ABC123.jpg", "Photo2019.jpg",
                     "DSC0001.jpg", "clip34.mp4"):
            self.touch(name)
        self.assertEqual(self.plan(), {})

    def test_a_set_number_before_the_counter_joins_the_tag(self):
        for i in (1, 2):
            self.touch(f"pamela anderson - 123 ({i}).webp")
        self.touch("pamela anderson - 124 (1).webp")
        plan = self.plan()
        self.assertEqual(plan["pamela anderson - 123 (1).webp"],
                         "Pamela Anderson [123 1].webp")
        self.assertEqual(plan["pamela anderson - 123 (2).webp"],
                         "Pamela Anderson [123 2].webp")
        self.assertEqual(plan["pamela anderson - 124 (1).webp"],
                         "Pamela Anderson [124 1].webp")

    def test_a_parenthesised_set_number_before_a_space_counter(self):
        self.touch("madonna (10) 1.webp")
        self.touch("madonna (10) 2.webp")
        self.touch("Trip (2019) 1.jpg")
        plan = self.plan()
        self.assertEqual(plan["madonna (10) 1.webp"], "Madonna [10 1].webp")
        self.assertEqual(plan["madonna (10) 2.webp"], "Madonna [10 2].webp")
        # A year is not a set number.
        self.assertEqual(plan["Trip (2019) 1.jpg"], "Trip (2019) [1].jpg")

    def test_a_dash_set_and_underscore_counter_join_the_tag(self):
        self.touch("outside-994_98.webp")
        self.touch("trip-2019_5.jpg")
        self.touch("clip-994_98.mp4")
        plan = self.plan()
        self.assertEqual(plan["outside-994_98.webp"], "Outside [994 98].webp")
        # A year is not a set; a video is not a photo set.
        self.assertNotIn("[", plan.get("trip-2019_5.jpg", ""))
        self.assertNotIn("[", plan.get("clip-994_98.mp4", ""))

    def test_a_set_tag_is_stable_on_a_rerun(self):
        self.touch("Pamela Anderson [123 1].webp")
        self.touch("Pamela Anderson [123 2].webp")
        self.assertEqual(self.plan(), {})

    def test_a_trailing_tilde_is_dropped(self):
        self.touch("madonna~ (46).webp")
        self.touch("madonna~ (47).webp")
        plan = self.plan()
        self.assertEqual(plan["madonna~ (46).webp"], "Madonna [1].webp")
        self.assertEqual(plan["madonna~ (47).webp"], "Madonna [2].webp")

    def test_an_all_lower_case_still_is_capitalised_as_a_name(self):
        self.touch("venus williams 2.webp")
        self.touch("ludwig van beethoven.jpg")
        plan = self.plan()
        self.assertEqual(plan["venus williams 2.webp"], "Venus Williams [2].webp")
        # Small words after the first stay lower case: particles in names.
        self.assertEqual(plan["ludwig van beethoven.jpg"], "Ludwig van Beethoven.jpg")

    def test_a_typed_capital_keeps_a_still_as_typed(self):
        self.touch("Veteran destroys rookie.jpg")
        self.touch("iPhone pics 3.jpg")
        plan = self.plan()
        self.assertNotIn("Veteran destroys rookie.jpg", plan)
        self.assertEqual(plan["iPhone pics 3.jpg"], "iPhone pics [3].jpg")

    def test_lower_case_videos_and_initialisms_are_not_capitalised(self):
        self.touch("funny_cat video.mp4")
        self.touch("e.e._cummings.jpg")
        plan = self.plan()
        self.assertEqual(plan["funny_cat video.mp4"], "funny cat video.mp4")
        self.assertEqual(plan["e.e._cummings.jpg"], "e.e. cummings.jpg")

    def test_a_hyphenated_word_in_a_spaced_name_keeps_its_hyphen(self):
        self.touch("Co-Ed Confidential - s4e10.mp4")
        self.touch("Anne-Marie at the beach 2.jpg")
        self.touch("Tilly-Marsh-001.jpg")
        plan = self.plan()
        self.assertNotIn("Co-Ed Confidential - s4e10.mp4", plan)
        self.assertEqual(plan["Anne-Marie at the beach 2.jpg"], "Anne-Marie at the beach [2].jpg")
        # No spaces: the dashes are separators.
        self.assertEqual(plan["Tilly-Marsh-001.jpg"], "Tilly Marsh [1].jpg")

    def test_a_one_letter_word_in_a_dotted_name_is_not_an_initial(self):
        self.touch("Black.Tie.Nights.S01E04.A.Girl.Thing.2004.DVDRip.XviD.mp4")
        self.assertEqual(
            self.plan(),
            {"Black.Tie.Nights.S01E04.A.Girl.Thing.2004.DVDRip.XviD.mp4":
             "Black Tie Nights S01E04 A Girl Thing 2004.mp4"},
        )

    def test_an_image_size_after_an_id_is_dropped_and_not_capitalised(self):
        self.touch("tumblr_nk92gedlwl1rrq7ino1_1280.webp")
        self.touch("tumblr_nqbbtlEXDm1tbwzz3o1_1280.webp")
        self.touch("Mascha_500.webp")
        plan = self.plan()
        self.assertEqual(plan["tumblr_nk92gedlwl1rrq7ino1_1280.webp"],
                         "tumblr nk92gedlwl1rrq7ino1.webp")
        self.assertEqual(plan["tumblr_nqbbtlEXDm1tbwzz3o1_1280.webp"],
                         "tumblr nqbbtlEXDm1tbwzz3o1.webp")
        # No ID before it: a counter, not a size.
        self.assertEqual(plan["Mascha_500.webp"], "Mascha [500].webp")

    def test_a_trailing_number_equal_to_the_image_size_is_dropped(self):
        # 853 wide (not a size on the common list): the "_853" is the
        # size the host served, not a counter.
        webp = webp_vp8x(853, 1280)
        self.touch("tumblr_nkr67uc5Wb1sztmibo3_853.webp").write_bytes(webp)
        self.touch("Mascha_035.webp").write_bytes(webp)
        plan = self.plan()
        self.assertEqual(plan["tumblr_nkr67uc5Wb1sztmibo3_853.webp"],
                         "tumblr nkr67uc5Wb1sztmibo3.webp")
        # 35 is neither dimension: still a counter.
        self.assertEqual(plan["Mascha_035.webp"], "Mascha [35].webp")

    def test_initialisms_keep_their_dots(self):
        self.touch("R.E.M._concert.jpg")
        self.touch("e.e._cummings.jpg")
        plan = self.plan()
        self.assertEqual(plan["R.E.M._concert.jpg"], "R.E.M. concert.jpg")
        self.assertEqual(plan["e.e._cummings.jpg"], "e.e. cummings.jpg")

    def test_multi_letter_abbreviations_still_lose_their_dot(self):
        # Only a *single* letter before the dot marks an initialism.
        self.touch("Mr. Smith.jpg")
        self.touch("holiday.photo.jpg")
        plan = self.plan()
        self.assertEqual(plan["Mr. Smith.jpg"], "Mr Smith.jpg")
        self.assertEqual(plan["holiday.photo.jpg"], "Holiday Photo.jpg")

    def test_a_date_stamped_name_keeps_its_clock_but_still_tidies_words(self):
        self.touch("2023-01-05 12.30.45.jpg")
        self.touch("2023-01-05 party_time.jpg")
        plan = self.plan()
        self.assertNotIn("2023-01-05 12.30.45.jpg", plan)  # clock intact
        self.assertEqual(plan["2023-01-05 party_time.jpg"], "2023-01-05 Party Time.jpg")

    def test_hyphenated_names_are_still_flattened(self):
        # Deliberate: once numbering is stripped, "Anne-Marie" cannot be told
        # apart from "Tilly-Marsh", and dashes-as-separators is the common case.
        self.touch("Anne-Marie.jpg")
        self.assertEqual(self.plan(), {"Anne-Marie.jpg": "Anne Marie.jpg"})

    def test_date_stems_survive_cleanup(self):
        self.touch("2023-01-05_party.jpg")
        self.assertEqual(self.plan(), {"2023-01-05_party.jpg": "2023-01-05 Party.jpg"})

    def test_date_prefix_uses_mtime_fallback(self):
        import os

        p = self.touch("misty vale.jpg")
        os.utime(p, (1577975400, 1577975400))  # 2020-01-02 local time
        plans = {r.src.name: r.dst.name for r in plan_renames(self.root, date_prefix=True)}
        self.assertEqual(plans, {"misty vale.jpg": "2020-01-02 Misty Vale.jpg"})


class FolderRenameTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_folders_cleaned_deepest_first(self):
        (self.root / "summer_trip/beach_day").mkdir(parents=True)
        plans = plan_folder_renames(self.root)
        self.assertEqual(
            [(p.src.name, p.dst.name) for p in plans],
            [("beach_day", "beach day"), ("summer_trip", "summer trip")],
        )

    def test_release_tags_are_stripped_from_folder_names(self):
        (self.root / "Movie.Name.2019.1080p.BluRay.x264-YTS").mkdir()
        plans = plan_folder_renames(self.root)
        self.assertEqual(
            [(p.src.name, p.dst.name) for p in plans],
            [("Movie.Name.2019.1080p.BluRay.x264-YTS", "Movie Name 2019")],
        )


class GraveyardRenameTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_neither_the_graveyard_nor_its_contents_are_renamed(self):
        graveyard = self.root / "old_originals"
        (graveyard / "trip_photos").mkdir(parents=True)
        (graveyard / "trip_photos" / "beach_day.jpg").write_bytes(b"x")
        (self.root / "beach_day.jpg").write_bytes(b"x")
        files = plan_renames(self.root, exclude=[graveyard])
        self.assertEqual([p.src for p in files], [self.root / "beach_day.jpg"])
        folders = plan_folder_renames(self.root, exclude=[graveyard])
        self.assertEqual(folders, [])


class ManifestDurabilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str, content: bytes = b"x") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_the_manifest_is_replaced_atomically(self):
        self.touch("a.jpg")
        record_batch(self.root, [Rename(self.root / "a.jpg", self.root / "A.jpg")])
        manifest = self.root / ".mediate-renames.json"
        self.assertTrue(manifest.exists())
        leftovers = [p.name for p in self.root.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "temp manifest left behind")

    def test_a_failed_manifest_write_keeps_the_previous_history(self):
        self.touch("a.jpg")
        record_batch(self.root, [Rename(self.root / "a.jpg", self.root / "A.jpg")])
        manifest = self.root / ".mediate-renames.json"
        before = manifest.read_text()
        with patch("mediate.renamer.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                record_batch(self.root, [Rename(self.root / "b.jpg", self.root / "B.jpg")])
        self.assertEqual(manifest.read_text(), before)
        leftovers = [p.name for p in self.root.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [], "temp manifest left behind")

    def test_undo_survives_one_unrestorable_entry(self):
        # A single failing rename must not abort the batch with a traceback.
        self.touch("A.jpg", b"one")
        self.touch("B.jpg", b"two")
        record_batch(self.root, [
            Rename(self.root / "a.jpg", self.root / "A.jpg"),
            Rename(self.root / "b.jpg", self.root / "B.jpg"),
        ])
        real_rename = os.rename

        def flaky(src, dst):
            if Path(src).name == "B.jpg":
                raise OSError("simulated failure")
            return real_rename(src, dst)

        with patch("mediate.renamer.os.rename", side_effect=flaky):
            restored = undo_last_batch(self.root, dry_run=False)
        self.assertEqual(restored, 1)
        self.assertTrue((self.root / "a.jpg").exists())   # the one that worked
        self.assertTrue((self.root / "B.jpg").exists())   # the one that failed
        # The batch stays recorded so the remainder can be retried.
        data = json.loads((self.root / ".mediate-renames.json").read_text())
        self.assertEqual(len(data["batches"]), 1)

    def test_a_fully_successful_undo_pops_the_batch(self):
        self.touch("A.jpg", b"one")
        record_batch(self.root, [Rename(self.root / "a.jpg", self.root / "A.jpg")])
        self.assertEqual(undo_last_batch(self.root, dry_run=False), 1)
        data = json.loads((self.root / ".mediate-renames.json").read_text())
        self.assertEqual(data["batches"], [])


class ApplyRenamesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def touch(self, rel: str, content: bytes = b"x") -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_same_base_files_are_numbered_rather_than_colliding(self):
        # Both clean to "Misty Vale". Unnumbered they would target one path
        # and apply_renames would skip the loser, which reads as the tool
        # doing nothing; they are numbered into one series instead.
        self.touch("misty_vale.jpg", b"underscore")
        self.touch("misty.vale.jpg", b"dots")
        plans = plan_renames(self.root)
        renamed, skipped, _ = apply_renames(plans, self.root, dry_run=False)
        self.assertEqual((renamed, skipped), (2, 0))
        names = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(names, ["Misty Vale [1].jpg", "Misty Vale.jpg"])
        self.assertEqual(
            sorted(p.read_bytes() for p in self.root.iterdir()),
            [b"dots", b"underscore"],  # nothing overwritten
        )

    def test_a_member_already_named_correctly_is_left_alone(self):
        self.touch("Misty Vale.jpg", b"keep")
        self.touch("misty-vale.jpg", b"extra")
        plans = plan_renames(self.root)
        self.assertEqual([(p.src.name, p.dst.name) for p in plans],
                         [("misty-vale.jpg", "Misty Vale [1].jpg")])

    def test_a_series_follows_the_casing_already_on_disk(self):
        # A library standardised under the old Title Case rule must not be
        # joined by a sentence-case newcomer with different capitals.
        self.touch("Misty Vale [1].jpg")
        self.touch("Misty Vale [2].jpg")
        self.touch("misty vale (3).jpg")
        plans = plan_renames(self.root)
        self.assertEqual([(p.src.name, p.dst.name) for p in plans],
                         [("misty vale (3).jpg", "Misty Vale [3].jpg")])

    def test_never_overwrites_an_unrelated_existing_file(self):
        # The never-overwrite guarantee still holds when the occupied target
        # is not part of any series being renumbered.
        self.touch("misty vale.jpg", b"media")
        self.touch("Misty Vale.txt", b"unrelated")
        plans = [Rename(self.root / "misty vale.jpg", self.root / "Misty Vale.txt")]
        renamed, skipped, applied = apply_renames(plans, self.root, dry_run=False)
        self.assertEqual((renamed, skipped, applied), (0, 1, []))
        self.assertEqual((self.root / "Misty Vale.txt").read_bytes(), b"unrelated")
        self.assertTrue((self.root / "misty vale.jpg").exists())

    def test_a_parent_directory_waits_for_its_children(self):
        # A directory rename listed before the files inside it must be
        # deferred, or those files' source paths stop existing mid-batch.
        self.touch("old_dir/a.jpg", b"inner")
        plans = [
            Rename(self.root / "old_dir", self.root / "New Dir"),
            Rename(self.root / "old_dir/a.jpg", self.root / "old_dir/A.jpg"),
        ]
        renamed, skipped, applied = apply_renames(plans, self.root, dry_run=False)
        self.assertEqual((renamed, skipped), (2, 0))
        # The child must be recorded first so an undo replays it last.
        self.assertEqual([r.src.name for r in applied], ["a.jpg", "old_dir"])
        self.assertEqual((self.root / "New Dir/A.jpg").read_bytes(), b"inner")

    def test_a_deep_descendant_also_defers_its_ancestor(self):
        self.touch("top/mid/deep/a.jpg", b"inner")
        plans = [
            Rename(self.root / "top", self.root / "Renamed Top"),
            Rename(self.root / "top/mid/deep/a.jpg", self.root / "top/mid/deep/A.jpg"),
        ]
        renamed, skipped, _ = apply_renames(plans, self.root, dry_run=False)
        self.assertEqual((renamed, skipped), (2, 0))
        self.assertEqual((self.root / "Renamed Top/mid/deep/A.jpg").read_bytes(), b"inner")

    def test_gap_close_waits_for_occupied_slot(self):
        # [2] -> [1] and [3] -> [2]: the second rename targets a slot that
        # is occupied until the first happens.
        self.touch("trip [2].jpg")
        self.touch("trip [3].jpg")
        plans = plan_renames(self.root)
        renamed, skipped, _ = apply_renames(plans, self.root, dry_run=False)
        self.assertEqual((renamed, skipped), (2, 0))
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()),
            ["Trip [1].jpg", "Trip [2].jpg"],
        )

    def test_dry_run_touches_nothing(self):
        self.touch("misty vale (1).jpg")
        plans = plan_renames(self.root)
        apply_renames(plans, self.root, dry_run=True)
        self.assertEqual(
            [p.name for p in self.root.iterdir()], ["misty vale (1).jpg"]
        )

    def test_dry_run_logs_each_old_and_new_name(self):
        self.touch("misty vale (1).jpg")
        self.touch("sub/Tilly-Marsh-001.jpg")
        plans = plan_renames(self.root)
        with self.assertLogs("mediate", level="INFO") as logs:
            renamed, skipped, applied = apply_renames(plans, self.root, dry_run=True)
        self.assertEqual((renamed, skipped, applied), (2, 0, []))
        output = "\n".join(logs.output)
        self.assertIn("misty vale (1).jpg would rename -> Misty Vale [1].jpg", output)
        self.assertIn(
            f"{Path('sub', 'Tilly-Marsh-001.jpg')} would rename -> Tilly Marsh [1].jpg",
            output,
        )

    def test_undo_restores_last_batch(self):
        self.touch("misty vale (1).jpg")
        self.touch("Tilly-Marsh-001.jpg")
        plans = plan_renames(self.root)
        renamed, _, applied = apply_renames(plans, self.root, dry_run=False)
        record_batch(self.root, applied)
        self.assertEqual(renamed, 2)
        self.assertIn(".mediate-renames.json", [p.name for p in self.root.iterdir()])
        restored = undo_last_batch(self.root, dry_run=False)
        self.assertEqual(restored, 2)
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir() if not p.name.startswith(".")),
            ["Tilly-Marsh-001.jpg", "misty vale (1).jpg"],
        )
        # A second undo has nothing left to reverse.
        self.assertEqual(undo_last_batch(self.root, dry_run=False), 0)


if __name__ == "__main__":
    unittest.main()


def webp_vp8x(width: int, height: int) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00"
    body += (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", len(body) + 4) + b"WEBP" + body


class MediaDimensionsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_headers_are_read_without_decoding(self):
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 640, 480)
        gif = b"GIF89a" + struct.pack("<HH", 320, 200)
        vp8l = b"RIFF\x00\x00\x00\x00WEBPVP8L\x00\x00\x00\x00\x2f" + struct.pack(
            "<I", (1279) | (719 << 14))
        vp8 = (b"RIFF\x00\x00\x00\x00WEBPVP8 \x00\x00\x00\x00" + b"\x00\x00\x00"
               + b"\x9d\x01\x2a" + struct.pack("<HH", 400, 300))
        jpeg = (b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00"
                + b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", 1080, 1920))
        self.assertEqual(media_dimensions(self.write("a.png", png)), (640, 480))
        self.assertEqual(media_dimensions(self.write("a.gif", gif)), (320, 200))
        self.assertEqual(media_dimensions(self.write("a.webp", webp_vp8x(500, 750))), (500, 750))
        self.assertEqual(media_dimensions(self.write("b.webp", vp8l)), (1280, 720))
        self.assertEqual(media_dimensions(self.write("c.webp", vp8)), (400, 300))
        self.assertEqual(media_dimensions(self.write("a.jpg", jpeg)), (1920, 1080))
        self.assertIsNone(media_dimensions(self.write("x.jpg", b"not an image")))
