"""Whole-book review history and guarded human translation edits."""

from __future__ import annotations

import re
from contextlib import closing
from datetime import datetime, timezone
from typing import cast

from fastapi import APIRouter, HTTPException
from wenyi_core.models.document import SKIP_META_KEY

from ..context import BackendStorage, current_context
from ..errors import CHAPTER_NOT_FOUND, SEGMENT_NOT_FOUND, ApiError
from ..review_presentation import adopt_all_suggestions, review_items
from ..schemas import (
    ChapterSegments,
    JobEnqueued,
    ReviewRun,
    ReviewRunRequest,
    SegmentEdit,
    SegmentRevision,
)
from .chapters import chapter_payload
from .dependencies import project_write, read_storage_for, require_project, start_job, storage_for

router = APIRouter(prefix="/projects/{pid}/review", tags=["review"])


def _review_run(storage, rid: str) -> dict:
    if not re.fullmatch(r"review-[A-Za-z0-9_-]+", rid):
        raise HTTPException(404, "review run not found")
    result = storage.read_artifact(f"reviews/{rid}/result.json")
    if not isinstance(result, dict):
        raise HTTPException(404, "review run not found")
    index = storage.read_artifact(f"reviews/{rid}/autofix/index.json")
    autofix = dict(result.get("autofix") or {})
    if isinstance(index, dict):
        autofix.update(index=index, records=index.get("records", []))
    return {
        "id": rid,
        "review_id": rid,
        "status": result.get("status", "running"),
        "created_at": result.get("started_at"),
        "issues": result.get("issues") or [],
        "changes": result.get("changes") or [],
        "autofix": autofix,
        "summary": result.get("summary") or {},
        "result": result,
    }


def _reconcile_running(pid: str, runs: list[dict]) -> None:
    """A killed writer cannot update its review artifact. Project the owning job on read."""
    repository = current_context().repository
    legacy = {}

    def apply(run: dict, job: dict | None) -> None:
        if (
            job
            and job["project_id"] == pid
            and job["kind"] in {"translation", "chapter_translation", "review"}
            and job["status"] in {"paused", "interrupted", "error"}
        ):
            run["status"] = job["status"]
            run["result"] = {**run["result"], "status": job["status"]}

    for run in runs:
        if run["status"] != "running":
            continue
        owner = run["result"].get("workflow_run_id")
        if isinstance(owner, str):
            apply(run, repository.get_job_by_arq_id(owner))
        else:
            legacy[run["id"]] = run
    if legacy:
        # Older artifacts have only scoped Review events. The newest matching
        # invocation wins, including a live resume of a previously paused Review.
        for job in repository.list_jobs(pid):
            if job["kind"] in {"translation", "chapter_translation", "review"}:
                rid = repository.job_review_id(job["id"])
                if rid in legacy:
                    apply(legacy.pop(rid), job)
                    if not legacy:
                        break


def _manual_edit_checker(storage, started_at):
    """Return a cached test: was this paragraph hand-edited after the review started?"""

    def parse(value):
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    since = parse(started_at) if started_at else None
    cache: dict[tuple[int, int], bool] = {}

    def check(chapter: int, segment: int) -> bool:
        key = (chapter, segment)
        if key not in cache:
            try:
                history = storage.load_segment_history(chapter, segment)
            except (KeyError, FileNotFoundError):
                history = []
            cache[key] = any(
                entry.get("kind") == "manual"
                and (since is None or ((at := parse(entry.get("created_at"))) and at >= since))
                for entry in history
            )
        return cache[key]

    return check


@router.post("/run", response_model=JobEnqueued)
async def run_ai_review(pid: str, body: ReviewRunRequest | None = None) -> dict:
    require_project(pid)
    with closing(storage_for(pid)) as storage:
        if not storage.exists():
            raise HTTPException(409, "Prepare and translate the book before review")
        manifest = storage.load_manifest()
        if not manifest.get("chapters") or storage.pending_chapters():
            raise HTTPException(409, "Complete every chapter translation before whole-book review")
    return await start_job(pid, "review", params={"autofix": body.autofix if body else None})


