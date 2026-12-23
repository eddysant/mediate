"""Keep photo-slap's favorites, tags and ratings on the files they describe.

photo-slap (a slideshow and library app) stores what the user marked in a
hidden `.photo-slap.json` at each folder it opened, keyed by path relative to
that folder. Every rename and every conversion here changes a path, so
without this the marks were left pointing at names that no longer exist, or,
where a numbered series closed a gap, at a different picture.

Only keys are rewritten. Values, and any field this version does not know,
go back exactly as they were read. A file that cannot be understood is left
alone, and nothing here ever fails a rename or a conversion.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import unicodedata
import uuid
from pathlib import Path
from typing import Iterable, List, Optional, Set

from .scanner import BUNDLE_EXTS

log = logging.getLogger("mediate")

SIDECAR_NAME = ".photo-slap.json"

# The sections keyed by path. "favorites" is a list of paths, the others map
# a path to its value; "tagNames" is a vocabulary and holds no paths.
SECTIONS = ("favorites", "tags", "ratings", "culling")


def is_open() -> bool:
    """Whether the photo-slap app is running.

    It keeps the marks in memory and writes the whole file back, so a change
    made here while it is open would be undone by its next save. `-x` matches
    the app itself, not its "photo-slap Helper" processes.
    """
    try:
        return subprocess.run(
            ["pgrep", "-x", "photo-slap"], capture_output=True, timeout=10
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("cannot tell whether photo-slap is open: %s", exc)
        return False


def _folded(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _name_on_disk(path: Path) -> str:
    """The name as its folder lists it: `~/pictures` opens `~/Pictures`."""
    try:
        for name in os.listdir(path.parent):
            if _folded(name) == _folded(path.name) and os.path.samefile(path.parent / name, path):
                return name
    except OSError:
        pass
    return path.name


def spelled_on_disk(path: Path) -> Path:
    """An absolute path, with every folder's name as the disk has it."""
    names = [_name_on_disk(p) for p in (path, *path.parents) if p != p.parent]
    return Path(path.anchor, *reversed(names))


