"""Cancelling jobs in every state: queued, reading, translating, in a batch; and after a restart."""
import subprocess
import sys
import threading
import time

import pytest

from fastapi.testclient import TestClient

from captionizerr import cancel, media
from captionizerr.app import create_app
from captionizerr.store import Store

from test_m4 import SAME, FakeBatch, settings
from test_service import HAS_FFMPEG, KEY, FakeProvider, make_video

ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg needed")
COST = (1000 * 4 + 800 * 20) / 1e6            # one FakeProvider request


def service(tmp_path, provider=FakeProvider, **kw):
    app = create_app(settings(tmp_path, **kw), provider_factory=provider, start_worker=False)
    app.state.store.save_settings({"_setup_done": True})
    return app, app.state.store, app.state.worker


def ours(tmp_path):
    return [p.name for p in (tmp_path / "lib").rglob("*captionizerr*")]


# ------------------------------------------------------------------ the helper
def test_run_is_killed_at_once_and_only_inside_a_scope():
    ev = threading.Event()
    threading.Timer(0.3, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(cancel.Cancelled), cancel.scope(ev):
        cancel.run([sys.executable, "-c", "import time; time.sleep(30)"])
    assert time.monotonic() - t0 < 5
    cancel.check()                                            # no scope any more: nothing to cancel
    assert cancel.run([sys.executable, "-c", "print('x' * 200000)"], text=True).stdout.strip() == "x" * 200000
    with pytest.raises(subprocess.CalledProcessError) as e:
        cancel.run([sys.executable, "-c", "import sys; sys.exit('Invalid argument')"], check_code=True, text=True)
    assert "Invalid argument" in e.value.stderr


# ------------------------------------------------------------------ not running
@pytest.mark.parametrize("state", ["queued", "waiting_source", "paused_budget"])
def test_cancel_before_it_runs_then_retry(tmp_path, state):
    app, store, w = service(tmp_path)
    j = store.enqueue("radarr", "Northwind (2020)", "/x/n.mkv", "ru", "northwind")
    if state == "waiting_source":
        store.set_waiting(j.id, "asked Bazarr")
    elif state != "queued":
        store.set_state(j.id, state, "x")
    assert w.cancel(j.id)[0]
    assert store.get(j.id).state == "cancelled" and store.next_queued() is None
    assert w.cancel(j.id) == (False, "it is not queued or running")
    w.check_waiting()
    assert store.resume_paused() == 0 and store.get(j.id).state == "cancelled"
    assert store.requeue(j.id) and store.next_queued().id == j.id


def test_cancelled_stays_cancelled_whatever_the_worker_reports(tmp_path):
    store = Store(tmp_path / "t.db")
    j = store.enqueue("sonarr", "Show S01E01", "/x/a.mkv", "ru", None)
    store.next_queued()
    store.cancel(j.id)
    store.set_state(j.id, "running", "x")
    store.set_waiting(j.id, "x")
    store.to_live(j.id, "x")
    store.finish(j.id, "failed", "x", cost_usd=0.2)
    assert not store.set_batched(j.id, "b", "x", 1.0)
    got = store.get(j.id)
    assert got.state == "cancelled" and got.cost_usd == 0.2   # but money spent is still recorded
    assert Store(tmp_path / "t.db").requeue_interrupted() == 0 and store.get(j.id).state == "cancelled"


# ------------------------------------------------------------------ running
@ffmpeg
def test_cancel_while_reading_stops_ffmpeg_and_leaves_nothing(tmp_path, monkeypatch):
    app, store, w = service(tmp_path)
    v = make_video(tmp_path / "lib/Show", "Show S01E01.mkv")
    j = store.enqueue("sonarr", "Show S01E01", str(v), "ru", None)
    real, started = cancel.run, threading.Event()

    def slow(args, **kw):
        started.set()
        return real([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
    monkeypatch.setattr(media.cancel, "run", slow)
    t = threading.Thread(target=w.process, args=(store.next_queued(),))
    t.start()
    assert started.wait(10) and w.stopping(j.id)
    assert w.cancel(j.id)[0]
    t.join(5)
    assert not t.is_alive() and not w.stopping(j.id)
    got = store.get(j.id)
    assert got.state == "cancelled" and "no subtitle file was written" in got.detail and got.cost_usd == 0
    assert ours(tmp_path) == [] and list((tmp_path / "config/cache").iterdir()) == []


@ffmpeg
def test_cancel_while_translating_starts_no_new_request_and_keeps_the_cost(tmp_path):
    calls = []

    class Slow(FakeProvider):
        max_cues = 3                                          # the episode takes three requests

        def complete(self, system, context, work):
            calls.append(work)
            assert w.cancel(j.id)[0]                          # pressed while the first one is being answered
            return super().complete(system, context, work)
    app, store, w = service(tmp_path, Slow)
    v = make_video(tmp_path / "lib/Show", "Show S01E01.mkv")
    j = store.enqueue("sonarr", "Show S01E01", str(v), "ru", None)
    w.process(store.next_queued())
    got = store.get(j.id)
    assert len(calls) == 1 and got.state == "cancelled" and ours(tmp_path) == []
    assert got.cost_usd == pytest.approx(COST) and store.spent() == pytest.approx(COST) and "$0.02" in got.detail
    assert got.model == "claude-opus-5-5" and '"output_tokens": 800' in got.usage


@ffmpeg
def test_cancel_during_the_last_request_writes_nothing(tmp_path):
    class Slow(FakeProvider):
        def complete(self, system, context, work):
            w.cancel(j.id)
            return super().complete(system, context, work)
    app, store, w = service(tmp_path, Slow)
    v = make_video(tmp_path / "lib/Show", "Show S01E01.mkv")
    j = store.enqueue("sonarr", "Show S01E01", str(v), "ru", None)
    w.process(store.next_queued())
    assert store.get(j.id).state == "cancelled" and ours(tmp_path) == []


@ffmpeg
def test_too_late_once_the_file_is_being_written(tmp_path, monkeypatch):
    app, store, w = service(tmp_path)
    v = make_video(tmp_path / "lib/Show", "Show S01E01.mkv")
    j = store.enqueue("sonarr", "Show S01E01", str(v), "ru", None)
    import captionizerr.worker as worker
    real, answers = worker.write_next_to, []

    def writing(*a, **k):
        answers.append(w.cancel(j.id))
        return real(*a, **k)
    monkeypatch.setattr(worker, "write_next_to", writing)
    w.process(store.next_queued())
    assert answers[0][0] is False and "too late" in answers[0][1]
    assert store.get(j.id).state == "done" and len(ours(tmp_path)) == 1


# ------------------------------------------------------------------ batches
class Batch(FakeBatch):
    status, cancelled = "in_progress", []

    def batch_status(self, bid):
        return Batch.status

    def cancel_batch(self, bid):
        Batch.cancelled.append(bid)


def two_in_a_batch(tmp_path):
    Batch.status, Batch.cancelled = "in_progress", []
    app, store, w = service(tmp_path, Batch, batch_min_wait_s=0)
    jobs = [store.enqueue("manual", f"Show S01E0{n}", str(make_video(tmp_path / "lib/Show", f"Show S01E0{n}.mkv")),
                          "ru", None, "batch") for n in (1, 2)]
    w.submit_batch()
    assert {store.get(j.id).state for j in jobs} == {"batched"}
    return store, w, *jobs


@ffmpeg
def test_batch_is_cancelled_only_when_no_other_job_needs_it(tmp_path):
    store, w, a, b = two_in_a_batch(tmp_path)
    held = store.reserved()
    ok, what = w.cancel(a.id)
    assert ok and "Other jobs share the batch" in what and Batch.cancelled == []
    assert store.reserved() == pytest.approx(held)            # may still be charged
    ok, what = w.cancel(b.id)
    assert ok and "may still be charged" in what and len(Batch.cancelled) == 1
    w.poll_batches()                                          # still stopping: asked again, nothing settled
    assert len(Batch.cancelled) == 2 and store.settling()
    Batch.status = "ended"
    w.poll_batches()
    assert store.settling() == {} and store.reserved() == 0
    for j in (a, b):                                          # the fake finished both parts: charged at half price
        got = store.get(j.id)
        assert got.state == "cancelled" and got.cost_usd == pytest.approx(COST / 2)
    assert ours(tmp_path) == []


@ffmpeg
def test_retry_of_a_cancelled_batch_job_still_books_the_old_charge(tmp_path):
    store, w, a, b = two_in_a_batch(tmp_path)
    w.cancel(a.id)
    assert store.requeue(a.id)
    Batch.status = "ended"
    w.poll_batches()
    assert store.get(b.id).state == "done" and store.get(b.id).cost_usd == pytest.approx(COST / 2)
    got = store.get(a.id)
    assert got.state == "queued" and got.cost_usd == pytest.approx(COST / 2)


@ffmpeg
def test_cancel_while_the_batch_is_being_submitted(tmp_path):
    class Racing(Batch):
        def submit_batch(self, items):
            w.cancel(j.id)
            return super().submit_batch(items)
    Batch.status = "in_progress"
    app, store, w = service(tmp_path, Racing, batch_min_wait_s=0)
    v = make_video(tmp_path / "lib/Show", "Show S01E01.mkv")
    j = store.enqueue("manual", "Show S01E01", str(v), "ru", None, "batch")
    w.submit_batch()
    assert store.get(j.id).state == "cancelled" and [*store.settling().values()] == [[j.id]] and store.reserved() > 0


def test_anthropic_cancels_the_batch():
    from types import SimpleNamespace as NS

    from captionizerr.providers.anthropic_provider import AnthropicProvider
    seen = []
    client = NS(messages=NS(batches=NS(cancel=seen.append)))
    AnthropicProvider(client=client).cancel_batch("msgbatch_1")
    assert seen == ["msgbatch_1"]


# ------------------------------------------------------------------ web and API
def test_api_and_buttons(tmp_path):
    app, store, w = service(tmp_path)
    c = TestClient(app)
    j = store.enqueue("sonarr", "Show S01E01", "/x/a.mkv", "ru", "show")
    assert f'action="/jobs/{j.id}/cancel"' in c.get("/").text and "Cancel</button>" in c.get(f"/jobs/{j.id}").text
    assert c.post(f"/api/jobs/{j.id}/cancel").status_code == 401
    assert c.post(f"/jobs/{j.id}/cancel").status_code == 403   # not from our own page
    h = {"X-Api-Key": KEY}
    assert c.post("/api/jobs/999/cancel", headers=h).status_code == 404
    assert c.post(f"/api/jobs/{j.id}/cancel", headers=h).json()["cancelled"] == j.id
    assert c.post(f"/api/jobs/{j.id}/cancel", headers=h).status_code == 409
    page = c.get(f"/jobs/{j.id}").text
    assert "Cancelled" in page and f'action="/jobs/{j.id}/cancel"' not in page and f"/jobs/{j.id}/retry" in page
    assert 'captionizerr_jobs{state="cancelled"} 1' in c.get("/metrics").text
    c.post(f"/jobs/{j.id}/retry", headers=SAME)
    assert store.get(j.id).state == "queued"
    c.post(f"/jobs/{j.id}/cancel", headers=SAME)
    assert store.get(j.id).state == "cancelled"


def test_retry_waits_until_the_cancelled_run_has_stopped(tmp_path):
    app, store, w = service(tmp_path)
    j = store.enqueue("sonarr", "Show S01E01", "/x/a.mkv", "ru", "show")
    job = store.next_queued()
    with w.working_on(job):
        w.cancel(j.id)
        r = TestClient(app).post(f"/jobs/{j.id}/retry", headers=SAME, follow_redirects=False)
        assert "still+stopping" in r.headers["location"] and store.get(j.id).state == "cancelled"
    assert store.requeue(j.id)


def test_turning_automatic_off_offers_to_cancel_the_open_import(tmp_path, monkeypatch):
    from captionizerr.arr import Arr
    app, store, w = service(tmp_path, radarr_url="http://r", radarr_key="k")
    monkeypatch.setattr(Arr, "get", lambda self, path, **k: {"id": 7, "title": "Northwind", "year": 2020})
    c = TestClient(app)
    auto = store.enqueue("radarr", "Northwind (2020)", "/x/n.mkv", "ru", "northwind-2020")
    hand = store.enqueue("manual", "Northwind (2020)", "/x/n.mkv", "de", "northwind-2020")
    assert "/library/cancel-imports" not in c.get("/library/film/7").text
    page = c.post("/library/film/7/settings", data={"title": "Northwind"}, headers=SAME).text
    assert "/library/cancel-imports" in page and "1 job started" in page
    page = c.post("/library/cancel-imports", data={"key": "northwind-2020", "back": "/library/film/7"}, headers=SAME).text
    assert "Cancelled 1 job(s)." in page and "/library/cancel-imports" not in page
    assert store.get(auto.id).state == "cancelled" and store.get(hand.id).state == "queued"
