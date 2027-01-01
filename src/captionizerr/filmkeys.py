"""Film notes and settings used to be keyed by the title alone; since 0.3.12 the year is part of the key.

`migrate` (once, at start) moves what films with a job history have; `adopt` copies what a film
without any job has, the first time it is looked up.
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

from .hooks import film_key, valid_key

log = logging.getLogger("captionizerr.filmkeys")
MARK = "_film_keys"
_FILM = re.compile(r"^(.+) \((\d{4})\)$")
_EPISODE = re.compile(r"[Ss]\d{1,2}[Ee]\d{1,3}")


def old_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "unknown"


def _files(s, key: str) -> list[Path]:
    return [Path(s.context_dir) / f"{key}.md", Path(s.feedback_dir) / f"{key}.jsonl"]


def _carry(s, store, old: str, new: str, move: bool) -> bool:
    """Notes, corrections and settings from `old` to `new`; whatever `new` already has wins."""
    did = False
    for a, b in zip(_files(s, old), _files(s, new)):
        if a.is_file() and not b.exists():
            (shutil.move if move else shutil.copy2)(str(a), str(b))
            did = True
    row = store.series(old)
    if row and not store.series(new):
        store.save_series(new, row["title"], row["enabled"], row["langs"], row["tone"])
        did = True
        if move:
            store.delete_series(old)
    return did


def migrate(s, store) -> int:
    """Returns the number of films whose key changed."""
    if store.load_settings().get(MARK):
        return 0
    films = []
    for video, title, key in store.film_jobs():          # oldest first: it is the one that drafted the notes
        m = _FILM.match(title)
        if m and not _EPISODE.search(Path(video).name) and key == old_key(m.group(1)):
            new = film_key(m.group(1), m.group(2))
            if new != key and (video, key, new) not in films:
                films.append((video, key, new))
    for video, old, new in films:
        store.rekey(video, old, new)
    for old, new in dict.fromkeys((o, n) for _, o, n in films):
        _carry(s, store, old, new, move=not store.key_in_use(old))
    store.save_settings({MARK: 1})
    if films:
        log.info("notes of %d film(s) now carry the year in their key", len(films))
    return len(films)


def adopt(s, store, title: str, year) -> str:
    """The film's key, with notes and settings saved under the old one copied over if nothing else uses them."""
    new, old = film_key(title, year), old_key(title)
    if new != old and valid_key(old) and old != "unknown" and not store.key_in_use(old):
        if not store.series(new) and not any(p.exists() for p in _files(s, new)):
            _carry(s, store, old, new, move=False)
    return new
