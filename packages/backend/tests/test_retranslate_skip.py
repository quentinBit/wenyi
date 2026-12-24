"""Per-segment retranslation and chapter skipping (local-model workflow)."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from wenyi_backend.routers import review
from wenyi_core.models.document import SKIP_META_KEY, Chapter, Segment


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
    statuses = []
    events = []

    @contextmanager
    def state_lock():
        yield

    storage = SimpleNamespace(
        exists=lambda: True,
        load_chapter=lambda index: chapter if index == 0 else (_ for _ in ()).throw(KeyError()),
        save_chapter=lambda ch, revision_kind=None: saved.append(revision_kind),
        set_chapter_status=lambda ci, status: statuses.append((ci, status)),
        log_event=lambda name, **kw: events.append((name, kw)),
        state_lock=state_lock,
    )
    return storage, chapter, saved, statuses, events


@pytest.fixture
def wired(monkeypatch):
    def wire(storage):
        @contextmanager
        def project_write(pid):
            yield {}, storage

        monkeypatch.setattr(review, "project_write", project_write)

    return wire


def test_retranslate_clears_only_one_segment(wired):
    storage, chapter, saved, statuses, events = make_storage(["譯一", "譯二"])
    wired(storage)
    assert review.retranslate_segment("p", 0, 1) == {"ok": True, "index": 1}
    assert chapter.segments[0].target == "譯一"
    assert chapter.segments[1].target is None
    assert saved == ["manual"]  # cleared text stays in revision history
    assert statuses == [(0, "pending")]
    assert events[0][0] == "segment_retranslate_requested"
    # Already pending: no-op.
    assert review.retranslate_segment("p", 0, 1)["already_pending"] is True


def test_retranslate_missing_segment_is_404(wired):
    storage, *_ = make_storage(["譯一"])
    wired(storage)
    with pytest.raises(Exception) as caught:
        review.retranslate_segment("p", 0, 9)
    assert getattr(caught.value, "status_code", None) == 404


def test_skip_marks_untranslated_segments_and_unskip_restores(wired):
    storage, chapter, saved, statuses, events = make_storage(["譯一", None])
    wired(storage)
    assert review.skip_chapter("p", 0, {"skip": True})["skip_translation"] is True
    assert chapter.meta["skip_translation"] is True
    # Translated segments keep their target and stay unmarked; pending ones
    # leave text_segments, so progress/titles/corpus/extraction skip them.
    assert SKIP_META_KEY not in chapter.segments[0].meta
    assert chapter.segments[1].meta[SKIP_META_KEY] is True
    assert [s.index for s in chapter.text_segments] == [0]
    assert statuses == [(0, "done")]

    assert review.skip_chapter("p", 0, {"skip": False})["skip_translation"] is False
    assert SKIP_META_KEY not in chapter.segments[1].meta
    assert [s.index for s in chapter.text_segments] == [0, 1]
    assert statuses[-1] == (0, "pending")


def test_skip_unprepared_book_is_409(wired):
    storage, *_ = make_storage([None])
    storage.exists = lambda: False
    wired(storage)
    with pytest.raises(HTTPException) as caught:
        review.skip_chapter("p", 0, {"skip": True})
    assert caught.value.status_code == 409
