"""Filename standardization: cleanup, numbering, GUID/random-token replacement.

Runs as a separate phase from conversion (`--rename` / `--rename-only`).
Rules, in order of application per file:

- GUID stems — and random-looking tokens like "ue73up" (letter/digit soup,
  no separators) — become "<folder name> [<token>]": the token says nothing,
  the folder usually says everything.
- "Copy of X" / "X - copy" / "X copy 2" markers are folded into numbering.
- Trailing numbering is parsed from "(N)", "[N]", "[site N]" or a
  dash-separated "-N" ("Wren Tally - 2", "Tilly-Marsh-001"). A bare
  space-number ("Terminator 2") is NOT numbering, except on a still image
  ("rosie 2"), where photo sets are named that way. Dash-numbers require a
  non-digit before the dash so dates ("2023-01-05") survive.
- A website token in the stem ("Nova-Quinn-Example.com-4") moves into the
  bracket tag: "Nova Quinn [Example.com 1]".
- Survivors are renumbered per (directory, base, site, extension) series,
  all still formats counting as one extension:
  compacted to start at 1 (a series of one keeps its number), gaps closed,
  zero-padded to the width of the largest, re-emitted as " [N]"/" [site N]".
  When two or more *unnumbered* files clean to the same base they would all
  target one path, so all but one are pulled into the same series; whichever
  already carries the final name keeps it, so re-runs do not churn.
- The base gets cleaned: NFC-normalized, underscores/dots to spaces, dashes
  to spaces when a letter is adjacent (digit-dash-digit survives: dates),
  whitespace collapsed. Casing is kept as typed, except that a small word
  in Title Case ("Of") is lowered unless leading, and a still image named
  without any capital is capitalised as a person's name; a video takes such
  casing from a still beside it. Camera counters (IMG_1234,
  PXL_20230101_123456) and screenshot/WhatsApp names are left verbatim.
- Extensions are lowercased. Stems ending in an unrecognized "[...]" tag
  (e.g. a previously emitted GUID tag) are left alone: idempotence.
- `--date-prefix` prepends the capture date ("2019-06-01 ") from EXIF
  (exiftool if installed), video creation_time (ffprobe), or file mtime.

Safety: a rename never overwrites; collisions are logged skips. Live Photo
.mov halves mirror their still's rename, .aae/.xmp sidecars, subtitles and
metadata files follow their media file. Every applied batch is recorded in .mediate-renames.json at the
library root; `--undo-renames` reverses the most recent batch.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import subprocess
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .exiftool import run_exiftool
from .photoslap import Marks
from .scanner import (
    BUNDLE_EXTS, GIF_EXTS, HEIC_EXTS, MP4_EXTS, PARTIAL_EXTS, PHOTO_EXTS, VIDEO_EXTS,
    is_downloading, is_excluded,
)

log = logging.getLogger("mediate")

# Photo outputs are renamed in the same pass as the files they came from.
RENAME_EXTS = (
    PHOTO_EXTS | HEIC_EXTS | GIF_EXTS | VIDEO_EXTS | MP4_EXTS
    | {".webp", ".avif", ".jxl"}
)
SIDECAR_EXTS = {".aae", ".xmp"}
# Other files that belong to a media file by sharing its name: subtitles, and
# what yt-dlp, gallery-dl and media servers write beside a download. Players
# find them by name, so they follow the rename. Unlike SIDECAR_EXTS they are
# never disposed of with an original.
COMPANION_EXTS = {
    ".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".smi",
    ".nfo", ".json", ".description",
}
# What may stand between the media file's name and that extension: languages
# and subtitle flags (".en.forced.srt", ".pt-BR.vtt", ".info.json"). Anything
# else ("Show.S01E02.srt" beside "Show.mp4") is a different file's name.
COMPANION_TAIL_RE = re.compile(
    r"^(?:\.(?:[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*|forced|full|signs|default|orig"
    r"|info|live_chat|english|french|spanish|german|italian|portuguese|russian"
    r"|japanese|korean|chinese))*\.[a-z]+$",
    re.IGNORECASE,
)
# One spelling per format in the names this tool writes.
EXT_ALIASES = {".jfif": ".jpg", ".jpe": ".jpg"}
MANIFEST_NAME = ".mediate-renames.json"

GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$|^[0-9a-fA-F]{32}$"
)
# Already-standardized tags this tool emits: "[N]" / "[site N]" / "[site]".
TAG_RE = re.compile(r"^(?P<base>.*?)[ ]*\[(?:(?P<site>[^\]\s]+)[ ]+)?(?P<n>\d+)\]$")
TAG_SITE_RE = re.compile(r"^(?P<base>.*?)[ ]*\[(?P<site>[^\]\s]+\.[A-Za-z]{2,})\]$")
BRACKET_TAIL_RE = re.compile(r"\[[^\]]*\]$")
NUM_PAREN_RE = re.compile(r"^(?P<base>.*?)[ _]*\((?P<n>\d+)\)$")
# "(1999)" in a filename is a release year, not Finder's duplicate counter.
# Reading it as a counter renamed "The Matrix (1999)" to "The Matrix [1]" and
# destroyed the year, so this range is excluded from numbering.
YEAR_RANGE = range(1900, 2100)
# Dash-number needs a non-digit, non-space char before the dash, so date
# stems like "2023-01-05" don't lose their day.
NUM_DASH_RE = re.compile(r"^(?P<base>.*?[^\s\d])[ ]*[-–][ ]*(?P<n>\d+)$")
# ...unless the word before the dash is a code with a letter in it
# ("16_CF3-1": CF3 is a name, the 1 a counter). Its last character is then a
# digit, so NUM_DASH_RE refuses it; a run of digits alone ("2023-01",
# "IMG_1234") still never qualifies.
NUM_DASH_CODE_RE = re.compile(
    r"^(?P<base>(?:.*[\s_.-])?(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]*\d)"
    r"[ ]*[-–][ ]*(?P<n>\d+)$"
)
# A bare number after a space: a counter only for still images (parse_stem).
# The word before may also be a year: "playboy 2009 10" is photo 10 of 2009.
NUM_SPACE_RE = re.compile(
    r"^(?P<base>.*(?:[^\s\d_]|(?<![^\s_])(?:19|20)\d\d))[\s_]+(?P<n>\d{1,4})$"
)
# Letters with digits glued on: "pam34". Letters lower case or capitalised
# only, so "iPhone12" and an all-caps code ("ABC123") are not split.
# On a still, a dash-counter after a year that follows a word: "treats
# magazine october 2011-1" is photo 1 of that issue. "2023-01" (a padded
# month) and "2023-01-05" stay dates.
NUM_YEAR_DASH_RE = re.compile(
    r"^(?P<base>.*[^\W\d_][\s_-]+(?:19|20)\d\d)[-–](?P<n>(?!0\d$)\d{1,4})$"
)
NUM_GLUED_RE = re.compile(r"^(?P<base>[A-Za-z][a-z]+)(?P<n>\d{1,4})$")
# A set number before the counter: "pamela anderson - 123 (1)",
# "madonna (10) 1".
SET_LABEL_RE = re.compile(
    r"^(?P<base>.*?[^\s\d])(?:[ ]+[-–][ ]+(?P<dash>\d{1,6})|[ ]*\((?P<paren>\d{1,6})\))$"
)
# An image host's size suffix after an ID: "tumblr_nk92gedlwl1rrq7ino1_1280".
# Only after a long letters-and-digits token, so "Mascha_500" stays photo 500.
SIZE_SUFFIX_RE = re.compile(
    r"^(?P<base>.*?(?:^|[\s_.-])(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{10,}"
    # tumblr's revision marker may sit between: "tumblr_<id>_r1_1280".
    r"(?:_r\d{1,2})?)"
    r"_(?:75|100|250|400|480|500|540|640|720|1080|1280|1920|2048)$"
)
# A dash, then a set number and a counter joined by "_": "outside-994_98".
SET_PAIR_RE = re.compile(r"^(?P<base>.*?[^\s\d_-])[ ]*[-–][ ]*(?P<set>\d{1,6})_(?P<n>\d{1,4})$")
STILL_EXTS = PHOTO_EXTS | HEIC_EXTS | {".webp", ".avif", ".jxl"}
# Finder's "Copy of X" and Windows' "Copy (2) of X".
COPY_OF_RE = re.compile(r"^copy(?:[ _]*\(\d+\))?[ _]+of[ _]+(?P<base>.+)$", re.IGNORECASE)
# Windows' "X - Copy (2)": the (2) is read as the counter first, which leaves
# this word behind.
COPY_WORD_TAIL_RE = re.compile(r"^(?P<base>.*?\S)[ _-]+copy$", re.IGNORECASE)
COPY_PAREN_RE = re.compile(r"^(?P<base>.*?)[ _-]*\(\s*copy\s*(?P<n>\d+)?\s*\)$", re.IGNORECASE)
COPY_TAIL_RE = re.compile(r"^(?P<base>.*?)[ _-]+copy(?:[ _-]*(?P<n>\d+))?$", re.IGNORECASE)
# Endings that mark a website in a filename. Deliberately a list, not "any
# 2-6 letters": that would read every dotted name ("Movie.Name",
# "holiday.photo") as a site. Endings that are also everyday English words
# (.to, .in, .it, .live, .red, .cam...) are left out for the same reason.
SITE_TLDS = (
    "com", "net", "org", "io", "co", "tv", "me", "cc", "xyz", "info", "biz",
    "site", "online", "club",
    "xxx", "porn", "sex", "adult", "sexy", "webcam",
    "ru", "uk", "ca", "de", "fr", "jp", "nl", "br", "pl", "es", "eu", "cn",
    "au", "nz", "se", "ch", "cz", "kr", "tw", "hk", "sg", "mx", "ar", "ws",
    "ly", "gg", "fm", "ai", "app", "dev", "vip", "icu", "cyou", "mobi", "asia",
)
# Domain labels here exclude dashes on purpose: in filenames a dash is far
# more likely a separator ("Nova-Quinn-Example.com") than part of a domain.
SITE_RE = re.compile(
    r"(?:(?<=^)|(?<=[-_.+\s]))"
    r"(?P<site>(?:[A-Za-z0-9]+\.)+"
    r"(?:" + "|".join(SITE_TLDS) + r"))"
    r"(?=$|[-_+\s])",
    re.IGNORECASE,
)
BRACKET_SITE_RE = re.compile(
    r"[\[\(](?P<site>(?:[A-Za-z0-9-]+\.)+(?:" + "|".join(SITE_TLDS) + r"))[\]\)]",
    re.IGNORECASE,
)
# Camera counters: nothing human-readable to fix, leave the stem verbatim.
PROTECTED_RE = re.compile(
    r"^(?:_?(?:IMG|DSC[NF]?|MVI|VID|PXL|GOPR|PANO|DJI)[-_]?E?\d+(?:[-_]\d+)*"
    # Canon's Adobe RGB form of IMG_1234.
    r"|_MG_\d+"
    # A pixiv download: artwork ID and page ("98393712_p0").
    r"|\d{5,}_p\d+)$", re.IGNORECASE
)
PIXIV_RE = re.compile(r"^\d{5,}_p\d+$", re.IGNORECASE)
# Names whose dots/format are meaningful (timestamps): skip word cleanup.
NO_CLEAN_RE = re.compile(r"^(?:screen ?shot|screen ?recording|whatsapp)", re.IGNORECASE)
DATE_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# The release date in a scene name: "Site.23.05.01.Title.XXX.1080p" (always
# year first there). Dotted triples elsewhere may be day first or a version.
SCENE_DATE_RE = re.compile(
    r"(?<=[^\W_])\.(?P<y>(?:20)?\d\d)\.(?P<m>\d\d)\.(?P<d>\d\d)(?=[.\s]|$)"
)

# Release/encode tags. A token only counts as a whole word: its neighbours
# must be separators, brackets or the ends of the name, so "Hevcraft" and
# "1080px" are left alone.
_W_START = r"(?<![A-Za-z0-9])"
_W_END = r"(?![A-Za-z0-9])"
# Source and codec markers. In a scene name ("Title.2019.1080p.BluRay.x264-GRP")
# everything from the first of these on is release metadata, so the name is
# cut there. "xxx" is treated the same way: in "Title - xXx.KTR.ss" it opens
# the scene tag, and it is never wanted in a cleaned name.
RELEASE_CUT_RE = re.compile(
    _W_START
    + r"(?:blu-?ray|bdrip|brrip|bdremux|remux|dvdrip|dvdscr|dvd5|dvd9|webrip|web-?dl"
    r"|hdtv|hdrip|x26[45]|h\.?26[45]|hevc|xvid|divx|xxx)"
    + _W_END,
    re.IGNORECASE,
)
# Scene labels that sit between the title and the codec marker
# ("Show.S03E06.DANISH.720p.WEB.H264-GROUP"): a language, the bare source
# "WEB", or a release flag. Stripped only from the end of what a cut left, so
# "Charlotte's Web" or "The Danish Girl" — which have no cut — keep them.
RELEASE_TAIL_RE = re.compile(
    r"[\s._-]+(?:web|repack|proper|internal|limited|uncut|subbed|dubbed|multi"
    r"|danish|swedish|norwegian|finnish|nordic|german|french|truefrench|italian"
    r"|spanish|dutch|flemish|polish|russian|portuguese|japanese|korean|chinese"
    r"|hindi|turkish)$",
    re.IGNORECASE,
)
# Removed wherever they stand, without cutting what follows: a resolution can
# sit in the middle of a name that carries on afterwards.
RELEASE_DROP_RE = re.compile(
    _W_START
    + r"(?:\d{3,4}[ ]?[x×][ ]?\d{3,4}[pi]?|v?\d{3,4}[pi](?:24|25|30|48|50|60|120)?"
    r"|[48]k(?:24|25|30|48|50|60|120)?|uhd|watermark(?:ed)?|spoilers?"
    # Frame rate and bitrate: "30fps", "23.976 fps", "8000kbps", "128kbit".
    r"|\d{2,3}(?:\.\d{1,3})?[ ]?fps|\d{2,5}[ ]?kb(?:ps|its?)"
    # A dashed frame size ("1920-1080") only from standard sizes, because a
    # dashed pair of numbers is usually a year range ("1999-2005").
    r"|(?:7680|4096|3840|2560|1920|1440|1280|1024|960|854|720|640)-"
    r"(?:4320|2160|1440|1080|720|576|540|480|360)"
    r"|(?:4320|2160|1440|1080|720|576|540|480|360)-"
    r"(?:7680|4096|3840|2560|1920|1440|1280|1024|960|854)"
    r"|dual[ ._-]?audio|(?:eng(?:lish)?|multi)[ ._-]?sub(?:s|bed|titled)?"
    # Content flags and quality labels that say nothing about the title.
    r"|nsfw|nsfl|18\+|f?hd|hq"
    # Where it was posted, not what it is; as a web address ("onlyfans.com")
    # it is left to the site rule.
    r"|(?:patreon|only[ ._-]?fans|fansly|many[ ._-]?vids)(?!\.[A-Za-z]{2,})"
    # A height glued to its quality label: "1080HD", "720p HQ".
    r"|\d{3,4}[pi]?[ ]?(?:f?hd|hq))"
    + _W_END,
    re.IGNORECASE,
)
# Audio and encode details that only ever appear inside a release group.
RELEASE_DETAIL_RE = re.compile(
    _W_START
    + r"(?:aac|ac3|e-?ac3|dts(?:-?hd)?|truehd|flac|opus|mp3|dd[p+]?\d?(?:\.\d)?"
    r"|\d{1,2}bit|10-?bit|hdr(?:10)?)(?:x\d)?"
    + _W_END,
    re.IGNORECASE,
)
BRACKET_GROUP_RE = re.compile(r"[\(\[][^\(\)\[\]]*[\)\]]")
# What may follow a removed release group as the encoder's own name:
# glued straight on ("(Dual Audio)sxales") or after a dash ("(720p) - GRP").
RELEASE_GROUP_TAIL_RE = re.compile(r"^(?:[A-Za-z0-9]+|\s*-\s*[A-Za-z0-9.]+)$")
# "Vol 1", "Volume 1", "Book 1", "Part 1": the number is part of the title,
# not a position in a series of duplicates.
VOLUME_WORD_RE = re.compile(
    r"(?:^|[\s_.-])(?P<word>vol|volume|book|part)[\s_.]*$", re.IGNORECASE
)


# A bare standard video height in brackets, "(1080)", is a resolution, not
# a duplicate counter.
BARE_HEIGHT_RE = re.compile(r"^\s*(?:240|360|480|540|576|720|1080|1440|2160|4320)\s*$")


def _is_release_group(content: str) -> bool:
    if BARE_HEIGHT_RE.match(content):
        return True
    # "[brazzers.xxx 3]" is this tool's own site tag; reading its "xxx" as a
    # scene marker threw the tag away on the next run.
    return bool(
        any(not _is_domain_ending(content, m) for m in RELEASE_CUT_RE.finditer(content))
        or RELEASE_DROP_RE.search(content)
        or RELEASE_DETAIL_RE.search(content)
    )


def _is_domain_ending(stem: str, m: "re.Match[str]") -> bool:
    """A cut marker that is really a site's ending: "xxx" right after
    "label." and followed by the end of the name or a separator, exactly as
    SITE_RE would read it. "Title.XXX.1080p" (followed by a dot) and
    "Title - xXx.KTR" (preceded by a space) are still scene tags, and so is
    one after several dotted words or a resolution ("Jane.Doe.XXX-KTR",
    "1080p.XXX"): a site has one label there, "www." aside."""
    labels = re.search(r"(?:[A-Za-z0-9]+\.)*$", stem[: m.start()]).group(0).split(".")[:-1]
    if labels and labels[0].lower() == "www":
        labels = labels[1:]
    if len(labels) > 1 or any(RELEASE_DROP_RE.fullmatch(label) for label in labels):
        return False
    return (
        m.group(0).lower() in SITE_TLDS
        and m.start() >= 2 and stem[m.start() - 1] == "."
        and stem[m.start() - 2].isalnum()
        and (m.end() == len(stem) or stem[m.end()] in "-_+ \t])")
    )


# "x_large"/"xx-small" only ever name a size, so they go after any
# separator; a bare "large"/"medium"/"small"/"thumb" only straight after a
# number ("262303.large"), since "Living.Large" is a title.
SIZE_LABEL_RE = re.compile(
    r"(?:[\s._-]+(?:xx?|extra)[_-]?(?:large|small)"
    r"|(?<=\d)[._](?:large|medium|small|thumb(?:nail)?)"
    # WordPress's mark on an upload it shrank: "Marisa-Papen-36-scaled".
    r"|[._-]scaled"
    # Compressors and retina exports: "beach-min" (TinyPNG), "-optimized",
    # "_compressed", "@2x". "-min" only after a letter: "5-min" is minutes.
    r"|(?<=[^\W\d_])-min|[._-](?:optimi[sz]ed|compressed)|@[23]x"
    # AI upscalers: "_enhanced", "_topaz_upscaled", "-ai-upscaled-4x". A
    # tool's name only together with the word: Topaz is also a surname.
    r"|[._-](?:(?:topaz|gigapixel|remini|ai)[._-]?){0,2}(?:upscaled?|enhanced)(?:[._-]?\dx)?"
    # youtube-dl's format code: "clip-f137". Lower-case, three digits, so a
    # car ("Ferrari-F430") keeps its name.
    r"|(?-i:[.-]f\d{3}))$",
    re.IGNORECASE,
)
ORIGINAL_TAIL_RE = re.compile(r"_original(?=[ _]*(?:\(\d+\))?$)", re.IGNORECASE)


# A web cache's content hash after a dot: "tharja p (4)_Original.958f336e".
# Exactly eight hex digits with a letter and a digit, so ".20240910" stays.
# Also an MD5/SHA-1/SHA-256 ("CD8B3329.JPG.da8539b6…": 32 digits).
HASH_TAIL_RE = re.compile(
    r"\.(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])(?:[0-9a-f]{8}|[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$",
    re.IGNORECASE,
)
# The extension of the file this one was made from, left in its name
# ("photo.jpg.webp", "CD8B3329.JPG.<hash>"): only a media extension, so
# "Mr.Smith" and "holiday.photo" keep their ending.
INNER_EXT_RE = re.compile(
    r"(?<=\S)\.(?:" + "|".join(sorted((e[1:] for e in RENAME_EXTS), key=len, reverse=True))
    + r")(?:[_-](?:large|orig|small|medium|thumb))?$",
    re.IGNORECASE,
)


# Twitter saves "photo.jpg_large" / ".jpg_orig": the real extension with
# the size glued on, which nothing recognises as media until it is fixed.
TWITTER_EXT_RE = re.compile(
    r"^\.(?P<ext>jpe?g|png|gif|webp)[_-](?:large|orig|small|medium|thumb)$", re.IGNORECASE
)
# An Instagram/Facebook download: three numeric IDs and "_n"/"_o".
INSTAGRAM_RE = re.compile(r"^\d{5,}_\d{5,}_\d{5,}_[nob]$", re.IGNORECASE)
URL_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")


def _url_decode(stem: str) -> str:
    """"Jane%20beach%20day" -> "Jane beach day": only a name with no spaces
    and an escape that decodes to a space or punctuation, like the "+" rule;
    a "/" from the decode becomes a space."""
    if re.search(r"\s", stem) or not URL_ESCAPE_RE.search(stem):
        return stem
    try:
        decoded = bytes(urllib.parse.unquote_to_bytes(stem)).decode("utf-8")
    except UnicodeDecodeError:
        return stem
    if "\x00" in decoded:
        return stem
    return decoded.replace("/", " ")


HTML_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9a-f]+|[a-z]+\d*);", re.IGNORECASE)


def _html_decode(stem: str) -> str:
    """"Jane &amp; Mary" -> "Jane & Mary", also when escaped twice. A decoded
    "/" becomes a space, and a control character leaves the name alone."""
    decoded = stem
    while HTML_ENTITY_RE.search(decoded):
        step = html.unescape(decoded)
        if step == decoded:
            break
        decoded = step
    if decoded == stem or any(ord(c) < 32 or c == "\ufffd" for c in decoded):
        return stem
    return decoded.replace("/", " ")


# Characters yt-dlp and Windows tools put in place of ones a file name may
# not hold. Quotes and brackets go, a slash is a gap, a bar or a colon
# separates two parts of a title.
_WIDE_SYMBOLS = {
    "\uff02": "", "\uff0a": "", "\uff1c": "", "\uff1e": "", "\uff1f": "",
    "\u29f8": " ", "\u29f9": " ", "\uff0f": " ", "\uff3c": " ",
}
WIDE_SYMBOL_RE = re.compile("[" + "".join(_WIDE_SYMBOLS) + "]")
WIDE_SEPARATOR_RE = re.compile(r"\s*[\uff5c\uff1a]\s*")
# In Japanese, Chinese or Korean the same characters are ordinary punctuation.
CJK_RE = re.compile("[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
# "Fancy" letters: mathematical alphabets (with the few that live among the
# letterlike symbols), and full-width Latin letters and digits.
FANCY_RE = re.compile(
    "[\U0001d400-\U0001d7ff\u210a-\u2113\u211b-\u211d\u2102\u2115\u2119\u211a\u2124"
    "\u2128\u212c\u212d\u212f-\u2131\u2133\u2134\uff10-\uff19\uff21-\uff3a\uff41-\uff5a]+"
)


def _plain_characters(stem: str) -> str:
    """Letters dressed up as symbols become letters, and look-alikes for
    forbidden characters become what they stood for."""
    stem = FANCY_RE.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), stem)
    if CJK_RE.search(stem) or not (
        WIDE_SYMBOL_RE.search(stem) or WIDE_SEPARATOR_RE.search(stem)
    ):
        return stem
    # Between digits a colon is a clock: "12:30" -> "12-30".
    stem = re.sub(r"(?<=\d)\uff1a(?=\d)", "-", stem)
    stem = WIDE_SEPARATOR_RE.sub(" - ", stem)
    stem = WIDE_SYMBOL_RE.sub(lambda m: _WIDE_SYMBOLS[m.group(0)], stem)
    return re.sub(r"\s+", " ", stem).strip(" -")


def _decode(stem: str) -> str:
    return _plain_characters(_html_decode(_url_decode(stem)))


# "https___www.site.com_title": a saved address, before a domain only.
URL_SCHEME_RE = re.compile(r"^https?[\s_:/.-]+(?=(?:[A-Za-z0-9-]+\.)+[A-Za-z])", re.IGNORECASE)
# Reddit's own file names end in "-v0-" and the image's 13-character ID.
REDDIT_ID_RE = re.compile(
    r"(?<=[^\W_])-v0-(?=[a-z0-9]*\d)[a-z0-9]{12,14}(?=(?:[ ]*\(\d{1,3}\))?$)"
)
# A downloader's or app's own name in front: "snaptik_…", "RDT_2023…".
# Joined by "_" or "-" only: "Reddit stories" is a title.
DOWNLOADER_RE = re.compile(
    r"^(?:reddit|rdt|snaptik|ssstik|snapinsta|snapsave)[_-]+(?=[^\W_])", re.IGNORECASE
)
# A TikTok or Twitter post number (18-19 digits) ending a readable name,
# perhaps before a browser's "(1)". With a counter after it ("<id> - 01") the
# number is what keeps one post's pictures together, so it stays.
POST_NUMBER_RE = re.compile(
    r"^(?P<base>.*?[^\W\d_].*?)[\s_.-]+(?:\d{18,19}|\[\d{18,19}\])"
    r"(?P<copy>[ ]*\(\d{1,3}\))?$"
)
# Hashtags closing a post's caption, two or more: a single one may be part of
# the sentence ("Support #MeToo"), unless it is a tag that only asks for
# reach. "#5" is a number, not a tag. A counter may follow.
_HASHTAG = r"#[^\s#]*[^\W\d_][^\s#]*"
HASHTAGS_RE = re.compile(
    r"(?<=[^\s_#])[\s_]+(?:" + _HASHTAG + r"(?:[\s_]*" + _HASHTAG + r")+"
    r"|#(?:fyp|foryou|foryoupage|viral|shorts|reels|tiktok))"
    r"(?=(?:[ ]*[\(\[]\d{1,4}[\)\]])?$)",
    re.IGNORECASE,
)


def strip_download_junk(stem: str) -> str:
    """Remove what a download adds around a post's caption: the tool's name,
    the post number, closing hashtags. For files only: a folder called
    "reddit_pics" was named by a person."""
    stem = _strip_host_suffixes(_decode(stem))
    if PROTECTED_RE.match(stem):
        return stem
    stem = DOWNLOADER_RE.sub("", URL_SCHEME_RE.sub("", stem))
    stem = REDDIT_ID_RE.sub("", stem)
    m = POST_NUMBER_RE.match(stem)
    if m:
        stem = m.group("base") + (m.group("copy") or "")
    stripped = HASHTAGS_RE.sub("", stem)
    # A caption that is nothing but hashtags keeps them.
    return stem if stripped.startswith("#") and " " not in stripped else stripped


def _scene_date(m: "re.Match[str]") -> str:
    year = int(m.group("y")[-2:]) + 2000
    try:
        return "." + date(year, int(m.group("m")), int(m.group("d"))).isoformat()
    except ValueError:
        return m.group(0)


def _strip_host_suffixes(stem: str) -> str:
    """What hosts and photo apps glue on after the name, outermost first: a
    cache hash, the source file's extension, Google Photos' "_Original", a
    size label ("xx_large"). Repeated, since they stack
    ("photo.jpg.958f336e_Original")."""
    while True:
        before = stem
        for pattern in (HASH_TAIL_RE, INNER_EXT_RE, ORIGINAL_TAIL_RE, SIZE_LABEL_RE):
            stem = pattern.sub("", stem) or stem
        if stem == before:
            return stem


def strip_release_tags(stem: str) -> str:
    """Remove release/encode metadata from a name.

    Bracketed groups that describe the encode ("(DVDRip 720x480p x265 HEVC)",
    "(Dual Audio)", "[1080p]") go whole, along with an encoder name glued on
    after them. In the rest, the first source/codec marker cuts the name
    (scene names put the title first and the tags after), and resolutions and
    subtitle/audio labels are dropped wherever they are. A marker at the very
    start is dropped rather than cut at, so the name never empties.
    """
    # Google Photos keeps the unedited copy as "<name>_Original". Removed
    # before anything else, and without the tidy-up below, so a name that
    # has nothing else to strip keeps every dot it had.
    stem = _strip_host_suffixes(_decode(stem))
    original = stem
    out = []
    pos = 0
    tail_from = None
    for m in BRACKET_GROUP_RE.finditer(stem):
        if _is_release_group(m.group(0)[1:-1]):
            out.append(stem[pos:m.start()])
            pos = m.end()
            tail_from = pos
    rest = stem[pos:]
    if tail_from is not None and RELEASE_GROUP_TAIL_RE.match(rest):
        rest = ""
    stem = "".join(out) + rest

    pos = 0
    cut = False
    while True:
        m = RELEASE_CUT_RE.search(stem, pos)
        if not m:
            break
        if _is_domain_ending(stem, m):
            pos = m.end()  # "brazzers.xxx" is a website, not a scene tag
            continue
        if stem[: m.start()].strip(" ._-"):
            stem = stem[: m.start()]
            cut = True
            break
        stem = stem[m.end():]
    stem = RELEASE_DROP_RE.sub(" ", stem)
    if cut:
        while True:
            trimmed = RELEASE_TAIL_RE.sub("", stem.rstrip(" ._-"))
            if trimmed == stem.rstrip(" ._-") or not trimmed.strip(" ._-"):
                break
            stem = trimmed
    if cut or re.search(r"\d{3,4}p(?![A-Za-z])", original, re.IGNORECASE):
        stem = SCENE_DATE_RE.sub(_scene_date, stem)
    if stem == original:
        return original  # nothing release-like: leave every dot where it was
    # Only now tidy what the removals left behind ("Title .2019", "( )").
    stem = re.sub(r"\(\s*\)|\[\s*\]", " ", stem)
    stem = re.sub(r"[ ._]{2,}", " ", stem)
    stem = re.sub(r"-[ ._]+-", "-", stem)  # "2024-1080HD-1" left "2024- -1"
    return stem.strip(" ._-–") or original


SMALL_WORDS = {
    "a", "an", "and", "as", "at", "but", "by", "de", "del", "der", "di",
    "for", "in", "la", "le", "nor", "of", "on", "or", "the", "to",
    "van", "von", "with",
}


@dataclass
class ParsedName:
    base: str
    number: Optional[int]
    is_dup: bool  # carried a copy marker
    site: Optional[str] = None
    opaque: bool = False  # ends in a tag we don't understand: leave alone


@dataclass
class Rename:
    src: Path
    dst: Path


def looks_random(stem: str) -> bool:
    """Heuristic for meaningless letter/digit soup like "ue73up": a single
    separator-less token with enough of both and enough letter<->digit
    flips. "photo2023" (one flip) and "4kvideo" (one digit) stay names."""
    if not re.fullmatch(r"[A-Za-z0-9]{6,}", stem) or PROTECTED_RE.match(stem):
        return False
    digits = sum(c.isdigit() for c in stem)
    letters = sum(c.isalpha() for c in stem)
    if digits < 2 or letters < 2:
        return False
    flips = sum(1 for a, b in zip(stem, stem[1:]) if a.isdigit() != b.isdigit())
    return flips >= 2


# gfycat/redgifs IDs are two adjectives and an animal run together
# ("legalobedienttadpole", "DarkVioletInfamousTiger"). Adjectives are an open
# set, so the animal is what identifies one; the list covers the common
# animals those sites drew from.
GFY_ANIMALS = frozenset("""
aardvark albatross alligator alpaca anaconda angelfish anole ant anteater
antelope ape armadillo asp auk axolotl baboon badger barnacle barracuda
basilisk bass bat bear beaver bee beetle betafish bettong bighorn bird bison
blackbird bluebird bluejay boa boar bobcat bonobo booby buck budgie buffalo
bug bull bullfrog bumblebee bunny bushbaby butterfly buzzard caiman camel
canary capybara cardinal caribou carp cat caterpillar catfish centipede
chameleon cheetah chick chickadee chicken chimpanzee chinchilla chipmunk
cicada civet clam clownfish cob cobra cockatiel cockatoo cockroach cod
coelacanth collie condor coral cormorant cougar cow coyote crab crane
crayfish cricket crocodile crow cub cuckoo curlew cuttlefish dachshund dalmatian
deer dingo dinosaur dodo doe dog dogfish dolphin donkey dormouse dove
dragon dragonfly drake dromedary duck dugong eagle earthworm earwig echidna
eel egret eider eland elephant elk emu ermine falcon fawn ferret finch
firefly fish flamingo flea fly flyingfish foal fowl fox frog gazelle gecko
gerbil gharial gibbon gila giraffe gnat gnu goat goldfinch goldfish goose
gopher gorilla goshawk grasshopper grebe greyhound grizzly grouse grub
guanaco guineafowl guineapig gull guppy gyrfalcon hagfish halibut hamster
hare harrier hart hawk hedgehog hen heron herring hippo hippopotamus hog
hornet horse horseshoecrab hound hummingbird husky hyena ibex ibis iguana
impala insect jackal jackrabbit jaguar jay jellyfish junebug kangaroo
katydid kestrel killdeer killerwhale kingfisher kinkajou kitten kiwi koala
koi komododragon kookaburra krill ladybird ladybug lamb lark leech lemming
lemur leopard liger limpet lion lionfish lizard llama lobster locust loon
louse lynx macaw mackerel maggot magpie mallard mamba mammoth manatee
mandrill manta mantis marlin marmoset marmot marten mastiff mayfly meerkat
mink minnow mole mollusk mongoose monkey moose mosquito moth mouse mule
muskox muskrat mussel narwhal newt nightingale ocelot octopus okapi opossum
orangutan orca oriole oryx osprey ostrich otter owl ox oyster panda
pangolin panther parakeet parrot partridge peacock peafowl pelican penguin
perch pheasant pig pigeon pika pike pinniped piranha platypus plover polecat
pony poodle porcupine porpoise possum prairiedog prawn puffin pug puma
python quail quokka rabbit raccoon ram rat rattlesnake raven reindeer
rhino rhinoceros roadrunner robin rooster salamander salmon sandpiper
sardine scorpion seahorse seal sealion serval shark sheep shrew shrimp
silkworm skink skunk sloth slug snail snake snipe sparrow spider sponge
squid squirrel stallion starfish starling stingray stinkbug stoat stork
sturgeon swallow swan swift swordfish tadpole tamarin tapir tarantula
tarsier termite tern terrier thrush tick tiger tigershark toad tortoise
toucan trout tuna turkey turtle unicorn urchin vicuna viper vole vulture
wallaby walrus warbler warthog wasp waterbuffalo weasel whale whippet
wildcat wildebeest wolf wolverine wombat woodchuck woodpecker worm wren
yak zebra zebu
""".split())


def is_word_id(token: str) -> bool:
    """A gfycat-style ID: 15+ letters ending in an animal, with at least 8
    letters of adjectives before it, so "hummingbird" is still a word."""
    if len(token) < 15 or not token.isalpha():
        return False
    low = token.lower()
    return any(low.endswith(a) and len(low) - len(a) >= 8 for a in GFY_ANIMALS)


def _drop_word_ids(stem: str) -> str:
    """Remove gfycat-style IDs from inside a name; the name never empties."""
    parts = re.split(r"([\s_.-]+)", stem)
    kept = [p for i, p in enumerate(parts) if not (i % 2 == 0 and is_word_id(p))]
    if len(kept) == len(parts):
        return stem
    out = re.sub(r"([\s_.-])[\s_.-]+", r"\1", "".join(kept)).strip(" _.-")
    return out or stem


# A video-site ID (YouTube's are 11 characters) left on the end of a
# readable name by a downloader: "Keep Cool 7onH1yCeTak", "hay-u9kbMXCkgyg".
TRAILING_ID_RE = re.compile(r"^(?P<base>.*?\S)[ _-]+(?P<id>[A-Za-z0-9_-]{11})$")


# One ordinary piece of a name: a word, a number, or a word with a number.
# "BeachDay" counts as words when each part after the first has three letters.
PLAIN_PIECE_RE = re.compile(r"(?:[A-Za-z]?[a-z]+(?:[A-Z][a-z]{2,})*|[A-Z]+)\d{0,4}|\d+")


def _looks_like_id(token: str) -> bool:
    """An ID, not a word: it has a letter and switches between letters and
    digits, or between cases mid-token, at least twice. "Masterpiece",
    "Episode2023" and an 11-digit number do not qualify."""
    if not any(c.isalpha() for c in token):
        return False
    # "_" and "-" occur in real IDs, but also between words: "Beach_01_HQ",
    # "01-May-2023" and "doe-150x150" are eleven characters by coincidence.
    pieces = [p for p in re.split(r"[_-]+", token) if p]
    if (all(PLAIN_PIECE_RE.fullmatch(p) for p in pieces)
            or any(RELEASE_DROP_RE.fullmatch(p) for p in pieces)):
        return False
    core = token.replace("-", "").replace("_", "")
    digit_flips = sum(1 for a, b in zip(core, core[1:]) if a.isdigit() != b.isdigit())
    case_flips = sum(
        1 for a, b in zip(core[1:], core[2:])
        if a.isalpha() and b.isalpha() and a.isupper() != b.isupper()
    )
    return digit_flips >= 2 or case_flips >= 2


# The same token twice at the end, "#tok tok": a post ID that a downloader
# wrote into both the title and the file name.
REPEATED_TOKEN_RE = re.compile(
    r"^(?P<base>.*?\S)[\s_-]+#?(?P<id>[A-Za-z0-9]{6,})[\s_-]+#?(?P=id)$", re.IGNORECASE
)


def split_trailing_id(stem: str) -> Optional[Tuple[str, str]]:
    """(readable base, id) when the name ends in a site ID, else None."""
    m = REPEATED_TOKEN_RE.match(stem)
    if (
        m and any(c.isdigit() for c in m.group("id"))
        and any(c.isalpha() for c in m.group("base"))
    ):
        return m.group("base"), m.group("id")
    m = TRAILING_ID_RE.match(stem)
    if not m or not _looks_like_id(m.group("id")):
        return None
    if not any(c.isalpha() for c in m.group("base")):
        return None  # nothing readable to keep: the GUID/random path's job
    return m.group("base"), m.group("id")


LEADING_ID_RE = re.compile(r"^[\s_.-]*(?P<id>[A-Za-z0-9_-]{11})[\s_.-]+(?P<rest>.*\S)$")


def _drop_leading_id(stem: str) -> str:
    """Drop a video-site ID that opens a name ("BgIJOG366Cz Your dolls…").

    Unlike a trailing ID it is removed, not bracketed: it is not where a
    reader looks, and a name left the same as another's is numbered into a
    series rather than overwriting it, so nothing can be lost.
    """
    m = LEADING_ID_RE.match(stem)
    # "98393712_p0" is eleven characters too, but it is a pixiv artwork and
    # page: dropping it left only "Original", and a folder of them became
    # one "Original [N]" series.
    if (m and _looks_like_id(m.group("id")) and not PIXIV_RE.match(m.group("id"))
            and any(c.isalpha() for c in m.group("rest"))):
        return m.group("rest")
    return stem


EPISODE_RE = re.compile(r"S\d{1,3}(?:E\d{1,4})+", re.IGNORECASE)
TRAILING_TOKEN_RE = re.compile(r"^(?P<base>.*\S)[\s_-]+(?P<tok>[A-Za-z0-9]{6,})$")


def _is_scrambled(token: str) -> bool:
    """Random-looking: a digit, and either the letters switch case at least
    three times ("q3NUmJOI") or, in 8+ characters, letters and digits
    alternate three times ("3rn56xm0q6od1"). "iPhone12", "r51com" and
    "S01E02" are names, not noise."""
    if not any(c.isdigit() for c in token) or not any(c.isalpha() for c in token):
        return False
    if EPISODE_RE.fullmatch(token):
        return False  # "S01E02E03" is an episode code, however it churns
    letters = [c for c in token if c.isalpha()]
    if sum(1 for a, b in zip(letters, letters[1:]) if a.isupper() != b.isupper()) >= 3:
        return True
    # All one case, but long and churning between letters and digits:
    # "3rn56xm0q6od1". The length floor keeps "S01E02" a name.
    flips = sum(1 for a, b in zip(token, token[1:]) if a.isdigit() != b.isdigit())
    return len(token) >= 8 and flips >= 3


def _drop_trailing_token(stem: str) -> str:
    """Drop a scrambled token left at the end of a readable name, once any
    counter has been taken off ("Bamboo_Swetie q3NUmJOI-5" -> "Bamboo_Swetie")."""
    m = TRAILING_TOKEN_RE.match(stem)
    if m and m.group("base").casefold() == "tumblr":
        # "tumblr <id>" is what an earlier run left of "tumblr_<id>_1280":
        # the ID is all that names the file, with its size or without.
        return stem
    if m and _is_scrambled(m.group("tok")) and any(c.isalpha() for c in m.group("base")):
        return m.group("base")
    return stem


# A trailing number that may be the file's own width or height.
TRAILING_SIZE_RE = re.compile(r"^(?P<base>.*?\S)[\s_-]+(?P<n>\d{3,4})$")


def _image_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    """Width and height from a PNG, GIF, JPEG or WebP header, without
    decoding; None for anything else or anything unreadable."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                chunk = head[12:16]
                if chunk == b"VP8X":
                    return (int.from_bytes(head[24:27], "little") + 1,
                            int.from_bytes(head[27:30], "little") + 1)
                if chunk == b"VP8L" and head[20] == 0x2F:
                    bits = int.from_bytes(head[21:25], "little")
                    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
                if chunk == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
                    return (int.from_bytes(head[26:28], "little") & 0x3FFF,
                            int.from_bytes(head[28:30], "little") & 0x3FFF)
                return None
            if head[:2] == b"\xff\xd8":
                fh.seek(2)
                while True:
                    marker = fh.read(4)
                    if len(marker) < 4 or marker[0] != 0xFF:
                        return None
                    kind, length = marker[1], int.from_bytes(marker[2:4], "big")
                    if 0xC0 <= kind <= 0xCF and kind not in (0xC4, 0xC8, 0xCC):
                        sof = fh.read(5)
                        return int.from_bytes(sof[3:5], "big"), int.from_bytes(sof[1:3], "big")
                    fh.seek(length - 2, os.SEEK_CUR)
    except OSError:
        return None
    return None