@router.get("/runs", response_model=list[ReviewRun])
def list_runs(pid: str) -> list[dict]:
    require_project(pid)
    with closing(storage_for(pid)) as storage:
        ids = {
            key.split("/")[1]
            for key in storage.list_artifacts("reviews/")
            if re.fullmatch(r"reviews/review-[A-Za-z0-9_-]+/result\.json", key)
        }
        runs = [_review_run(storage, rid) for rid in sorted(ids, reverse=True)]
    _reconcile_running(pid, runs)
    return runs


@router.get("/runs/{rid}", response_model=ReviewRun)
def get_run(pid: str, rid: str) -> dict:
    require_project(pid)
    with closing(storage_for(pid)) as storage, storage.state_lock():
        run = _review_run(storage, rid)
        run["items"] = review_items(
            storage,
            rid,
            run["result"],
            run["autofix"],
            manual_edited=_manual_edit_checker(storage, run.get("created_at")),
        )
    _reconcile_running(pid, [run])
    return run


@router.post("/runs/{rid}/adopt-all")
def adopt_all_review_suggestions(pid: str, rid: str) -> dict:
    with project_write(pid) as (_project, storage):
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before adopting review suggestions")
        run = _review_run(storage, rid)
        return adopt_all_suggestions(
            storage,
            rid,
            run,
            manual_edited=_manual_edit_checker(storage, run.get("created_at")),
        )


@router.post("/runs/{rid}/force-fix", response_model=JobEnqueued)
async def force_fix_review_issues(pid: str, rid: str) -> dict:
    """AI-fix remaining opinion-only issues as a job; ambiguity stays pending."""
    require_project(pid)
    if not re.fullmatch(r"review-[A-Za-z0-9_-]+", rid):
        raise HTTPException(404, "review run not found")
    with closing(storage_for(pid)) as storage:
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before force-fixing review issues")
        _review_run(storage, rid)
    return await start_job(pid, "review", params={"force_fix_review_id": rid})


@router.get("/{ci}", response_model=ChapterSegments)
def get_chapter_for_review(pid: str, ci: int) -> dict:
    project = require_project(pid)
    storage = read_storage_for(pid)
    try:
        return chapter_payload(storage, ci, project=project)
    finally:
        storage.close()


@router.put("/{ci}/segments/{seg_idx}")
def edit_segment(pid: str, ci: int, seg_idx: int, body: SegmentEdit) -> dict:
    with project_write(pid) as (_project, storage):
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before editing translations")
        try:
            chapter = storage.load_chapter(ci)
        except (KeyError, FileNotFoundError):
            raise ApiError(CHAPTER_NOT_FOUND, 404, "chapter not found") from None
        segment = next((item for item in chapter.segments if item.index == seg_idx), None)
        if segment is None:
            raise ApiError(SEGMENT_NOT_FOUND, 404, "segment not found")
        before = segment.target
        if before != body.expected_target:
            raise HTTPException(
                409, "This paragraph changed; reload its latest translation before saving"
            )
        if before == body.target:
            return {"ok": True, "index": seg_idx}
        segment.target = body.target
        chapter.meta.pop("review_passed", None)
        chapter.meta["review_invalidated_at"] = datetime.now(timezone.utc).isoformat()
        with storage.state_lock():
            storage.save_chapter(chapter, revision_kind="manual")
            storage.log_event(
                "manual_translation_edited",
                chapter=ci,
                index=seg_idx,
                before=before,
                after=body.target,
                history_recorded=True,
            )
    return {"ok": True, "index": seg_idx}


