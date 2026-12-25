# mediate — Architecture Notes

User-facing documentation is in [README.md](README.md); this file is the
implementation record — why each decision is the way it is, and which bug
taught it.

macOS-only, stdlib-only Python (≥3.11) CLI by Misty Vale, built with AI assistance. Recursively
standardizes a media library: photos → lossless WebP (`cwebp`), videos and
GIF/WebP animations → h264/yuv420p/AAC MP4 (`ffmpeg`). Originals are disposed
of (Trash by
default) **only** after a strict validation checklist. No Python dependencies —
everything is subprocess calls to `cwebp`/`ffmpeg`/`ffprobe` (+ `sips` on macOS).

## Module map (`mediate/`)

| Module | Role |
|---|---|
| `cli.py` | argparse, dual logging (console + `conversion.log`), `recover_pending_transactions`/`run_rename_shortcuts`/`build_options`/`plan_jobs`/`summarize_run` around a ThreadPoolExecutor, exit codes |
| `scanner.py` | `os.walk` traversal → `MediaJob(path, kind)`; kind ∈ photo/heic/gif/webp/video/mp4; Live Photo pairing helper; `find_partial_downloads` for the closing list |
| `probe.py` | codec/remux classification, durations, and decode-health checks, all through `probecache` |
| `probecache.py` | the cache itself: identity-keyed (+ sampled fingerprint) JSON memo under the user cache dir, plus the one `ffprobe -of json` call |
| `inventory.py` | the normalized inventory of all streams, stream groups, chapters, track identity, rotation, colour, artwork — and the pure queries over it that the safety policy is built from |
| `converters.py` | the pipeline: temp-file protocol, `classify_job()` (every probe-based skip, no filesystem writes) + `process_job()`, `Outcome`/`Options`/`Plan` |
| `ffmpegcmd.py` | pure inventory→argv construction: explicit stream mapping, per-track metadata, encoder/preset selection (`--encode-preset`, `--hardware`), `-c copy` remuxing for compatible containers, the rotation display-matrix finalizer |
| `photo.py` | the still-image pipeline: cwebp/avifenc encode, HEIC→PNG decode, jpegtran/sips rescues, exiftool metadata repair |
| `proc.py` | the shared `run(argv)` seam — argv lists, captured text, debug-logged; separate so photo and video can both use it without a cycle |
| `validators.py` | the format-agnostic checklist: exit code, existence, size, full-decode health, `verify_mp4_layout` (faststart + mp42 brand), Apple playback — plus the photo checks: capture date, `verify_webp_is_lossless` (RIFF chunks), `verify_avif_is_lossless` (colr/nclx), `verify_photo_color_profile` (ICC) |
| `videoverify.py` | what a converted video must still prove about its source: `verify_video_streams` dispatches lazily to named per-concern checks (audio tracks, subtitles, artwork, chapters, video format) over the duration/stream-identity normalizers |
| `progress.py` | concurrent FFmpeg progress plus cooperative cancellation and child termination |
| `safety.py` | source snapshots, link/readability policy, output writability and aggregate per-filesystem free-space reservations |
| `journal.py` | atomic `.mediate-run.json` state and interrupted-job prioritization |
| `transaction.py` | durable two-phase validated-output replacement plus startup rollback/completion recovery |
| `capabilities.py` | FFmpeg/cwebp/cjxl version, encoder/demuxer, progress, rotation, smoke-encode, and ffprobe JSON preflight |
| `disposal.py` | serializable Trash (the file's own volume's `.Trashes`, else `~/.Trash`) / graveyard / hard-delete policy; `_same_volume` is a seam so tests can exercise the external-drive branch |
| `macmeta.py` | ctypes `setattrlist(2)` to copy the original's birthtime (Finder "date created") onto outputs |
| `exiftool.py` | pool of up to 4 persistent `exiftool -stay_open` daemons behind `run_exiftool(args)` (assigned via `threading.local` so a slot dies with its thread, atexit-stopped, one-shot fallback); all exiftool queries go through it |
| `photoslap.py` | rewrites the paths in photo-slap's `.photo-slap.json` after every rename, undo, conversion and recovery; refuses to start on a marked library while that app is open |
| `markrepair.py` | `--repair-marks`: replays `conversion.log` and the rename manifest over marks that 0.26.0 or earlier left under old names |
| `renamer.py` | `--rename`/`--rename-only` phase: stem parsing (paren/bracket/dash numbers, copy markers, `[site N]` tags, websites), cleanup (casing kept as typed), per-(dir, base, site, ext) series renumbering compacted to 1 with gap-closing and zero-padding, GUID/random-token→folder-name, `--date-prefix`, `--rename-folders`, manifest + `--undo-renames`, never-overwrite apply loop |

## The safety pipeline (order matters)

`process_job` in `converters.py`:

1. Probe-based skips (standard/HEVC mp4, static gif, HEIC without `--convert-heic`).
1a. Before altering a video, inventory every stream, stream group, and chapter. All audio
    tracks (including commentary) are mapped; chapters, rotation, and colour
    are preserved. Compatible text subtitles and cover streams are mapped;
    incompatible streams cause a safety skip unless `--allow-stream-removal`.
    HDR/high-bit-depth (including SMPTE 2094-50), LCEVC, alpha, interlaced,
    and unusual/VFR video is blocked
    before an 8-bit encode unless `--allow-video-downgrade`.
1b. For non-MP4 video containers (MOV/MKV/etc): probe streams via
    `video_stream_status()`. If streams are already h264/yuv420p + AAC, set
    the remux flag so `_build_remux_command()` (`-c copy`) is used instead of
    the full re-encode. HEVC streams in non-MP4 containers are skipped
    (same as HEVC MP4s) unless `--reencode-hevc`.
2. Convert into a **hidden temp name** (`.stem.<rand8>.part.ext`) in the same
   directory — never the final name, so a crash can't leave a half-written file
   looking finished.
3. Validate (`validators.py`). Failure → delete temp, keep original, log stderr.
4. Metadata verification: a photo output must actually be lossless (WebP
   VP8L; AVIF identity matrix in full range), must keep its EXIF
   `DateTimeOriginal`, and must keep any ICC profile the source carried.
   Every MP4 output must be faststart and mp42-branded.
   Videos must keep duration within 1s/2%, every audio track's duration/language/
   title/commentary/dispositions/channel layout/sample rate/profile/A-V offset,
   chapters and timings, rotation, compatible subtitle/art streams, and advanced
   picture metadata. This is what stops cwebp's silent TIFF metadata drop and FFmpeg's
   default “best stream” selection from quietly losing an alternate track.
5. Size guard (after validation, before disposal): a re-encode that is not
   smaller is discarded and the original kept, unless `--allow-larger`.
6. Write a durable local transaction manifest, atomically stage the original,
   atomically install the validated output, and restore timestamps. A crash
   before installation rolls back on startup; a crash after a proven install
   finishes the recorded disposal policy.
7. Dispose of the staged original and its sidecars using the serializable
   Trash/graveyard/hard-delete policy, then remove the manifest.

## Gotchas / hard-won details

- **Output-name collisions are resolved before the pool starts** (`cli.py`):
  `a.jpg` + `a.png` both map to `a.webp`; with concurrent workers both would
  pass the `final.exists()` pre-check and the second rename would clobber the
  first *after both originals were disposed*. `intended_output()` claims names
  planning-time; later duplicates become SKIPPED outcomes. The claim **must**
  be computed with the run's `--output-format`: a claimed name is stored on
  the job and used verbatim as the final path, so claiming with the wrong
  extension both mis-names the output and stops real collisions being seen.
  `tests/test_cli_main.py` guards this for both formats.
- **A promise in the argv is not a property of the file** — the lesson the
  lossless bug taught, now applied to the rest of them. Three more checks
  compare the output against what the command claimed, each cheap enough to
  run on every file: `verify_mp4_layout` walks top-level ISOBMFF boxes **by
  seeking** (never reading `mdat`, so a 4 GB file costs the same as a 40 KB
  one) to require `moov` before `mdat` and an `mp42` brand, both asserted by
  all three mp4-producing commands and previously unverified;
  `verify_photo_color_profile` requires an ICC profile the source carried to
  survive, since a dropped Display P3 profile shifts colour and leaves
  nothing else to notice; and `verify_avif_is_lossless` reads the
  `colr`/`nclx` box. Mutation-confirmed: dropping `+faststart` fails 6 of the
  7 end-to-end tests, `-metadata none` fails the ICC test, and removing
  `--lossless` from avifenc fails the AVIF test.
- **The AVIF lossless check proves a *necessary* condition, not a
  sufficient one** — and that asymmetry with WebP is deliberate. WebP says
  `VP8L` or it does not. "Lossless AVIF" is a conjunction spread across the
  AV1 sequence header, of which the cheaply readable part is the
  `colr`/`nclx` box's matrix coefficients: measured on real avifenc output,
  `--lossless` wrote identity (0) and the same source at `-q 60` wrote 6
  (BT.601). So it catches an encoder that quietly stopped honouring
  `--lossless` — the failure that actually happened on the WebP side — but
  not a hypothetical identity-matrix encode with a lossy quantizer. A
  missing `colr` box **fails closed**: being unable to confirm the promise
  that justifies deleting the original is not a reason to delete it. The
  byte scan stops at `mdat` so it cannot read a matrix out of pixel noise,
  which has its own test.