def media_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    """A still's header dimensions, else the first video stream's via
    ffprobe. None when neither can tell."""
    dims = _image_dimensions(path)
    if dims or path.suffix.lower() not in (VIDEO_EXTS | MP4_EXTS) or not shutil.which("ffprobe"):
        return dims
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        capture_output=True, text=True,
    )
    m = re.fullmatch(r"(\d+)x(\d+)", proc.stdout.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def strip_own_size(stem: str, path: Path) -> Optional[str]:
    """Drop a trailing number that is the file's own width or height
    ("tumblr_<id>_500" on a 500-pixel-wide image). The file is only read
    when the name ends in such a number."""
    # "…_1280_Original": the size is only last once the suffix is off.
    stem = _strip_host_suffixes(stem)
    m = TRAILING_SIZE_RE.match(stem)
    if not m:
        return None
    dims = media_dimensions(path)
    if dims and int(m.group("n")) in dims:
        return m.group("base")
    return None


# On a video, a number set off by a spaced dash with three or more digits and
# no padding is a title ("eva green - 300", "- 1917"), not a counter: an
# episode or download counter is small or zero-padded ("La Blue Girl - 01").
def _titled_number(stem: str, m: "re.Match[str]") -> bool:
    n = m.group("n")
    sep = stem[len(m.group("base")): len(stem) - len(n)]
    return (len(n) >= 3 and not n.startswith("0")
            and sep[:1].isspace() and sep[-1:].isspace())


# "photo-3-of-12", "(3 of 12)": a counter that also gives the total.
OF_TOTAL_RE = re.compile(
    r"^(?P<base>.*?[^\s_.-])(?:[\s_.-]*(?P<open>[\(\[])\s*|[\s_.-]+)"
    r"(?P<n>\d{1,3})[\s_-]*of[\s_-]*(?P<total>\d{1,3})\s*[\)\]]?$",
    re.IGNORECASE,
)
MID_COUNTER_RE = re.compile(r"^(?P<head>.*?\S)[ ]*\((?P<n>\d{1,4})\)(?P<tail>[ ]+[-–][ ]+\S.*)$")
# Quotation marks, straight or curly, unless between two letters or digits:
# that is an apostrophe ("Charlotte's", "90's", "5'11").
QUOTE_RE = re.compile(r"(?<![A-Za-z0-9])[\"“”‘’']|[\"“”‘’'](?![^\W_])")


def parse_stem(stem: str, still: bool = False, keep_token: bool = False) -> ParsedName:
    """Split a stem into base, number, copy marker and site.

    ``still`` is for still images, where a bare trailing space-number is a
    counter ("rosie huntington whiteley 2"): photos come in numbered sets.
    Elsewhere it is part of the title ("Terminator 2") and never counts.
    """
    dup = False
    # Finder produces "Copy of Copy of X" for a copy of a copy, so strip
    # every leading marker rather than only the outermost one.
    while True:
        m = COPY_OF_RE.match(stem)
        if not m:
            break
        stem = m.group("base")
        dup = True
    stem = _drop_word_ids(strip_release_tags(strip_download_junk(stem)))
    m = OF_TOTAL_RE.match(stem)
    titled = False
    if m and 1 <= int(m.group("n")) <= int(m.group("total")):
        if m.group("n", "total") == ("7", "9") and not m.group("open"):
            titled = True  # Star Trek's Seven of Nine, a cosplay staple
        else:
            stem = f"{m.group('base')} ({m.group('n')})"
    m = SIZE_SUFFIX_RE.match(stem)
    sized = bool(m) or keep_token
    if m:
        stem = m.group("base")
    number: Optional[int] = None
    site: Optional[str] = None
    m = TAG_RE.match(stem)
    if m:
        number = int(m.group("n"))
        site = m.group("site")
        stem = m.group("base")
    else:
        m = TAG_SITE_RE.match(stem)
        if m:
            site = m.group("site")
            stem = m.group("base")
        elif BRACKET_TAIL_RE.search(stem):
            return ParsedName(stem, None, dup, None, opaque=True)
        elif (still and (pair := SET_PAIR_RE.match(stem))
              and int(pair.group("set")) not in YEAR_RANGE):
            # "outside-994_98" is photo 98 of set 994: "[994 98]".
            site = pair.group("set")
            number = int(pair.group("n"))
            stem = pair.group("base")
        else:
            patterns = (NUM_PAREN_RE, NUM_DASH_RE, NUM_DASH_CODE_RE)
            # Camera and screenshot names ("IMG_1234") are counters already.
            if still and not (PROTECTED_RE.match(stem) or NO_CLEAN_RE.match(stem)):
                patterns += (NUM_SPACE_RE, NUM_GLUED_RE, NUM_YEAR_DASH_RE)
            if titled:
                patterns = ()
            for pattern in patterns:
                m = pattern.match(stem)
                if m:
                    candidate = int(m.group("n"))
                    if (pattern in (NUM_PAREN_RE, NUM_SPACE_RE, NUM_GLUED_RE)
                            and candidate in YEAR_RANGE):
                        break  # a year: leave it in the name
                    if not still and pattern is NUM_DASH_RE and _titled_number(stem, m):
                        break  # "eva green - 300": the film, not download 300
                    vol = VOLUME_WORD_RE.search(m.group("base"))
                    if vol:
                        # "Saga Vol-1" is volume one, not duplicate one.
                        head = m.group("base")[: vol.start("word")]
                        stem = f"{head}{vol.group('word')} {m.group('n')}"
                        break
                    number = candidate
                    stem = m.group("base")
                    while word := COPY_WORD_TAIL_RE.match(stem):
                        # "X - Copy (2)": a copy, numbered with X's series.
                        dup = True
                        stem = word.group("base")
                    if still and pattern in (NUM_PAREN_RE, NUM_SPACE_RE):
                        # "x - 123 (1)", "x (10) 1": the first number names
                        # the set, the last is the counter, so it becomes
                        # "[123 01]" the way a site would. A year stays.
                        label = SET_LABEL_RE.match(stem)
                        if label and pattern is NUM_PAREN_RE and label.group("paren"):
                            # "x (1) (1)": Windows' copy of a copy, not set 1.
                            dup = True
                            stem = label.group("base")
                            label = None
                        if label:
                            setno = label.group("dash") or label.group("paren")
                            if not (label.group("paren") and int(setno) in YEAR_RANGE):
                                site = setno
                                stem = label.group("base")
                    break
            if number is None and not dup:
                # "Name (48) - 'Title' (2022)": the counter sits before the
                # title, not at the end. A year there stays.
                m = MID_COUNTER_RE.match(stem)
                if m and int(m.group("n")) not in YEAR_RANGE:
                    number = int(m.group("n"))
                    stem = m.group("head") + m.group("tail")
            if number is None and not dup:
                for pattern in (COPY_PAREN_RE, COPY_TAIL_RE):
                    m = pattern.match(stem)
                    if m:
                        dup = True
                        number = int(m.group("n")) if m.group("n") else None
                        stem = m.group("base")
                        # "X - Copy - Copy": a copy of a copy.
                        while m := COPY_WORD_TAIL_RE.match(stem):
                            stem = m.group("base")
                        break
    if site is None:
        m = BRACKET_SITE_RE.search(stem)
        if m and (stem[: m.start()] + stem[m.end():]).strip(" ._-"):
            # "[Site.com] Title": the brackets go along with the site.
            site = m.group("site")
            stem = f"{stem[: m.start()].rstrip()} {stem[m.end():].lstrip()}".strip()
        elif m := SITE_RE.search(stem):
            site = m.group("site")
            stem = stem[: m.start("site")] + stem[m.end("site"):]
    if site:
        site = re.sub(r"^www\.(?=.*\.)", "", site, flags=re.IGNORECASE)
    stem = _drop_leading_id(stem)
    if not sized:
        # A host's ID before a size suffix is the file's identity, not junk.
        stem = _drop_trailing_token(stem)
    if number is not None:
        # "Swetie (5) q3NUmJOI-5": once the token is gone the "(5)" only
        # repeats the counter. A different number ("Events (3)-10") is kept.
        m = re.match(r"^(?P<base>.*?)[ _]*\((?P<n>\d+)\)$", stem)
        if m and int(m.group("n")) == number:
            stem = m.group("base")
        # "...-1 (1)-005": an earlier duplicate marker, written twice, left
        # in front of the real counter. Repeated, it cannot be a title.
        m = re.match(r"^(?P<base>.*?\S)[\s_-]+(?P<n>\d{1,3})[ ]*\((?P=n)\)$", stem)
        if m:
            stem = m.group("base")
    return ParsedName(stem, number, dup, site)


# A dot directly after a *single* letter belongs to an initialism
# ("R.E.M.", "e.e. cummings"). A dot after a longer run is a separator, so
# "Mr. Smith" and "holiday.photo" still clean up.
# Only when another initial follows, or the word ends there: in a dotted
# scene name "A.Girl.Thing" the "A." is the word "a", not an initial.
INITIAL_DOT_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z])\.(?=[A-Za-z](?:\.|(?![A-Za-z0-9]))|[\s_]|$)"
)
# Digits either side of a dot are a time or a version, never a separator.
# Only consulted for date-stamped names, where "12.30.45" is a clock.
DIGIT_DOT_RE = re.compile(r"(?<=\d)\.(?=\d)")
# A word that is nothing but single letters and dots is an initialism.
INITIALISM_RE = re.compile(r"^(?:[A-Za-z]\.)+[A-Za-z]?$")
# Invisible formatting that is almost always scrape residue. U+200C/U+200D
# (the zero-width non-joiner and joiner) are deliberately NOT here: they join
# visible glyphs in Indic scripts and in emoji sequences, so stripping them
# would silently split a family emoji into three people.
INVISIBLE_RE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060\ufeff]")
_KEEP_DOT = "\x00"
_KEEP_HYPHEN = "\x01"
_KEEP_FIELD = "\x02"
# A "+" with something other than a space or another "+" on both sides.
PLUS_RE = re.compile(r"(?<=[^\s+])\+(?=[^\s+])")
# A single "+" glued between two letters.
LETTER_PLUS_RE = re.compile(r"(?<=[^\W\d_])(?<!\+\+)\+(?=[^\W\d_])")