@router.post("/{ci}/segments/{seg_idx}/retranslate")
def retranslate_segment(pid: str, ci: int, seg_idx: int) -> dict:
    """Clear one segment's target so the next translation resume redoes it.

    A truncated or garbled paragraph otherwise has no repair path short of
    hand-editing or redoing the book: completed targets are never
    retranslated. Clearing only this segment keeps every other saved
    translation; resume batches split done/pending, so neighbours are not
    retranslated either. The cleared text stays in revision history.
    """
    with project_write(pid) as (_project, storage):
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before retranslating")
        try:
            chapter = storage.load_chapter(ci)
        except (KeyError, FileNotFoundError):
            raise ApiError(CHAPTER_NOT_FOUND, 404, "chapter not found") from None
        segment = next((item for item in chapter.segments if item.index == seg_idx), None)
        if segment is None:
            raise ApiError(SEGMENT_NOT_FOUND, 404, "segment not found")
        if segment.target is None:
            return {"ok": True, "index": seg_idx, "already_pending": True}
        segment.target = None
        segment.target_before_polish = None
        chapter.meta.pop("review_passed", None)
        chapter.meta["review_invalidated_at"] = datetime.now(timezone.utc).isoformat()
        with storage.state_lock():
            storage.save_chapter(chapter, revision_kind="manual")
            storage.set_chapter_status(ci, "pending")
            storage.log_event(
                "segment_retranslate_requested",
                chapter=ci,
                index=seg_idx,
            )
    return {"ok": True, "index": seg_idx}


@router.get("/{ci}/segments/{seg_idx}/history", response_model=list[SegmentRevision])
def segment_history(pid: str, ci: int, seg_idx: int) -> list[dict]:
    project = require_project(pid)
    if not project.get("initialized"):
        raise HTTPException(409, "Prepare the book before inspecting translation history")
    storage = read_storage_for(pid)
    try:
        return cast(BackendStorage, storage).load_segment_history(ci, seg_idx)
    except KeyError:
        raise ApiError(SEGMENT_NOT_FOUND, 404, "segment not found") from None
    finally:
        storage.close()


@router.post("/{ci}/skip")
def skip_chapter(pid: str, ci: int, body: dict) -> dict:
    """Mark a chapter as not to translate (references, appendices, indexes).

    Skipped chapters keep their source text on export, produce no glossary
    terms, and are excluded from whole-book review. Unskipping returns an
    unfinished chapter to pending so translation resumes into it.
    """
    skip = bool(body.get("skip", True))
    with project_write(pid) as (_project, storage):
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before skipping chapters")
        try:
            chapter = storage.load_chapter(ci)
        except (KeyError, FileNotFoundError):
            raise ApiError(CHAPTER_NOT_FOUND, 404, "chapter not found") from None
        chapter.meta["skip_translation"] = skip
        # Also mark the segments themselves, the mechanism the pipeline
        # already honours: text_segments then excludes them, so progress
        # totals, the source corpus, glossary extraction, annotation
        # repair and chapter-title translation all leave the chapter
        # alone, not just the pending-chapter list. Translated segments
        # keep their targets either way.
        for segment in chapter.segments:
            if skip and segment.target is None and segment.source.strip():
                segment.meta[SKIP_META_KEY] = True
            elif not skip:
                segment.meta.pop(SKIP_META_KEY, None)
        with storage.state_lock():
            storage.save_chapter(chapter)
            if skip:
                storage.set_chapter_status(ci, "done")
            elif any(segment.target is None for segment in chapter.text_segments):
                storage.set_chapter_status(ci, "pending")
            storage.log_event("chapter_skip_changed", chapter=ci, skip=skip)
    return {"ok": True, "chapter": ci, "skip_translation": skip}


@router.post("/{ci}/complete")
def mark_reviewed(pid: str, ci: int) -> dict:
    with project_write(pid) as (_project, storage):
        if not storage.exists():
            raise HTTPException(409, "Prepare the book before marking review complete")
        try:
            chapter = storage.load_chapter(ci)
        except (KeyError, FileNotFoundError):
            raise ApiError(CHAPTER_NOT_FOUND, 404, "chapter not found") from None
        if any(segment.target is None for segment in chapter.text_segments):
            raise HTTPException(409, "Translate every text segment before marking review complete")
        chapter.meta["review_passed"] = True
        chapter.meta["manual_reviewed_at"] = datetime.now(timezone.utc).isoformat()
        with storage.state_lock():
            storage.save_chapter(chapter)
            storage.log_event("manual_review_completed", chapter=ci)
    return {"ok": True, "chapter": ci, "review_passed": True}