- **ICC checks pass on "cannot tell", lossless checks do not.** A photo
  whose format neither ExifTool nor the byte sniff can read returns None
  from `_has_icc_profile`, and the check passes: guessing "absent" would
  fail every conversion of an unfamiliar format over a profile that was
  never there. The lossless checks take the opposite line, because there the
  unverifiable claim *is* the justification for disposal.
- **`cwebp -preset` RESETS every parameter it follows — including
  `-lossless`** (`ffmpegcmd.py`). The photo command was
  `cwebp -lossless -metadata all -preset photo`, and that trailing preset
  silently turned the whole encode *lossy*: measured on a PNG source, the
  decoded output differed from the source at 31 dB PSNR (23,834 bytes
  against 120,902 for the real lossless encode). Nothing caught it —
  `verify_photo_metadata` only compares capture dates, so the file passed
  validation and the original was disposed of. The tool's headline promise
  was not being kept for any photo. The fix is to drop `-preset` entirely
  (it only tunes *lossy* parameters, so before `-lossless` it is merely
  inert) and, more importantly, to stop trusting the argument list:
  `verify_webp_is_lossless` walks the output's RIFF chunks and requires
  `VP8L`, failing closed on `VP8 ` or anything unrecognizable. Two tests
  guard it from different directions — a command test asserting `-preset`
  never appears, and an end-to-end test that decodes a converted PNG and
  requires `psnr_avg:inf` against the original. Both were confirmed to fail
  when the old argument order is reinstated. `avifenc --lossless --jobs all`
  has no equivalent hazard and was verified lossless by decode, so the AVIF
  path has no structural check; that asymmetry is deliberate, since proving
  an AVIF lossless would mean parsing AV1 OBUs.
- **Still-encoder effort was measured too, and the default stays**
  (`ffmpegcmd.py`): on 3024x4032 lossless stills, cwebp's `fast` (`-z 3`)
  was ~28% quicker for ~3% larger, and `max` (`-z 9`) was 4.3x slower for
  ~1% smaller — and on grain it came out *larger*. avifenc's scale runs the
  other way (`--speed` falls as effort rises), which is why `--photo-effort`
  names levels (`fast`/`default`/`max`) instead of passing a number through
  to two encoders. Also measured: `cwebp -mt` makes no difference whatsoever
  to a lossless encode, so per-file threading is not a lever — the worker
  pool is, which is why `_resolve_workers` leaves photo-only runs uncapped
  while capping video.
- **HEIC pipeline must use a PNG intermediate** (`_decode_heic` in
  `photo.py`): `sips → PNG → cwebp`, falling back to FFmpeg's mov/mp4
  demuxer (HEIC is ISOBMFF carrying HEVC — there is no separate "heic"
  demuxer to look for) when sips is missing or chokes on a particular
  file. Both preserve the EXIF block; anything a
  decoder drops is restored by `_repair_photo_metadata`. Because the mov
  demuxer exposes *every* auxiliary image as a stream, the largest-area
  stream is mapped explicitly and the decoded PNG's IHDR dimensions are
  checked against it — otherwise a thumbnail or depth map would silently
  replace the photo, which nothing downstream would catch. sips copies EXIF into PNG and cwebp extracts it; with a
  TIFF intermediate cwebp prints "EXIF extraction from TIFF is unsupported" and
  silently drops all metadata (the bug that shaped this design). cwebp can't
  read HEIC at all (HEVC-compressed stills, patent-encumbered).
- **Bundle guard is deliberately non-overridable** (`scanner.py`): directories
  with `.photoslibrary`/`.app`/`.fcpbundle`-style suffixes are pruned from
  `os.walk`. `Photos Library.photoslibrary` is *not* hidden — without this,
  pointing mediate at `~/Pictures` would convert/delete Apple Photos' masters.
- **Live Photo protection covers both halves** (`find_live_photo_companions` +
  `cli.py`): same-stem `.mov`/still files are candidates, but matching Apple
  `ContentIdentifier` metadata is required when ExifTool is available.
  Converting *either* verified half breaks the pairing, so both are skipped
  unless `--convert-live-photos`. Without ExifTool, naming remains the
  conservative fallback.
- **HEVC MP4s are skipped by default**: re-encoding HEVC→h264 at crf 18 *grows*
  the file (verified 7.6 KB → 11.3 KB on a test clip) and Apple plays HEVC
  natively. `--reencode-hevc` opts into the size hit for non-Apple targets.
- **A container's declared duration can be a lie** (`verify_video_duration`):
  concatenated MPEG program streams — how a ripped DVD's `VTS_01_N.VOB`
  parts are normally joined — restart their timestamps at each join, so
  ffprobe reports only the final segment (3.9s for a 10s file) and packet
  spans are fooled identically. Only a decode is reliable, so
  `decoded_duration()` is consulted **only** when validation would otherwise
  fail *and* the output is longer than the source claims: a conversion cannot
  invent content, but a container can understate itself. A short output is
  still genuine truncation and fails on the cheap comparison without paying
  for a decode. The same measurement settles per-audio-track durations.
- **A rescue must use the tolerance of the check it overrides**
  (`_durations_agree`): whole-file durations allow 1s
  (`FILE_DURATION_FLOOR`), a single audio track 0.25s
  (`TRACK_DURATION_FLOOR`). The understated-container rescue ran through the
  file-level floor, so a track failing the 0.25s check by 0.5s was rejected
  and then silently readmitted. Both callers now pass the floor explicitly.
- **Every failure after the original is staged is rolled back before it
  is reported** (`commit`/`_install_and_dispose`): only a failed disposer
  used to roll back. A failed install, timestamp or manifest write left the
  original hidden in `.mediate-txn-*` while the user was told "original
  kept" — and past the install, the next run's recovery disposed of it.
  After disposal the opposite rule holds: rolling back would delete the
  only remaining copy, so bookkeeping failures there are left to recovery.
  Crash-simulating tests raise `RuntimeError` from the checkpoint, which is
  deliberately *not* caught, so they still leave state for recovery.
- **A salvage never installs over its source** (`process_job`): an MP4's
  output is its own name, and the move to `.repaired.mp4` used to happen
  only for `--keep-originals`. A salvage is known only after validation and
  promises to keep the damaged original, so it installs beside it instead.
  FFmpeg reports truncation for Matroska but not for a cut-off MP4, so the
  test uses WebM data under an `.mp4` name.
- **APFS is case-insensitive, `Path` is not**: `IMG_1.MP4` with
  `with_suffix(".mp4")` named the source itself, so `exists()` called the
  name taken and the output got a GUID suffix (`intended_output` now keeps a
  case-variant extension). Likewise `A.png`/`a.jpg` both claim one
  `a.webp`, so output claims and `unique_output_path` compare case-folded.
- **A graveyard inside the library is excluded from every walk**
  (`iter_media`, `plan_renames`, `plan_folder_renames`): its contents are
  backups, and scanning them converted and disposed of them on the next run.
- **A cross-volume move copies to a hidden name first** (`disposal._move`):
  `shutil.move` copied straight to the final name, so an interrupted copy
  left a truncated file looking like the backup. Only `EXDEV` falls back to
  copying; any other rename error is raised rather than retried as a copy.
- **The journal never fails a job** (`RunJournal._write_locked`): its last
  write runs after the job committed, so an `OSError` there reported a
  finished conversion as FAILED. It only explains and reorders runs.
- **The not-smaller filter must look up the kind the verdict was stored
  under**: a `.gif` becomes a static photo only inside `classify_job`, so a
  static GIF's verdict is under the photo settings.
- **A transaction without a disposal policy is refused, not completed**
  (`prepare`): the only way to finish one is to delete the original outright,
  which is never what a missing policy should mean. `recover_transactions`
  already refused the same state; `prepare` now fails before anything is
  staged, and `commit` rolls back rather than deleting.
- **Validation requires empty stderr, not just exit 0**, on the video integrity
  pass — ffmpeg reports many corruptions on stderr while still exiting 0.
- **Container signalling is exempt from removal risks** (`probe.py`):
  `dvd_nav_packet` (every ripped DVD VOB), `epg`, and `scte_35` are data
  streams describing seek points/menus or broadcast splicing. They exist only
  inside their source container, have no MP4 representation, and carry no
  content — so, like the MOV chapter carrier, they are not counted as
  removable. Counting them made *every* VOB need `--allow-stream-removal`,
  which would then also have permitted discarding real subtitles. DVD bitmap
  subtitles (`dvd_subtitle`) still block: MP4 cannot carry VOBSUB, so that
  loss is real and stays opt-in.
- **Disposal tests must never touch the real Trash** (`test_disposal.py`):
  every test redirects `HOME` into a temp dir, because
  `Path.home()` reads `HOME` and an unpatched run would move fixtures into
  the developer's own `~/.Trash`. Trash is the *default* mode, so this is the
  path an ordinary invocation takes.
