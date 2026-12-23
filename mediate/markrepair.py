"""`--repair-marks`: put photo-slap's marks back on files renamed before
mediate knew about them (0.26.0 and earlier).

Those runs left favorites, tags and ratings under the old names. What each
file was called when is in `conversion.log`, which is only ever appended to
and has had one line per rename, undo and conversion, in the same words,
since 0.3.0. `.mediate-renames.json` fills in for a log that was deleted.

How far a mark can be trusted depends on when photo-slap last saved it:

- Whatever was logged *after* that save certainly happened to the marked file,
  so it is replayed in full, reused names included.
- Before it, a name that no longer exists can still be followed to where its
  file went, if only one file ever had it. A name that several files had is
  the doubtful case: the mark may be a leftover, or may have been made since.
  Those are reported and not touched.

So this must run before anything else rewrites the marks: crash recovery and
any 0.27.0 rename or conversion give that file a new date.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Set, Tuple

from .photoslap import (
    SECTIONS,
    SIDECAR_NAME,
    PhotoSlapLibrary,
    _Sidecar,
    spelled_on_disk,
)
from .renamer import MANIFEST_NAME
from .scanner import BUNDLE_EXTS

log = logging.getLogger("mediate")

LOG_NAME = "conversion.log"
# Written after a repair, which has reported every name in doubt until then.
REPAIRED = "[marks] repaired"

LINE_RE = re.compile(
    r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) [A-Z]+ +(?:\[(ren|ok|fix)\] +(.*)|(\[marks\] repaired))"
)
TIME = "%Y-%m-%d %H:%M:%S"
# How long after moving a conversion's marks its line may reach the log: the
# original is disposed of, and the output hashed, in between.
LOG_DELAY = timedelta(minutes=1)
SIZE = r"\d+(?:\.\d+)? [KMG]?B"
CONVERTED_RE = re.compile(rf"(.*) \({SIZE} -> {SIZE}\)(.*)")


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _parents(path: str) -> Iterator[str]:
    """`path`, then every folder above it."""
    while path:
        yield path
        path = path.rpartition("/")[0]


@dataclass
class Event:
    """A file or folder that went from one name to another."""

    time: str
    base: str  # the folder whose log this is, as it is called now
    src: str  # relative to base, until History has placed it
    dst: str
    conversion: bool = False
    kept: bool = False  # a conversion that left its original in place
    restored: bool = False  # by --undo-renames
    followed: bool = False  # the marks are known to have moved with it
    settled: bool = False  # an earlier repair has dealt with it


def _read_manifest(base: Path) -> List[dict]:
    try:
        batches = json.loads((base / MANIFEST_NAME).read_text(encoding="utf-8"))["batches"]
        return [
            {
                "time": batch["time"].replace("T", " "),
                "pairs": [(_nfc(e["from"]), _nfc(e["to"])) for e in batch["renames"]],
                "followed": bool(batch.get("marks_followed")),
            }
            for batch in batches
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def _read_log(path: Path, base: str, exact: Dict[Tuple[str, str], str]) -> List[Event]:
    """The changes of name in one log.

    A line gives the new name without its folder. That is the old one's,
    unless a hand-edited plan said otherwise, which `exact` knows.
    """
    events: List[Event] = []
    latest = ""
    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return []
    with handle:
        for line in handle:
            match = LINE_RE.match(line)
            if not match:
                continue
            time, kind, text, repaired = match.groups()
            # The lines are in order even where the clock was not: it goes
            # back an hour every autumn, and with every flight west.
            latest = time = max(time, latest)
            if repaired:
                events.append(Event(time, base, "", ""))
                continue
            text = _nfc(text)
            kept = restored = False
            if kind == "ren":
                restored = text.endswith(" (restored)")
                text = text.removesuffix(" (restored)")
            else:
                converted = CONVERTED_RE.fullmatch(text)
                if not converted:
                    continue
                text = converted[1]
                kept = not converted[2].startswith(", original ")
            names = text.split(" -> ")
            if len(names) != 2:
                continue  # an arrow in a file name: there is no telling which
            src, name = names
            dst = exact.get((src, name)) or f"{src.rpartition('/')[0]}/{name}".lstrip("/")
            if src != dst:
                events.append(Event(time, base, src, dst, kind != "ren", kept, restored))
    return events


def _read_folder(folder: Path, logs: Iterable[Path]) -> List[Event]:
    """What the runs on one folder did, from its logs and its manifest."""
    base = _nfc(str(folder))
    batches = _read_manifest(folder)
    exact = {}
    for batch in batches:
        for src, dst in batch["pairs"]:
            exact[src, dst.rpartition("/")[2]] = dst
            exact[dst, src.rpartition("/")[2]] = src
    events = [event for path in sorted(logs) for event in _read_log(path, base, exact)]
    renames: Dict[Tuple[str, str], List[Event]] = {}
    for event in sorted(events, key=lambda event: event.time):
        if not event.conversion and not event.restored:
            renames.setdefault((event.src, event.dst), []).append(event)
    # Newest first, so that a rename made twice is matched to the right run.
    # What no log has (it was deleted, or was a --log-file) is taken from here.
    for batch in reversed(batches):
        missing = []
        for pair in batch["pairs"]:
            if renames.get(pair):
                renames[pair].pop().followed = batch["followed"]
            else:
                missing.append(Event(batch["time"], base, *pair, followed=batch["followed"]))
        events = missing + events
    return events


def read_history(root: Path, log_path: Path) -> List[Event]:
    """Every recorded change of name that can matter here, oldest first.

    That includes runs on folders inside the library, and on those around it.
    """
    sources = {root: {root / LOG_NAME, log_path}}
    for folder in root.parents:
        sources[folder] = {folder / LOG_NAME}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".") and Path(d).suffix.lower() not in BUNDLE_EXTS
        ]
        if LOG_NAME in filenames or MANIFEST_NAME in filenames:
            sources.setdefault(Path(dirpath), {Path(dirpath) / LOG_NAME})
    events = [e for folder, logs in sources.items() for e in _read_folder(folder, logs)]
    events.sort(key=lambda event: event.time)
    # A repair settled everything under the folder it was run on.
    repaired: Set[str] = set()
    around = set(_parents(_nfc(str(root))))
    for event in reversed(events):
        if not event.src:
            repaired.add(event.base)
        elif repaired & (around | set(_parents(event.base))):
            event.settled = True
    return [event for event in events if event.src]


class History:
    """Where a file that had a given name at a given moment is now.

    Moments are indexes into the events: `at` means just before that event.
    """

    def __init__(self, events: List[Event], folders: List[str]) -> None:
        """`folders` are followed back through the renames of folders above
        them; `spells` then says what each was called, and when."""
        self.events = events
        self.spells: Dict[str, List[Tuple[int, int, str]]] = {f: [] for f in folders}
        self._place(folders)
        self._leaves: Dict[str, List[int]] = {}
        self._arrives: Dict[str, List[int]] = {}
        self._outputs: Dict[str, List[int]] = {}
        for index, event in enumerate(events):
            self._leaves.setdefault(event.src, []).append(index)
            arrives = self._outputs if event.conversion else self._arrives
            arrives.setdefault(event.dst, []).append(index)

    def _place(self, folders: List[str]) -> None:
        """Make every event absolute, working back from today's names."""
        now = {folder: folder for folder in {*folders, *(e.base for e in self.events)}}
        until = dict.fromkeys(folders, len(self.events))
        above = {p for place in now.values() for p in _parents(place)}
        for index in range(len(self.events) - 1, -1, -1):
            event = self.events[index]
            here = now[event.base]
            event.src, event.dst = f"{here}/{event.src}", f"{here}/{event.dst}"
            if event.dst not in above or event.conversion:
                continue
            for folder, place in now.items():
                if place == event.dst or place.startswith(event.dst + "/"):
                    if folder in until:
                        self.spells[folder].append((index + 1, until[folder], place))
                        until[folder] = index
                    now[folder] = event.src + place[len(event.dst):]
            above = {p for place in now.values() for p in _parents(place)}
        for folder in folders:
            self.spells[folder].append((0, until[folder], now[folder]))

    def after(self, time: str) -> int:
        """The first moment certainly later than `time`."""
        return next((i for i, e in enumerate(self.events) if e.time > time), len(self.events))

    def folder_at(self, folder: str, at: int) -> str:
        return next(place for low, high, place in self.spells[folder] if low <= at <= high)

    def left(self, path: str, low: int, high: int) -> List[int]:
        """The moments in this range when a file of that name was moved."""
        return sorted(
            index
            for name in _parents(path)
            for index in self._leaves.get(name, ())
            if low <= index < high
        )

    def given_up(self, path: str, low: int, high: int) -> List[int]:
        """The same, less the renames of a folder around it after the file of
        that name had already gone: those moved something else."""
        came = [
            index
            for name in _parents(path)
            for table in (self._arrives, self._outputs)
            for index in table.get(name, ())
        ]
        found: List[int] = []
        for index in self.left(path, low, high):
            own = self.events[index].src == path
            if own or not found or any(found[-1] < c < index for c in came):
                found.append(index)
        return found

    def deleted(self, path: str, low: int, high: int, present: bool) -> List[int]:
        """The moments in this range by which a file of this name must have
        been deleted: it took the name and never gave it up, yet another took
        it after that, or (unless `present`) nothing has it now."""
        came = sorted(
            index
            for table in (self._arrives, self._outputs)
            for index in table.get(path, ())
            if low <= index < high
        )
        ends = came[1:] if present else [*came[1:], high]
        return [b for a, b in zip(came, ends) if not self.left(path, a + 1, b)]

    def trace(
        self, path: str, at: int, to_output: bool = False, late: int = 0
    ) -> Optional[str]:
        """What `path` ended up as, or None if another file took its name:
        nothing here overwrites, so it must have gone.

        `to_output` leaves a kept original for the file that was made from
        it. Conversions logged before `late` may be how `path` itself came
        to be: their marks are saved a moment before their line is written.
        """
        while True:
            best = None
            for name in _parents(path):
                for index in self._next(self._leaves, name, at):
                    event = self.events[index]
                    if event.kept and not to_output:
                        continue
                    if best is None or index < best[0]:
                        best = (index, event.dst + path[len(name):])
                    break
                for table, since in ((self._arrives, at), (self._outputs, max(at, late))):
                    for index in self._next(table, name, since):
                        if best is None or index < best[0]:
                            best = (index, None)
                        break
            if best is None:
                return path
            if best[1] is None:
                return None
            at, path = best[0] + 1, best[1]

    @staticmethod
    def _next(table: Dict[str, List[int]], name: str, at: int) -> Iterator[int]:
        indexes = table.get(name, [])
        yield from indexes[bisect_left(indexes, at):]


