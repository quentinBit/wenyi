"""Bulk force-adopt of review suggestions (the human override of autofix)."""

from contextlib import contextmanager
from types import SimpleNamespace

from wenyi_backend.review_presentation import adopt_all_suggestions as _adopt_all_suggestions
from wenyi_core.models.document import Chapter, Segment


def make_storage(targets):
    chapter = Chapter(
        index=0,
        title="Intro",
        segments=[
            Segment(index=i, source=f"Source {i}", target=target)
            for i, target in enumerate(targets)
        ],
    )
    saved = []
    events = []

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


def run_with(issues, changes, records=None):
    return {
        "created_at": "2026-12-20T00:00:00+00:00",
        "result": {"issues": issues, "changes": changes},
        "autofix": {"records": records or []},
    }


def test_adopts_pending_suggestion_and_counts_opinion_only():
    storage, chapter, saved, events = make_storage(["喀什縣令", "舊譯文"])
    run = run_with(
        issues=[
            {"issue_key": "a", "chapter": 0, "index": 0, "detail": "Keriya 不是喀什"},
            {"issue_key": "b", "chapter": 0, "index": 1, "detail": "純意見，無建議譯文"},
        ],
        changes=[
            {
                "chapter": 0,
                "index": 0,
                "issue_keys": ["a"],
                "suggested_target": "克里亞縣令",
            }
        ],
    )
    result = _adopt_all_suggestions(storage, "review-x", run)
    assert result["adopted"] == 1
    assert result["no_suggestion"] == 1
    assert result["skipped"] == 0
    assert chapter.segments[0].target == "克里亞縣令"
    assert chapter.segments[1].target == "舊譯文"
    assert saved == [None]  # not "manual": must not read as a hand edit
    assert events[0][0] == "review_suggestions_bulk_adopted"


def test_same_segment_multiple_items_last_wins():
    storage, chapter, _saved, _events = make_storage(["原文譯法"])
    run = run_with(
        issues=[
            {"issue_key": "a", "chapter": 0, "index": 0},
            {"issue_key": "b", "chapter": 0, "index": 0},
        ],
        changes=[
            {"chapter": 0, "index": 0, "issue_keys": ["a"], "suggested_target": "第一版"},
            {"chapter": 0, "index": 0, "issue_keys": ["b"], "suggested_target": "第二版"},
        ],
    )
    result = _adopt_all_suggestions(storage, "review-x", run)
    assert result["adopted"] == 1
    assert result["skipped"] == 1
    assert result["skipped_items"][0]["reason"] == "superseded"
    assert chapter.segments[0].target == "第二版"


def test_hand_edited_paragraph_is_not_overwritten():
    storage, chapter, saved, _events = make_storage(["人工改過的譯文"])
    storage.load_segment_history = lambda ci, seg: [
        {"kind": "manual", "created_at": "2026-12-20T01:00:00+00:00"}
    ]
    run = run_with(
        issues=[{"issue_key": "a", "chapter": 0, "index": 0}],
        changes=[{"chapter": 0, "index": 0, "issue_keys": ["a"], "suggested_target": "AI 建議"}],
    )
    result = _adopt_all_suggestions(storage, "review-x", run, manual_edited=lambda ci, seg: True)
    assert result["adopted"] == 0
    assert chapter.segments[0].target == "人工改過的譯文"
    assert saved == []


def test_failed_publication_suggestion_is_adopted():
    storage, chapter, _saved, _events = make_storage(["舊譯文"])
    run = run_with(
        issues=[{"issue_key": "a", "chapter": 0, "index": 0}],
        changes=[{"chapter": 0, "index": 0, "issue_keys": ["a"], "suggested_target": "新譯文"}],
        records=[
            {
                "record_id": "fix-a",
                "chapter": 0,
                "index": 0,
                "issue_keys": ["a"],
                "status": "not_applied",
                "reason": "verification_failed",
            }
        ],
    )
    result = _adopt_all_suggestions(storage, "review-x", run)
    assert result["adopted"] == 1
    assert chapter.segments[0].target == "新譯文"