- **Stream-inventory failures fail closed**: a video is skipped because it is
  unsafe to alter without knowing what it contains. Narrow codec/GIF probes
  still fail open into conversion/validation where no destructive stream
  selection can occur before the full video preflight.
- **Capability probes called from workers must be locked**:
  `ffmpeg_heic_support()` runs inside `classify_job`, so eight workers
  reaching their first HEIC together would each spawn both ffmpeg listings to
  compute one boolean. It locks like `_ffprobe_supports_stream_groups()`.
- **Animated WebP is FFmpeg 9 capability-gated**: the scanner reads only the
  VP8X feature byte, so static WebPs remain ignored. Animation conversion is
  attempted only when FFmpeg exposes the native `webp_anim` demuxer; alpha and
  ICC/EXIF/XMP loss require the existing explicit downgrade/removal flags.
- **Completed MP4s are filtered before the candidate count** (`cli.py`) and
  their probe cache is saved even when that leaves no work. A single worker
  exception becomes one FAILED outcome instead of aborting result collection;
  together these prevent repeat runs from appearing to discover missed files.
- **Legacy container coverage is intentionally extension-based but probe-safe**:
  ASF/VOB/QuickTime/RealMedia/Ogg/DVD/camcorder/MPEG stream formats enter the
  same ffprobe preflight. A recognized extension with no video stream is safely
  skipped rather than treated as convertible media.
- **Rotation survives encoding via two passes**: `-noautorotate` prevents pixel
  rotation; after the encode, a quick `-c copy` pass with `-display_rotation`
  writes the display matrix. The validator compares normalized angles.
- All subprocess commands are **argv lists** (no shell), with `-nostdin` on
  every ffmpeg call (it grabs the TTY otherwise) and `-y` (safe: temp names are
  unique and pre-checked).
- Trash on macOS prefers the file's own volume's `.Trashes/<uid>` — moving a
  huge video to home `~/.Trash` from an external drive would be a full copy.
  Note: terminal processes can't *list* `~/.Trash` (TCC), but renames into it work.
- `setattrlist` is the only stable macOS API for setting `ATTR_CMN_CRTIME`;
  also, setting mtime older than birthtime implicitly lowers birthtime, so the
  utime→set_birthtime order matters less than it looks — but keep it anyway.
- **exiftool arguments never carry a newline into the daemon**
  (`exiftool.py`): `-@ -` is strictly one argument per line, so a path
  containing `\n` (legal on APFS) would split into two exiftool arguments —
  and `_repair_photo_metadata` passes `-overwrite_original`. Such calls fall
  back to a one-shot argv invocation, where the OS passes each argument
  intact. The daemon also *checks* its pipes instead of asserting them:
  `python -O` strips `assert`, and the resulting `AttributeError` is not what
  callers catch.
- **Unnumbered same-base files join the series** (`_assign`): "a b", "a_b"
  and "a-b" all clean to "A B" and would target one path, where the
  never-overwrite loop skips all but one — indistinguishable from the tool
  doing nothing. Extras are numbered instead. The member already carrying the
  final name keeps it, so an already-standardized library does not churn.
- **The ancestor check in `apply_renames` must stay a set lookup**: the
  condition is "p.src is a strict ancestor of a pending source", so the
  ancestors are collected once per round. Scanning every source per plan is
  quadratic — measured at 12s for 1,600 renames, extrapolating past three
  hours for a 50k library before a single file moves.
- **The rename manifest is written atomically** (`_write_manifest`): it is
  the only record that makes renames reversible. `undo_last_batch` also
  survives a single unrestorable entry, and keeps the batch recorded when
  any entry failed so the remainder can be retried.
- **The renamer skips symlinks** — both files (`_walk_files`) and
  directories (`plan_folder_renames`, which walks separately and needs its
  own check), matching the converter's refusal of symlinked media. Renaming
  a link moves a pointer whose target may live anywhere, and a broken link
  would be quietly tidied.
- **Every `sips` call still needs a `shutil.which` guard**, even now that
  mediate is macOS-only: `_run` raises `FileNotFoundError` when it is
  absent, which `process_job` reports as "converter not found: sips" —
  blaming a tool the user never asked for and discarding the real cwebp
  diagnostic. Both call sites (the GIF decode fallback in `_convert_photo`
  and `_decode_heic`) check it. The platform half of that condition is gone;
  the presence half is what the guard was actually for.
- **macOS-only is enforced in exactly one place** (`require_macos` in
  `cli.py`), and it runs *after* `parse_args` so `--version` and `--help`
  still answer anywhere — packaging and the release job both read `--version`
  from a build that is not on a Mac. Before that ordering was fixed the
  guard broke the release workflow's own verification step. There used to be
  eleven platform branches across eight modules (freedesktop Trash, XDG
  cache dir, a Windows Recycle Bin refusal, `macmeta` no-op, an Apple
  playback skip); they are gone, because the destructive path was running
  with weaker guarantees on platforms nothing tested.
- **Names are trimmed to 255 bytes** (`fit_within_name_max`): the filesystem
  limit is bytes, not characters, so trimming happens on the encoded form
  without splitting a character. The trailing `[N]` tag and any
  `--date-prefix` are preserved and the descriptive middle is shortened —
  dropping the tag would collapse two long series members onto one name.
- **Invisible formatting is stripped, joiners are not** (`INVISIBLE_RE`):
  zero-width space, LTR/RTL marks, directional overrides, word joiner and BOM
  are scrape residue. U+200C/U+200D are deliberately excluded — they join
  visible glyphs in Indic scripts and emoji, so stripping them would split a
  family emoji into three people.
- **Renamer gap-closing needs the deferred-apply loop** (`apply_renames`):
  `[2]→[1], [3]→[2]` — the second rename's target is occupied until the first
  happens. Renames whose target is another pending rename's source wait a
  round; anything still blocked when a full round makes no progress is skipped
  (never overwritten). `samefile()` distinguishes a real collision from a
  case-only rename on case-insensitive APFS (`exists()` lies there).
- **Meaningful punctuation is protected before word cleanup** (`clean_base`):
  a dot after a *single* letter is an initialism (`R.E.M.`, `e.e.`) and is
  kept — but only when another initial follows or the word ends there, since
  in a dotted scene name `A.Girl.Thing` the `A.` is the word "a" — — a dot after a longer run stays a separator, so
  `Mr. Smith` still flattens. A stem starting `YYYY-MM-DD` additionally keeps
  digit-dot-digit (a clock), but is *not* exempted from the rest of the
  word cleanup around the timestamp. Both protections work by
  sentinel substitution around the existing `[_.]+` pass.
- **Casing is kept exactly as typed** (`clean_base`): Title Casing every
  word was wrong for names that are sentences ("Veteran destroys rookie…"),
  and sentence case was tried next and was wrong too — the owner's verdict
  was "unless it's a name it should be kept as is", and no rule can tell a
  name from a word. So nothing is capitalised: not the first word, not a
  `Vol`/`Part` label, not an initialism. The one correction is a small
  word in Title Case after the first word (`Belladonna.Of.Sadness`), lowered
  because that capital is mechanical; `OF` in capitals and a leading `The`
  are left alone. The exception is a **still image whose name has no
  capital at all** (`clean_base(still=True)`): photo sets are named after
  people (`venus williams 2`), and the owner wants those capitalised, while
  a name with no capital typed carries no casing to keep. Each word is
  capitalised except `SMALL_WORDS` after the first (`Ludwig van Beethoven`).
  One typed capital anywhere, a lower-case initialism (`e.e. cummings`),
  or a word mixing letters and digits (an ID: `tumblr nk92gedlwl1rrq7ino1`
  came out `Tumblr …` beside an `EXD`-carrying twin left as `tumblr …`)
  keeps the name as typed; videos never get it, since their names are the
  sentences the as-typed rule was made for. Because the old rule Title Cased whole libraries, `_assign` makes every member of a
  series take the casing of a member already in standard form; otherwise a
  new `misty vale (3)` would land as `misty vale [3]` beside `Misty Vale [1]`.
- **A video borrows casing only from a still beside it** (`_borrow_casing`):
  videos are never capitalised by rule, because their names are sentences,
  but `eva green (1).mp4` next to `Eva Green - Sin City.webp` is the same
  person, and the folder has already shown how the name is written. Only
  the shared leading words take the still's casing, and only when at least
  two of them have letters or they are the still's whole name — one common
  first word (`eva moon` beside `Eva Sun`) is not evidence. It runs before
  `_assign`, so a lowercase series member on disk stops counting as
  settled instead of forcing the old casing back.
- **A spaced dash before a 3+ digit unpadded number is a video title**
  (`_titled_number`): `eva green - 300` was numbered `[4]` in a series of
  `(1)`–`(3)`, losing the film. Counters are small or padded
  (`La Blue Girl - 01`), and the unspaced `Events-300` still counts. Stills
  keep the old reading, since `- 150` there is photo 150.
