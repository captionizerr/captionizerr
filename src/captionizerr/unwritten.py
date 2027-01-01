"""Finished translations whose subtitle file could not be written (folder permissions, full disk).

They are paid for, so they are kept in `config/failed/` and a Retry writes them without asking the
model again: `<job>.json` holds the lines, `<job>.<srt|ass>` is the same file ready to copy by hand.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from . import cues as cuesmod
from .media import Source
from .pipeline import Result
from .pricing import Usage
from .profile import Profile
from .providers.base import ProviderResult
from .validate import check, casing_metrics


def _fingerprint(doc: cuesmod.SubtitleDoc) -> str:
    """Identifies the source lines: the kept translation only fits exactly these."""
    return hashlib.sha1(json.dumps([[c.index, c.start_ms, c.end_ms, c.text] for c in doc.cues]).encode()).hexdigest()


@dataclass
class Kept:
    source: Source
    lines: str
    translations: dict[int, str]
    confirmed: set[int]

    def result(self, doc: cuesmod.SubtitleDoc, profile: Profile) -> Result | None:
        """The pipeline's result again, at no cost; None when the source is not the same any more."""
        if _fingerprint(doc) != self.lines:
            return None
        issues = check(doc.cues, self.translations, profile, confirmed_drops=self.confirmed)
        seq = [(c.index, self.translations[c.index]) for c in doc.cues if self.translations.get(c.index)]
        return Result(self.translations, issues, issues, [], self.confirmed, casing_metrics(seq))


def save(folder: Path, job_id: int, doc: cuesmod.SubtitleDoc, source: Source, res: Result) -> Path:
    """Returns the subtitle file a person could copy next to the video."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    data = {"source": {"path": str(source.path), "lang": source.lang, "origin": source.origin},
            "lines": _fingerprint(doc), "translations": res.translations, "confirmed": sorted(res.confirmed_drops)}
    tmp = folder / f"{job_id}.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / f"{job_id}.json")
    out = folder / f"{job_id}.{doc.fmt}"
    out.write_text(cuesmod.render(doc, res.translations), encoding="utf-8")
    return out


def load(folder: Path, job_id: int) -> Kept | None:
    try:
        d = json.loads((Path(folder) / f"{job_id}.json").read_text(encoding="utf-8"))
        src = d["source"]
        return Kept(Source(Path(src["path"]), src["lang"], src["origin"]), d["lines"],
                    {int(k): v for k, v in d["translations"].items()}, set(d["confirmed"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_answer(folder: Path, job_id: int, r: ProviderResult) -> None:
    """A batch's answer, kept from the moment it arrives until its subtitle is written: if the small
    live requests after it fail, or the service restarts, the paid part isn't bought again."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{job_id}.batch.tmp"
    tmp.write_text(json.dumps({"text": r.text, "usage": vars(r.usage), "model": r.model, "stop_reason": r.stop_reason},
                              ensure_ascii=False), encoding="utf-8")
    tmp.replace(folder / f"{job_id}.batch")


def load_answer(folder: Path, job_id: int) -> ProviderResult | None:
    try:
        d = json.loads((Path(folder) / f"{job_id}.batch").read_text(encoding="utf-8"))
        return ProviderResult(d["text"], Usage(**d["usage"]), d["model"], d["stop_reason"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def drop(folder: Path, job_id: int) -> None:
    for ext in ("json", "srt", "ass", "batch"):
        (Path(folder) / f"{job_id}.{ext}").unlink(missing_ok=True)
