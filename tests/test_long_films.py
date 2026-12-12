"""Cut-off replies, long films, three-line cues and an empty AI account."""
import pytest

from captionizerr import cues as cuesmod
from captionizerr.config import Settings
from captionizerr.cues import two_lines
from captionizerr.pipeline import translate
from captionizerr.pricing import Usage
from captionizerr.profile import Profile
from captionizerr.providers.anthropic_provider import AnthropicProvider
from captionizerr.providers.base import CreditError, ProviderError, ProviderResult, api_error
from captionizerr.store import Store
from captionizerr.worker import CREDIT_PREFIX, Worker


def doc(tmp_path, texts):
    p = tmp_path / "x.srt"
    p.write_text("".join(f"{i}\n00:{i // 20:02d}:{i % 20 * 3:02d},000 --> 00:{i // 20:02d}:{i % 20 * 3 + 2:02d},900\n{t}\n\n"
                         for i, t in enumerate(texts, 1)), encoding="utf-8")
    return cuesmod.load(p)


def numbers(work):
    return [int(l.split("|")[0]) for l in work.splitlines() if l.split("|")[0].isdigit()]


class Fake:
    name, model, max_cues = "fake", "claude-opus-5-5", None

    def __init__(self, cut_at=None, suffix=""):
        self.calls, self.cut_at, self.suffix = [], cut_at, suffix

    def complete(self, system, context, work):
        self.calls.append(work)
        lines = [f"{n}|Строка {n} готова.{self.suffix}" for n in numbers(work)]
        if self.cut_at and len(self.calls) == 1:
            return ProviderResult("\n".join(lines[:self.cut_at])[:-7], Usage(1, 1), self.model, "max_tokens")
        return ProviderResult("\n".join(lines), Usage(1, 1), self.model, "end_turn")


def test_half_line_of_a_cut_off_reply_is_requested_again(tmp_path):
    p = Fake(cut_at=4)
    res = translate(doc(tmp_path, ["Hello there."] * 8), Profile(target_lang="ru"), p, log=lambda m: None)
    assert numbers(p.calls[1]) == [4, 5, 6, 7, 8]
    assert res.translations[4] == "Строка 4 готова."


def test_cut_off_batch_result_is_handled_the_same(tmp_path):
    p = Fake()
    first = ProviderResult("1|Строка 1 готова.\n2|Стр", Usage(1, 1), p.model, "max_tokens")
    res = translate(doc(tmp_path, ["Hello there."] * 3), Profile(target_lang="ru"), p, log=lambda m: None, first=first)
    assert numbers(p.calls[0]) == [2, 3] and res.translations[2] == "Строка 2 готова."


def test_long_film_is_split_evenly_and_normal_ones_are_not(tmp_path):
    p = Fake()
    p.max_cues = AnthropicProvider.max_cues
    n = p.max_cues + 100
    translate(doc(tmp_path, ["Hello there."] * n), Profile(target_lang="ru"), p, log=lambda m: None)
    assert [len([x for x in numbers(c)]) for c in p.calls] == [n // 2, n // 2]
    p.calls.clear()
    translate(doc(tmp_path, ["Hello there."] * p.max_cues), Profile(target_lang="ru"), p, log=lambda m: None)
    assert len(p.calls) == 1


@pytest.mark.parametrize("src,out", [
    ("One line.", "One line."),
    ("Two\nlines.", "Two\nlines."),
    ("Wait!\nYou left the lamp\non the table.", "Wait!\nYou left the lamp on the table."),
    ("I put the lamp\non the table\nby the door", "I put the lamp\non the table by the door"),
    ("- Where is the lamp\nI gave you?\n- On the table.", "- Where is the lamp I gave you?\n- On the table."),
    ("- One.\n- Two.\n- Three.", "- One.\n- Two.\n- Three."),
    ("<i>The lamp</i>\n<i>is on</i>\n<i>the table</i>", "<i>The lamp is on</i>\n<i>the table</i>"),
])
def test_two_lines(src, out):
    assert two_lines(src) == out


def test_three_line_cues_go_out_and_come_back_as_two(tmp_path):
    p = Fake(suffix=" / Ещё одна / и последняя.")
    res = translate(doc(tmp_path, ["I put the lamp\non the table\nby the door"] * 3), Profile(target_lang="ru"), p,
                    log=lambda m: None)
    assert "I put the lamp / on the table by the door" in p.calls[0]
    assert len(p.calls) == 1 and not res.issues_initial          # no paid fix pass
    assert all(t.count("\n") == 1 for t in res.translations.values())


def test_thinking_tokens_are_logged(tmp_path):
    class Thinks(Fake):
        def complete(self, *a):
            r = super().complete(*a)
            r.thinking_tokens = 321
            return r
    said = []
    translate(doc(tmp_path, ["Hello there."]), Profile(target_lang="ru"), Thinks(), log=said.append)
    assert any("(321 thinking)" in m for m in said)


def test_credit_errors_are_recognised():
    assert isinstance(api_error(400, "Your credit balance is too low to access the API."), CreditError)
    assert isinstance(api_error(402, "Payment required"), CreditError)
    assert isinstance(api_error(429, "You exceeded your current quota"), CreditError)
    for e in (api_error(429, "rate limited"), api_error(400, "bad request")):
        assert isinstance(e, ProviderError) and not isinstance(e, CreditError)


def test_no_credit_pauses_and_retries_after_an_hour(tmp_path, monkeypatch):
    store = Store(tmp_path / "c.db")
    w = Worker(Settings(data_dir=tmp_path, languages=["ru"]), store, Fake)
    job = store.enqueue("sonarr", "Show S01E01", "/lib/a.mkv", "ru", "show")

    def broke(j):
        w.stop()
        raise CreditError("400: credit balance is too low")
    monkeypatch.setattr(w, "process", broke)
    monkeypatch.setattr(w, "ticks", lambda: None)
    w._loop()
    j = store.get(job.id)
    assert j.state == "paused_budget" and j.detail.startswith(CREDIT_PREFIX)
    w.retry_credit()
    assert store.get(job.id).state == "paused_budget"             # not yet
    store._q("UPDATE jobs SET updated=updated-4000")
    w.retry_credit()
    assert store.get(job.id).state == "queued"
    store.set_state(job.id, "paused_budget", "estimate $1 would exceed the cap")
    store._q("UPDATE jobs SET updated=updated-4000")
    w.retry_credit()
    assert store.get(job.id).state == "paused_budget"             # the monthly cap is the owner's decision