- **Underscored fields joined by dashes are separated by " - "**
  (`_dash_fields`): `Demi_Moore-Margaret_Qualley-The_Substance-2024` uses
  underscores for spaces and dashes between fields, and flattening both to
  spaces ran the people and the title together. Only a dash between two
  fields that each contain an underscore qualifies, letter on both sides, so
  `Anne-Marie_Photos` and `The_Substance-2024` still flatten. A small word
  right after ` - ` keeps its capital (`- The Substance`): it opens a title,
  so the `Belladonna.Of.Sadness` lowering does not apply there. The same
  name had `-1 (1)-005`: a number written twice (`1 (1)`) before the
  counter is an old duplicate marker and goes; a different pair
  (`2 (1)`) stays, and the tidy-up collapses the `- -` a dropped `1080HD`
  leaves.
- **Google Photos' `_Original` goes first and alone** (`ORIGINAL_TAIL_RE`,
  top of `strip_release_tags`): it is stripped before `original` is taken,
  so a name with nothing else to remove skips the dot tidy-up that would
  break `e.e. cummings`. Underscore only — `The Original` is a title — and
  it may sit before a `(N)`. Beside its edited twin the two clean to one
  name, and the ordinary same-base rule numbers the extra rather than
  letting one overwrite the other.
- **A pixiv `<id>_p<page>` is a camera-style name, not a video ID**
  (`PROTECTED_RE`, `PIXIV_RE`): `98393712_p0` is exactly 11 characters, so
  `_drop_leading_id` read it as a YouTube ID and dropped it — a folder of
  `<id>_p0_Original.webp` became an `Original [N]` series with every
  artwork ID gone. It is now protected verbatim like `IMG_1234`, and never
  dropped as a leading ID.
- **Image-host size labels** (`SIZE_LABEL_RE`, beside `_Original` at the
  top of `strip_release_tags`): `262303.xx_large` came out `262303 Xx
  Large`. The `x`/`xx` forms never mean anything else and go after any
  separator; bare `large`/`medium`/`small`/`thumb` are ordinary words, so
  they go only directly after a digit, where a title word would not sit.
  WordPress's `-scaled` (its mark on an upload it shrank) goes too, but only
  glued on by `-`/`.`/`_`: spaced, "Scaled" is a word.
  Two orderings hid a size until 0.25.5: `SIZE_SUFFIX_RE` wanted the size
  straight after the ID, but tumblr puts a revision (`_r1`) between them;
  and `strip_own_size` runs on the raw stem, before `strip_release_tags`,
  so `_1280_Original` never ended in its number. It now strips
  `_Original` itself first. Everything hosts glue on is peeled by one helper,
  `_strip_host_suffixes`, outermost first — a cache hash (`.958f336e`,
  `HASH_TAIL_RE`: exactly 8 hex with a letter and a digit), `_Original`,
  then a size label — and both `strip_release_tags` and `strip_own_size`
  call it, so the two can never disagree about what the name ends in. It
  loops until nothing changes, because they stack in any order
  (`x.jpg.958f336e_Original` needs `_Original`, then the hash, then the
  `.jpg`). `INNER_EXT_RE` — a media extension left inside the name by an
  earlier conversion or download — is built from `RENAME_EXTS`, so only
  extensions this tool handles count and `Mr.Smith` keeps its word; hashes
  also cover MD5/SHA-1/SHA-256 lengths.
- **gfycat-style word IDs are found by their animal** (`GFY_ANIMALS`,
  `is_word_id`): `legalobedienttadpole` is adjective+adjective+animal, and
  adjectives are an open set, so the closed list — the animal — is the
  signal. 15+ letters with 8+ before the animal keeps real words
  (`hummingbird`, `parkinglotcat`, `bighippopotamus`) out. Inside a name the
  token is dropped (`_drop_word_ids`, right after `strip_release_tags`);
  a name that is nothing else becomes its folder's name as a *dup* member,
  so `_assign` numbers it after the real series (a plain member would keep
  an unnumbered slot beside `[1]`, `[2]`), and a lone one is just the folder
  name. An animal missing from the list means the ID survives — add it.
- **Platform names are dropped like quality labels** (`RELEASE_DROP_RE`):
  `Patreon`, `OnlyFans`/`Only Fans`, `Fansly`, `ManyVids` say where a file
  was posted, not what it is. Not when followed by `.tld`: the word drop
  would leave a bare `.com` behind, and as an address the site rule already
  owns it.
- **Quotes go, apostrophes stay** (`QUOTE_RE` in `clean_base`): a quote
  mark is removed unless it sits between two letters or digits, which keeps
  `Charlotte's`, `don’t`, `90's` and `5'11` (a letter-only right side was
  tried first and turned the height into `511`). A possessive at a word's
  end (`Jones'`) is the cost. **A counter before ` - Title` moves to the
  end** (`MID_COUNTER_RE`), consulted only when nothing at the end counted:
  `Name (48) - 'Piove' (2022)` ends in a year, so the trailing patterns
  find nothing, and the `(48)` was left mid-name. A year in that slot stays.
- **A dash-counter after a year counts on a still** (`NUM_YEAR_DASH_RE`):
  `…-october-2011-1` was left as `October 2011-1`, because a dash-number
  needs a non-digit before the dash — the rule that keeps `2023-01-05` a
  date. The year must follow a word, and a zero-padded `-01`…`-09` after it
  is a month (`Party 2023-01`), so dates survive; videos are unchanged,
  like the space form (`playboy 2009 10`) it mirrors.
- **A sweep of common download junk** (0.25.5, from a probe of 27 typical
  names): Windows' copies — `X - Copy (2)` (the `(2)` is taken as the
  counter first, so `COPY_WORD_TAIL_RE` then strips the leftover word and
  marks a dup), `Copy (2) of X` (`COPY_OF_RE`), and `X (1) (1)`, which the
  still set rule had read as set 1 photo 1: a paren set before a paren
  counter is a copy of a copy, while `x - 123 (1)` and `x (10) 1` stay
  sets. Twitter's `.jpg_large`/`.jpg_orig` (`TWITTER_EXT_RE`) were skipped
  by both phases as unknown extensions; the renamer restores the real one,
  and since renaming runs after conversion, the next run converts it.
  Instagram's `<id>_<id>_<id>_n` goes the gfycat way (folder name, dup).
  `%XX` escapes decode only in a name with no spaces, like `+`, and only
  if the bytes are UTF-8. `-min` needs a letter before it (`5-min` is
  minutes) and `-f137` is lower-case three digits (`Ferrari-F430`). Left
  alone on purpose: `-edited`/`(edited)` (they say which copy is the edit),
  Telegram's `photo_<date>_<time>`, emoji.
- **An eleven-character ID is judged by its pieces** (`_looks_like_id`):
  `Beach_1080p`, `doe-150x150`, `Beach_01_HQ` and `01-May-2023` are eleven
  characters with enough letter/digit flips, so they were bracketed as
  YouTube IDs. A token with `_` or `-` in it is refused when every piece is
  an ordinary word, number or word+number, or any piece is a release label.
  CamelCase counts as words when each later part has three letters
  (`BeachDay-02`). Measured on 200,000 random IDs, that rejects 0.7% of real
  ones, which then simply stay in the name unbracketed.
- **Companion files follow the rename but are never disposed of**
  (`COMPANION_EXTS`, `_companion_names`): subtitles and yt-dlp/gallery-dl
  metadata were left under the old name, so players lost them. Kept apart
  from `SIDECAR_EXTS` because those go to the Trash with a converted
  original, and a subtitle must not. The match is the *longest* media stem or
  full file name, and what follows it must be a language or subtitle flag
  (`COMPANION_TAIL_RE`): `Show.S01E02.srt` is not `Show.mp4`'s. The video
  wins over a thumbnail with the same stem. For this, every rename goes through
  `emit()`, so random-token and trailing-ID names are covered as well.
- **Stills are one series across formats** (`_series_kind`): the size guard
  leaves some JPEGs beside new WebPs, and separate numbering made two
  photos `[2]`. One picture in two formats must then share a number, and
  the name alone cannot prove it, because libraries numbered the old way
  hold unrelated `x [2].jpg` and `x [2].webp`. A numbered pair therefore
  also needs the same mtime, which every conversion copies (0.01s
  tolerance: `os.utime` is given floats). An unnumbered pair needs only the name,
  or `IMG_1234.heic` + `.jpg` would be renumbered. Two files with the same
  *output* extension (`a.jfif`, `a.jpg`) never share.
- **`xxx` is a site's ending after one label only** (`_is_domain_ending`):
  `Jane.Doe.XXX-KTR` was read as a domain, giving
  `KTR [Site.23.05.01.Jane.Doe.XXX]`. More than one dotted label (`www.`
  aside), or a resolution as the label, makes it a scene tag.
- **aria2 writes to the final name** (`is_downloading`): unlike `.part` files
  the incomplete file looks finished, so both walks skip a file with an
  `.aria2` sibling. Renaming it would also strand the control file.
- **Disc folders are not walked by the renamer** (`DISC_DIRS`): players find
  `VIDEO_TS/VTS_01_1.VOB` by that exact path. Conversion still reads VOBs.