def _plus_as_space(base: str) -> str:
    """Undo URL form-encoding, where every space became "+".

    "Miami+Tv+Ppv+Events" is how a browser download names "Miami Tv Ppv
    Events". Only a name with no spaces at all is read that way — once a name
    has spaces, its "+" was typed on purpose ("Romeo + Juliet") — and only
    when some "+" touches a letter, so arithmetic like "1+1" stays. In an
    encoded name every single "+" goes, digits included ("04+08+17" is a
    date with its spaces encoded); a doubled ("C++") or trailing ("Disney+")
    one is a word, never a gap.

    A name that does have spaces still loses a "+" glued between two
    letters ("Veteran+destroys rookie"): that is a stray separator, while
    the spaced "Romeo + Juliet" and "C++"/"Disney+" are kept.
    """
    if re.search(r"\s", base):
        return LETTER_PLUS_RE.sub(" ", base)
    encoded = any(
        base[m.start() - 1].isalpha() or base[m.end()].isalpha()
        for m in PLUS_RE.finditer(base)
    )
    return PLUS_RE.sub(" ", base) if encoded else base


def _caseless(base: str) -> bool:
    """A name typed with no casing to keep: no capital anywhere, no
    lower-case initialism ("e.e. cummings"), and no word mixing letters and
    digits, which is an ID ("tumblr nk92gedlwl1rrq7ino1"), not a person."""
    words = base.split(" ")
    return (not any(c.isupper() for c in base)
            and not any(INITIALISM_RE.match(w) for w in words)
            and not any(any(c.isdigit() for c in w) and any(c.isalpha() for c in w)
                        for w in words))


