"""AI force-fix of opinion-only review issues; ambiguity stays pending."""

from contextlib import contextmanager
from types import SimpleNamespace

from wenyi_backend.review_force_fix import force_fix_remaining
from wenyi_core.models.document import Chapter, Segment


def make_storage(targets):
    chapter = Chapter(
        index=0,
        title="Intro",
        segments=[Segment(index=i, source=f"Source {i}", target=t) for i, t in enumerate(targets)],
    )
    saved, events = [], []

    @contextmanager
    def state_lock():
        yield

    storage = SimpleNamespace(
        load_chapter=lambda index: chapter if index == 0 else None,
        read_artifact=lambda key: None,
        load_segment_history=lambda ci, seg: [],
        save_chapter=lambda ch, revision_kind=None: saved.append(revision_kind),
        log_event=lambda name, **kw: events.append((name, kw)),
        state_lock=state_lock,
    )
    return storage, chapter, saved, events


def run_with(issues):
    return {
        "created_at": "2026-12-20T00:00:00+00:00",
        "result": {"issues": issues, "changes": []},
        "autofix": {"records": []},
    }


class FakeFixer:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def propose(self, round_number, ref, chapter, index, source, current, issues, **kw):
        self.calls.append((index, [i["issue_id"] for i in issues]))
        result = self.behaviour(index, current, issues)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(after=result)


def test_fixes_opinion_only_issue_and_writes_back():
    storage, chapter, saved, events = make_storage(["喀什縣令"])
    run = run_with(
        [{"issue_key": "a", "chapter": 0, "index": 0, "detail": "Keriya 應修正為克里亞縣令"}]
    )
    fixer = FakeFixer(lambda i, cur, issues: "克里亞縣令")
    result = force_fix_remaining(storage, "review-x", run, fixer)
    assert result["fixed"] == 1 and result["ambiguous"] == 0
    assert chapter.segments[0].target == "克里亞縣令"
    assert saved == [None]  # not "manual": must not read as a hand edit
    assert events[0][0] == "review_force_fixed"


def test_fixer_failure_and_no_change_stay_ambiguous():
    storage, chapter, saved, _ = make_storage(["舊譯文", "另一段"])
    run = run_with(
        [
            {"issue_key": "a", "chapter": 0, "index": 0, "detail": "問題一"},
            {"issue_key": "b", "chapter": 0, "index": 1, "detail": "問題二"},
        ]
    )
    fixer = FakeFixer(lambda i, cur, issues: RuntimeError("boom") if i == 0 else cur)
    result = force_fix_remaining(storage, "review-x", run, fixer)
    assert result["fixed"] == 0 and result["ambiguous"] == 2
    assert chapter.segments[0].target == "舊譯文"
    assert saved == []
    reasons = {e["reason"] for e in result["ambiguous_items"]}
    assert reasons == {"fixer_failed:RuntimeError", "no_net_change"}


def test_same_paragraph_issues_merge_into_one_call():
    storage, chapter, _saved, _events = make_storage(["舊譯文"])
    run = run_with(
        [
            {"issue_key": "a", "chapter": 0, "index": 0, "detail": "術語不對"},
            {"issue_key": "b", "chapter": 0, "index": 0, "detail": "上下文不通順"},
        ]
    )
    fixer = FakeFixer(lambda i, cur, issues: "新譯文")
    result = force_fix_remaining(storage, "review-x", run, fixer)
    assert len(fixer.calls) == 1
    assert len(fixer.calls[0][1]) == 2
    assert result["fixed"] == 1 and result["fixed_issues"] == 2


def test_hand_edited_paragraph_is_left_alone():
    storage, chapter, saved, _events = make_storage(["人工改過的譯文"])
    run = run_with([{"issue_key": "a", "chapter": 0, "index": 0, "detail": "問題"}])
    fixer = FakeFixer(lambda i, cur, issues: "AI 修訂")
    result = force_fix_remaining(
        storage, "review-x", run, fixer, manual_edited=lambda ci, seg: True
    )
    # Hand-edited after review reads as fixed in review_items: not even attempted.
    assert fixer.calls == []
    assert result["fixed"] == 0
    assert chapter.segments[0].target == "人工改過的譯文"
    assert saved == []


def test_finished_chapter_is_saved_before_next_chapter_starts():
    # A thousand-issue local run must not lose finished chapters if it is
    # interrupted: chapter 0 is on disk before the model is called for ch. 1.
    chapters = {
        ci: Chapter(
            index=ci,
            title=f"Ch {ci}",
            segments=[Segment(index=0, source="Source", target="舊譯文")],
        )
        for ci in (0, 1)
    }
    order = []

    @contextmanager
    def state_lock():
        yield

    storage = SimpleNamespace(
        load_chapter=lambda index: chapters[index],
        read_artifact=lambda key: None,
        load_segment_history=lambda ci, seg: [],
        save_chapter=lambda ch, revision_kind=None: order.append(("save", ch.index)),
        log_event=lambda name, **kw: None,
        state_lock=state_lock,
    )
    run = run_with(
        [
            {"issue_key": "a", "chapter": 0, "index": 0, "detail": "問題一"},
            {"issue_key": "b", "chapter": 1, "index": 0, "detail": "問題二"},
        ]
    )

    class OrderFixer(FakeFixer):
        def propose(self, round_number, ref, chapter, index, source, current, issues, **kw):
            order.append(("fix", chapter))
            return super().propose(round_number, ref, chapter, index, source, current, issues, **kw)

    result = force_fix_remaining(storage, "review-x", run, OrderFixer(lambda i, c, x: "新譯文"))
    assert result["fixed"] == 2
    assert order == [("fix", 0), ("save", 0), ("fix", 1), ("save", 1)]