- **Stand-in characters go even from finished names**: yt-dlp's default
  `Title ｜ Part？ [id]` ends in a tag, which makes it opaque, so
  `_plain_characters` runs there as well. It is safe to, being idempotent and
  touching nothing this tool writes. Skipped in CJK names.
- **Post captions are cleaned for files only** (`strip_download_junk`, apart
  from `strip_release_tags`): folder names go through the latter, and
  `reddit_pics` was named by a person. A post number followed by a counter
  (`<id> - 01`) stays, because dropping it would interleave the pictures of
  several posts in one series. 17 digits is a timestamp, so only 18-19 count.
  `Topaz` is dropped only next to `upscaled`/`enhanced`: it is a surname too.
- **A missing or mangled extension is read from the contents**
  (`_recover_ext`): only when there is no suffix at all or a media extension
  followed by `!?&@:`, so an ordinary run opens no extra files, and an expired
  link saved as `page.jpg?w=1` stays put because it is HTML. A 40-hex name with no
  extension is skipped: that is how an iPhone backup stores its files. A
  *recognised* but wrong extension (WebP bytes in a `.jpg`) is not checked.
  `.jfif`/`.jpe` are in `JPEG_EXTS` (`scanner.py`), which every JPEG-only
  branch now shares.
- **Scene dates are spelled out only beside scene evidence**
  (`SCENE_DATE_RE`): a cut or a resolution. Scene names are year-first;
  `Jane.01.05.23` on its own may be day-first, and guessing would write a
  wrong date into the name.
- **What one run writes, the next must not strip** (`RerunTests`): a second
  run read `[Brazzers.xxx]` as a release group and `tumblr <id>` as a name
  with a junk token, and dropped both. `_is_release_group` now honours
  `_is_domain_ending`, and the token after `tumblr` is kept. An ID left by
  another host's size suffix is still dropped on the second run.
- **A dashed frame size is dropped only from a list** (`RELEASE_DROP_RE`):
  `1920-1080` is a resolution, but a dashed number pair is far more often a
  year range, so only standard widths against standard heights qualify,
  either orientation.
- **"+" is a space only in a URL-encoded name** (`_plus_as_space`):
  browser downloads arrive as `Miami+Tv+Ppv+Events.mp4`, and the cleanup
  used to keep every `+`. A literal `+` is real in `C++`, `Disney+`, `1+1`
  and `Romeo + Juliet`, so the rule is narrow: the name has no whitespace
  (once it has spaces, its `+` was typed on purpose), some `+` touches a
  letter (so pure arithmetic stays), and only a single `+` between two
  non-space characters goes — then digits included, since `04+08+17` is a
  date whose spaces were encoded too. `SITE_RE` also accepts `+` as a
  separator, or `clip+example.com` would never surface its site.
  One widening: in a name that *does* have spaces, a single `+` glued
  between two letters (`Veteran+destroys rookie`) is still a stray
  separator and goes; spaced, doubled and trailing ones stay.
- **A parenthesised 1900–2099 number is a year, not a counter** (`parse_stem`):
  `The Matrix (1999)` used to become `The Matrix [1]`, destroying the year.
  Only `(N)` is exempted — `[1999]` stays a tag and dash-numbers are
  unaffected — so ordinary `photo (1)` duplicates still fold.
- **Release tags are stripped before numbering is parsed**
  (`strip_release_tags`, run at the top of `parse_stem` and on folder
  names): otherwise `La Blue Girl - 01 (DVDRip … x265 HEVC)(Dual Audio)sxales`
  hides its episode number behind the group and only gets its dots turned
  to spaces. Three token classes, because they need different handling: a
  source/codec marker (`BluRay`, `x264`, `HEVC`, `xxx`) *cuts* the rest of
  the name, since scene names put the title first; a resolution or
  subtitle/audio label is *dropped* in place, since it can sit mid-title;
  audio/encode details (`AAC`, `FLACx2`, `10bit`) only count inside a
  bracketed group. A marker at the very start is dropped instead of cut at,
  so the name never empties. After a cut, scene labels left at the end
  (`RELEASE_TAIL_RE`: a language, bare `WEB`, `REPACK`/`PROPER`, as in
  `S03E06.DANISH.720p.WEB.H264`) are peeled off too — only then, because
  those words are ordinary in titles (`Charlotte's Web`, `The Danish
  Girl`), and a cut is the evidence that the name is a scene name. The tidy-up that collapses the leftover dots
  runs **only when something was removed** — run unconditionally it turned
  `e.e. cummings` into `e.e cummings` and broke the initialism rule.
- **A trailing video-site ID is bracketed, not dropped**
  (`split_trailing_id`): downloaders append YouTube's 11-character ID
  (`Keep Cool 7onH1yCeTak`, `hay-u9kbMXCkgyg`). Dropping it would collide
  two downloads of the same title, so it becomes `[id]`, which also makes
  the name opaque and stable on re-runs. An 11-character token only counts
  if it has a letter and switches letter/digit or case at least twice, so
  `Masterpiece`, `Episode2023` and an 11-digit number stay words. A
  token written twice at the end (`#3ltc5rczrk22x 3ltc5rczrk22x`,
  `REPEATED_TOKEN_RE`) is bracketed once whatever its length — repeated,
  it is plainly the file's ID — but needs a digit, so `bye bye` stays. A
  *leading* ID (`_drop_leading_id`, after the site is pulled out) is
  dropped instead: names that then coincide group into one series and are
  numbered, so nothing is overwritten. `(1080)` and the other standard
  heights in brackets count as a release group (`BARE_HEIGHT_RE`); before,
  a site name plus `(1080)` produced `[EPORNER.COM 1080]`.
  A shorter scrambled token at the end (`_drop_trailing_token`, e.g.
  `q3NUmJOI`) is dropped once the counter is off: it needs a digit and at
  least three case switches among its letters, or — all one case — 8+
  characters alternating letters/digits three times (`3rn56xm0q6od1`).
  `iPhone12`, `r51com` and `S01E02` survive, and episode codes
  (`S01E02E03`, `EPISODE_RE`) are exempt however much they churn. A trailing `(N)` equal to the
  counter is then a repeat and goes; a different one (`Events (3)-10`)
  stays.
- **Random tokens are cut to 12 characters** (`_shorten_tokens`): a 64-hex
  hash in brackets identified a file no better than its first dozen and made
  the name unreadable. GUIDs lose their hyphens first. Where two tokens in
  one folder share those 12, *just those* are lengthened to the first
  character that differs (compared case-folded, for APFS) rather than
  numbered, since numbering would throw away the part that tells them apart.
  The random check runs on the name *after* `strip_release_tags`, which
  drops `watermark(ed)`, or `<hash>_watermarked` would not read as random.
- **Website endings are a curated list** (`SITE_TLDS`), widened to `.xxx`,
  `.porn`, country codes and the like. "Any 2–6 letters" would read every
  dotted name (`Movie.Name`, `holiday.photo`) as a site, so endings that
  are everyday words stay out. `.xxx` also collides with the `xxx` scene
  cut: `_is_domain_ending` exempts it when it reads as a domain (after
  `label.`, followed by the end or a separator), so `brazzers.xxx` is a
  site while `Title.XXX.1080p` and `Title - xXx.KTR` are still cut.
- **"Vol"/"Volume"/"Book"/"Part" before a number makes it part of the title**
  (`VOLUME_WORD_RE`): `Saga Vol-1` was `Saga Vol [1]`, a duplicate counter.
  The label keeps the casing it was typed in (`part-4` → `part 4`).
  The check is on the word directly before the dash/paren number, so
  `Saga Vol 1 (2)` still reads the `(2)` as a counter.
- **A hyphen is kept only in a name that already has spaces**: once
  numbering is stripped, `Anne-Marie` is structurally identical to
  `Tilly-Marsh`, and in a space-less name dash-as-separator is the common
  case — keeping them would turn `Tilly-Marsh-001` into `Tilly-Marsh [1]`.
  But a name with spaces used spaces as its separators, so a hyphen glued
  between two letters there was typed as one (`Co-Ed Confidential - s4e10`
  is left alone). Same reasoning as the `+` rule; letter–digit dashes
  (`Saga Vol-1`) still split.
- **Renamer protected patterns run on the number-stripped base**: `IMG_1234
  (1).JPG` still gets `(1)→[1]` and `.jpg`, but the `IMG_1234` stem is
  verbatim. `PROTECTED_RE` must allow multi-group counters
  (`PXL_20230101_123456`). Word cleanup replaces dots, so timestamped names
  (Screenshot/WhatsApp) are in `NO_CLEAN_RE` — their dots are times.
- **Live Photo `.mov`s mirror their still's rename** rather than renumbering
  in their own series; otherwise diverging gap-closes would break the
  dir+stem pairing the converter's Live Photo guard relies on. With
  `--date-prefix` the mirror/sidecar map must store the *prefixed* stem
  (`finalize()` returns what it actually emitted) or the pair diverges.
  When ExifTool is installed, only stem-pairs with equal, non-empty
  `ContentIdentifier`s are protected; missing or different identifiers mean
  the files are not a verified Live Photo pair.
