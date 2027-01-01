"""Background worker.

One thread, one loop. Each pass:
- runs the periodic ticks: send collected backlog jobs as one Message Batch, poll open batches,
  re-check jobs waiting for Bazarr, and the daily housekeeping;
- takes the next live job (batch-mode jobs too when the provider has no Batch API) and runs it.

A job is prepared the same way for live and batch: pick a source subtitle, build the profile
and series context, check the budget. Live jobs then call the model; batch jobs send the same
main request in a batch and finish when the result comes back (missing cues and fixes run live).
"""
from __future__ import annotations

import logging
import json
import random
import re
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import bible, cancel, cues as cuesmod
from . import langs, maintenance, media, reuse, speechsync, unwritten
from .arr import Arr, radarr_id_for_path, radarr_movies, sonarr_ids_for_path
from .bazarr import Bazarr
from .config import Settings
from .jellyfin import refresh_all
from .notify import ntfy
from .pipeline import cues_to_send, first_request, translate
from .pricing import FALLBACK, charge, price
from .profile import Profile
from .providers.base import CreditError, ProviderResult
from .prompt import context_block, episode_block, system_prompt
from .store import Job, Store, month_now
from .writer import WriteRefused, check_writable, replace_own, target_path, write_next_to

log = logging.getLogger("captionizerr.worker")

TICK_BATCH_POLL = 300        # seconds between batch status checks
TICK_WAITING = 300           # between checks for a Bazarr download
CUT_PREFIX = "Source cut short:"
BUSY_PREFIX = "Video busy:"
BUSY_RETRY_S = 1800          # a file that can't be read right now is tried again every 30 minutes...
CREDIT_PREFIX = "AI credit used up:"
CREDIT_RETRY_S = 3600        # jobs paused for lack of AI credit are tried again every hour
BUSY_GIVE_UP_S = 24 * 3600   # ...for a day


def busy_read(err: str) -> bool:
    """A read failure that usually passes: the file is open elsewhere (seeding torrent on a network
    share, a lease or lock), not missing or broken."""
    return any(x in err for x in ("Invalid argument", "Resource busy", "Device or resource busy",
                                   "Permission denied", "Stale file handle", "Input/output error"))
SIDECAR_SETTLE = 120         # a new sidecar must be this old (Bazarr syncs right after download)
MAINTENANCE_EVERY = 86400


@dataclass
class Prepared:
    video: Path
    doc: cuesmod.SubtitleDoc
    profile: Profile
    context: str | None
    source: media.Source
    reuse: "reuse.Reuse | None" = None      # translations carried over from a replaced release
    previous: Path | None = None            # that release's (orphaned) translation file
    warning: str = ""                       # the source is incomplete: said in the job detail, job goes to review
    note: str = ""                          # worth saying in the detail, no review needed


