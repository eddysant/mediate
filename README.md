# mediate

Settles your media library's format disputes: a terminal app that recursively
standardizes photos and videos into compatible, space-efficient formats — and
only parts with an original after the converted file passes a strict
validation checklist. Even then it goes to the Trash, not oblivion.

**macOS only.** Stdlib-only Python (≥ 3.11); everything else is `ffmpeg`,
`cwebp`, and friends. The checks that make deleting an original safe are
Apple's — AVFoundation playback validation, `sips` for HEIC stills,
`setattrlist` for Finder's creation date, the per-volume `.Trashes` layout —
so mediate refuses to run anywhere else rather than doing the destructive
part with weaker guarantees.

[Quick start](#quick-start) · [What it converts](#what-it-converts) ·
[Options](#options) · [Renaming](#renaming) · [Config](#config-file) ·
[What it skips](#what-it-skips) · [Is it safe?](#is-it-safe) ·
[Tests](#tests)

## Quick start

```sh
brew install eddysant/tap/mediate     # installs ffmpeg + webp too
```

Or grab the single-file `mediate.pyz` from the
[latest release](https://github.com/eddysant/mediate/releases/latest), or run
straight from a checkout with `python3 -m mediate`.

```sh
mediate ~/Pictures/Library --dry-run   # see what would happen
mediate ~/Pictures/Library             # convert; originals -> Trash
```

Always start with `--dry-run`.

**A conversion that comes out larger is thrown away and the original kept.**
That is most camera JPEGs: a lossless WebP has to reproduce the JPEG's
compression noise exactly, and measured on a 4032×4032 photo that turned
2.2 MB into 6.4 MB. mediate remembers which files did not shrink, so later
runs do not encode them again. `--allow-larger` converts them anyway.

### Requirements

| | |
|---|---|
| **Required** | `ffmpeg`, `ffprobe`, `cwebp` — `brew install ffmpeg webp` |
| FFmpeg 6+ | 9+ only if animated WebPs are present |
| `avifenc` | optional, for `--output-format avif` — `brew install libavif` |
| `cjxl`, `djxl` | optional, for `--jpeg-xl` — `brew install jpeg-xl` |
| `jpegtran` | optional, recovers truncated JPEGs — `brew install jpeg-turbo` (bundled in the Homebrew formula) |
| `exiftool` | optional, improves metadata checks, Live Photo detection, and `--date-prefix` |

HEIC conversion uses `sips`, built into macOS, falling back to FFmpeg. Before
converting anything, mediate checks tool versions and runs a tiny test encode,
so missing encoders fail up front with an installation hint.

## What it converts

| Input | Output | Tool |
|---|---|---|
| JPEG / PNG / TIFF | Lossless WebP, or lossless AVIF with `--output-format avif` | `cwebp` / `avifenc` |
| JPEG with `--jpeg-xl` | JPEG XL, repacked so the original rebuilds byte for byte | `cjxl` |
| HEIC / HEIF (opt-in) | Lossless WebP / AVIF via a PNG intermediate, EXIF preserved | `sips` or `ffmpeg`, then `cwebp` / `avifenc` |
| MOV / MKV / AVI / WMV / WebM / ASF / VOB / legacy video | MP4 (h264 `-crf 22 -preset medium`, `yuv420p`; AAC at 80k per channel, 160k stereo) | `ffmpeg` |
| 10-bit / HDR (HLG, HDR10) video | MP4 (HEVC Main10 `hvc1`, `yuv420p10le`, colour and mastering metadata kept) | `ffmpeg` (`libx265`, or VideoToolbox with `--hardware`) |
| Animated GIF / animated WebP | MP4 (`faststart`, even-dimension scale filter) | `ffmpeg` |

Legacy coverage includes QuickTime, Windows Media (`.asf`, `.wmv`, `.dvr-ms`,
`.wtv`), DVD and camcorder formats (`.vob`, `.vro`, `.mod`, `.tod`, `.dv`),
RealMedia, Ogg video, MPEG transport and elementary streams, MXF, 3GPP, Flash
video, and common DivX/Xvid extensions — all through the same validation
pipeline.

> **Photos converted before v0.15.0 were not actually lossless.** A stray
> `-preset photo` after `cwebp`'s `-lossless` flag reset the parameter set and
> produced an ordinary lossy file; validation did not notice, so those
> originals were disposed of. Those `.webp` files cannot be recovered, but
> anything still in the Trash or a graveyard is the untouched original.
> Conversions are now checked for a genuine lossless stream and fail closed
> otherwise.

## Options

### Everyday

- `--dry-run` — traverse and print what would happen; nothing is written or deleted.
- `--keep-originals` — convert but never touch inputs. A non-standard `foo.mp4`
  becomes `foo.standardized.mp4`, since the original keeps its name.
- `--allow-larger` — keep a conversion even when it is larger than the
  original, for a uniform format at the cost of space. By default the larger
  output is discarded. Even with this flag the original is kept beside the
  larger output; add `--dispose-larger` to dispose of it as well. Remuxes and repairs are never size-checked: they do not
  re-encode the picture.
- `--workers N` — concurrent conversions: an integer, or `auto` (the default).
- `--log-file PATH` — default is `conversion.log` in the target directory. The
  console shows one line per file; the log adds timestamps and full converter
  stderr on failures.
- `--verbose` · `--no-config` · `--version`

### Convert more

- `--convert-heic` — convert HEIC/HEIF, skipped by default because it is
  already space-efficient, so most conversions will be discarded as larger.
- `--reencode-hevc` — convert HEVC MP4s to h264 for non-Apple compatibility,
  accepting the size increase.
- `--convert-live-photos` — convert Live Photo pairs anyway.
- `--skip-rejected` — leave out files you marked as rejects in
  [photo-slap](#with-photo-slap).
- `--output-format {webp,avif}` — photo output format. Both are lossless; AVIF
  is often *larger* than WebP for photos.
- `--jpeg-xl` — repack JPEGs as JPEG XL instead. A JPEG is already lossy, so a
  lossless WebP of one stores the same pixels at about three times the size,
  and is usually kept as the original. JPEG XL instead repacks the JPEG
  itself: 19–23% smaller on real photos, about 0.3s each, and `djxl` rebuilds
  the original JPEG *byte for byte* — mediate does exactly that, and compares,
  before disposing of anything. Other photos keep `--output-format`. Apple
  apps (Photos, Preview, Safari) open JPEG XL on macOS 14 and later.
- `--validate-existing` — fully decode already-standardized MP4s and repair any
  corruption found. Expensive, so off by default; newly converted outputs are
  always validated regardless.

### Speed

- `--encode-preset PRESET` — libx264 preset, default `medium`. On grainy
  footage `slow` measures both slower *and larger* — its psy settings spend
  bits preserving grain. `veryfast` is where quality starts to fall off.
- `--photo-effort {fast,default,max}` — photos are always lossless, so effort
  trades time against size, never quality. For WebP the default is the sweet
  spot; for AVIF `max` is a real option if size matters more than time.
- `--hardware` — use VideoToolbox. Roughly 5–7x faster, but measurably lower
  quality per byte, which is why it is opt-in. Outputs go through the same
  strict validation either way.

`--workers` barely affects video (x264 already saturates every core) but is the
only parallelism photos have. The numbers behind all of this are in
[AGENTS.md](AGENTS.md#measured-numbers).

### Accept a loss (explicit opt-ins)

- `--allow-stream-removal` — let MP4 conversion discard incompatible subtitles,
  artwork, extra video tracks, and data/attachment streams. Compatible text
  subtitles and JPEG/PNG cover streams are always preserved.
- `--allow-video-downgrade` — permit 8-bit h264 conversion of alpha,
  interlaced, variable-frame-rate, 12-bit, 4:2:2/4:4:4 or dynamic-HDR (Dolby
  Vision, HDR10+) video. Ordinary 10-bit and HLG/HDR10 sources need no flag:
  they become 10-bit HEVC with their colour signalling intact.

### Where originals go

Trash by default — the file's own volume's `.Trashes`, so a video on an
external drive is a rename rather than a full copy.

- `--graveyard DIR` — move originals to DIR, mirroring the folder structure.
  DIR may sit inside the library: mediate never converts or renames what is in it.
- `--hard-delete` — permanently delete them.

### Exit codes

`0` nothing failed · `1` a file failed validation · `2` usage error (bad
directory, missing tools).

## Renaming

Besides formats, mediate can settle *naming* disputes. `--rename` runs after
conversion, so fresh outputs are covered too; `--rename-only` skips conversion
entirely. Both respect `--dry-run`.

```sh
mediate ~/Pictures/Library --rename-only --dry-run   # preview
mediate ~/Pictures/Library --undo-renames            # regret the last batch
mediate ~/Pictures/Library --repair-marks            # photo-slap marks lost by 0.26.0 or earlier

# review-then-commit: write the plan, edit the JSON, apply it
mediate ~/Pictures/Library --rename-only --plan-file plan.json
mediate ~/Pictures/Library --apply-plan plan.json
```

**Cleanup** — underscores, dots and dashes become spaces (except a hyphen
between two letters in a name that already has spaces: `Co-Ed Confidential`
keeps it, `Tilly-Marsh-001` does not, and in a name spelled with underscores
a dash between two multi-word fields becomes ` - `:
`Demi_Moore-Margaret_Qualley-The_Substance` → `Demi Moore - Margaret Qualley - The Substance`); whitespace
collapses; casing is kept exactly as typed — nothing is capitalised or
lowercased — except small words like "of" written in Title Case after the
first word, which are lowered (`Belladonna.Of.Sadness` → `Belladonna of
Sadness`) unless they open a title after ` - ` (`Olga Kurylenko - The Assassin`). One exception, for still images only: a name typed with no
capital at all is read as a person's name and capitalised
(`venus williams 2.webp` → `Venus Williams [2].webp`, `ludwig van beethoven`
→ `Ludwig van Beethoven`). One typed capital anywhere (`iPhone pics`,
`Veteran destroys rookie`) keeps the name as typed, as does a lower-case
initialism (`e.e. cummings`) or a word mixing letters and digits (an ID,
as in `tumblr nk92gedlwl1rrq7ino1`). Videos are not capitalised on their own,
since their names are more often sentences, but a video typed with no capital
takes the casing of a still in the same folder whose name begins with the
same words — at least two of them, or the still's whole name
(`eva green (1).mp4` beside `Eva Green - Sin City.webp` → `Eva Green [1].mp4`). A series keeps the casing already on disk, so a library tidied by
an older, Title-Casing version does not split. Extensions are lowercased;
Unicode is NFC-normalized. Meaningful
punctuation is protected: initialisms keep their dots (`e.e._cummings` →
`e.e. cummings`) while a longer abbreviation is still a
separator (`Mr. Smith` → `Mr Smith`), and a name beginning `YYYY-MM-DD` keeps
the clock in its dots. Quotation marks go, straight or curly (`'Piove'` →
`Piove`); an apostrophe between two letters or digits stays (`Charlotte's Web`,
`5'11`).
A URL-encoded download name has its `+` signs turned back into spaces
(`Miami+Tv+Ppv+Events.mp4` → `Miami Tv Ppv Events.mp4`). That only applies to
a name with no spaces in which some `+` touches a letter; in a name that has
spaces, a stray `+` glued between two letters goes too. `C++`, `Disney+`, `1+1`
and `Romeo + Juliet` keep theirs.

**Numbering** — `photo (1)` → `photo [1]`, `Wren Tally - 2` → `Wren Tally [2]`,
`Tilly-Marsh-001` → `Tilly Marsh [1]`, `16_CF3-1` → `16 CF3 [1]`. `Copy of X` markers join the numbering.
A series of two or more compacts to start at 1 with gaps closed, and zero-pads
once it reaches double digits so lexical order matches numeric order. A file
that is alone in its series keeps its own number (`Events-5` → `Events [5]`):
with no gap to close, renumbering it would only lose the number. Series are per
directory + base name + site + extension, except that all still formats count as
one: a set of which some photos stayed `.jpg` and others became `.webp` is
numbered straight through. The same picture kept in two formats shares its number. A parenthesised year is not
numbering — `The Matrix (1999).mp4` keeps it. A counter in front of the title moves to the
end: `Elena Di Cioccio (48) - 'Piove' (2022).mp4` → `Elena di Cioccio - Piove (2022) [48].mp4`
(a year there stays put). Google Photos' `_Original` suffix is dropped
(`IMG_1234_Original.jpg` → `IMG_1234.jpg`); beside the edited `IMG_1234.jpg`
it becomes `IMG_1234 [1].jpg` instead, so neither is overwritten. A pixiv download's artwork and page (`98393712_p0`) is
kept whole, like a camera name. An image host's size label goes too
(`262303.xx_large.webp` → `262303.webp`): `x_large`/`xx_small` anywhere at the
end, a bare `.large`/`.medium`/`.small`/`.thumb` only right after a number, so
`Living.Large` keeps its word. WordPress's `-scaled` goes as well
(`Marisa-Papen-36-scaled.webp` → `Marisa Papen [36].webp`). A tumblr revision marker between the ID and the size
does not hide the size (`tumblr_<id>_r1_1280_Original.webp` → `tumblr <id> r1.webp`). A web cache's
eight-character hex hash after a dot goes as well (`tharja p (4)_Original.958f336e.webp`
→ `Tharja P [4].webp`), as does an MD5/SHA one, and so does the extension of
the file a conversion was made from (`beach day.jpg.webp` → `Beach Day.webp`,
`CD8B3329.JPG.<md5>.webp` → `<folder> [CD8B3329].webp`, its random name
handled like any other); `.20240910` and `.deadbeef` are not hashes, and only
media extensions count, so `holiday.photo` keeps its ending. Compressor and retina suffixes go
(`-min`, `-optimized`, `_compressed`, `@2x`; `5-min` keeps its minutes), as do
youtube-dl format codes (`-f137`), frame rates on a resolution (`4K60`,
`1080p60`) and `[SPOILER]`. Twitter's `photo.jpg_large`/`.jpg_orig` gets its real
extension back (and is converted on the next run), an Instagram/Facebook
download (`<id>_<id>_<id>_n.jpg`) takes its folder's name like any random
name, and a URL-encoded name is decoded (`Jane%20beach%20day.jpg` →
`Jane beach day.jpg`). Windows copies join the series like Finder's:
`X - Copy (2)`, `Copy (2) of X` and `X (1) (1)`. gfycat/redgifs-style IDs — two adjectives and an animal
run together, as in `legalobedienttadpole` or `DarkVioletInfamousTiger` — are
removed: from inside a name it simply goes (`Jane Doe beach
darkvioletinfamoustiger.mp4` → `Jane Doe beach.mp4`), and a file named only
that takes its folder's name and joins its numbered series. It is recognised by
a list of animal names, needs 15+ letters with at least 8 before the animal, so
`hummingbird` and `grasshopper` stay words. A repeated duplicate marker
left in front of the counter goes (`Clip-1 (1)-005` → `Clip [5]`). Nor, on a video, is a
spaced dash before a number of three or more digits without padding:
`eva green - 300.mp4` is the film *300* (`Show - 01` and `Events-300` still
count).

Still images get three more rules, because photos come in numbered sets and
films do not: a bare space- or underscore-number counts
(`rosie huntington whiteley 2.webp` → `Rosie Huntington Whiteley [2].webp`,
`Mascha_035.webp` → `Mascha [35].webp`, `sasha grey playboy 2009 10.webp` →
`Sasha Grey Playboy 2009 [10].webp`, or after a dash,
`…-october-2011-1.webp` → `… October 2011 [1].webp` — a number after a year
counts, though not the month and day of a date (`2023-01`, `2023-01-05`) — while `Terminator 2.mp4` and camera
names like `IMG_1234` are left alone),
digits glued to a word count (`pam34.webp` → `pam [34].webp`; `iPhone12` and
all-caps codes like `ABC123` are not split), and a set number before the
counter joins the tag (`pamela anderson - 123 (1).webp` and
`madonna (10) 1.webp` → `pamela anderson [123 01].webp`, `madonna [10 1].webp`;
`outside-994_98.webp` → `Outside [994 98].webp`). An image host's size suffix after
an ID is dropped (`tumblr_nk92gedlwl1rrq7ino1_1280.webp` →
`tumblr nk92gedlwl1rrq7ino1.webp`), while `Mascha_500` stays photo 500. More
generally, a trailing number that equals the file's own width or height is
the size it was saved at, and goes, for photos and videos alike: the
header (or ffprobe, for video) is read only when a name ends in such a
number.
Years are never read as either number. A stray `~` at the end of a name is
dropped.

**Download leftovers** go: the tool's name in front (`reddit_`, `RDT_`,
`snaptik_`, `ssstik_`, `snapinsta_`, `snapsave_`) or a saved address (`https___`), Reddit's
image ID (`jane-doe-v0-ab1cd2ef3gh4a` → `Jane Doe`), a TikTok or Twitter post
number at the end (`@jane_beach_7123456789012345678.mp4` → `@jane beach.mp4`;
with a counter after it the number stays, since it holds one post's pictures
together), and closing hashtags (`Jane Doe #beach #fyp` → `Jane Doe`; a single
one stays unless it is `#fyp`, `#viral` and the like, as in `Support #MeToo`).
HTML entities are decoded (`Jane &amp; Mary` → `Jane & Mary`), "fancy" letters
become plain ones (`𝓙𝓪𝓷𝓮` → `Jane`), the wide symbols yt-dlp writes for
forbidden characters are resolved (`Jane ｜ Beach？` → `Jane - Beach`, but not in a
Japanese, Chinese or Korean name, where they are ordinary punctuation), upscaler
suffixes dropped (`_enhanced`, `_topaz_upscaled`), and a counter that gives
its total counts (`photo-3-of-12` → `photo [3]`; `Part 1 of 2` stays `Part 1`,
and an unbracketed `7 of 9` is left to Star Trek).

**Extensions** — `.jfif` and `.jpe` are JPEGs: they are converted like any
other, and written as `.jpg` when renamed. A file with no extension, or with a URL's leftovers on it
(`beach.jpg!d`, `beach.jpg?w=1024`, `beach.jpg:large`), gets the one its
contents call for, and is converted on the next run. Unfinished downloads
(`.crdownload`, `.part`, `.aria2`, …) are never touched, only listed at the end
of a run, and neither is a file aria2 is still writing (`clip.mp4` beside
`clip.mp4.aria2`).

**Release tags** are stripped: encode groups in brackets
(`(DVDRip 720x480p x265 HEVC)`, `(Dual Audio)`, `[1080p]`) along with an
encoder name glued on after them, everything from the first source or codec
marker in a scene name (`Movie.Name.2019.1080p.BluRay.x264-YTS.LT` →
`Movie Name 2019`), together with the language, `WEB` and `REPACK`/`PROPER`
labels just before that marker (`Date.Mig.Noegen.S03E06.DANISH.720p.WEB.H264-BALLIN`
→ `Date Mig Noegen S03E06`; with no marker, `Charlotte's Web` keeps its web), `xxx` scene tags (`Title - xXx.KTR.ss` → `Title`), and
resolutions, frame rates and bitrates (`30fps`, `8000kbps`), dimensions (`1920x1080`, `1920 x 1080`, `1920×1080`, and
`1920-1080` when both are standard frame sizes, so `1999-2005` stays) and labels
like `720p`, `1080HD`, platform names (`Patreon`, `OnlyFans`, `Fansly`,
`ManyVids` — as a web address they stay a site tag), `4K`, `HD`, `Eng Sub`, `NSFW`, `18+` wherever they stand. An
episode number left behind becomes the tag:
`La Blue Girl - 01 (DVDRip 720x480p x265 HEVC AC3x2 2.0x2)(Dual Audio)sxales.mp4`
→ `La Blue Girl [1].mp4`. In a scene name the release date is written out:
`Site.23.05.01.Title.XXX.1080p` → `Site 2023-05-01 Title`. Elsewhere such a
triple stays as it is, since it could be day first.

**Volumes** keep their number in the name: `Saga Vol-1` → `Saga Vol 1`,
`Saga Volume (2)` → `Saga Volume 2`, likewise `Book` and `Part`
(`fantasy-8-part-4-960x540` → `fantasy 8 part 4`).

**Websites** move into the tag, without `www.` and with any brackets of their own
(`[Site.com] Jane Doe` → `Jane Doe [Site.com]`), including unusual endings like `.xxx`,
`.porn` or country codes (`hot scene - brazzers.xxx-3` →
`hot scene [brazzers.xxx 3]`). Endings that are ordinary words (`.to`,
`.live`, `.photo`) are not treated as sites, or dotted names would be: `Nova-Quinn-Example.com-4` →
`Nova Quinn [Example.com 4]`. A site forms its own series, so
`…Example.com-4` and `…Example.com-7` together become `[Example.com 1]` and
`[Example.com 2]`.

**Video-site IDs** trailing a readable name go into brackets:
`nhac thoa than cuc hay-u9kbMXCkgyg.mp4` → `nhac thoa than cuc hay [u9kbMXCkgyg].mp4`.
They are kept rather than dropped, because two downloads of one title often
differ only by their ID. Words that merely add up to eleven characters
(`Beach_1080p`, `Beach_01_HQ`, `01-May-2023`) are not IDs. A token written twice is kept once
(`Bluesky video #3ltc5rczrk22x 3ltc5rczrk22x` → `Bluesky video [3ltc5rczrk22x]`).
An ID that *opens* a name is dropped
(`EPORNER.COM - BgIJOG366Cz Your dolls (1080)` → `Your dolls [EPORNER.COM]`);
a name that then matches another's is numbered, never overwritten. A bare
video height in brackets, `(1080)`, is treated as a resolution, not a counter.
A short scrambled token is dropped too, along with a `(5)` that only repeats
the counter: `web cam Bamboo_Swetie (5) q3NUmJOI-5` → `web cam Bamboo Swetie [5]`.

**Meaningless names** take their folder's name — GUIDs and random tokens alike:
`Nova/ue73up.jpg` → `Nova [ue73up].jpg`. A long token is cut to 12 characters
(`Folder/15bf4a6e135d…fc685_watermarked.mp4` → `Folder [15bf4a6e135d].mp4`),
lengthened only where two in one folder would otherwise match. Noise such as
`watermarked` is dropped first.

**Left verbatim** — everything inside a disc's `VIDEO_TS` or `BDMV` folder, camera
counters (`IMG_1234`, `_MG_1234`, `DSC_0001`, `PXL_…`) and screenshot, screen
recording and WhatsApp names, where the dots and digits are data. Names already
carrying an unrecognized `[…]` tag are left alone too, which is what makes
re-runs idempotent.

**Options** — `--rename-folders` cleans directory names with the same rules;
`--date-prefix` prepends the capture date (`2019-06-01 Misty Vale [01].webp`).

**Safety** — a rename never overwrites, symlinks are skipped, names are
trimmed to the filesystem's 255-byte limit with the numbering tag kept intact,
and Live Photo halves, `.aae`/`.xmp` sidecars, subtitles (`.srt`, `.en.srt`,
`.vtt`, `.ass`, …) and metadata files (`.info.json`, `.nfo`, `.description`)
follow their media file so pairings survive. Every applied batch is recorded in `.mediate-renames.json`
at the library root, and `--undo-renames` reverses the most recent batch,
repeatable batch by batch.

### With photo-slap

[photo-slap](https://github.com/eddysant/photo-slap-modern) keeps your
favorites, tags, star ratings and keep/reject marks in a hidden
`.photo-slap.json`, by file name. mediate updates it as it goes, so they follow
every rename, folder rename, `--undo-renames` and conversion. If a conversion
keeps the original, both files get the marks.

Quit photo-slap first. While it is open it would write the old names back, so
mediate stops (exit code 2) if the library has any marks. If you open it during
a run, files you have marked are skipped and picked up next time.

`--skip-rejected` leaves files you marked as rejects unconverted, so no time
goes into pictures you are about to delete. The run says how many there were,
and `conversion.log` lists them. They are still renamed with the others, since
they are part of the same numbered series. Put the flag in the
[config file](#config-file) to have it on every run.

Renames and conversions made by mediate 0.26.0 or earlier did not update the
marks. `--repair-marks` puts them back, going by `conversion.log`:

```bash
mediate ~/Pictures/Library --repair-marks --dry-run   # look first
mediate ~/Pictures/Library --repair-marks
```

- Run it before anything else, and before photo-slap's cleanup of missing
  files. It relies on when the marks were last saved.
- Run it on the folder you ran mediate on, or one above it.
- A mark that could belong to more than one file is listed with `[?]` and left
  where it is, for you to check. This only happens if photo-slap saved marks
  after mediate renamed the files.
- In that case also look over numbered series you had deleted pictures from. If
  mediate never saw a deleted picture, its marks can't be told from those of
  the file that took its number.
- The old marks are kept beside the new ones, in the hidden
  `.photo-slap.json.before-repair-…`.

## Config file

Default flags live in `~/.config/mediate/config` (or `$MEDIATE_CONFIG`), one
flag per line, `#` comments:

```
# my defaults
--convert-heic
--workers 4
```

They are prepended to every invocation. `--no-config` ignores the file for one
run.

## What it skips

**Already standardized** — static `.webp`, static `.avif`, `.jxl`, static GIFs, hidden
files and directories, and MP4s that are already h264/8-bit 4:2:0/AAC.

**Would get bigger** — HEVC MP4s play natively on Apple devices and are
smaller than h264, so re-encoding only grows the file (`--reencode-hevc` to
force). HEIC/HEIF likewise (`--convert-heic`).

**Would break a pairing** — a `.mov` and same-named still whose Apple
`ContentIdentifier` matches are a Live Photo. Converting either half breaks the
pairing in Apple Photos, so both are left alone (`--convert-live-photos`).

**Would lose content** — videos whose MP4 conversion would discard
styled/bitmap subtitles, incompatible attachments, extra video angles, data
streams, or stream groups such as an LCEVC enhancement layer. Simple text
subtitles and JPEG/PNG covers are kept automatically; `--allow-stream-removal`
opts into dropping the rest.

**Would lose picture semantics** — video that would silently lose alpha,
interlacing, variable frame rate, more than 10 bits, 4:2:2/4:4:4 chroma or
dynamic HDR metadata in the encode. `--allow-video-downgrade` is the explicit
opt-in. 10-bit and HLG/HDR10 video is not in this group: it is encoded as HEVC
Main10, which keeps the depth, transfer function and static HDR metadata.

**Application bundles** — `*.photoslibrary`, `*.app`, `*.fcpbundle` and friends
are never traversed. Converting files inside an Apple Photos library would
corrupt it, so **this cannot be overridden**.

## Is it safe?

That is the whole point of the tool, so: an original is disposed of **only**
after its replacement passes every one of these.

1. The converter exited `0` and wrote a file larger than 0 bytes.
2. **(Videos)** A full decode — `ffmpeg -v error -i out.mp4 -f null -` — exits
   `0` *and* prints nothing. FFmpeg reports many corruptions on stderr while
   still exiting 0, so silence is required.
3. **(Videos)** AVFoundation, the playback stack behind Quick Look, reports the
   MP4 as playable. An FFmpeg-readable file that Apple rejects is discarded.
4. **(Videos)** The MP4 is faststart and declares the `mp42` brand — both
   requested by the command, and here confirmed to have reached the file.
5. **(Photos) The output really is lossless** — a WebP must contain a `VP8L`
   stream, an AVIF an identity colour matrix. This is what catches an encoder
   that stops honouring `-lossless`, which happened silently before v0.15.0.
   A JPEG XL must rebuild the original JPEG byte for byte, which proves its
   metadata and colour profile survived too.
6. **Metadata survived** — the EXIF capture date, and any ICC colour profile
   the source carried. A dropped Display P3 profile shifts every colour and
   breaks nothing visibly.
7. **Streams survived** — duration within 1s/2%, plus every audio track's
   language, title, dispositions, channel layout, sample rate and A/V offset,
   and chapters, rotation, colour, aspect ratio, field order, frame rate,
   subtitles, artwork and HDR side data.

On any failure the partial output is removed, the original is untouched, and
the reason is logged.

Around that checklist:

- **Nothing is written under its final name until it is proven.** Conversions
  go to a hidden temp file and enter a durable two-phase replacement only after
  validation. On startup, an interrupted transaction either restores the
  original or finishes a proven installation.
- **Ctrl-C is safe.** It terminates active FFmpeg children, removes partial
  outputs, records queued work in `.mediate-run.json`, and prioritizes
  unfinished files next run.
- **The filesystem is checked first** — readable regular file, no symlink or
  hard-link ambiguity, writable output directory, and enough free space
  (reserved per filesystem so concurrent workers cannot all spend the same
  bytes). Device, inode, size and mtime are rechecked before disposal, so a
  moving source is never replaced.
- **Output names never collide.** Two inputs mapping to one output (`a.jpg` and
  `a.png` both becoming `a.webp`) are given distinct names before any worker
  starts.
- **Dates are preserved** — modification time and Finder's creation date, so
  both EXIF-based and Finder-based sorting keep working.
- **Damaged sources are handled, not guessed at.** Truncated JPEGs are rebuilt
  with `jpegtran -copy all` and retried; truncated videos keep the damaged
  original and report the salvageable duration; containers that understate
  their own length — concatenated DVD VOBs — are measured by decoding before a
  correct conversion is rejected.

The reasoning behind each of these, and the bugs that produced them, is in
[AGENTS.md](AGENTS.md).

## Good to know

- **Progress.** Interactive terminals show one live bar per concurrent encode,
  with media time, percent, speed and ETA. Redirected logs get 10% updates and
  a heartbeat at least once a minute.
- **Caching.** ffprobe results are cached in `~/Library/Caches/mediate`, keyed
  by filesystem identity, so a re-run over a large library does not re-probe
  everything. Expensive decode results carry a content fingerprint too.
- **Sidecars.** `.aae`/`.xmp` files describe their original, so they travel
  with it when it is disposed of.
- **Failures are isolated** — one file's unexpected error is recorded as that
  file's failure and does not stop the rest of the run.
- **Known limit.** `.tif` inputs whose EXIF matters will fail the metadata
  check and stay untouched, by design: cwebp cannot carry TIFF metadata.

## Tests

```sh
python3 -m unittest discover tests
```

Alongside the pure-Python tests, the suite generates real media to cover
ASF/VOB, surround and multi-track audio, chapters, subtitle and artwork
preservation, rotation, high-bit-depth blocking, corrupt packets, and missing
MP4 indexes. Those run automatically when `ffmpeg`, `ffprobe` and `libx264` are
available and skip cleanly otherwise.