class Disk:
    """Names below a folder, exactly as the disk lists them.

    `exists()` says yes to `beach.JPG` when the file is `Beach.jpg`, but
    photo-slap looks its marks up by the listed name.
    """

    def __init__(self, top: Path) -> None:
        self._found: Dict[str, Optional[str]] = {_nfc(str(top)): str(top)}
        self._top = _nfc(str(top)) + "/"
        self._listed: Dict[str, Dict[str, str]] = {}

    def find(self, path: str) -> Optional[str]:
        """The listed spelling of a path, or None if it is not there."""
        if path not in self._found:
            self._found[path] = self._look(path) if path.startswith(self._top) else None
        return self._found[path]

    def _look(self, path: str) -> Optional[str]:
        folder, _, name = path.rpartition("/")
        real = self.find(folder)
        if real is None:
            return None
        if real not in self._listed:
            try:
                self._listed[real] = {_nfc(n): n for n in os.listdir(real)}
            except OSError:
                self._listed[real] = {}
        listed = self._listed[real].get(name)
        return None if listed is None else f"{real}/{listed}"


@dataclass
class Report:
    sidecars: int = 0
    moved: int = 0
    doubtful: int = 0
    removed: int = 0
    gone: int = 0
    failed: int = 0


class _SidecarRepair:
    """Works out, for one `.photo-slap.json`, which file each mark is for."""

    def __init__(self, sidecar: _Sidecar, root: Path, history: History) -> None:
        self.sidecar, self.history = sidecar, history
        self.file = sidecar.directory / SIDECAR_NAME
        self.folder = _nfc(str(sidecar.directory))
        self.root = _nfc(str(root)) + "/"
        self.disk = Disk(sidecar.directory)
        saved = datetime.fromtimestamp(self.file.stat().st_mtime)
        self.at = history.after(saved.strftime(TIME))
        self.late = history.after((saved + LOG_DELAY).strftime(TIME))

    def _show(self, path: Optional[str]) -> str:
        if path is None:
            return "a file that is gone"
        return path[len(str(self.sidecar.directory)) + 1:]

    def _now(self, path: str, at: int, late: int = 0) -> Optional[str]:
        """The file now, if it is really there."""
        for to_output in (False, True):
            end = self.history.trace(path, at, to_output, late)
            found = end and self.disk.find(end)
            if found:
                return found
        return None

    def _earlier(self, key: str, present: bool) -> Dict[Optional[str], int]:
        """The files that had this name and lost it before the marks were
        saved, by what they are called now (None: gone), and when that was.

        A file that took its marks along left none behind, so it is not one
        of them. `present`: the file the name belongs to is still there."""
        found: Dict[Optional[str], int] = {}
        for low, high, place in self.history.spells[self.folder]:
            path = f"{place}/{key}"
            for at in self.history.given_up(path, low, min(high, self.at)):
                event = self.history.events[at]
                if event.followed or event.settled:
                    continue
                now = self._now(path, at)
                found[now] = max(at, found.get(now, 0))
            end = min(high, self.at)
            for at in self.history.deleted(path, low, end, present):
                if at == end or not self.history.events[at].followed:
                    found[None] = max(at, found.get(None, 0))
        return found

    def _reported(self, key: str) -> bool:
        """Whether an earlier repair may have left these marks to the user."""
        return any(
            self.history.events[at].settled
            for low, high, place in self.history.spells[self.folder]
            for at in self.history.given_up(f"{place}/{key}", low, min(high, self.at))
        )

    def run(self, report: Report, dry_run: bool) -> None:
        old = self.sidecar.sections
        new: Dict[str, dict] = {name: {} for name in SECTIONS}
        then = self.history.folder_at(self.folder, self.at)
        places: List[Tuple[int, str, str]] = []  # (how recent, key, new key)
        doubtful: Set[str] = set()  # files with marks that may be another's
        stay: List[str] = []
        remove: List[str] = []
        for key in dict.fromkeys(k for section in old.values() for k in section):
            path = f"{then}/{_nfc(key)}"
            now = self._now(path, self.at, self.late)
            taken = self.disk.find(f"{self.folder}/{_nfc(key)}")
            earlier = self._earlier(_nfc(key), present=now is not None)
            if not any(
                place and _nfc(place).startswith(self.root)
                for place in (path, f"{self.folder}/{key}", now, *earlier)
            ):
                stay.append(key)  # outside this library
            elif now:
                places.append((len(self.history.events), key, self._show(now)))
                others = sorted(self._show(p) for p in earlier if p != now)
                if others:
                    report.doubtful += 1
                    doubtful.add(self._show(now))
                    log.info(
                        "[?]    %s: its marks may belong to %s instead; check them",
                        self._show(now), " or ".join(others),
                    )
            elif len(earlier) == 1 and None not in earlier and taken in (None, *earlier):
                (place, when), = earlier.items()
                places.append((when, key, self._show(place)))
            elif any(earlier):
                report.doubtful += 1
                stay.append(key)
                log.info(
                    "[?]    %s: its marks may belong to %s; not moved",
                    key, " or ".join(sorted(map(self._show, earlier))),
                )
            elif taken and not self._reported(_nfc(key)):
                remove.append(key)
            else:
                report.gone += 1
                stay.append(key)
                log.info("[gone] %s: not in the library any more; its marks are kept", key)

        # The most recent name first: it is the likelier to be the file's own.
        own = {key for _when, key, place in places if key == place}
        for when, key, place in sorted(places, key=lambda p: p[0], reverse=True):
            if place in own:
                # Its name says it is this file's, which no other key can say.
                yields = key != place and place in doubtful
            else:
                yields = when < len(self.history.events) and place in doubtful
            if yields or self._differ(new, key, place):
                # Choosing between them is the user's: nothing is dropped.
                report.doubtful += 1
                stay.append(key)
                log.info("[?]    %s: became %s, which has other marks now; not moved", key, place)
                continue
            self._put(new, key, place)
            if place != key:
                report.moved += 1
                log.info("%s %s -> %s", "[dry]  marks:" if dry_run else "[mark]", key, place)
        placed = {key for section in new.values() for key in section}
        for key in stay:
            if key in placed:
                remove.append(key)
            else:
                self._put(new, key, key)
        for key in remove:
            report.removed += 1
            log.info(
                "[gone] %s: its name is another file's now, so its marks are only "
                "in the backup", key,
            )
        if new == old or dry_run:
            return
        try:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            # Copied with its date, so that a repair still works if it is
            # put back.
            shutil.copy2(self.file, f"{self.file}.before-repair-{stamp}")
            self.sidecar.sections = new
            self.sidecar.write()
        except (OSError, ValueError) as exc:
            report.failed += 1
            log.error("[FAIL] %s is unchanged: %s", self.file, exc)

    def _differ(self, new: Dict[str, dict], old_key: str, key: str) -> bool:
        """Whether both have a rating, or both a keep/reject, and not the same."""
        return any(
            old_key in old and old[old_key] != new[name].get(key, old[old_key])
            for name, old in self.sidecar.sections.items()
            if name != "tags"
        )

    def _put(self, new: Dict[str, dict], old_key: str, key: str) -> None:
        for name, section in new.items():
            if old_key not in self.sidecar.sections[name]:
                continue
            value = self.sidecar.sections[name][old_key]
            have = section.setdefault(key, value)
            if name == "tags" and isinstance(have, list) and isinstance(value, list):
                section[key] = list(dict.fromkeys([*have, *value]))


def repair_marks(root: Path, log_path: Path, dry_run: bool) -> Report:
    """Repair every sidecar that has marks for files in this library."""
    # On a case-insensitive disk the root may be typed another way than
    # photo-slap read it, and here names are compared as text.
    root = spelled_on_disk(root)
    report = Report()
    sidecars = PhotoSlapLibrary(root).load().sidecars
    history = History(read_history(root, log_path), [_nfc(str(s.directory)) for s in sidecars])
    log.debug("marks: %d recorded change(s) of name", len(history.events))
    for sidecar in sidecars:
        report.sidecars += 1
        _SidecarRepair(sidecar, root, history).run(report, dry_run)
    if sidecars and not dry_run and not report.failed:
        log.info(REPAIRED)
    return report