def _borrow_casing(members: List["_Member"]) -> None:
    """Give a caseless video the casing a still in its folder settled on.

    Videos keep their typed casing, since their names are often sentences,
    but "eva green (1).mp4" beside "Eva Green - Sin City.webp" names the same
    person, and the folder has already said how that name is written. The
    shared leading words, at least two of them or the still's whole name,
    take the still's casing; the rest of the video's name is left as typed.
    """
    stills: Dict[Path, List[List[str]]] = {}
    for m in members:
        if m.ext in STILL_EXTS and any(c.isupper() for c in m.cleaned):
            stills.setdefault(m.path.parent, []).append(m.cleaned.split(" "))
    for m in members:
        if m.ext in STILL_EXTS or not _caseless(m.cleaned):
            continue
        words = m.cleaned.split(" ")
        best: List[str] = []
        for still in stills.get(m.path.parent, ()):
            k = 0
            while k < min(len(words), len(still)) and words[k] == still[k].casefold():
                k += 1
            named = sum(1 for w in words[:k] if any(c.isalpha() for c in w))
            if (named >= 2 or (k == len(still) and named)) and k > len(best):
                best = still[:k]
        if best:
            m.cleaned = " ".join(best + words[len(best):])


def _dash_fields(base: str) -> str:
    """In a name spelled with underscores for spaces, a dash between two
    multi-word fields separates them ("Demi_Moore-Margaret_Qualley" ->
    "Demi Moore - Margaret Qualley"). A dash next to a one-word field
    ("Anne-Marie_Photos", "The_Substance-2024") stays an ordinary separator."""
    fields = base.split("-")
    out = fields[0]
    for prev, field in zip(fields, fields[1:]):
        joined = ("_" in prev.strip("_") and "_" in field.strip("_")
                  and prev[-1:].isalpha() and field[:1].isalpha())
        out += (_KEEP_FIELD if joined else "-") + field
    return out


