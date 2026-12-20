"""Force-fix remaining review issues with the model, leaving only ambiguity.

Autofix publishes only revisions that pass blind recheck, and adopt-all
only writes suggestions that already carry a target text. What remains is
opinion-only pending/failed items. The user asked the AI to just fix
those and leave only the genuinely ambiguous ones for human judgement.

This module groups such items by paragraph, asks the ReviewFixer for a
complete-paragraph revision (its strict protocol validation still applies;
only the blind-recheck publication gate is bypassed), and writes the
result through the guarded path. Anything that cannot be fixed cleanly —
model/protocol failure, no net change, missing location, paragraph changed
or hand-edited since the review — is reported as ambiguous and left alone.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from .review_presentation import review_items


def load_review_run(storage, rid: str) -> dict | None:
    """Read a review run artifact in the shape review_items expects."""
    result = storage.read_artifact(f"reviews/{rid}/result.json")
    if not isinstance(result, dict):
        return None
    index = storage.read_artifact(f"reviews/{rid}/autofix/index.json")
    autofix = dict(result.get("autofix") or {})
    if isinstance(index, dict):
        autofix.update(index=index, records=index.get("records", []))
    return {"created_at": result.get("started_at"), "result": result, "autofix": autofix}


def manual_edit_checker(storage, started_at):
    """Was this paragraph hand-edited after the review started? (cached)"""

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


def _has_usable_suggestion(item: dict) -> bool:
    location = item.get("location")
    if location is None:
        return False
    return any(
        isinstance(change, dict)
        and isinstance(change.get("suggested_target"), str)
        and change["suggested_target"].strip()
        and change.get("chapter") == location["chapter"]
        and change.get("index") == location["text_index"]
        and change["suggested_target"] != location.get("current_target")
        for change in item.get("changes") or []
    )


def force_fix_remaining(
    storage,
    rid: str,
    run: dict,
    fixer,
    *,
    manual_edited=None,
    progress: Callable[[int, int, str], None] | None = None,
    glossary_terms=(),
) -> dict:
    """Fix every pending/failed opinion-only item the model can fix cleanly.

    ``fixer`` is a ReviewFixer (or a test double with the same propose()).
    Returns fixed/ambiguous counts with per-paragraph detail; ambiguous
    items stay pending in the review page for the human to adjudicate.
    """
    items = review_items(storage, rid, run["result"], run["autofix"], manual_edited=manual_edited)
    groups: dict[tuple[int, int], dict] = {}
    ambiguous: list[dict] = []
    for item in items:
        if item["status"] not in {"pending", "failed"}:
            continue
        if _has_usable_suggestion(item):
            continue  # adopt-all's territory; not this pass
        location = item.get("location")
        if location is None or not location.get("current_target"):
            ambiguous.append({"id": item["id"], "reason": "no_location"})
            continue
        key = (location["chapter"], location["segment_index"])
        group = groups.setdefault(
            key,
            {"location": location, "issues": []},
        )
        detail = (item.get("detail") or "").strip()
        suggestion = (item.get("suggestion") or "").strip()
        group["issues"].append(
            {
                "issue_id": item["id"],
                "type": item.get("type") or "",
                # ReviewFixer requires non-empty detail and suggestion;
                # opinion items often carry only one of the two.
                "detail": detail or suggestion or "Review flagged this paragraph.",
                "suggestion": suggestion or detail or "Fix the flagged problem.",
                "chapter": location["chapter"],
                "index": location["text_index"],
            }
        )

    fixed: list[dict] = []
    total = len(groups)
    chapters: dict[int, Any] = {}
    dirty: set[int] = set()

    def flush(before: int | None = None) -> None:
        # Save each finished chapter as the pass moves past it: a local-model
        # run over a thousand issues takes a long time, and an interruption
        # must not lose every chapter already fixed. Not
        # revision_kind="manual" either — that reads as a hand edit and would
        # mark still-pending suggestion items on these paragraphs fixed, so
        # a later adopt-all would skip them. History is still recorded
        # (kind "update"); the event log carries the provenance.
        for done_ci in sorted(c for c in dirty if before is None or c < before):
            chapter = chapters[done_ci]
            chapter.meta.pop("review_passed", None)
            chapter.meta["review_invalidated_at"] = datetime.now(timezone.utc).isoformat()
            with storage.state_lock():
                storage.save_chapter(chapter)
                storage.log_event(
                    "review_force_fixed",
                    chapter=done_ci,
                    review_id=rid,
                    segments=[e["segment_index"] for e in fixed if e["chapter"] == done_ci],
                )
            dirty.discard(done_ci)

    for done, ((ci, seg_idx), group) in enumerate(sorted(groups.items()), start=1):
        flush(before=ci)
        if progress is not None:
            progress(done - 1, total, "progress.stage.forceFixingReview")
        location = group["location"]
        try:
            patch = fixer.propose(
                1,
                f"ch{ci}:text{location['text_index']}:seg{seg_idx}",
                ci,
                location["text_index"],
                location.get("source") or "",
                location["current_target"],
                group["issues"],
                relevant_glossary=glossary_terms,
            )
        except Exception as error:  # noqa: BLE001 - any failure leaves it for the human
            ambiguous.append(
                {
                    "chapter": ci,
                    "segment_index": seg_idx,
                    "issues": len(group["issues"]),
                    "reason": f"fixer_failed:{type(error).__name__}",
                }
            )
            continue
        after = (getattr(patch, "after", "") or "").strip()
        if not after or after == location["current_target"].strip():
            ambiguous.append(
                {
                    "chapter": ci,
                    "segment_index": seg_idx,
                    "issues": len(group["issues"]),
                    "reason": "no_net_change",
                }
            )
            continue
        if ci not in chapters:
            try:
                chapters[ci] = storage.load_chapter(ci)
            except (KeyError, FileNotFoundError):
                chapters[ci] = None
        chapter = chapters[ci]
        segment = (
            next((s for s in chapter.segments if s.index == seg_idx), None)
            if chapter is not None
            else None
        )
        if segment is None:
            ambiguous.append(
                {"chapter": ci, "segment_index": seg_idx, "reason": "segment_not_found"}
            )
            continue
        if segment.target != location["current_target"]:
            # Changed since the review snapshot (incl. hand edits): never clobber.
            ambiguous.append({"chapter": ci, "segment_index": seg_idx, "reason": "target_changed"})
            continue
        segment.target = after
        dirty.add(ci)
        fixed.append({"chapter": ci, "segment_index": seg_idx, "issues": len(group["issues"])})
    if progress is not None:
        progress(total, total, "progress.stage.forceFixingReview")
    flush()
    return {
        "ok": True,
        "fixed": len(fixed),
        "fixed_issues": sum(e["issues"] for e in fixed),
        "ambiguous": len(ambiguous),
        "fixed_items": fixed,
        "ambiguous_items": ambiguous,
    }