- **Renamer parse-order matters**: recognized tags (`[N]`, `[site N]`,
  `[site]`) parse first; any *other* trailing `[…]` marks the name opaque
  (already standardized, e.g. a GUID tag) and only the extension case is
  touched — that's what makes re-runs idempotent. Dash-numbers require a
  non-digit before the dash (`Tilly-Marsh-001` numbers, `2023-01-05` does
  not) — except after a letter-and-digit code (`NUM_DASH_CODE_RE`:
  `16_CF3-1` → `16 CF3 [1]`), where the word before the dash has a letter,
  so a pure digit run (`2023-01`, `IMG_1234`, `Terminator 2`) never counts; a bare space-number (`Terminator 2`) is not numbering
  except on a still image (`STILL_EXTS`, `parse_stem(still=True)`), where
  photo sets are named `rosie 2`, `Mascha_035` or `playboy 2009 10` (a
  year is the one number the counter may follow; `2023 01 05` stays a date) (underscore too, but
  never on a `PROTECTED_RE`/`NO_CLEAN_RE` name such as `IMG_1234`). Stills also split glued digits
  (`NUM_GLUED_RE`, `pam34` — letters lower or capitalised only, so
  `iPhone12`/`ABC123` stay, and protected camera names are skipped) and read
  a number before the counter as a set (`SET_LABEL_RE`: `x - 123 (1)`,
  `x (10) 1` → `[123 01]`, `[10 1]`; and `SET_PAIR_RE`, `x-994_98` →
  `[994 98]`). An image host's size suffix after an ID
  (`SIZE_SUFFIX_RE`, `tumblr_<id>_1280`) is dropped and the ID is then
  kept — `_drop_trailing_token` would otherwise read it as junk, though it
  is the only thing naming the file. The ID requirement (10+ characters
  with letters and digits) is what keeps `Mascha_500` a counter.
  The stronger evidence is the file itself (`strip_own_size`): a trailing
  3–4 digit number equal to its width or height goes, whatever the name
  before it. `_image_dimensions` reads PNG/GIF/JPEG/WebP headers directly
  (no decode, no subprocess); video falls back to one ffprobe. The read
  happens only for names ending in such a number, so a 50k-file plan does
  not open 50k files. The ID left before it is kept, as with the list rule. The set rides in the site slot of the
  tag, which is why `TAG_RE` reads it back and re-runs are stable; a
  parenthesised year is never a set. `SITE_RE`
  domain labels deliberately exclude dashes — in filenames a dash is a
  separator, not part of a hyphenated domain.
- **Padding tracks the current series size** — width is the digit count of
  the largest number, so a series shrinking below 10 unpads on the next run
  and one passing 99 widens to 3. A flat width of 2 put `[100]` lexically
  between `[09]` and `[10]`, which is the one thing padding exists to
  prevent. A series of two or more compacts to start at 1; **a series of
  one keeps its own number** (`_assign`). Compacting a lone `Events-5` to
  `[1]` closed no gap and kept no order — it just threw the number away,
  and on a batch of downloads those numbers are the only record of which
  file was which. It is stable on re-runs (`[5]` parses back to 5), and
  a plain twin (`Events.mp4` beside `Events-5.mp4`) still makes a series
  of two numbered as before.
- **photo-slap's marks are moved in the order the renames happened**
  (`Marks.move`, called from inside `apply_renames`): favorites, tags,
  ratings and keep/reject live in `.photo-slap.json`, keyed by path relative
  to its folder. Closing a gap reuses names (`[3]→[2]`), so a before/after
  table is not enough. A mark already stored under the *new* name belonged to
  a file that has since gone, and is dropped even when the arriving file has
  none of its own, or a deleted picture's five stars land on its neighbour.
  A change of case only is the exception: that is the same file.
  - Sidecars **above** the root count too: `~/Pictures` opened in photo-slap
    holds the marks for `mediate ~/Pictures/2023`. Those keys pass through the
    root's own name, so it is read from the disk (`_name_on_disk`), because
    `~/pictures` opens the same folder and `resolve()` keeps the typed case.
  - A sidecar *inside* a renamed folder moves with it and its keys, relative
    to itself, still hold.
  - photo-slap holds the marks in memory and writes the whole file back, so a
    run on a marked library is refused while it is open (`pgrep -x`, which its
    helper processes do not match). Conversions re-read the file every time
    instead of holding it for hours, and a marked file whose turn comes with
    the app open is skipped. An app opened *during* one file's encode is the
    gap that is left.
  - The transaction calls `on_replaced` after disposal and **before** its
    manifest goes, so a crash there is finished by recovery. Recovery cannot
    know whether the marks had moved already, so it never drops any.
  - `marks_followed` in the rename manifest: a batch from before this existed
    left the marks under the old names, which undoing it makes right again, so
    undo must not touch them.
  - A sidecar that is not version 1, or does not parse, is left byte for byte.
    Unknown fields are written back. A failed write is an error in the log and
    never a failed rename or conversion.
- **`--skip-rejected` drops rejects before anything is probed, but a Live
  Photo still sees them** (`PhotoSlapLibrary.rejected`):
  taken off the job list, a rejected still would leave its `.mov` looking
  unpaired and it would be converted, so `plan_jobs` gets them as `left_out`
  for the pairing check alone. Where two sidecars disagree the shallower one
  decides, as in photo-slap's `mergeSidecars`. Renaming ignores the flag: a
  reject holds a number in its series until it is deleted.
- **`--repair-marks` trusts a mark by the date it was saved** (`markrepair.py`).
  `conversion.log` is append-only and has named every rename, undo and
  conversion in the same words since 0.3.0, so **the wording of `[ren]`,
  `[ok]` and `[fix]` lines is now a file format**; the tests write those lines
  out literally to catch a change. What was logged after the sidecar's mtime
  certainly happened to the marked file and is replayed, reused names
  included. Before it, a name is followed only if one file ever had it: a mark
  under a reused name may be a leftover or may be new, and is reported.
  - It therefore runs before crash recovery, which can rewrite the sidecar and
    lose that date, and its backup is copied with the date so that a repair
    still works if it is put back.
  - An earlier owner that has since been deleted counts as doubt, not as
    absent. Leaving it out would call the other owner certain.
  - File order in a log beats its timestamps, which go back in autumn and on
    flights west. Comparing them with the mtime can still be off by that much.
  - A settled rename can never claim a mark. The repair keeps the marks of
    files that are gone, and a second run once gave those to other files that
    had used the same names.
  - The manifest supplies what a log cannot: deleted logs, target folders of
    hand-edited plans, and `marks_followed`, which clears 0.27.0's renames of
    doubt.
  - A name taken twice without being given up in between had an owner that
    was deleted, which is doubt as well. A picture deleted before mediate ever
    logged its name leaves no such trace: if photo-slap saved after another
    file got that name, the old marks look like that file's own. Nothing
    recorded tells them apart.
  - Two different ratings that lead to one file are both kept, under their own
    names. The only marks that leave the file are those whose name is another
    file's now, and the backup has them.
  - A folder's own rename says nothing about a file that had already left the
    name. Counting it raised a false doubt for every file a `--rename-folders`
    run had renamed.
  - `[marks] repaired` in the log settles everything before it, so a reused
    name is reported once. That is not the same as `marks_followed`: marks an
    earlier repair left to the user must not be removed by the next one.
  - Written against a fuzzer that ran the real renamer over random histories of
    renames, conversions, deletions, undos and saves, which found most of the
    rules above. Over the last 7,800 of them, half with nothing saved after the
    runs, the only unreported marks on a wrong picture were of the kind
    nothing recorded can tell apart.
- **Rename manifest**: every applied batch (files then folders, in execution
  order) is appended to `.mediate-renames.json` at the root; undo replays it
  reversed, so folder renames undo before the files inside them. Folder
  plans are applied only after all file renames resolved — file plan paths
  are computed against pre-rename folder names.