def clean_base(base: str, still: bool = False) -> str:
    """Tidy separators and casing. ``still`` (a still image) also capitalises
    a name typed entirely in lower case: photo sets are named after people
    ("venus williams 2"), and a name with no capital typed at all has no
    casing to keep."""
    base = unicodedata.normalize("NFC", base)
    base = INVISIBLE_RE.sub("", base)
    if PROTECTED_RE.match(base) or NO_CLEAN_RE.match(base):
        return base.strip()
    # A date-stamped export carries a clock in its dots, so "12.30.45" must
    # not become "12 30 45" — but the words around it still get tidied.
    is_dated = bool(DATE_START_RE.match(base))
    # Once a name has spaces, a hyphen glued between two letters was typed as
    # a hyphen ("Co-Ed Confidential"), like "+" in _plus_as_space. A name with
    # no spaces uses dashes as separators ("Tilly-Marsh-001").
    if re.search(r"\s", base):
        base = re.sub(r"(?<=[^\W\d_])-(?=[^\W\d_])", _KEEP_HYPHEN, base)
    elif "_" in base:
        base = _dash_fields(base)
    base = _plus_as_space(base)
    base = QUOTE_RE.sub("", base)
    base = INITIAL_DOT_RE.sub(lambda m: m.group(1) + _KEEP_DOT, base)
    if is_dated:
        base = DIGIT_DOT_RE.sub(_KEEP_DOT, base)
    base = re.sub(r"[_.]+", " ", base)
    # Dashes become spaces when a letter is adjacent; digit-dash-digit
    # (dates, ranges) survives.
    base = re.sub(r"(?<=[A-Za-z])[-–]|[-–](?=[A-Za-z])", " ", base)
    base = re.sub(r"\s+", " ", base).strip(" -–_.~")
    # "( o s  o)" -> "(o s o)": no padding just inside brackets.
    base = re.sub(r"([\(\[])\s+", r"\1", base)
    base = re.sub(r"\s+([\)\]])", r"\1", base)
    base = base.replace(_KEEP_DOT, ".").replace(_KEEP_HYPHEN, "-").replace(_KEEP_FIELD, " - ")
    words = base.split(" ")
    out = []
    # Casing is kept exactly as typed: the user's names are titles,
    # sentences, handles and shouting alike, and no rule can tell a name
    # from a word. The one correction is a small word in Title Case after
    # the first word ("Belladonna.Of.Sadness" -> "Belladonna of Sadness"),
    # which is mechanical capitalisation, never intent. "OF" in capitals
    # and a leading "The" are left alone.
    first = next((i for i, w in enumerate(words) if any(c.isalpha() for c in w)), 0)
    # A lower-case initialism ("e.e. cummings") is lower case on purpose.
    # Nor is a name carrying an ID ("tumblr nk92gedlwl1rrq7ino1") a person's.
    capitalise = still and _caseless(base)
    for i, word in enumerate(words):
        if capitalise and word[:1].isalpha() and (i == first or word not in SMALL_WORDS):
            out.append(word[0].upper() + word[1:])
        elif (
            i > first
            # After " - " a new title starts: "Demi Moore - The Substance".
            and words[i - 1] not in ("-", "–")
            and word.lower() in SMALL_WORDS
            and word[:1].isupper() and word[1:].islower()
        ):
            out.append(word.lower())
        else:
            out.append(word)
    return " ".join(out)


