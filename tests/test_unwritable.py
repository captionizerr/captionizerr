"""A folder we can't write to: found before paying, and never at the price of a lost translation."""
import os

import pytest

from captionizerr import unwritten
from captionizerr.providers.base import ProviderError
from captionizerr.writer import check_writable

from test_cancel import COST, Batch, ffmpeg, ours, service
from test_service import FakeProvider, make_video

needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "lib/Show"
    d.mkdir(parents=True)
    yield d
    d.chmod(0o755)


class Counting(FakeProvider):
    calls = 0

    def complete(self, system, context, work):
        Counting.calls += 1
        return super().complete(system, context, work)


def test_check_leaves_nothing_behind(folder):
    assert check_writable(folder / "x.mkv") == "" and list(folder.iterdir()) == []
    assert "No such file" in check_writable(folder / "gone/x.mkv")


@ffmpeg
@needs_permissions
def test_read_only_folder_fails_before_any_model_call(tmp_path, folder):
    Counting.calls = 0
    app, store, w = service(tmp_path, Counting, auto_notes=True)
    v = make_video(folder, "Show S01E01.mkv")
    folder.chmod(0o555)
    j = store.enqueue("radarr", "Show S01E01", str(v), "ru", "show")
    w.process(store.next_queued())
    got = store.get(j.id)
    assert got.state == "failed" and f"can't write to {folder}" in got.detail and "Permission denied" in got.detail
    assert Counting.calls == 0 and got.cost_usd == 0
    folder.chmod(0o755)
    store.requeue(j.id)
    w.process(store.next_queued())
    assert store.get(j.id).state == "done"


@ffmpeg
@needs_permissions
def test_read_only_folder_is_never_sent_in_a_batch(tmp_path, folder):
    app, store, w = service(tmp_path, Batch, batch_min_wait_s=0)
    v = make_video(folder, "Show S01E01.mkv")
    folder.chmod(0o555)
    j = store.enqueue("manual", "Show S01E01", str(v), "ru", None, "batch")
    before = len(Batch.batches)
    w.submit_batch()
    assert store.get(j.id).state == "failed" and len(Batch.batches) == before


@ffmpeg
@needs_permissions
@pytest.mark.parametrize("batch", [False, True])
def test_failed_write_keeps_the_translation_and_retry_is_free(tmp_path, folder, batch):
    class Locks(Batch):
        """The folder becomes read-only while the model works."""
        calls = 0

        def complete(self, system, context, work):
            Locks.calls += 1
            folder.chmod(0o555)
            return super().complete(system, context, work)
    Batch.status = "ended"
    app, store, w = service(tmp_path, Locks, batch_min_wait_s=0)
    v = make_video(folder, "Show S01E01.mkv")
    j = store.enqueue("manual", "Show S01E01", str(v), "ru", None, "batch" if batch else "live")
    if batch:
        w.submit_batch()
        w.poll_batches()
    else:
        w.process(store.next_queued())
    price = COST / 2 if batch else COST
    got = store.get(j.id)
    assert got.state == "failed" and got.cost_usd == pytest.approx(price), got.detail
    kept = tmp_path / f"config/failed/{j.id}.srt"
    assert f"config/failed/{j.id}.srt" in got.detail and "Строка номер 3" in kept.read_text(encoding="utf-8")
    folder.chmod(0o755)
    store.requeue(j.id)
    if batch:
        w.submit_batch()                                      # not sent again: moved to the live queue
    w.process(store.next_queued())
    got = store.get(j.id)
    assert got.state == "done" and Locks.calls == 1, got.detail
    assert got.cost_usd == pytest.approx(price) and store.spent() == pytest.approx(price)
    assert ours(tmp_path) == ["Show S01E01.captionizerr.ru.srt"] and not kept.exists()
    assert unwritten.load(tmp_path / "config/failed", j.id) is None


@ffmpeg
def test_kept_translation_is_not_used_for_a_changed_source(tmp_path, folder, monkeypatch):
    import captionizerr.worker as worker
    Counting.calls = 0
    app, store, w = service(tmp_path, Counting)
    v = make_video(folder, "Show S01E01.mkv")
    real = worker.write_next_to

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(worker, "write_next_to", full)
    j = store.enqueue("manual", "Show S01E01", str(v), "ru", None)
    w.process(store.next_queued())
    assert "No space left on device" in store.get(j.id).detail
    src = unwritten.load(w.failed_dir, j.id).source.path
    src.write_text(src.read_text(encoding="utf-8").replace("Line number 3", "Another line"), encoding="utf-8")
    monkeypatch.setattr(worker, "write_next_to", real)
    store.requeue(j.id)
    w.process(store.next_queued())
    got = store.get(j.id)
    assert got.state == "done" and Counting.calls == 2 and got.cost_usd == pytest.approx(2 * COST)


@ffmpeg
def test_a_job_that_fails_halfway_records_what_it_cost(tmp_path, folder):
    class Breaks(FakeProvider):
        max_cues = 3
        calls = 0

        def complete(self, system, context, work):
            Breaks.calls += 1
            if Breaks.calls == 2:
                raise ProviderError("500: overloaded")
            return super().complete(system, context, work)
    app, store, w = service(tmp_path, Breaks)
    v = make_video(folder, "Show S01E01.mkv")
    j = store.enqueue("manual", "Show S01E01", str(v), "ru", None)
    with pytest.raises(ProviderError):
        w.process(store.next_queued())                        # the loop marks it failed
    store.finish(j.id, "failed", "ProviderError: 500: overloaded")
    assert store.get(j.id).cost_usd == pytest.approx(COST) and store.spent() == pytest.approx(COST)