- **The encode preset default was measured, not assumed** (`ffmpegcmd.py`):
  it was `-preset slow` until benchmarked on an M2. On grainy 1080p, `slow`
  took 207s for a 532 MB file; `medium` took 76s for 524 MB — 2.7x faster
  *and smaller*, because `slow`'s psy settings spend bits preserving grain
  at crf 18. SSIM against the source was 0.9471 vs 0.9448; on clean footage
  the gap was 0.000005. The default is now `medium` (x264's own default),
  overridable with `--encode-preset`. Two things that are *not* levers:
  worker count (8 workers 133s vs 1 worker 150s for the same eight files —
  x264 already saturates the cores, so the pool does almost nothing for
  video) and the post-encode validation decode (0.8s against a 16.7s
  encode). crf was 18 until AV1/VP9 WebMs came out 3-5x their source
  size; re-measured on 60s segments, crf 22 is ~35% smaller than 18 for
  SSIM 0.9943 → 0.9903 (640x480) and 0.9931 → 0.9862 (1080p), so the default
  is now 22. The size-guard verdict key carries the crf, so a "not smaller"
  verdict from an old default is not trusted.
- **`--hardware` must rewrite the chroma siting VideoToolbox drops**
  (`_hardware_metadata_args`): `h264_videotoolbox` silently ignores
  `-chroma_sample_location`, so the output VUI loses the source's siting and
  the strict validator correctly rejected *every* source that declared it
  ("chroma_location changed: source left, output None"). The fix is the
  `h264_metadata` bitstream filter in the same encode pass, which patches
  the VUI without touching a pixel (verified SSIM 1.000000) — not a
  relaxed validator. Hardware is opt-in because its quality per byte is
  genuinely lower: at a matched file size its SSIM was 0.925 vs libx264's
  0.933, and reaching libx264's quality (q=90) grew a 977 MB source to
  1.2 GB. `-q:v 75` is the size-matched setting; `-crf` is not supported by
  that encoder at all, so the two encoders' argument lists cannot be shared.
- **10-bit and HDR go to HEVC Main10, not to a skip** (`hevc10_preserves`,
  `Plan.hevc10`): a 10-bit or HLG/PQ source used to need
  `--allow-video-downgrade` and an 8-bit h264 encode. HEVC Main10 in an
  `hvc1` MP4 keeps depth, transfer, primaries and static HDR10 side data
  (mastering display, content light level), and is what Apple plays for HDR.
  Eligibility is narrow on purpose: ≤10-bit 4:2:0, and the only advanced
  features are depth and HDR. Dynamic metadata (Dolby Vision, HDR10+,
  2094-x), 12-bit, 4:2:2/4:4:4, alpha, interlacing and VFR keep the old
  skip — FFmpeg's encoders do not regenerate per-frame metadata, so the
  encode would only be rejected by validation. `_verify_video_format`
  requires hevc/yuv420p10le/hvc1 for these, and the existing side-data
  subset check is what proves mastering metadata survived (verified on a
  real HLG WebM that declares it). FFmpeg 9 ignores output-side
  `-color_trc` for FFV1, so test fixtures tag colour with `setparams`.
- **JPEG XL repacks JPEGs; it does not re-encode them** (`--jpeg-xl`,
  `photo_format`): a JPEG is already lossy, so lossless WebP stores the same
  pixels at ~3x the size and the size guard usually keeps the original.
  `cjxl --lossless_jpeg=1` instead re-does only the JPEG's entropy coding:
  measured 19–23% smaller on eight real JPEGs, ~0.3s for 12 MP, and every
  one rebuilt byte for byte. That rebuild *is* the check
  (`verify_jxl_reconstructs_jpeg`): djxl writes the JPEG back and it must
  equal the source exactly, which also proves EXIF/XMP/ICC survived, so the
  photo metadata checks are not repeated. A JXL without reconstruction data
  decodes to *a* JPEG, never the same one, and fails — a test plants exactly
  that encode through `process_job`. Only JPEGs qualify, because only they
  have something to rebuild; everything else keeps `--output-format`, so
  the per-file format (and the size-guard key, which carries it) is decided
  from the path. No jpegtran rescue: it rewrites the JPEG, which defeats the
  point. Effort barely matters here: `-e` 3/5/7 gave identical sizes, `-e 9`
  0.3–0.5% smaller for 10x the time. Opt-in, like AVIF, so the default run's
  dependencies are unchanged; djxl is a hard requirement alongside cjxl.
- **AAC bitrate follows the channel count** (`aac_bitrate_kbps`): a flat
  256k was nearly the whole of a 640x480 WebM's ~330 kbps. Mono/stereo get
  80k per channel (160k stereo), surround 64k per channel (5.1 → 384k, which
  the flat value had starved), capped at 512k.
- **`--allow-larger` is not consent to dispose of the smaller original**
  (`kept_larger` in `process_job`): five WebMs went to the Trash for
  outputs 3-5x their size. A larger re-encode is now installed beside the
  original (a same-name `.mp4` as `.standardized.mp4`) and recorded with
  `mark_conversion_complete`; `--dispose-larger` is the explicit second
  confirmation, and is refused without `--allow-larger`. The end-to-end
  `run_cli` passes both, since its one-second fixtures always grow.
- **A skip reason is grouped, the detail is not** (`Outcome.reason`): the
  closing summary counts files per reason, but most details embed a
  filename, an exception or a stream list and would each be a group of one.
  Those sites set `reason` explicitly; a detail that is already a constant
  string is its own reason, so a new skip needs no extra work and degrades
  to its own line rather than being miscounted.
- **The declared Python floor is read, not repeated** (`PythonFloorTests`):
  the AST check parses every module at the version `pyproject.toml`
  declares. Hardcoding it there meant that raising `requires-python` left
  the test silently asserting the old floor — the one thing it exists to
  catch.
- **Not growing the file is the default, and the verdict is remembered**
  (`process_job`, `mark_not_smaller`): the size guard used to be the opt-in
  `--only-if-smaller`, so an ordinary run kept every larger output — and a
  lossless WebP of a JPEG is larger almost by definition (measured: a
  4032x4032 quality-90 JPEG, 2.19 MB → 6.44 MB). It is now on unless
  `--allow-larger`; `--only-if-smaller` is still parsed, hidden, because
  config files carry it. Two things the flip needed. The guard judges
  **re-encodes only**: a remux, an audio-only conversion or a repair moves
  the size by container overhead in either direction, so guarding them
  would skip iPhone `.mov` remuxes at random. And the verdict is cached per
  file identity *and* encoder settings (`size_guard_settings`), with those
  files filtered before the candidate count — otherwise every run would
  re-encode every JPEG (4.7s each at 12 MP) just to discard it again. The
  end-to-end fixtures are a second of test pattern and grow when converted,
  so `run_cli` passes `--allow-larger`; the default has its own tests.
- **Existing MP4s are classified through a pool, not a comprehension**
  (`_classify_concurrently` in `cli.py`): an uncached classification is one
  ffprobe, and the filter that runs before the worker pool used to make them
  one at a time — 78s for 3,000 MP4s on a cold cache against 16s on 8
  threads. Only uncached files pay it (a first run, a moved library, a lost
  cache); a warm pass over 12,000 files is 0.5s. The probe cache locks its
  own reads and writes, which is what makes the status function shareable.
- **The AVFoundation checker is compiled once, and a broken cache is never
  a verdict** (`_run_compiled_checker` in `validators.py`): `swift -e`
  re-interprets the script per video (0.29s) and had to be serialized behind
  a lock, which made `--validate-existing` single-file — 40 checks took
  11.6s; compiled, 0.24s on 8 threads. The binary lives under
  `~/Library/Caches/mediate`, **not** the temp dir, because it is executed,
  and is keyed by the script plus the macOS version. Only exit codes 0/1/2
  are the script's own verdicts: anything else (a dyld abort after an OS
  upgrade, a file that will not exec) means the checker did not run, so it
  is deleted and that video is re-checked by the interpreter. Without that
  rule a stale binary would fail every conversion. A failed compile is
  remembered for the run, not retried per video.
- **Probe results are cached** (`probecache.py`: path+mtime_ns+ctime_ns+size+device+
  inode keyed JSON; health adds a sampled BLAKE2 fingerprint) in the user cache
  dir, loaded/saved by cli — a 50k-file re-run would otherwise
  spawn ffprobe per MP4/GIF/WebP animation. `load_probe_cache()` must run before the pool.
  The save is a temp-file + `os.replace`, like the journal and transaction
  manifests: a truncated cache silently discards expensive
  `--validate-existing` decode results.
  `media_duration()` lives in `probe.py` (shared by validation and progress).
- **Concurrent FFmpeg progress** (`progress.py`): all encodes, remuxes, and
  integrity decodes use `-progress pipe:1 -nostats`. Interactive terminals get
  one stable line per active worker (bar/time/speed/ETA); redirected logs get
  10% updates plus one-minute heartbeats. The console logging handler clears
  and redraws live lines around ordinary records. stderr MUST be drained on a
  thread or the pipe fills and FFmpeg deadlocks.
- **Live lines MUST fit the terminal** (`format_progress(max_columns=…)`):
  the redraw erases one row per job, so a line wider than the terminal wraps
  onto a second physical row that never gets cleared — the display smears
  instead of updating, which is what long filenames used to do. The width is
  re-read every draw (so a resize is picked up) **minus one column**, because
  filling the last column leaves the cursor past the margin and some
  terminals wrap there immediately. Space is allocated filename-first: the
  ETA is dropped, then the speed, then the clock, then the bar shrinks to 8,
  and only then is the name elided *in the middle* so the leading date and
  the extension both survive. `_rendered_rows` still counts physical rows, so
  a mis-detected width degrades rather than corrupting. Plain
  (non-TTY) logs keep the unbounded line: nothing is redrawn there, and the
  one-shot `[ok]`/`scanning` records stay full-fidelity on purpose.
- **Standard MP4 health is opt-in via `--validate-existing` and full-decode
  cached**. Normal runs trust standard stream classification. With the flag,
  damaged files first get a lossless tolerant remux and only then a
  `+genpts+discardcorrupt`/`ignore_err` re-encode. Every rung gets the complete
  strict validator. HEVC repair still requires
  `--reencode-hevc`. `mark_video_healthy()` avoids decoding a just-validated
  output again on the next scan.