def media_date(path: Path) -> str:
    """Capture date as YYYY-MM-DD: EXIF via exiftool when installed, video
    creation_time via ffprobe, else the file's mtime."""
    out = run_exiftool(["-s3", "-d", "%Y-%m-%d", "-DateTimeOriginal", "-CreateDate", str(path)])
    if out:
        for line in out.splitlines():
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", line.strip()):
                return line.strip()
    if path.suffix.lower() in (VIDEO_EXTS | MP4_EXTS) and shutil.which("ffprobe"):
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True,
        )
        stamp = proc.stdout.strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}", stamp):
            return stamp[:10]
    return date.fromtimestamp(path.stat().st_mtime).isoformat()


# Practical per-component limit on APFS/HFS+/ext4/NTFS.
NAME_MAX_BYTES = 255
TAG_TAIL_RE = re.compile(r" \[[^\]]*\]$")


def fit_within_name_max(stem: str, ext: str) -> str:
    """Trim a stem's middle so ``stem + ext`` fits the filesystem limit.

    The trailing " [N]" tag is what keeps a series distinct and a leading
    --date-prefix is the whole point of that flag, so both are kept and the
    descriptive middle is shortened. Trimming is done on encoded bytes (the
    limit is bytes, not characters) without splitting a character.
    """
    if len((stem + ext).encode("utf-8")) <= NAME_MAX_BYTES:
        return stem
    match = TAG_TAIL_RE.search(stem)
    tag = match.group(0) if match else ""
    head = stem[: match.start()] if match else stem
    budget = NAME_MAX_BYTES - len((tag + ext).encode("utf-8"))
    if budget <= 0:
        return stem  # tag and extension alone overflow; let the rename fail
    head = head.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip()
    return head + tag if head else stem


@dataclass
class _Member:
    path: Path
    stem: str
    parsed: ParsedName
    cleaned: str
    ext: str


# A DVD's or Blu-ray's folders: players find the files by these exact names.
DISC_DIRS = {"video_ts", "audio_ts", "bdmv"}


def _is_disc(path: Path) -> bool:
    return any(part.lower() in DISC_DIRS for part in path.parts)


def _walk_files(root: Path, exclude: frozenset = frozenset()) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        if _is_disc(Path(dirpath)):
            dirnames[:] = []
            continue
        present = set(filenames)
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".") and Path(d).suffix.lower() not in BUNDLE_EXTS
            and not is_excluded(Path(dirpath) / d, exclude)
        ]
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = Path(dirpath) / name
            if path.is_symlink():
                # The converter refuses symlinked media outright; renaming it
                # here would move a link whose target may live anywhere.
                log.debug("[skip] %s: symbolic link, not renamed", path)
                continue
            if is_downloading(name, present):
                log.debug("[skip] %s: aria2 is still downloading it", path)
                continue
            yield path


def _tag(site: Optional[str], n: Optional[int], width: int) -> str:
    parts = []
    if site:
        parts.append(site)
    if n is not None:
        parts.append(f"{n:0{width}d}")
    return f" [{' '.join(parts)}]" if parts else ""


def _series_kind(ext: str) -> str:
    """Stills are one series whatever their format: a run leaves the JPEGs
    that would not shrink beside the new WebPs, and numbering each format on
    its own gave two different photos "[2]"."""
    return "still" if ext in STILL_EXTS else ext


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _share_number(a: _Member, b: _Member) -> bool:
    """One picture in two formats ("x.jpg" and the "x.webp" made from it).

    Without a number, the same name is taken as proof. With one it is not:
    formats used to be numbered separately, so "x [2].jpg" and "x [2].webp"
    may be two photos. A conversion copies the original's modification time.
    """
    if a.stem.casefold() != b.stem.casefold() or a.ext == b.ext:
        return False
    return a.parsed.number is None or abs(_mtime(a.path) - _mtime(b.path)) < 0.01