class Worker:
    def __init__(self, settings: Settings, store: Store, provider_factory):
        self.s, self.store, self.provider_factory = settings, store, provider_factory
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.current: Job | None = None
        self._last: dict[str, float] = {}
        self._batch_cap: tuple | None = None
        self._stops: dict[int, threading.Event] = {}     # jobs being worked on -> their cancel signal
        self._writing: set[int] = set()                  # ...of which past the point of no return
        self._cancel_lock = threading.Lock()

    # ------------------------------------------------------------ lifecycle
    def start(self):
        t = threading.Thread(target=self._loop, name="captionizerr-worker", daemon=True)
        t.start()
        return t

    def wake(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    # ------------------------------------------------------------ cancelling
    @contextmanager
    def working_on(self, job: Job):
        """Everything done for one job happens in here, so that cancel() can stop it. A cancelled job
        leaves this block quietly; its row already says so, and the last word on it is added here."""
        stop = threading.Event()
        with self._cancel_lock:
            self._stops[job.id] = stop
        try:
            now = self.store.get(job.id)
            if now and now.state == "cancelled":         # between being picked up and getting here
                stop.set()
            with cancel.scope(stop):
                yield
        except cancel.Cancelled:
            pass
        finally:
            with self._cancel_lock:
                self._stops.pop(job.id, None)
                self._writing.discard(job.id)
                stopped = stop.is_set()
            if stopped:
                self._say_cancelled(job.id)

    def _say_cancelled(self, job_id: int):
        j = self.store.get(job_id)
        paid = f"; ${j.cost_usd:.2f} had already been spent" if j and j.cost_usd else ""
        self.store.cancelled_detail(job_id, f"cancelled while running; no subtitle file was written{paid}")

    def start_writing(self, job: Job):
        """From here on the job can't be cancelled: either the cancel came first and nothing is
        written, or the file is written and the job finishes."""
        with self._cancel_lock:
            cancel.check()
            self._writing.add(job.id)

    def stopping(self, job_id: int) -> bool:
        """Still being worked on (a cancelled job may be waiting for the answer to its last request)."""
        with self._cancel_lock:
            return job_id in self._stops

    def cancel(self, job_id: int) -> tuple[bool, str]:
        """Cancel a queued, waiting, paused, batched or running job. Returns (done, what happened)."""
        with self._cancel_lock:
            if job_id in self._writing:
                return False, "too late to cancel: its subtitle file is already being written"
            stop = self._stops.get(job_id)
            stopping = "cancelled; stopping. A request already sent to the AI is still charged"
            was = self.store.cancel(job_id, stopping if stop else "cancelled")
            if was is None:
                return False, "it is not queued or running"
            if stop:
                stop.set()                               # the worker adds how it ended
                return True, stopping
        what = self._cancel_in_batch(was.batch_id) if was.state == "batched" else "cancelled before it was translated"
        self.store.cancelled_detail(job_id, what)
        return True, what

    def _cancel_in_batch(self, batch_id: str) -> str:
        """The API can only cancel a whole batch, so it is cancelled once no other job needs it."""
        if batch_id in self.store.batched():
            return ("cancelled; its result will be thrown away. Other jobs share the batch, so this part "
                    "keeps running and may still be charged")
        try:
            self.batch_provider().cancel_batch(batch_id)
        except Exception as e:                           # poll_batches tries again
            log.warning("batch %s: cancel failed: %s", batch_id, e)
            return "cancelled; the batch couldn't be cancelled yet (trying again), so it may still be charged"
        return "cancelled, and so was its batch; parts that were already finished may still be charged"

    def record_step(self, job: Job):
        """For translate(on_step=...): put each request's cost on the job as soon as it is answered."""
        return lambda st: self.store.add_cost(job.id, charge(st.model, st.usage, st.batch),
                                              vars(st.usage), st.model)

    def batch_capable(self) -> bool:
        """Whether the configured provider has a Batch API. Cached per provider setting, so the
        loop doesn't build a new API client every pass."""
        key = (getattr(self.s, "provider", ""), getattr(self.s, "active_model", ""))
        if self._batch_cap is None or self._batch_cap[0] != key:
            try:
                ok = bool(getattr(self.provider_factory(), "supports_batch", False))
            except Exception:
                ok = False
            self._batch_cap = (key, ok)
        return self._batch_cap[1]

    def _loop(self):
        while not self._stop.is_set():
            n = self.store.resume_last_month()     # new month: budget resets, resume paused jobs
            if n:
                log.info("new month: resumed %d paused jobs", n)
            self.ticks()
            job = self.store.next_queued(include_batch=not self.batch_capable())
            if job is None:
                self._wake.wait(timeout=30)
                self._wake.clear()
                continue
            self.current = job
            try:
                self.process(job)
            except CreditError as e:
                self.pause_for_credit(job, e)
            except Exception as e:                  # never let one job kill the worker
                log.exception("job %s crashed", job.id)
                self.store.finish(job.id, "failed", f"{type(e).__name__}: {e}")
            finally:
                self.current = None

    def ticks(self, force: bool = False):
        now = time.time()
        for name, fn, every in (("batch_submit", self.submit_batch, 0), ("batch_poll", self.poll_batches, TICK_BATCH_POLL),
                                ("waiting", self.check_waiting, TICK_WAITING),
                                ("credit", self.retry_credit, TICK_WAITING), ("maintenance", self.maybe_maintain, 0)):
            if not force and every and now - self._last.get(name, 0) < every:
                continue
            self._last[name] = now
            try:
                fn()
            except Exception:
                log.exception("tick %s failed", name)

    # ------------------------------------------------------------ preparing a job
    def context_for(self, series_key: str | None) -> str | None:
        from .hooks import valid_key
        if not valid_key(series_key):
            return None
        f = self.s.context_dir / f"{series_key}.md"
        return f.read_text(encoding="utf-8") if f.is_file() else None

    def pinned_source(self, job: Job) -> media.Source | None:
        """The exact source a batch request was built from (its line numbers must still match)."""
        try:
            d = json.loads(job.source_pin or "{}")
            p = Path(d["path"])
            return media.Source(p, d["lang"], d["origin"]) if p.is_file() else None
        except (KeyError, ValueError, TypeError):
            return None

    def prepare(self, job: Job, provider, paid: bool = False,
                pinned: media.Source | None = None) -> Prepared | None:
        """Everything before the model call. Returns None when the job was finished or parked here.
        `paid`: the translation already exists (batch result, or kept after a failed write), so don't
        ask Bazarr for a better source, don't draft notes, and don't give up on an unwritable folder yet."""
        s, store = self.s, self.store
        video = s.map_path(job.video_path)
        if not s.in_library(video):
            store.finish(job.id, "failed", f"refused: not a video under the library roots {s.library_roots}")
            return None
        if not video.is_file():
            store.finish(job.id, "failed", f"video not found: {video}")
            return None
        if not job.redo and (target_path(video, job.lang, "srt").exists() or target_path(video, job.lang, "ass").exists()):
            store.finish(job.id, "skipped", store.EXISTS)
            store.fold_repeat_skip(job.id)
            return None
        already = ""
        try:
            present = media.target_tracks(media.probe(video)[0], job.lang)
        except subprocess.CalledProcessError:
            present = []                                     # unreadable: the source lookup below says so
        if present:
            names = ", ".join(p.title or "an untitled track" for p in present[:2])
            if s.existing_subs == "skip" and job.source in ("sonarr", "radarr") and not job.redo:
                store.finish(job.id, "skipped", f"the video already has {job.lang.upper()} subtitles ({names}); "
                                                "not translated (Settings → General). Start it by hand to translate anyway")
                return None
            already = f"the video already has {job.lang.upper()} subtitles ({names})"
            if s.existing_subs == "ask" and job.source in ("sonarr", "radarr") and not (job.redo or job.approved):
                self.ask(job, already)
                return None
        if not paid and (problem := check_writable(video)):      # before anything slow or paid
            store.finish(job.id, "failed", f"{problem}, then Retry. Nothing was translated")
            return None
        try:
            auto_sync = s.whisper_url if s.speech_sync in ("auto", "all") else ""
            src = pinned or media.find_source(video, s.cache_dir, s.source_langs, job.lang, s.any_source,
                                              speech_url=auto_sync)
        except subprocess.CalledProcessError as e:      # ffprobe/ffmpeg can't open it
            why = ((e.stderr or "") if isinstance(e.stderr, str) else "").strip().splitlines()
            reason = why[-1][-160:] if why else "ffprobe failed"
            if busy_read(reason) and self.wait_busy(job, reason):
                return None
            store.finish(job.id, "failed", f"can't read the video ({reason}); "
                                           "if the library is on a network share, check the mount and retry")
            return None
        if src and src.origin == "sidecar" and time.time() - src.path.stat().st_mtime < SIDECAR_SETTLE:
            store.set_waiting(job.id, f"{src.path.name} is brand new; waiting for Bazarr's sync to finish")
            return None
        if not src and self.may_transcribe(job):
            src = self.heard_source(job, video)
            if src is None:
                return None
        if not src:
            self.ask_bazarr(job, video)
            return None
        speech_note = ""
        sync_these = {"auto": ("sidecar", "sidecar, re-timed"), "all": ("sidecar", "sidecar, re-timed", "embedded")}
        if auto_sync and not pinned and src.origin in sync_these.get(s.speech_sync, ()):
            try:        # a downloaded subtitle: put it on the speech before translating
                path, speech_note = speechsync.synced_copy(s.whisper_url, video, src.path, src.lang, s.cache_dir)
                if path != src.path:
                    src = media.Source(path, src.lang, f"{src.origin}, synced to speech")
            except speechsync.SpeechError as e:
                speech_note = f"speech sync skipped: {e}"
        doc = cuesmod.load(src.path)
        if not cues_to_send(doc):
            store.finish(job.id, "no_source", f"the {src.lang} subtitle ({src.origin}) has no dialogue lines")
            return None
        warning = ""
        duration = media.probe(video)[1]
        cut = last_cut = media.cut_off(doc.cues, duration)
        if cut is not None and src.origin == "embedded" and media.end_confirmed(video, src.lang, doc.cues, cut, duration):
            cut = None                     # another subtitle ends there too: only the last line was stretched
        if cut is not None:
            where = f"{media.clock(cut)} of {media.clock(duration * 1000)}" if duration else media.clock(cut)
            if not paid and not job.wait_since and self._ask_bazarr_quietly(job):
                store.set_waiting(job.id, f"{CUT_PREFIX} the {src.lang} subtitle ({src.origin}) stops at {where}; "
                                          f"asked Bazarr for a complete one, translating anyway in "
                                          f"{s.bazarr_wait_hours:g} h if none arrives")
                return None
            warning = (f"incomplete source: the {src.lang} subtitle ({src.origin}) stops at {where}, so the rest of "
                       f"the video has no subtitles. Put a complete {src.lang} subtitle next to the video "
                       f"(e.g. from Bazarr) and press Re-translate")
        if src.origin == "speech" and not warning:
            warning = (f"made from the {src.lang.upper()} audio with speech recognition (the video had no subtitle "
                       "anywhere); names, overlapping voices and songs may be wrong, so give it a read")
        inside = media.stretched_inside(doc.cues, last_cut)
        if inside and not warning:
            c = inside[0]
            warning = (f"a source line at {media.clock(c.start_ms)} stayed on screen for "
                       f"{media.clock(c.end_ms - c.start_ms)}, so dialogue may be missing there; it was shortened")
        note = "a source line that stayed on screen over a minute was shortened" if media.clamp_long_cues(doc) else ""
        note = "; ".join(x for x in (speech_note, note, already) if x)
        ser = store.series(job.series_key) if job.series_key else None
        profile = s.profile(job.lang, src.lang, (ser or {}).get("tone"))
        context = self.context_for(job.series_key)
        if context is None and s.auto_notes and job.series_key and not paid:
            context = self.make_notes(job, doc, provider)
        prep = Prepared(video, doc, profile, context, src, warning=warning, note=note)
        self.find_reuse(prep, job)
        return prep

    def ask(self, job: Job, why: str) -> None:
        """Existing subtitles may be fine or bad: the user decides, from the notification or the dashboard.
        Nothing is read from the video or paid for until then."""
        s, token = self.s, secrets.token_urlsafe(24)
        if not self.store.ask(job.id, token, f"{why}. Translate anyway?"):
            return
        base = s.public_url.rstrip("/")
        label = (lambda yes: {"action": "http", "label": "Translate" if yes else "Skip", "method": "POST", "clear": True,
                              "url": f"{base}/api/ask/{token}/{'translate' if yes else 'skip'}"})
        more = " The answer also counts for other episodes of this show that are waiting by then." if job.source == "sonarr" else ""
        ntfy(s.ntfy_url, s.ntfy_topic, f"Translate {job.title}?",
             f"{why[0].upper()}{why[1:]}.{more}\nSpent this month: ${self.store.spent():.2f} of ${s.monthly_cap_usd:.2f}.",
             priority=4, tags=["question"], click=f"{base}/jobs/{job.id}" if base else None,
             actions=[label(True), label(False)] if base else None)

    def answer(self, job_id: int, yes: bool) -> int:
        """The user's answer, for this job and the episodes that share its question. Returns the jobs answered."""
        n = sum(self.store.answer(j.id, yes, "you chose to translate it" if yes else
                                  "the video already has subtitles in this language; you chose not to translate it")
                for j in self.store.same_question(job_id))
        if n and yes:
            self.wake()
        return n

    def find_reuse(self, prep: Prepared, job: Job) -> None:
        """An upgrade left our old translation behind: carry it over if the dialogue matches."""
        try:
            old = reuse.predecessor(prep.video, job.lang, self.s.VIDEO_EXT)
            src_key = old
            if not old:
                # our file for this very video was deleted (an *arr upgrade or upgrade loop): use our own copy
                src_key = target_path(prep.video, job.lang, prep.doc.fmt)
                old = None if src_key.exists() else reuse.kept(self.s.data_dir / "kept", src_key)
            if not old:
                return
            old_src = reuse.stored_source(self.s.data_dir / "sources", src_key)
            r = reuse.align(prep.doc, cuesmod.load(old), cuesmod.load(old_src[0]) if old_src else None)
            log.info("job %s: previous release %s matches %.0f%% (%s)", job.id, old.name, 100 * r.coverage, r.method)
            if r.coverage >= reuse.MIN_COVERAGE:
                prep.reuse = r
                prep.previous = old if src_key == old else None   # a kept copy isn't in the library: nothing to clear
        except Exception as e:
            log.warning("job %s: reuse check failed: %s", job.id, e)

    def estimate(self, provider, doc, profile, context) -> float:
        """Free token count of the real prompt, plus output at the calibrated ratio (0.85x episode input)."""
        episode = episode_block(cues_to_send(doc))
        try:
            n_in = provider.count_tokens(system_prompt(profile), context_block(context), episode)
            n_ep = provider.count_tokens("", "", episode)
        except Exception:
            n_in = n_ep = int(len(episode) / 2.5)
        p_in, p_out, _ = price(provider.model) or FALLBACK
        return (n_in * 1.15 * p_in + n_ep * 0.85 * 1.1 * p_out) / 1_000_000

    def over_budget(self, job: Job, est: float, reserved: float = 0.0) -> bool:
        s, store = self.s, self.store
        spent = store.spent()
        in_flight = store.reserved()          # submitted batches count as spent until their results arrive
        if spent + in_flight + reserved + est <= s.monthly_cap_usd:
            return False
        extra = f", ${in_flight:.2f} reserved for open batches" if in_flight else ""
        store.set_state(job.id, "paused_budget",
                        f"estimate ${est:.2f} would exceed the ${s.monthly_cap_usd:.2f} cap (spent ${spent:.2f}{extra})")
        if store.alert_once("cap"):
            ntfy(s.ntfy_url, s.ntfy_topic, "Captionizerr: monthly budget reached",
                 f"Spent ${spent:.2f} of ${s.monthly_cap_usd:.2f}. New translations are paused until the cap is "
                 f"raised or the month resets. Paused: {job.title}.", priority=4, tags=["warning"],
                 click=s.public_url or None)
        return True

    def pause_for_credit(self, job: Job, e: Exception):
        """The AI account is empty: keep the job and try again later, instead of failing it."""
        self.store.set_state(job.id, "paused_budget",
                             f"{CREDIT_PREFIX} the AI provider refused the request. Top up the account; "
                             f"it is tried again every hour, or press Resume. ({str(e)[:300]})")
        if self.store.alert_once("credit", time.strftime("%Y-%m-%d")):
            ntfy(self.s.ntfy_url, self.s.ntfy_topic, "Captionizerr: AI credit used up",
                 f"Top up the AI provider's account. Paused: {job.title}. Paused jobs are tried again every hour.",
                 priority=4, tags=["warning"], click=self.s.public_url or None)

    def retry_credit(self):
        if self.store.resume_prefixed(CREDIT_PREFIX, CREDIT_RETRY_S):
            self.wake()

    # ------------------------------------------------------------ live job
    def process(self, job: Job):
        with self.working_on(job):
            cancel.check()
            if job.source == "sync":
                self.resync(job)
            else:
                self.translate_job(job)

    def translate_job(self, job: Job):
        self.store.set_state(job.id, "running", "reading the video's subtitle tracks (a large file can take a few minutes)")
        provider = self.provider_factory()
        kept = unwritten.load(self.failed_dir, job.id)
        if kept:                                         # translated before, but the file couldn't be written
            prep = self.prepare(job, provider, paid=True, pinned=kept.source if kept.source.path.is_file() else None)
            if prep is None:
                return
            res = kept.result(prep.doc, prep.profile)
            if res:
                log.info("job %s: writing the translation kept from the failed attempt", job.id)
                self.finalize(job, prep, res)
                return
            log.info("job %s: the source changed since the failed attempt; translating again", job.id)
            unwritten.drop(self.failed_dir, job.id)
        answer = unwritten.load_answer(self.failed_dir, job.id)
        if answer and (pin := self.pinned_source(job)):  # a paid batch answer whose last steps didn't finish
            self.finish_answer(job, answer, provider, pin)
            return
        prep = self.prepare(job, provider)
        if prep is None:
            return
        est = self.estimate(provider, prep.doc, prep.profile, prep.context)
        if prep.reuse:
            est *= max(0.05, 1 - prep.reuse.coverage) * 2      # only the unmatched lines (and their context)
        if self.over_budget(job, est):
            return
        what = (f"re-timing the previous release ({100 * prep.reuse.coverage:.0f}% reused)" if prep.reuse
                else f"translating {len(prep.doc.cues)} cues from {prep.source.lang} ({prep.source.origin})")
        self.store.set_state(job.id, "running", f"{what}, est ${est:.2f}")
        res = translate(prep.doc, prep.profile, provider, series_context=prep.context, title=job.title,
                        log=lambda m: log.info("job %s %s", job.id, m.strip()),
                        prefilled=prep.reuse.translations if prep.reuse else None, on_step=self.record_step(job))
        self.finalize(job, prep, res)

    @property
    def failed_dir(self) -> Path:
        return self.s.data_dir / "failed"

    def resync(self, job: Job):
        """Move an existing translation onto the speech: its source's lines are found in a Whisper
        transcript and the translation follows (same lines, same times). Nothing is re-translated."""
        s, store = self.s, self.store
        if not s.whisper_url:
            store.finish(job.id, "failed", "no Whisper service set up (Settings → Connections)")
            return
        video = s.map_path(job.video_path)
        out = next((p for f in ("srt", "ass") if (p := target_path(video, job.lang, f)).is_file()), None)
        if not video.is_file() or out is None:
            store.finish(job.id, "failed", "the video or its translation is gone")
            return
        stored = reuse.stored_source(s.data_dir / "sources", out)
        if not stored:
            store.finish(job.id, "failed", "the source this translation was made from wasn't kept, so lines can't be matched")
            return
        store.set_state(job.id, "running", "listening to the audio (a few minutes per episode)")
        src = cuesmod.load(stored[0])
        try:
            moves = speechsync.sync_cues(s.whisper_url, video, stored[1], src.cues)
        except speechsync.SpeechError as e:
            if busy_read(str(e)) and self.wait_busy(job, str(e)[-160:]):
                return
            store.finish(job.id, "failed", str(e))
            return
        if moves is None:
            store.finish(job.id, "done", "too few lines were found in the speech; timing left as it was", str(out))
            return
        if not any(moves):
            store.finish(job.id, "done", speechsync.summary(moves), str(out))
            return
        self.start_writing(job)
        before = [(c.start_ms, c.end_ms) for c in src.cues]
        speechsync.apply(src.cues, moves)
        new = {b: (c.start_ms, c.end_ms) for b, c in zip(before, src.cues)}
        drops = reuse.stored_drops(s.data_dir / "sources", out)
        if drops is not None:                            # skipped lines move with the timing
            moved_start = {b[0]: n[0] for b, n in new.items()}
            reuse.store_drops(s.data_dir / "sources", out, [moved_start.get(d, d) for d in drops])
        doc = cuesmod.load(out)
        moved = 0
        for c in doc.cues:
            if (c.start_ms, c.end_ms) in new:
                c.start_ms, c.end_ms = new[(c.start_ms, c.end_ms)]
                if c.event is not None:
                    c.event.start, c.event.end = c.start_ms, c.end_ms
                moved += 1
        text = cuesmod.render(doc, {c.index: c.text for c in doc.cues})
        replace_own(out, text, s.history_dir)            # the previous timing stays in the editor's history
        reuse.keep(s.data_dir / "kept", out)
        try:
            import tempfile
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d) / f"src{stored[0].suffix}"
                src.ssa.save(str(tmp), format_="ass" if tmp.suffix == ".ass" else "srt")
                reuse.store_source(s.data_dir / "sources", out, tmp, stored[1])
        except Exception as e:
            log.warning("job %s: stored source not updated: %s", job.id, e)
        store.finish(job.id, "done", f"{speechsync.summary(moves)}; {moved} of {len(doc.cues)} translated lines follow",
                     str(out), 0.0, {}, "whisper")

    def finalize(self, job: Job, prep: Prepared, res):
        """Write the file and close the job. The cost is already on record (record_step)."""
        s, store = self.s, self.store
        self.start_writing(job)
        try:
            out_text = cuesmod.render(prep.doc, res.translations)
            existing = target_path(prep.video, job.lang, prep.doc.fmt)
            if job.redo and existing.exists():
                out = replace_own(existing, out_text, s.history_dir)    # previous version stays in editor history
            else:
                out = write_next_to(prep.video, job.lang, prep.doc.fmt, out_text)
        except WriteRefused as e:
            store.finish(job.id, "skipped", str(e))
            return
        except Exception as e:                           # paid for: keep it, so that a Retry only has to write it
            log.exception("job %s: subtitle not written", job.id)
            why = (f"can't write to {prep.video.parent} ({e.strerror or e})" if isinstance(e, OSError)
                   else f"{type(e).__name__}: {e}")
            try:
                copy = unwritten.save(self.failed_dir, job.id, prep.doc, prep.source, res)
                kept = (f"The translation is kept in config/failed/{copy.name}: fix the cause and press Retry, "
                        "it is written without translating again")
            except Exception as e2:
                log.warning("job %s: translation not kept: %s", job.id, e2)
                kept = f"The translation couldn't be kept either ({e2})"
            store.finish(job.id, "failed", f"translated, but the subtitle file wasn't written: {why}. {kept}")
            return
        unwritten.drop(self.failed_dir, job.id)
        state = "needs_review" if res.needs_review or prep.warning else "done"
        used_model = res.steps[0].model if res.steps else ""
        unpriced = res.cost() is None
        cost = sum(charge(st.model, st.usage, st.batch) for st in res.steps)
        via = " via Batch" if any(st.batch for st in res.steps) else ""
        if prep.reuse:
            via += (f"; re-timed from the previous release: {len(prep.reuse.translations)} lines reused "
                    f"({prep.reuse.method} match), {len(res.translations) - len(prep.reuse.translations)} translated")
        from .editor import FLAG_LABEL
        open_ = "".join("; open: " + ", ".join(f"#{i.index} {FLAG_LABEL.get(i.kind, i.kind.replace('_', ' '))}"
                                                 for i in res.issues_final[:4]) if res.issues_final else "")
        detail = (f"{len(res.translations)} cues from {prep.source.lang} ({prep.source.origin}){via}; "
                  f"{len(res.issues_initial)} flagged, {len(res.issues_final)} open{open_}")
        if prep.warning:
            detail = f"{prep.warning[0].upper()}{prep.warning[1:]}. " + detail
        elif prep.note:
            detail += f"; {prep.note}"
        if unpriced:   # never pretend it was free: say so where the owner will see it
            detail += f"; cost unknown: no price for {used_model}, so it is counted at ${FALLBACK[0]:g}/${FALLBACK[1]:g} per 1M tokens (set it in Settings → AI provider)"
            log.warning("job %s: no price known for %s; cost estimated", job.id, used_model)
        reuse.keep(s.data_dir / "kept", out)
        try:
            reuse.store_source(s.data_dir / "sources", out, prep.source.path, prep.source.lang)
            still_open = {i.index for i in res.issues_final}
            reuse.store_drops(s.data_dir / "sources", out,
                              [c.start_ms for c in prep.doc.cues if not c.is_tag_only and c.text.strip()
                               and not (res.translations.get(c.index) or "").strip() and c.index not in still_open])
            if prep.previous:
                maintenance.quarantine(s, prep.previous)        # replaced: out of the library, kept 30 days
        except Exception as e:
            log.warning("job %s: source copy / quarantine: %s", job.id, e)
        store.finish(job.id, state, detail, str(out), model=used_model)
        forced_cost = self.translate_forced(job, prep)
        refresh_all(s, [job.video_path])
        self.notify_done(job, prep.doc, res, state, cost + forced_cost)
        total = store.spent()
        if total >= s.alert_at * s.monthly_cap_usd and store.alert_once("warn"):
            ntfy(s.ntfy_url, s.ntfy_topic, "Captionizerr: budget at "
                 f"{100 * total / s.monthly_cap_usd:.0f}%", f"Spent ${total:.2f} of ${s.monthly_cap_usd:.2f} this month.",
                 priority=3, tags=["moneybag"])

    def translate_forced(self, job: Job, prep: Prepared) -> float:
        """Also translate the forced track, if the file has one, into `….<lang>.forced.<fmt>`.
        Small (tens of lines), always live. Never fails the main job. Returns its cost."""
        s = self.s
        paid: list = []
        try:
            if not job.redo and (target_path(prep.video, job.lang, "srt", True).exists()
                                 or target_path(prep.video, job.lang, "ass", True).exists()):
                return 0.0
            src = media.find_forced(prep.video, s.cache_dir, s.source_langs, job.lang)
            if not src:
                return 0.0
            doc = cuesmod.load(src.path)
            if not cues_to_send(doc):
                return 0.0
            provider = self.provider_factory()
            res = translate(doc, s.profile(job.lang, src.lang, prep.profile.tone), provider,
                            series_context=prep.context, title=f"{job.title} (forced: foreign-language lines and signs)",
                            log=lambda m: log.info("job %s forced %s", job.id, m.strip()), on_step=paid.append)
            text = cuesmod.render(doc, res.translations)
            existing = target_path(prep.video, job.lang, doc.fmt, True)
            out = (replace_own(existing, text, self.s.history_dir) if job.redo and existing.exists()
                   else write_next_to(prep.video, job.lang, doc.fmt, text, forced=True))
            c = sum(charge(st.model, st.usage, st.batch) for st in res.steps)
            self.store.record("forced", f"{job.title}: forced track", job.video_path, job.lang, job.series_key,
                              f"{len(res.translations)} lines → {out.name}", c, vars(res.usage),
                              res.steps[0].model if res.steps else "")
            return c
        except Exception as e:
            log.warning("job %s: forced track not translated: %s", job.id, e)
            if not paid:
                return 0.0
            used = sum((st.usage for st in paid[1:]), paid[0].usage)
            c = sum(charge(st.model, st.usage) for st in paid)
            self.store.record("forced", f"{job.title}: forced track", job.video_path, job.lang, job.series_key,
                              f"not finished: {type(e).__name__}: {e}", c, vars(used), paid[0].model)
            return c

    # ------------------------------------------------------------ backlog via the Batch API
    def submit_batch(self):
        """Send every collected backlog job as one batch once the newest is `batch_min_wait_s` old
        (so a season ticked in the UI goes out together and shares the cached series context)."""
        jobs = self.store.queued_batch()
        if not jobs or not self.batch_capable():
            return
        if time.time() - max(j.created for j in jobs) < self.s.batch_min_wait_s:
            return
        provider = self.provider_factory()
        items, sent, reserved = [], [], 0.0
        for job in jobs:
            if not self.store.claim(job.id, "queued", "running", "preparing for batch"):
                continue
            with self.working_on(job):
                try:
                    cancel.check()
                    if unwritten.load(self.failed_dir, job.id) or unwritten.load_answer(self.failed_dir, job.id):
                        self.store.to_live(job.id, "already translated; only the last steps are still to be done")
                        self.wake()
                        continue
                    prep = self.prepare(job, provider)
                    if prep is None:
                        continue
                    if prep.reuse:                 # mostly carried over: a few live lines beat a batch
                        self.store.to_live(job.id, "previous release can be re-timed; running live")
                        self.wake()
                        continue
                    est = self.estimate(provider, prep.doc, prep.profile, prep.context) / 2
                    if self.over_budget(job, est, reserved):
                        continue
                    params = provider.batch_params(*first_request(prep.doc, prep.profile, prep.context, job.title))
                    cancel.check()
                    reserved += est
                    items.append((str(job.id), params))
                    sent.append((job, est, prep.source))
                except Exception as e:
                    log.exception("batch prep failed for job %s", job.id)
                    self.store.finish(job.id, "failed", f"{type(e).__name__}: {e}")
        gone = {job.id for job, _, _ in sent if self.store.get(job.id).state == "cancelled"}   # while others were prepared
        items = [x for x in items if int(x[0]) not in gone]
        sent = [x for x in sent if x[0].id not in gone]
        if not items:
            return
        try:
            bid = provider.submit_batch(items)
        except CreditError as e:
            for job, _, _ in sent:
                self.pause_for_credit(job, e)
            return
        except Exception as e:
            for job, _, _ in sent:
                self.store.finish(job.id, "failed", f"batch submit failed: {e}")
            return
        for job, est, src in sent:
            if not self.store.set_batched(job.id, bid, f"in batch {bid} (est ${est:.2f}); results within 24 h", est,
                                          json.dumps({"path": str(src.path), "lang": src.lang, "origin": src.origin})):
                self.store.settle_later(bid, job.id, est)        # cancelled during the submit: may be charged
        log.info("submitted batch %s with %d jobs, est $%.2f", bid, len(sent), reserved)

    def batch_provider(self):
        """Batches are always Anthropic's. If the owner switched to another provider while a batch
        was open, still collect it with Anthropic instead of stranding the jobs."""
        p = self.provider_factory()
        if getattr(p, "supports_batch", False):
            return p
        from .providers.anthropic_provider import AnthropicProvider
        return AnthropicProvider(model=self.s.model, effort=self.s.effort, api_key=self.s.anthropic_key or None)

    def poll_batches(self):
        groups, settling = self.store.batched(), self.store.settling()
        if not groups and not settling:
            return
        provider = self.batch_provider()
        for bid in list(dict.fromkeys([*groups, *settling])):
            jobs = groups.get(bid, [])
            try:
                status = provider.batch_status(bid)
                if status != "ended":
                    if not jobs and status == "in_progress":     # only cancelled jobs left in it
                        provider.cancel_batch(bid)
                    continue
                results = provider.batch_results(bid)
            except Exception as e:
                log.warning("batch %s: %s", bid, e)
                continue
            for job_id in settling.get(bid, []):                 # cancelled, but this part was finished: charged
                r = results.get(str(job_id))
                if self.store.settled(bid, job_id) and isinstance(r, ProviderResult):
                    self.store.add_cost(job_id, charge(r.model, r.usage, True), vars(r.usage), r.model)
            for job in jobs:
                self.finish_batched(job, results.get(str(job.id)), provider)

    def finish_batched(self, job: Job, result, provider):
        store = self.store
        if not store.claim(job.id, "batched", "running", "batch result arrived; checking and fixing"):
            return
        if result is None or isinstance(result, Exception):
            # refusals (no fallback inside a batch), expiry and errors: run it live instead
            store.to_live(job.id, f"batch: {result or 'no result'}; retrying live")
            self.wake()
            return
        store.add_cost(job.id, charge(result.model, result.usage, True), vars(result.usage), result.model)
        try:
            unwritten.save_answer(self.failed_dir, job.id, result)
        except OSError as e:                             # a safety net only: carry on without it
            log.warning("job %s: batch answer not kept: %s", job.id, e)
        with self.working_on(job):
            try:
                cancel.check()
                self.finish_answer(job, result, provider, self.pinned_source(job))
            except CreditError as e:
                self.pause_for_credit(job, e)
            except Exception as e:
                log.exception("batch job %s failed", job.id)
                store.finish(job.id, "failed", f"{type(e).__name__}: {e}")

    def finish_answer(self, job: Job, result: ProviderResult, provider, pin: "media.Source | None"):
        """From a batch's (already charged) main answer to the subtitle file."""
        prep = self.prepare(job, provider, paid=True, pinned=pin)
        if prep is None:
            return
        res = translate(prep.doc, prep.profile, provider, series_context=prep.context, title=job.title,
                        log=lambda m: log.info("job %s %s", job.id, m.strip()), first=result,
                        on_step=self.record_step(job))
        self.finalize(job, prep, res)

    # ------------------------------------------------------------ Bazarr fallback
    def may_transcribe(self, job: Job) -> bool:
        """Last resort, after Bazarr (when there is one) has had its chance."""
        s = self.s
        if not (s.whisper_url and s.speech_source):
            return False
        if not Bazarr(s.bazarr_url, s.bazarr_key).configured:
            return True
        return bool(job.wait_since) and time.time() - job.wait_since > s.bazarr_wait_hours * 3600

    def heard_source(self, job: Job, video: Path) -> "media.Source | None":
        """A subtitle made from the audio with Whisper. None: the job was finished or parked here."""
        s, store = self.s, self.store
        store.set_state(job.id, "running", "no subtitle anywhere: making one from the audio with Whisper "
                                           "(a few minutes per episode, longer for a film)")
        try:
            dur = media.probe(video)[1] or 0.0
            path, lang, n = speechsync.transcript_file(
                s.whisper_url, video, s.source_langs, s.cache_dir, dur, max_line=s.max_line,
                on_progress=lambda done, total: store.set_state(
                    job.id, "running", f"making a subtitle from the audio with Whisper: {100 * done // max(1, total)}%"))
        except speechsync.SpeechError as e:
            if busy_read(str(e)) and self.wait_busy(job, str(e)[-160:]):
                return None
            store.finish(job.id, "no_source", f"no subtitle anywhere, and making one from the audio failed: {e}")
            return None
        except subprocess.CalledProcessError as e:
            store.finish(job.id, "no_source", f"no subtitle anywhere, and the audio can't be read: {str(e)[-160:]}")
            return None
        if langs.same(lang, job.lang):
            store.finish(job.id, "no_source", f"no subtitle anywhere, and the audio is already in {job.lang.upper()}")
            return None
        log.info("job %s: %d lines made from the %s audio", job.id, n, lang)
        return media.Source(path, lang, "speech")

    def ask_bazarr(self, job: Job, video: Path):
        s, store = self.s, self.store
        want = ", ".join(s.source_langs)
        bz = Bazarr(s.bazarr_url, s.bazarr_key)
        if not bz.configured:
            store.finish(job.id, "no_source", f"no text subtitle in {want} (or any other language) in or next to the "
                                              "file; set up Bazarr to fetch one")
            return
        if job.wait_since:
            if time.time() - job.wait_since > s.bazarr_wait_hours * 3600:
                store.finish(job.id, "no_source", f"Bazarr found no {want} subtitle within {s.bazarr_wait_hours:g} h")
            else:
                store.set_waiting(job.id, f"waiting for Bazarr to download a {want} subtitle")
            return
        try:
            asked = self._bazarr_request(bz, job)
        except Exception as e:
            store.finish(job.id, "no_source", f"no source subtitle, and asking Bazarr failed: {e}")
            return
        if not asked:
            store.finish(job.id, "no_source", "no source subtitle; Sonarr/Radarr don't know this file, so Bazarr can't search")
            return
        store.set_waiting(job.id, f"asked Bazarr for a {want} subtitle; checking every few minutes")

    def wait_busy(self, job: Job, reason: str) -> bool:
        """Park a job whose video can't be read right now; False once it has waited a day."""
        if job.wait_since and job.detail.startswith(BUSY_PREFIX) and time.time() - job.wait_since > BUSY_GIVE_UP_S:
            return False
        self.store.set_waiting(job.id, f"{BUSY_PREFIX} can't read the video right now ({reason}); it is probably "
                                       "still being seeded or is open elsewhere. Trying again every 30 minutes for a day")
        return True

    def _ask_bazarr_quietly(self, job: Job) -> bool:
        """Ask Bazarr for a better source without failing the job when it can't help."""
        bz = Bazarr(self.s.bazarr_url, self.s.bazarr_key)
        if not bz.configured:
            return False
        try:
            return self._bazarr_request(bz, job)
        except Exception as e:
            log.info("job %s: asking Bazarr for a complete source failed: %s", job.id, e)
            return False

    def _bazarr_request(self, bz: Bazarr, job: Job) -> bool:
        s = self.s
        langs = [l for l in s.source_langs if l != job.lang][:2] or ["en"]
        if s.sonarr_url and s.sonarr_key and job.source != "radarr":
            ids = sonarr_ids_for_path(Arr(s.sonarr_url, s.sonarr_key), job.video_path)
            if ids:
                for l in langs:
                    bz.request_episode(ids[0], ids[1], l)
                return True
        if s.radarr_url and s.radarr_key and job.source != "sonarr":
            rid = radarr_id_for_path(Arr(s.radarr_url, s.radarr_key), job.video_path)
            if rid:
                for l in langs:
                    bz.request_movie(rid, l)
                return True
        return False

    def check_waiting(self):
        s = self.s
        for job in self.store.waiting_answers():          # replaced or deleted meanwhile: the question is void
            video = s.map_path(job.video_path)
            if not video.is_file() and any(Path(r).is_dir() and any(Path(r).iterdir()) for r in s.library_roots
                                           if video.is_relative_to(r)):
                self.store.answer(job.id, False, "the video was replaced or deleted before you answered")
        for job in self.store.waiting():
            if job.detail.startswith(BUSY_PREFIX):        # retried by time, not by a new subtitle file
                if time.time() - job.updated >= BUSY_RETRY_S:
                    self.store.claim(job.id, "waiting_source", "queued", job.detail)
                    self.wake()
                continue
            video = s.map_path(job.video_path)
            if not video.is_file():
                self.store.finish(job.id, "failed", f"video not found: {video}")
                continue
            side = [p for p, l, _ in media.sidecars(video) if l != job.lang]
            settled = [p for p in side if time.time() - p.stat().st_mtime >= SIDECAR_SETTLE]
            if job.detail.startswith(CUT_PREFIX):   # only a subtitle that arrived after we asked can help
                settled = [p for p in settled if p.stat().st_mtime > job.wait_since]
            if settled:
                self.store.claim(job.id, "waiting_source", "queued", f"source arrived: {settled[0].name}")
                self.wake()
            elif job.wait_since and time.time() - job.wait_since > s.bazarr_wait_hours * 3600:
                if job.detail.startswith(CUT_PREFIX) or (s.whisper_url and s.speech_source):
                    # an incomplete source is used as it is; no source at all is made from the audio
                    self.store.claim(job.id, "waiting_source", "queued",
                                     "no complete subtitle arrived; translating the incomplete one"
                                     if job.detail.startswith(CUT_PREFIX) else
                                     "Bazarr found nothing; making a subtitle from the audio")
                    self.wake()
                    continue
                self.store.finish(job.id, "no_source",
                                  f"Bazarr found no {', '.join(s.source_langs)} subtitle within {s.bazarr_wait_hours:g} h")

    # ------------------------------------------------------------ housekeeping
    def maybe_maintain(self):
        last = (self.store.load_settings().get("_maintenance_last") or {}).get("at", 0)
        if time.time() - last >= MAINTENANCE_EVERY:
            maintenance.run(self.s, self.store)

    # ------------------------------------------------------------ series notes
    def make_notes(self, job: Job, doc, provider) -> str | None:
        """First episode of a series without notes: draft them from the overview + this episode."""
        s, store = self.s, self.store
        if store.spent() + 0.5 > s.monthly_cap_usd:
            return None
        title = (store.series(job.series_key) or {}).get("title") or job.title.rsplit(" S", 1)[0]
        overview = ""
        episode = bool(re.search(r"[Ss]\d{1,2}[Ee]\d{1,3}", job.title + Path(job.video_path).name))
        if not episode and s.radarr_url and s.radarr_key:
            try:
                for x in radarr_movies(Arr(s.radarr_url, s.radarr_key)):
                    if x["path"] == job.video_path:
                        overview = x["overview"]
                        break
            except Exception as e:
                log.warning("notes: Radarr lookup failed: %s", e)
        elif episode and s.sonarr_url and s.sonarr_key:
            try:
                from .arr import sonarr_series
                from .hooks import slug
                for x in sonarr_series(Arr(s.sonarr_url, s.sonarr_key)):
                    if slug(x["title"]) == job.series_key:
                        title, overview = x["title"], x["overview"]
                        break
            except Exception as e:                       # notes are a bonus, never block the job
                log.warning("notes: Sonarr lookup failed: %s", e)
        cancel.check()
        try:
            text, res = bible.generate_notes(provider, title, overview, job.lang, doc.cues)
        except Exception as e:
            log.warning("notes: generation failed for %s: %s", job.series_key, e)
            return None
        if not text.strip():
            return None
        s.context_dir.mkdir(parents=True, exist_ok=True)
        f = s.context_dir / f"{job.series_key}.md"
        if f.exists():                                   # someone wrote notes meanwhile: theirs win
            return f.read_text(encoding="utf-8")
        f.write_text(text.strip() + "\n", encoding="utf-8")
        kind = "series notes" if episode else "film notes"
        store.record("notes", f"{title}: {kind} drafted", job.video_path, job.lang, job.series_key,
                     (f"auto-generated from {'the overview and ' if overview else ''}this {'episode' if kind == 'series notes' else 'film'}; "
                     f"edit them on the {'series' if kind == 'series notes' else 'film'} page"),
                     charge(res.model, res.usage), vars(res.usage), res.model)
        return text

    def notify_done(self, job: Job, doc, res, state: str, cost: float):
        by = {c.index: c for c in doc.cues}
        flagged = [i.index for i in res.issues_initial if res.translations.get(i.index)]
        pool = [n for n, t in res.translations.items() if t and n in by and len(by[n].text) > 15]
        pick = list(dict.fromkeys(flagged[:4] + random.sample(pool, min(10, len(pool)))))[:10]
        lines = [f"• {by[n].text.replace(chr(10), ' ')}\n  → {res.translations[n].replace(chr(10), ' ')}" for n in sorted(pick)]
        head = "needs review: " + "; ".join(f"#{i.index} {i.kind}" for i in res.issues_final[:5]) + "\n\n" \
            if state == "needs_review" else ""
        ntfy(self.s.ntfy_url, self.s.ntfy_topic,
             f"Subtitles ({job.lang}) ready: {job.title}",
             f"{head}${cost:.2f} · spot-check:\n\n" + "\n".join(lines),
             priority=4 if state == "needs_review" else 2, tags=["speech_balloon"], click=self.s.public_url or None)