- **Plan files** (`write_plan`/`load_plan`): editable JSON, `--plan-file` to
  write, `--apply-plan` to execute. `load_plan` rejects absolute paths and
  `..` segments — a plan file is user input. Applied plans are recorded in
  the undo manifest like any batch.
- **Config file** (`~/.config/mediate/config` or `$MEDIATE_CONFIG`): flags
  one per line, prepended to argv in `parse_args` unless `--no-config`.
  Tests must set `MEDIATE_CONFIG=/nonexistent` to stay hermetic.
- **CI** (`.github/workflows/ci.yml`): unit tests on macos x Python
  3.11 (the `requires-python` floor) and the newest stable `3.x` for every
  push/PR, plus weekly, both in **one** job because Mac runners are scarce.
  GitHub cancels a job that has waited 15 minutes for a Mac, and that marks
  the whole run as failed **even under `continue-on-error`**, which a first
  attempt at this relied on. So `test`, on Linux, starts the workflow a second
  time with only the `mac` job in it (`.github/scripts/ci-mac.sh`), passes or
  fails as that did, and cancels it itself after 13 minutes without a Mac. That
  is a "NOT TESTED" warning on a green run, not a failure, unless the run was
  due to publish a release. **A cancelled `mac` on a pull request is that: read
  `test`.** `release` needs its `tested` output, so nothing untested ships. The floor follows CPython's own support window: it
  moved 3.10 → 3.11 when 3.10 went EOL in October 2026, and 3.11's own EOL
  is October 2027 — raise it then, before the runners drop it. Ubuntu was
  dropped when mediate became macOS-only — it had been the only thing
  exercising eleven non-macOS branches, and once those branches went there
  was nothing left for it to test. The floor was 3.9 until it went EOL in
  October 2025: `setup-python` then stopped publishing 3.9 linux builds past
  Ubuntu 24.04, `ubuntu-latest` rolled past that image, and the job began
  failing *inside setup-python* and silently **skipping** the tests rather
  than reporting a failure. Watch for that shape whenever the floor nears
  EOL — a green-looking matrix with a skipped test step. The test job
  additionally *asserts* `h264_videotoolbox` is in
  the brewed FFmpeg, and that `avifenc`/`avifdec` and `exiftool` are on
  PATH: those tests skip themselves without them, and a skipped test looks
  like a pass — the same failure shape one level down. **ExifTool is
  installed on both runners for exactly this reason**: it is optional at
  runtime, but without it the capture-date and colour-profile checks fall
  back to a byte sniff and the end-to-end ICC test skips, so the check
  shipped with no real-media coverage on any job until it was added.
  `tests/test_cli_main.py` reads the floor out of pyproject rather
  than repeating it, so the AST check cannot drift from the declared one; a `v*` tag
  additionally builds `mediate.pyz` (stdlib zipapp) and creates the GitHub
  Release with `--generate-notes`. Releasing = bump version in
  `__init__.py`/`pyproject.toml` and merge to `main`: a push to `main`
  whose version has no `v*` tag yet makes the release job create the tag
  and release itself (`gh release create --target`), after the tests pass;
  any other push to `main` skips it. That exists because a cloud session may
  push only its own branch — it cannot push a tag or create one via the API
  — so a tag-only trigger left every release waiting on a Mac. Pushing a
  `v*` tag by hand still works. The tag it creates comes from
  `GITHUB_TOKEN`, which starts no new workflow, so there is no double
  release. The release job
  **fails** if the tag disagrees with either file, or if the built zipapp's
  `--version` disagrees with the tag. The release job still runs on
  `ubuntu-latest`: building a stdlib zipapp is platform-neutral, and
  `--version` answers there because `require_macos` runs after `parse_args`.
- **Dependencies are kept current three different ways**, because they
  are three different kinds. The only pinned versions are the GitHub
  Actions, and Dependabot (`.github/dependabot.yml`) opens one grouped PR a
  week when they move — they were two majors stale before it existed. The
  media tools are deliberately *unpinned*: CI brews the latest on every run,
  and users get new releases via `brew upgrade` with no mediate release in
  between, so CI also runs on a **weekly schedule** and logs each tool's
  version; a red scheduled run on an unchanged repo means a tool changed
  under us. CPython's top end is `"3.x"` in the workflow rather than a number,
  so it cannot go stale; the floor stays an explicit number because
  `requires-python` is a promise to users and moves only on purpose.
- **Homebrew tap** (`eddysant/homebrew-tap`, sibling checkout at
  `~/Code/homebrew-tap`): `Formula/mediate.rb` wraps the release source
  tarball (libexec + PYTHONPATH bin shim on brewed python; ffmpeg/webp as
  deps, exiftool in caveats). **The bump is automatic and lives in the tap**,
  not here: `.github/workflows/update-mediate-formula.yml` there reads this
  repo's latest release on a daily schedule and commits the new `url`/`sha256`
  to its own repository with the built-in `github.token`. Nothing needs to be
  done after tagging; `gh workflow run "Update mediate Formula" --repo
  eddysant/homebrew-tap` forces it immediately.
  This replaced a `tap-update` job here that pushed cross-repo with a
  `TAP_TOKEN` PAT. That failed every `v*` build with a 403 — and the failure
  hid for a while because the tap is public, so the *checkout* succeeded with
  a token that had no write access. Pulling from the tap side needs no PAT at
  all, which is why the job is gone rather than repaired.

## Testing

- `tests/test_end_to_end.py` is the only test that runs `cli.main()` over real
  media: scan → plan → convert → validate → transact → dispose → journal, in
  one invocation, asserting on the filesystem afterwards (outputs playable,
  every original accounted for in the graveyard, standard MP4s byte-identical,
  no `.part.` or `.mediate-txn-` leftovers, a second run a no-op). It disposes
  to a graveyard under its temp dir **and** redirects `HOME`, because both the
  Trash and the probe cache are reached through `Path.home()`.
- `python3 -m unittest discover tests` — pure-Python scanner/rename/probe tests
  plus `tests/test_cli_main.py`, which drives `cli.main()` end to end (output
  claiming per format, exit codes, rename/undo/plan phases, handler
  idempotence, the closing summary's reason grouping, `--help` grouping) and
  `classify_job()` directly, and asserts every `mediate/*.py`
  still parses under the floor pyproject declares
  plus generated-media FFmpeg integration coverage for ASF/VOB, surround and
  multi-audio, chapters, subtitle/artwork policy, corruption, advanced-video
  blocking, rotation, failure-injected transactions, aggregate reservations,
  and a real toolchain smoke check, including a genuine VideoToolbox
  encode-and-validate for `--hardware`. Media tests auto-skip when
  ffmpeg/ffprobe/libx264 are unavailable.
- End-to-end verification is manual but scriptable: generate fixtures with
  ffmpeg lavfi (`testsrc=size=321x239` exercises the odd-dimension GIF filter;
  `sips -s format heic` fabricates HEICs; `exiftool` seeds EXIF), run against a
  scratch dir, assert with `ffprobe`/`exiftool`/`stat -f %SB`. The dry run must
  be checked before the real run — it exercises the planning-time skip logic.
- The Homebrew ffmpeg here has no `libwebp` encoder; make `.webp` fixtures with
  `cwebp`, not ffmpeg.

## Measured numbers

These are the measurements the defaults were chosen from, moved here out of
the README. Re-measure before changing a default; do not re-reason about it.

**Encoder preset**, Apple M2, 1080p30 sources, SSIM against the original:

| preset | grainy 30s clip | size | SSIM | clean clip | SSIM |
|---|---|---|---|---|---|
| `slow` | 207s | 532 MB | 0.9471 | 13.1s | 0.997767 |
| `medium` *(default)* | 76s | 524 MB | 0.9448 | 7.5s | 0.997762 |
| `fast` | 66s | 522 MB | 0.9447 | 6.9s | 0.997744 |
| `veryfast` | 22s | 421 MB | 0.9215 | 3.6s | — |

**Photo effort**, 3024x4032 lossless stills:

| level | cwebp | avifenc |
|---|---|---|
| `fast` | 3.4s, 4.09 MB | 0.6s, 5.99 MB |
| `default` | 4.7s, 3.97 MB | 2.0s, 5.24 MB |
| `max` | 20.4s, 3.93 MB | 60.8s, 4.71 MB |

**Not levers**: `--workers` for video (8 workers 133s vs 1 worker 150s on the
same eight files — x264 already saturates the cores), and the post-encode
validation decode (~5% of an encode). `--hardware` is 5–7x faster than
`medium` but SSIM 0.925 against libx264's 0.933 at a matched size.

## Known limits

- `.tif` inputs whose EXIF matters fail the metadata check and stay
  untouched, by design: cwebp cannot carry TIFF metadata, and the check
  exists to stop a silent loss rather than to be worked around.

## Improvement ideas (not yet done)

*(none currently recorded)*