def _assign(groups: Dict[Tuple, List[_Member]]) -> Iterator[Tuple[_Member, str]]:
    """_assign_series, with a picture kept in two formats counted once."""
    slim: Dict[Tuple, List[_Member]] = {}
    twins: Dict[int, List[_Member]] = {}
    for key, members in groups.items():
        slim[key] = kept = []
        by_stem: Dict[str, List[_Member]] = {}
        for m in members:
            same = by_stem.setdefault(m.stem.casefold(), [])
            lead = next(
                (k for k in same
                 if all(_share_number(m, other) for other in [k, *twins.get(id(k), [])])),
                None,
            )
            if lead is not None:
                twins.setdefault(id(lead), []).append(m)
            else:
                same.append(m)
                kept.append(m)
    for member, final_stem in _assign_series(slim):
        yield member, final_stem
        for twin in twins.get(id(member), []):
            yield twin, final_stem


def _assign_series(groups: Dict[Tuple, List[_Member]]) -> Iterator[Tuple[_Member, str]]:
    """Yield (member, final_stem): numbering compacted to start at 1, gaps
    closed, zero-padded once the series reaches double digits — except a
    lone numbered file, which keeps its own number."""
    for members in groups.values():
        # One series, one spelling. A member already in standard form
        # (from an earlier run, perhaps under the old Title Case rule) sets
        # the casing for the rest, so "Misty Vale [1]" is not joined by a
        # "Misty vale [2]" from a fresh download.
        settled = sorted(
            (m for m in members
             if m.stem == m.cleaned + _tag(m.parsed.site, None, 1)
             or (m.stem.startswith(m.cleaned + " [") and m.stem.endswith("]"))),
            key=lambda m: m.path.name,
        )
        if settled:
            for m in members:
                m.cleaned = settled[0].cleaned
        plain = [m for m in members if m.parsed.number is None and not m.parsed.is_dup]
        numbered = sorted(
            (m for m in members if m.parsed.number is not None and not m.parsed.is_dup),
            key=lambda m: (m.parsed.number, m.path.name),
        )
        dups = sorted(
            (m for m in members if m.parsed.is_dup),
            key=lambda m: (m.parsed.number or 0, m.path.name),
        )
        assigned: List[Tuple[_Member, Optional[int]]] = []
        seq = 1
        if len(plain) > 1:
            # Several distinct files clean to one name ("a b", "a_b", "a-b").
            # Left unnumbered they would all target the same path and
            # apply_renames — which never overwrites — would skip all but one,
            # reading as "it did nothing". Number the extras instead. The
            # member that already carries the final name keeps it, so a
            # library standardized on an earlier run does not churn.
            plain = sorted(plain, key=lambda m: m.path.name)
            keeper = next(
                (m for m in plain
                 if m.stem == m.cleaned + _tag(m.parsed.site, None, 1)),
                plain[0],
            )
            assigned.append((keeper, None))
            for m in plain:
                if m is not keeper:
                    assigned.append((m, seq))
                    seq += 1
        else:
            assigned.extend((m, None) for m in plain)
        if len(numbered) == 1 and not plain and not dups:
            # A series of one has no gap to close and no order to keep, so
            # compacting it to [1] only destroys information: "Events-5" is
            # download 5, not the first of anything. It keeps its number.
            only = numbered[0]
            assigned.append((only, only.parsed.number))
            seq = only.parsed.number + 1
            numbered = []
        for m in numbered:
            assigned.append((m, seq))
            seq += 1
        if not plain and not numbered and len(dups) == 1:
            # A lone "Copy of X" with no X around: it simply becomes X.
            assigned.append((dups[0], None))
        else:
            for m in dups:
                assigned.append((m, seq))
                seq += 1
        # Width is the digit count of the largest number in the series, not a
        # flat 2: a 105-member series padded to 2 puts "[100]" lexically
        # between "[09]" and "[10]", which is exactly what padding exists to
        # prevent.
        width = len(str(max(seq - 1, 1)))
        for m, n in assigned:
            yield m, m.cleaned + _tag(m.parsed.site, n, width)


# A random token kept in a name is cut to this many characters: a 64-digit
# hash identifies the file no better than its first dozen, and makes every
# name unreadable.
TOKEN_KEEP = 12


def _shorten_tokens(
    randoms: List[Tuple[Path, str, str, str]]
) -> Iterator[Tuple[Path, str, str, str]]:
    """Yield (path, folder, token, ext) with each token cut to TOKEN_KEEP chars.

    Where two tokens in one folder (same folder name and extension) share
    that prefix, just those are lengthened until they differ: numbering them
    instead would discard the part of the token that tells them apart.
    Compared case-folded, because APFS is case-insensitive.
    """
    groups: Dict[Tuple, List[Tuple[Path, str, str]]] = {}
    for path, folder, token, ext in randoms:
        groups.setdefault((path.parent, folder.casefold(), ext), []).append((path, folder, token))
    for (_, _, ext), members in groups.items():
        folded = [token.casefold() for _, _, token in members]
        for i, (path, folder, token) in enumerate(members):
            keep = TOKEN_KEEP
            for j, other in enumerate(folded):
                if j != i:
                    shared = len(os.path.commonprefix([folded[i], other]))
                    keep = max(keep, shared + 1)
            yield path, folder, token[:keep], ext


# A media extension with a URL's leftovers stuck to it: "a.jpg!d",
# "a.jpg?w=1024", "a.jpg:large", "a.jpg@600w.com".
URL_EXT_RE = re.compile(
    r"^(?P<stem>.+?)\.(?:"
    + "|".join(sorted((e[1:] for e in RENAME_EXTS), key=len, reverse=True))
    + r")[!?&@:].*$",
    re.IGNORECASE,
)
_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"mif1", b"msf1"}
_MP4_BRANDS = {
    b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"dash", b"MSNV",
}


def sniff_media_ext(path: Path) -> Optional[str]:
    """The extension a file's first bytes call for, or None if they are not
    a format recognised here."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64)
    except OSError:
        return None
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF":
        return {b"WEBP": ".webp", b"AVI ": ".avi"}.get(head[8:12])
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm" if b"webm" in head else ".mkv" if b"matroska" in head else None
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in _HEIC_BRANDS:
            return ".heic"
        if brand == b"qt  ":
            return ".mov"
        if brand in _MP4_BRANDS:
            return ".mp4"
    return None


def _recover_ext(path: Path) -> Optional[Tuple[str, str]]:
    """(stem, extension) for a file whose name hides that it is media: no
    extension at all, or one with URL leftovers. The contents decide."""
    suffix = path.suffix.lower()
    if suffix in PARTIAL_EXTS:
        return None
    m = URL_EXT_RE.match(path.name)
    if m:
        stem = m.group("stem")
    elif not suffix and not re.fullmatch(r"[0-9a-f]{40}", path.name):
        # 40 hex digits and no extension is how an iPhone backup names its
        # files; renaming one breaks the backup.
        stem = path.name
    else:
        return None
    ext = sniff_media_ext(path)
    return (stem, ext) if ext else None


def _companion_names(
    companions: List[Path],
    stems: Dict[Tuple[Path, str], str],
    names: Dict[Tuple[Path, str], str],
) -> Iterator[Rename]:
    """Renames for subtitles and metadata files, matched on the longest media
    name they start with: the stem ("clip.en.srt") or the whole file name
    ("photo.jpg.json")."""
    for path in companions:
        dots = [i for i, c in enumerate(path.name) if c == "." and i]
        for i in reversed(dots):
            key, tail = (path.parent, path.name[:i]), path.name[i:]
            new = names.get(key) or stems.get(key)
            if new is not None and COMPANION_TAIL_RE.match(tail):
                yield Rename(path, path.with_name(new + tail))
                break


def plan_renames(
    root: Path, date_prefix: bool = False, exclude: Iterable[Path] = ()
) -> List[Rename]:
    excluded = frozenset(path.resolve() for path in exclude)
    plans: List[Rename] = []
    groups: Dict[Tuple, List[_Member]] = {}
    movs: List[_Member] = []
    sidecars: List[Path] = []
    randoms: List[Tuple[Path, str, str, str]] = []
    companions: List[Path] = []
    final_stems: Dict[Tuple[Path, str], str] = {}
    video_stems: Dict[Tuple[Path, str], str] = {}
    final_names: Dict[Tuple[Path, str], str] = {}
    old_stems: Dict[Path, str] = {}

    def finalize(path: Path, new_stem: str, ext: str) -> str:
        if date_prefix and not DATE_START_RE.match(new_stem):
            new_stem = f"{media_date(path)} {new_stem}"
        new_stem = fit_within_name_max(new_stem, ext)
        emit(path, new_stem, ext)
        return new_stem  # what actually got emitted (mirrors/sidecars follow it)

    def emit(path: Path, new_stem: str, ext: str) -> None:
        plans.append(Rename(path, path.with_name(new_stem + ext)))
        key = (path.parent, old_stems[path])
        final_stems[key] = new_stem
        final_names[path.parent, path.name] = new_stem + ext
        if ext in VIDEO_EXTS | MP4_EXTS:
            # A subtitle belongs to the video, not to a thumbnail beside it.
            video_stems[key] = new_stem

    for path in _walk_files(root, excluded):
        ext = path.suffix.lower()
        if ext in SIDECAR_EXTS:
            sidecars.append(path)
            continue
        if ext in COMPANION_EXTS:
            companions.append(path)
            continue
        stem = path.name[: -len(path.suffix)] if path.suffix else path.name
        twitter = TWITTER_EXT_RE.match(path.suffix)
        if twitter:
            ext = "." + twitter.group("ext").lower()
        if ext not in RENAME_EXTS:
            recovered = _recover_ext(path)
            if recovered is None:
                continue
            stem, ext = recovered
        ext = EXT_ALIASES.get(ext, ext)
        old_stems[path] = stem
        # Noise such as "_watermarked" is stripped first, or a hash carrying
        # it would not be recognised as the random token it is.
        core = strip_release_tags(strip_download_junk(stem))
        if GUID_RE.match(core) or looks_random(core):
            # The folder name goes through the same cleanup the file would
            # have had; otherwise --rename-folders tidies the directory to
            # "My Holiday Photos" while the files inside still read
            # "my_holiday_photos [<guid>]".
            raw_folder = path.parent.name
            folder = clean_base(strip_release_tags(raw_folder)) or raw_folder or "media"
            token = core.replace("-", "").lower() if GUID_RE.match(core) else core
            randoms.append((path, folder, token, ext))
            continue
        if is_word_id(core) or INSTAGRAM_RE.match(core):
            # The whole name is a gfycat-style ID: like a leading ID, it is
            # dropped, and the file takes its folder's name, numbered into
            # that series with any others.
            raw_folder = path.parent.name
            folder = clean_base(strip_release_tags(raw_folder)) or "media"
            member = _Member(path, stem, ParsedName(folder, None, True, None), folder, ext)
            key = (path.parent, folder.casefold(), "", _series_kind(ext))
            if ext == ".mov":
                movs.append(member)
            else:
                groups.setdefault(key, []).append(member)
            continue
        trailing = split_trailing_id(stem)
        if trailing:
            # Kept, in brackets, rather than dropped: two downloads of the
            # same title differ only by their ID, and dropping it would make
            # them collide. The bracket also marks the name as settled, so a
            # re-run leaves it alone.
            base, video_id = trailing
            cleaned = clean_base(strip_release_tags(strip_download_junk(base)), still=ext in STILL_EXTS)
            if cleaned:
                finalize(path, f"{cleaned} [{video_id}]", ext)
                continue
        own_size = strip_own_size(stem, path)
        parsed = parse_stem(own_size or stem, still=ext in STILL_EXTS,
                            keep_token=own_size is not None)
        if parsed.opaque:
            # Already standardized: only the extension, and characters no
            # finished name contains ("Title ｜ Part？ [id]", as yt-dlp writes).
            emit(path, _plain_characters(stem), ext)
            continue
        cleaned = clean_base(parsed.base, still=ext in STILL_EXTS)
        if not cleaned:
            continue
        member = _Member(path, stem, parsed, cleaned, ext)
        if ext == ".mov":
            movs.append(member)  # may mirror a Live Photo still; decided below
        else:
            key = (path.parent, cleaned.casefold(), (parsed.site or "").casefold(),
                   _series_kind(ext))
            groups.setdefault(key, []).append(member)

    _borrow_casing([m for ms in groups.values() for m in ms] + movs)

    for path, folder, token, ext in _shorten_tokens(randoms):
        finalize(path, f"{folder} [{token}]", ext)

    for member, final_stem in _assign(groups):
        finalize(member.path, final_stem, member.ext)

    # A .mov sharing dir+stem with a still is (likely) a Live Photo half:
    # mirror the still's rename so the pairing convention survives.
    mov_groups: Dict[Tuple, List[_Member]] = {}
    for member in movs:
        mirrored = final_stems.get((member.path.parent, member.stem))
        if mirrored is not None:
            emit(member.path, mirrored, member.ext)
        else:
            key = (member.path.parent, member.cleaned.casefold(),
                   (member.parsed.site or "").casefold(), member.ext)
            mov_groups.setdefault(key, []).append(member)
    for member, final_stem in _assign(mov_groups):
        finalize(member.path, final_stem, member.ext)

    for sidecar in sidecars:
        stem = sidecar.name[: -len(sidecar.suffix)]
        new_stem = final_stems.get((sidecar.parent, stem))
        if new_stem is not None:
            plans.append(
                Rename(sidecar, sidecar.with_name(new_stem + sidecar.suffix.lower()))
            )

    plans.extend(_companion_names(companions, {**final_stems, **video_stems}, final_names))

    return [p for p in plans if p.dst.name != p.src.name]


def plan_folder_renames(root: Path, exclude: Iterable[Path] = ()) -> List[Rename]:
    """Clean directory names with the same base rules, deepest first so
    each rename's path is unaffected by its ancestors' pending renames.
    Excluded directories (a graveyard) are neither renamed nor entered:
    renaming one would leave the next run's --graveyard pointing elsewhere."""
    excluded = frozenset(path.resolve() for path in exclude)
    dirs: List[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        # Symlinked directories are excluded for the same reason symlinked
        # files are: renaming one moves a pointer whose target may live
        # anywhere, including outside the library.
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".")
            and Path(d).suffix.lower() not in BUNDLE_EXTS
            and not (Path(dirpath) / d).is_symlink()
            and not is_excluded(Path(dirpath) / d, excluded)
            and not _is_disc(Path(dirpath) / d)
        ]
        dirs.extend(Path(dirpath) / d for d in dirnames)
    plans = []
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        name = strip_release_tags(d.name)
        if BRACKET_TAIL_RE.search(name):
            continue
        cleaned = clean_base(name)
        if cleaned and cleaned != d.name:
            plans.append(Rename(d, d.with_name(cleaned)))
    return plans


