"""Asking before translating, and the 0.3.12 fixes (prices, new month, kept batch answers, film keys)."""
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from captionizerr import media as M
from captionizerr import unwritten
from captionizerr import worker as W
from captionizerr.app import create_app
from captionizerr.hooks import film_key, slug
from captionizerr.media import SubStream
from captionizerr.pricing import Usage, charge, cost
from captionizerr.providers.base import CreditError, RefusalError
from test_m4 import SAME, FakeBatch, ffmpeg, settings
from test_service import KEY, FakeProvider, make_video


@pytest.fixture
def asking(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(W, "ntfy", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(M, "probe", lambda v: ([SubStream(3, "subrip", "rus", "Full", False, False)], 7300.0))
    monkeypatch.setattr(M, "find_source", lambda *a, **k: None)
    s = settings(tmp_path, existing_subs="ask", public_url="http://host:8095/", ntfy_url="http://n", ntfy_topic="t",
                 ui_password="secret")
    app = create_app(s, provider_factory=FakeProvider, start_worker=False)
    st, w = app.state.store, app.state.worker

    def add(title, name, source="radarr", key="example-2000"):
        v = tmp_path / "lib" / name
        v.parent.mkdir(parents=True, exist_ok=True)
        v.write_bytes(b"x")
        j = st.enqueue(source, title, str(v), "ru", key)
        w.process(st.next_queued())
        return j.id
    return app, st, w, add, sent


def path_of(url):
    return url.removeprefix("http://host:8095")


def test_ask_with_buttons_then_translate(asking):
    app, st, w, add, sent = asking
    c = TestClient(app)
    j = add("Example (2000)", "Example.mkv")
    assert st.get(j).state == "waiting_answer" and st.next_queued() is None
    yes, no = sent[0][1]["actions"]
    assert (yes["label"], no["label"], yes["method"]) == ("Translate", "Skip", "POST")
    assert sent[0][1]["click"] == f"http://host:8095/jobs/{j}"
    assert c.get(path_of(yes["url"])).status_code in (401, 405)            # a link preview answers nothing
    assert st.get(j).state == "waiting_answer"
    listed = c.get("/api/jobs", headers={"X-Api-Key": KEY}).json()
    assert "ask_token" not in listed[0]
    assert c.post(path_of(yes["url"])).json() == {"answered": 1, "choice": "translate"}   # no login needed
    assert c.post(path_of(no["url"])).status_code == 410                   # the token works once
    w.process(st.next_queued())
    assert st.get(j).state not in ("waiting_answer", "skipped") and len(sent) == 1        # not asked again


def test_ask_then_skip_and_guessing_locks_out(asking):
    app, st, w, add, sent = asking
    c = TestClient(app)
    j = add("Example (2000)", "Example.mkv")
    assert c.post(path_of(sent[0][1]["actions"][1]["url"])).json()["choice"] == "skip"
    assert st.get(j).state == "skipped" and not st.asked("")
    codes = [c.post("/api/ask/guess/translate").status_code for _ in range(12)]
    assert codes[0] == 410 and codes[-1] == 429


def test_one_question_per_show(asking):
    app, st, w, add, sent = asking
    ids = [add(f"Show S01E0{i}", f"Show/Show S01E0{i}.mkv", "sonarr", "show") for i in (1, 2, 3)]
    other = add("Other S01E01", "Other/Other S01E01.mkv", "sonarr", "other")
    assert len(sent) == 2
    assert w.answer(ids[1], True) == 3
    assert {st.get(i).state for i in ids} == {"queued"} and st.get(other).state == "waiting_answer"


def test_answer_on_the_web_by_hand_and_when_the_video_goes(asking, tmp_path):
    app, st, w, add, sent = asking
    app.state.settings.ui_password = ""
    c = TestClient(app)
    a, b, d = add("A (2000)", "A.mkv"), add("B (2000)", "B.mkv"), add("D (2000)", "D.mkv")
    assert f'action="/jobs/{a}/answer"' in c.get("/?msg=x").text and "Your answer needed" in c.get(f"/jobs/{a}").text
    assert c.post(f"/jobs/{a}/answer", data={"choice": "skip"}).status_code == 403
    c.post(f"/jobs/{a}/answer", data={"choice": "skip"}, headers=SAME, follow_redirects=False)
    assert st.get(a).state == "skipped"
    assert st.enqueue("manual", "B", st.get(b).video_path, "ru", None).id == b and st.get(b).state == "queued"
    Path(st.get(d).video_path).unlink()
    w.check_waiting()
    assert st.get(d).state == "skipped" and "replaced or deleted" in st.get(d).detail
    r = c.post("/settings/general", data={"languages": "ru", "existing_subs": "ask"}, headers=SAME, follow_redirects=False)
    assert r.status_code == 303 and app.state.settings.existing_subs == "ask"


def test_unpriced_model_counts_against_the_cap():
    u = Usage(1_000_000, 1_000_000)
    assert cost("mystery", u) is None and charge("mystery", u) == 24.0 and charge("mystery", u, True) == 12.0
    assert charge("claude-opus-5-6", u) == 24.0 and charge("claude-sonnet-5-6", u) == 12.0


def test_paused_last_month_resumes_after_a_restart(tmp_path):
    app = create_app(settings(tmp_path), provider_factory=FakeProvider, start_worker=False)
    st = app.state.store
    a, b = (st.enqueue("radarr", x, f"/x/{x}", "ru", None).id for x in "ab")
    for i in (a, b):
        st.set_state(i, "paused_budget", "estimate")
    st._q("UPDATE jobs SET updated=? WHERE id=?", (time.time() - 40 * 86400, a))
    assert st.resume_last_month() == 1
    assert (st.get(a).state, st.get(b).state) == ("queued", "paused_budget")


@ffmpeg
@pytest.mark.parametrize("error,state", [(CreditError("402: no credit"), "paused_budget"), (RefusalError("no"), "failed")])
def test_batch_answer_is_not_bought_twice(tmp_path, error, state):
    calls = []

    class P(FakeBatch):
        broken = True

        def complete(self, system, context, work):
            r = super().complete(system, context, work)
            if "Translate these cues" not in work:
                calls.append("full")
                r.text = "\n".join(r.text.splitlines()[:-1])              # one cue forgotten: a live request follows
            elif P.broken:
                raise error
            return r
    app = create_app(settings(tmp_path, batch_min_wait_s=0, auto_notes=False), provider_factory=P, start_worker=False)
    st, w = app.state.store, app.state.worker
    v = make_video(tmp_path / "lib/Show/Season 1", "Show S01E01.mkv")
    j = st.enqueue("manual", "Show S01E01", str(v), "ru", None, "batch").id
    w.submit_batch(); w.poll_batches()
    assert st.get(j).state == state and unwritten.load_answer(w.failed_dir, j)
    paid = st.get(j).cost_usd
    P.broken = False
    assert st.requeue(j)
    w.submit_batch()                                                       # not sent again: goes live
    w.process(st.next_queued())
    done = st.get(j)
    assert done.state == "done" and calls == ["full"] and not unwritten.load_answer(w.failed_dir, j)
    assert done.cost_usd == pytest.approx(paid + charge(P.model, Usage(1000, 800)))


@ffmpeg
def test_film_notes_use_radarrs_description(tmp_path, monkeypatch):
    seen = []

    class P(FakeProvider):
        def complete(self, system, context, work):
            seen.append(work)
            return super().complete(system, context, work)
    v = make_video(tmp_path / "lib/Example (2000)", "Example (2000).mkv")
    monkeypatch.setattr(W, "radarr_movies", lambda a: [{"path": "/else", "overview": "Wrong"},
                                                       {"path": str(v), "overview": "A made-up plot."}])
    app = create_app(settings(tmp_path, radarr_url="http://r", radarr_key="k"), provider_factory=P, start_worker=False)
    app.state.store.enqueue("radarr", "Example (2000)", str(v), "ru", "example-2000")
    app.state.worker.process(app.state.store.next_queued())
    assert "OVERVIEW: A made-up plot." in seen[0]


def test_film_keys():
    assert film_key("Example", 1960) != film_key("Example", 2020) != slug("Example")
    assert slug("Пример") != slug("Другой") and slug("Пример 2") != slug("Другой 2")
    assert slug("1234") == "1234" and slug("Café") == "caf" and slug("!!") == "unknown"


def test_film_keys_migrate_once(tmp_path):
    s = settings(tmp_path)
    st = create_app(s, provider_factory=FakeProvider, start_worker=False).state.store
    st._q("DELETE FROM settings")
    note = lambda k: s.context_dir / f"{k}.md"
    for k in ("solo", "twin", "both"):
        note(k).write_text(k)
    st.save_series("solo", "Solo", False, ["de"], "")
    solo = st.enqueue("radarr", "Solo (2001)", "/l/Solo.mkv", "ru", "solo").id
    drafted = st.record("notes", "Solo: film notes drafted", "/l/Solo.mkv", "ru", "solo", "", 0.1)
    st.enqueue("radarr", "Twin (1960)", "/l/Twin60.mkv", "ru", "twin")
    st.enqueue("radarr", "Twin (2020)", "/l/Twin20.mkv", "ru", "twin")
    st.enqueue("radarr", "Both (1999)", "/l/Both.mkv", "ru", "both")
    ep = st.enqueue("sonarr", "Both S01E01", "/l/Both S01E01.mkv", "ru", "both").id
    create_app(s, provider_factory=FakeProvider, start_worker=False)
    assert st.get(solo).series_key == st.get(drafted).series_key == "solo-2001"
    assert note("solo-2001").read_text() == "solo" and not note("solo").exists()
    assert st.series("solo-2001")["enabled"] is False and st.series("solo") is None
    assert note("twin-1960").is_file() and not note("twin-2020").exists()       # the older one drafted them
    assert note("both").is_file() and st.get(ep).series_key == "both"           # the series keeps its notes
    note("solo-2001").write_text("edited")
    create_app(s, provider_factory=FakeProvider, start_worker=False)
    assert note("solo-2001").read_text() == "edited"


def test_film_switched_off_before_the_upgrade_stays_off(tmp_path):
    app = create_app(settings(tmp_path), provider_factory=FakeProvider, start_worker=False)
    app.state.store.save_series("quiet", "Quiet", False, [], "")
    r = TestClient(app).post("/api/hooks/radarr", headers={"X-Api-Key": KEY}, json={
        "eventType": "Download", "movie": {"title": "Quiet", "year": 2001, "folderPath": "/l"},
        "movieFile": {"relativePath": "q.mkv"}})
    assert r.json()["queued"] == [] and app.state.store.series("quiet-2001")["enabled"] is False
