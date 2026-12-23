"""Every job outcome leaves one line in the log."""
import logging

import pytest

from captionizerr.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "t.db")


def add(store, title="Northwind S02E04"):
    return store.enqueue("sonarr", title, f"/lib/{title}.mkv", "ru", "northwind")


def test_done_is_info_with_cost_and_title(store, caplog):
    caplog.set_level(logging.INFO, logger="captionizerr.jobs")
    j = add(store)
    store.finish(j.id, "done", "8 cues from en", cost_usd=0.1234)
    queued, done = [r for r in caplog.records if r.name == "captionizerr.jobs"]
    assert queued.getMessage() == f"job {j.id} queued: Northwind S02E04 [ru, sonarr]"
    assert done.levelno == logging.INFO
    assert done.getMessage() == f"job {j.id} done: Northwind S02E04 [ru, sonarr] $0.123 - 8 cues from en"


@pytest.mark.parametrize("state", ["failed", "needs_review", "no_source"])
def test_problems_are_warnings(store, caplog, state):
    j = add(store)
    store.finish(j.id, state, "why")
    assert [r.levelno for r in caplog.records if state in r.getMessage()] == [logging.WARNING]


def test_budget_pause_and_restart_are_logged(store, caplog):
    j = add(store)
    store.set_state(j.id, "paused_budget", "over the cap")
    assert "over the cap" in caplog.text
    store.set_state(j.id, "running")
    store.requeue_interrupted()
    assert "1 interrupted job(s) queued again" in caplog.text


def test_detail_stays_on_one_line_and_percent_signs_are_safe(store, caplog):
    j = add(store, "100% Northwind")
    store.finish(j.id, "failed", "first\nsecond 50%s")
    msg = caplog.records[-1].getMessage()
    assert "\n" not in msg and "first second 50%s" in msg and "100% Northwind" in msg