def apply_renames(
    plans: List[Rename], root: Path, dry_run: bool, marks: Optional[Marks] = None
) -> Tuple[int, int, List[Rename]]:
    """Execute the plan without ever overwriting. Returns
    (renamed, skipped, applied-in-order) — the applied list feeds the manifest.

    Renames whose target is currently occupied by another file that is itself
    about to move (e.g. closing a numbering gap) wait for that move; anything
    still blocked when no progress can be made is skipped and logged.

    `marks` are photo-slap's, told of each rename as it happens: closing a
    gap reuses names, so only the order they happened in tells whose is whose."""
    renamed = skipped = 0
    applied: List[Rename] = []
    if dry_run:
        for p in plans:
            log.info("[dry]  %s would rename -> %s", p.src.relative_to(root), p.dst.name)
        return len(plans), 0, []

    pending = list(plans)
    sources = {p.src for p in pending}
    while pending:
        deferred: List[Rename] = []
        progress = False
        # "Some other pending source lies inside p.src" is exactly "p.src is a
        # strict ancestor of a pending source", so the ancestors are collected
        # once per round and tested by lookup. Scanning every source for every
        # plan instead is quadratic: measured at ~12s for 1,600 renames and
        # extrapolating to over three hours for a 50k-file library, before a
        # single file is moved.
        source_ancestors = {
            ancestor for source in sources for ancestor in source.parents
        }
        for p in pending:
            if p.src in source_ancestors:
                deferred.append(p)
                continue
            
            occupied = p.dst.exists()
            if occupied:
                try:
                    if p.src.samefile(p.dst):
                        occupied = False  # case-only rename on APFS
                except OSError:
                    pass
            if occupied and p.dst in sources:
                deferred.append(p)  # target will move; try again next round
                continue
            if occupied:
                log.info("[skip] %s target already exists: %s", p.src.relative_to(root), p.dst.name)
                skipped += 1
                sources.discard(p.src)
                progress = True
                continue
            try:
                os.rename(p.src, p.dst)
            except OSError as exc:
                log.error("[FAIL] %s rename failed: %s", p.src.relative_to(root), exc)
                skipped += 1
            else:
                log.info("[ren]  %s -> %s", p.src.relative_to(root), p.dst.name)
                renamed += 1
                applied.append(p)
                if marks is not None:
                    marks.move(p.src, p.dst)
            sources.discard(p.src)
            progress = True
        if not progress:
            for p in deferred:
                log.info("[skip] %s target occupied: %s", p.src.relative_to(root), p.dst.name)
                skipped += 1
            break
        pending = deferred
    return renamed, skipped, applied


def write_plan(root: Path, plans: List[Rename], path: Path) -> None:
    """Serialize a rename plan for review/editing before applying."""
    path.write_text(
        json.dumps(
            {
                "root": str(root),
                "renames": [
                    {"from": str(p.src.relative_to(root)), "to": str(p.dst.relative_to(root))}
                    for p in plans
                ],
            },
            indent=1,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def load_plan(root: Path, path: Path) -> List[Rename]:
    """Load an (possibly hand-edited) plan. Every path must be relative and
    stay inside root — a plan file is user input, not trusted state."""
    data = json.loads(path.read_text(encoding="utf-8"))
    plans: List[Rename] = []
    for entry in data.get("renames", []):
        src_rel, dst_rel = Path(entry["from"]), Path(entry["to"])
        for rel in (src_rel, dst_rel):
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"plan entry escapes the library root: {rel}")
        plans.append(Rename(root / src_rel, root / dst_rel))
    return plans


def _manifest_path(root: Path) -> Path:
    return root / MANIFEST_NAME


def _write_manifest(path: Path, data: dict) -> None:
    """Replace the manifest atomically.

    This file is what makes renames reversible, so a crash or a full disk
    mid-write must not be able to truncate it — same temp-file + os.replace
    protocol the journal, transactions, and the probe cache use.
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def record_batch(root: Path, applied: List[Rename], marks_followed: bool = False) -> None:
    if not applied:
        return
    path = _manifest_path(root)
    data = {"batches": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    data.setdefault("batches", []).append({
        "time": datetime.now().isoformat(timespec="seconds"),
        "renames": [
            {"from": str(p.src.relative_to(root)), "to": str(p.dst.relative_to(root))}
            for p in applied
        ],
        # Undoing a batch whose tags never moved must not move them either:
        # they still use the old names, and are right again once it is undone.
        "marks_followed": marks_followed,
    })
    _write_manifest(path, data)


def undo_last_batch(root: Path, dry_run: bool, marks: Optional[Marks] = None) -> int:
    """Reverse the most recent rename batch. Returns count of restores."""
    path = _manifest_path(root)
    if not path.exists():
        log.info("no rename manifest at %s — nothing to undo", path)
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.error("cannot read rename manifest: %s", exc)
        return 0
    batches = data.get("batches", [])
    if not batches:
        log.info("rename manifest is empty — nothing to undo")
        return 0
    batch = batches[-1]
    log.info("undoing rename batch from %s (%d rename(s))", batch.get("time"), len(batch["renames"]))
    restored = 0
    failed = 0
    if not batch.get("marks_followed"):
        marks = None
    for entry in reversed(batch["renames"]):
        original = root / entry["from"]
        current = root / entry["to"]
        if dry_run:
            log.info("[dry]  would restore %s -> %s", entry["to"], original.name)
            restored += 1
            continue
        if not current.exists():
            log.info("[skip] %s no longer exists", entry["to"])
            continue
        occupied = original.exists()
        if occupied:
            try:
                if current.samefile(original):
                    occupied = False
            except OSError:
                pass
        if occupied:
            log.info("[skip] cannot restore %s: %s already exists", entry["to"], original.name)
            continue
        try:
            os.rename(current, original)
        except OSError as exc:
            # One unrestorable entry must not abort the rest of the batch
            # with a traceback and leave it half reversed.
            log.error("[FAIL] cannot restore %s: %s", entry["to"], exc)
            failed += 1
            continue
        log.info("[ren]  %s -> %s (restored)", entry["to"], original.name)
        if marks is not None:
            marks.move(current, original)
        restored += 1
    if not dry_run:
        if failed:
            # Keep the batch recorded so the remainder can be retried once
            # the cause is cleared; dropping it would strand those files.
            log.error(
                "%d entr(y/ies) could not be restored; keeping the batch in %s "
                "so --undo-renames can be retried",
                failed, path.name,
            )
        else:
            batches.pop()
            _write_manifest(path, data)
    return restored