class _Sidecar:
    """One `.photo-slap.json`."""

    def __init__(self, directory: Path, data: dict) -> None:
        self.directory = directory
        self.data = data
        self.changed = False
        favorites = data.get("favorites", [])
        if not isinstance(favorites, list) or not all(isinstance(k, str) for k in favorites):
            raise ValueError("favorites is not a list of paths")
        self.sections = {"favorites": dict.fromkeys(favorites, True)}
        for name in SECTIONS[1:]:
            section = data.get(name, {})
            if not isinstance(section, dict):
                raise ValueError(f"{name} is not a table")
            self.sections[name] = dict(section)
        # Folders with something marked inside. Only a rename of one of these
        # has to look through the keys; for a file, a lookup is enough.
        self._folders = set()
        for section in self.sections.values():
            for key in section:
                self._note_folders(key)

    @classmethod
    def read(cls, directory: Path) -> Optional["_Sidecar"]:
        """None when there is no sidecar here, or none safe to rewrite."""
        path = directory / SIDECAR_NAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("not a version 1 file")
            return cls(directory, data)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("photo-slap: leaving %s alone, it cannot be read: %s", path, exc)
            return None

    def write(self) -> None:
        for name, section in self.sections.items():
            if section or name in self.data:
                self.data[name] = list(section) if name == "favorites" else section
        path = self.directory / SIDECAR_NAME
        temporary = path.with_name(f"{SIDECAR_NAME}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            temporary.write_text(
                json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(temporary, path)
        except (OSError, ValueError):
            temporary.unlink(missing_ok=True)
            raise
        self.changed = False

    def _note_folders(self, key: str) -> None:
        folder = key.rpartition("/")[0]
        while folder and folder not in self._folders:
            self._folders.add(folder)
            folder = folder.rpartition("/")[0]

    def put(self, name: str, key: str, value: object) -> None:
        self.sections[name][key] = value
        self._note_folders(key)
        self.changed = True

    def keys_at(self, key: str) -> List[tuple]:
        """Every (section name, key) for this path, or for anything in it."""
        if key not in self._folders:
            return [(name, key) for name, section in self.sections.items() if key in section]
        inside = key + "/"
        return [
            (name, stored)
            for name, section in self.sections.items()
            for stored in section
            if stored == key or stored.startswith(inside)
        ]


class Marks:
    """The sidecars a set of moves touches, held while they are applied."""

    def __init__(self, library: "PhotoSlapLibrary", sidecars: Iterable[_Sidecar]) -> None:
        self._library = library
        self.sidecars = list(sidecars)
        self.saved = True

    def cover(self, path: Path) -> bool:
        """Whether the user marked this file, or anything in this folder."""
        for sidecar in self.sidecars:
            if path == sidecar.directory or path in sidecar.directory.parents:
                if any(sidecar.sections.values()):
                    return True
            else:
                key = self._library.key(sidecar.directory, path)
                if key is not None and sidecar.keys_at(key):
                    return True
        return False

    def move(self, src: Path, dst: Path, keep: bool = False, replace: bool = True) -> None:
        """Follow one rename that has just happened. With `keep` the source
        is still there, so both files carry the marks.

        Nothing was at `dst` a moment ago, so marks already stored under it
        belonged to a file that has since gone. They are dropped even when
        `src` has none of its own: the file arriving there must not inherit
        them. `replace=False` keeps them, for a move that may have been
        followed already.
        """
        if src == dst:
            return
        same_file = _folded(str(src)) == _folded(str(dst))
        moved = []
        for sidecar in self.sidecars:
            if src == sidecar.directory or src in sidecar.directory.parents:
                # The sidecar is inside the renamed folder and went with it.
                # Its keys are relative to itself, so they still hold.
                sidecar.directory = dst / sidecar.directory.relative_to(src)
                continue
            old = self._library.key(sidecar.directory, src)
            if old is None:
                continue
            for name, key in sidecar.keys_at(old):
                section = sidecar.sections[name]
                value = section[key] if keep else section.pop(key)
                sidecar.changed = True
                moved.append((sidecar, name, key[len(old):], value))
        if replace and not same_file:
            for sidecar in self.sidecars:
                new = self._library.key(sidecar.directory, dst)
                for name, key in sidecar.keys_at(new) if new is not None else ():
                    del sidecar.sections[name][key]
                    sidecar.changed = True
        for sidecar, name, rest, value in moved:
            home = self._home(sidecar, dst)
            new = self._library.key(home.directory, dst)
            if new is None:
                new = os.path.relpath(dst, home.directory)
            home.put(name, new + rest, value)

    def _home(self, sidecar: _Sidecar, dst: Path) -> _Sidecar:
        """The sidecar an entry belongs in once its file is at `dst`: its own,
        unless a hand-edited plan moved the file out from under it."""
        if self._library.key(sidecar.directory, dst) is not None:
            return sidecar
        around = [s for s in self.sidecars if s.directory in dst.parents]
        return max(around, key=lambda s: len(s.directory.parts), default=sidecar)

    def save(self) -> None:
        for sidecar in self.sidecars:
            if not sidecar.changed:
                continue
            try:
                sidecar.write()
            except (OSError, ValueError) as exc:
                self.saved = False
                log.error(
                    "photo-slap: could not update %s, so favorites, tags and ratings "
                    "of the files just moved still use their old names: %s",
                    sidecar.directory / SIDECAR_NAME, exc,
                )


class PhotoSlapLibrary:
    """The sidecars at, below and above one library root.

    Above matters as much as below: `~/Pictures` opened in photo-slap holds
    the marks for `~/Pictures/2023`, which is where mediate may be run.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        # How each folder above the root spells the way down to it. The root
        # is as the user typed it, which on a case-insensitive disk need not
        # be how photo-slap read it.
        self._way_down = {}
        way = ""
        for path in (root, *root.parents):
            if path == path.parent:
                break
            way = f"{_name_on_disk(path)}/{way}"
            self._way_down[path.parent] = way

    def key(self, directory: Path, path: Path) -> Optional[str]:
        """`path` as the sidecar in `directory` names it, or None."""
        if directory not in path.parents:
            return None
        way = self._way_down.get(directory)
        if way is not None:
            if path == self.root:
                return way.rstrip("/")
            if self.root in path.parents:
                return way + path.relative_to(self.root).as_posix()
        return path.relative_to(directory).as_posix()

    def _marks(self, directories: Iterable[Path]) -> Marks:
        found = (_Sidecar.read(directory) for directory in directories)
        return Marks(self, [sidecar for sidecar in found if sidecar is not None])

    def load(self) -> Marks:
        """Every sidecar that can mention a file in this library."""
        directories = list(self.root.parents)
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [
                d for d in dirnames
                if not d.startswith(".") and Path(d).suffix.lower() not in BUNDLE_EXTS
            ]
            if SIDECAR_NAME in filenames:
                directories.append(Path(dirpath))
        return self._marks(directories)

    def in_the_way(self) -> bool:
        """Whether photo-slap is open and has marks on files in this library."""
        return is_open() and self.load().cover(self.root)

    def holds(self, path: Path) -> bool:
        """The same for one file, which needs no walk to answer."""
        return self._marks(path.parents).cover(path) and is_open()

    def rejected(self, paths: Iterable[Path]) -> Set[Path]:
        """Those of `paths` the user marked "reject".

        Where two sidecars disagree about a file, the one in the shallower
        folder decides, because that is the mark photo-slap itself shows.
        """
        culling = {
            sidecar.directory: sidecar.sections["culling"]
            for sidecar in self.load().sidecars if sidecar.sections["culling"]
        }
        found = set()
        for path in paths if culling else ():
            for directory in reversed(path.parents):
                if directory not in culling:
                    continue
                decision = culling[directory].get(self.key(directory, path))
                if decision in ("keep", "reject"):
                    if decision == "reject":
                        found.add(path)
                    break
        return found

    def converted(self, src: Path, dst: Path) -> None:
        """Give a finished conversion its original's marks."""
        self._follow(src, dst, replace=True)

    def recovered(self, src: Path, dst: Path) -> None:
        """The same for a conversion an earlier run was interrupted in. That
        run may have got as far as moving the marks, so none are dropped."""
        self._follow(src, dst, replace=False)

    def _follow(self, src: Path, dst: Path, replace: bool) -> None:
        # Read fresh each time rather than held for the run, which may last
        # hours: whatever photo-slap saved meanwhile has to survive.
        with self._lock:
            marks = self._marks(src.parents)
            marks.move(src, dst, keep=src.exists(), replace=replace)
            marks.save()
