"""Project review evidence and publication records into read-only workbench rows."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from wenyi_core.review.models import integer_index


def _rows(value) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _keys(item: dict) -> set[str]:
    values = [item.get("issue_key"), item.get("issue_id")]
    for key in ("issue_keys", "issue_ids"):
        if isinstance(item.get(key), list):
            values.extend(item[key])
    return {value for value in values if isinstance(value, str) and value}


def _status(records: list[dict]) -> str:
    statuses = [record.get("status") for record in records]
    if any(status in {"failed", "not_applied"} for status in statuses):
        return "failed"
    if statuses and all(status == "applied" for status in statuses):
        return "fixed"
    if statuses and all(status == "not_applied_no_net_change" for status in statuses):
        return "unchanged"
    return "pending"


def review_items(
    storage,
    rid: str,
    result: dict,
    autofix: dict,
    manual_edited: Callable[[int, int], bool] | None = None,
) -> list[dict[str, Any]]:
    """Join by issue identity, retaining unlinked suggestions and publication failures.

    Source/current-target excerpts are explicitly current chapter data, not invented
    historical evidence. Paragraph links use Segment.index, never a review text offset.
    """
    detailed = _rows(storage.read_artifact(f"reviews/{rid}/rounds/final/unresolved_issues.json"))
    details = {key: row for row in detailed for key in _keys(row)}
    changes = _rows(result.get("changes"))
    index = autofix.get("index")
    locations = _rows(index.get("locations")) if isinstance(index, dict) else []
    publications = {
        record_id: row
        for row in locations
        for record_id in row.get("record_ids", [])
        if isinstance(record_id, str)
    }
    records = []
    for record in _rows(autofix.get("records")):
        record_id = record.get("record_id")
        published = publications.get(record_id) if isinstance(record_id, str) else None
        if (
            published is not None
            and published.get("chapter") == record.get("chapter")
            and published.get("index") == record.get("index")
        ):
            record = {**record, "publication": published}
        records.append(record)
    used_changes: set[int] = set()
    used_records: set[int] = set()
    chapters = {}

    def location(chapter_index, text_index, expected_segment=None):
        ci, ti = integer_index(chapter_index), integer_index(text_index)
        if ci is None or ti is None or ci < 0 or ti < 0:
            return None
        if ci not in chapters:
            try:
                chapter = storage.load_chapter(ci)
                chapters[ci] = (
                    (chapter.meta.get("title_translated") or chapter.title, chapter.text_segments)
                    if chapter is not None
                    else None
                )
            except (KeyError, FileNotFoundError):
                chapters[ci] = None
        data = chapters[ci]
        if data is None or ti >= len(data[1]):
            return None
        title, segments = data
        segment = segments[ti]
        if expected_segment is not None and segment.index != expected_segment:
            return None
        return {
            "chapter": ci,
            "text_index": ti,
            "segment_index": segment.index,
            "chapter_title": title,
            "source": segment.source,
            "current_target": segment.target,
        }

    def item(key, kind, value, suggestions, publications):
        refs = []
        for record in [value, *publications]:
            if isinstance(record.get("evidence_refs"), list):
                refs.extend(record["evidence_refs"])
        evidence = []
        for ref in dict.fromkeys(ref for ref in refs if isinstance(ref, str)):
            match = re.fullmatch(r"ch(\d+):text(\d+):seg(\d+)", ref)
            if match and (resolved := location(*(int(part) for part in match.groups()))):
                evidence.append(resolved)
        status = _status(publications)
        loc = location(value.get("chapter"), value.get("index"))
        # A paragraph the user edited by hand after this review counts as handled.
        if (
            status in {"pending", "failed"}
            and loc is not None
            and manual_edited is not None
            and manual_edited(loc["chapter"], loc["segment_index"])
        ):
            status = "fixed"
        return {
            "id": key,
            "kind": kind,
            "type": str(value.get("type") or ""),
            "detail": str(value.get("detail") or value.get("explanation") or ""),
            "suggestion": str(value.get("suggestion") or ""),
            "status": status,
            "location": loc,
            "evidence": evidence,
            "issue": value if kind == "issue" else {},
            "changes": suggestions,
            "publications": publications,
        }

    items = []
    for position, issue in enumerate(_rows(result.get("issues"))):
        detail = next((details[key] for key in sorted(_keys(issue)) if key in details), {})
        issue = {**detail, **issue}
        keys = _keys(issue)
        matched_changes = [i for i, change in enumerate(changes) if keys & _keys(change)]
        matched_records = [i for i, record in enumerate(records) if keys & _keys(record)]
        used_changes.update(matched_changes)
        used_records.update(matched_records)
        items.append(
            item(
                f"issue:{issue.get('issue_key') or issue.get('issue_id') or position}",
                "issue",
                issue,
                [changes[i] for i in matched_changes],
                [records[i] for i in matched_records],
            )
        )
    for position, change in enumerate(changes):
        if position in used_changes:
            continue
        matched = [
            i
            for i, record in enumerate(records)
            if i not in used_records
            and record.get("origin") == "change"
            and record.get("chapter") == change.get("chapter")
            and record.get("index") == change.get("index")
            and (
                record.get("after") == change.get("suggested_target")
                or bool(_keys(record) & _keys(change))
            )
        ]
        used_records.update(matched)
        items.append(
            item(f"change:{position}", "change", change, [change], [records[i] for i in matched])
        )
    for position, record in enumerate(records):
        if position not in used_records:
            items.append(
                item(
                    f"publication:{record.get('record_id') or position}",
                    "publication",
                    record,
                    [],
                    [record],
                )
            )
    return items


def adopt_all_suggestions(storage, rid: str, run: dict, manual_edited=None) -> dict:
    """Force-adopt every pending/failed suggestion that carries a target text.

    Autofix only publishes revisions that pass blind recheck; the rest stay
    pending for a human. This is the human's explicit override: write every
    suggested_target that still matches its paragraph, through the same
    guarded path as a manual edit (expected-target check, revision history).
    Opinion-only items (no suggested_target) are counted and left alone.
    Paragraphs hand-edited after the review started already read as fixed
    in review_items, so they are never overwritten here.
    """
    items = review_items(storage, rid, run["result"], run["autofix"], manual_edited=manual_edited)
    # One winner per paragraph: changes are already net per paragraph, but
    # several items can point at the same segment; the last suggestion wins
    # and earlier ones are reported as superseded instead of overwriting.
    winners: dict[tuple[int, int], dict] = {}
    skipped: list[dict] = []
    no_suggestion = 0
    for item in items:
        if item["status"] not in {"pending", "failed"}:
            continue
        location = item.get("location")
        candidates = [
            change
            for change in item.get("changes") or []
            if isinstance(change, dict)
            and isinstance(change.get("suggested_target"), str)
            and change["suggested_target"].strip()
            and location is not None
            and change.get("chapter") == location["chapter"]
            and change.get("index") == location["text_index"]
            and change["suggested_target"] != location.get("current_target")
        ]
        if not candidates:
            no_suggestion += 1
            continue
        change = candidates[-1]
        key = (location["chapter"], location["segment_index"])
        if key in winners:
            skipped.append({"chapter": key[0], "segment_index": key[1], "reason": "superseded"})
        winners[key] = {
            "expected": location.get("current_target"),
            "target": change["suggested_target"],
        }

    adopted: list[dict] = []
    by_chapter: dict[int, list[tuple[int, dict]]] = {}
    for (ci, seg_idx), plan in sorted(winners.items()):
        by_chapter.setdefault(ci, []).append((seg_idx, plan))
    for ci, plans in by_chapter.items():
        try:
            chapter = storage.load_chapter(ci)
        except (KeyError, FileNotFoundError):
            skipped.extend(
                {"chapter": ci, "segment_index": seg, "reason": "chapter_not_found"}
                for seg, _ in plans
            )
            continue
        changed = False
        for seg_idx, plan in plans:
            segment = next((s for s in chapter.segments if s.index == seg_idx), None)
            if segment is None:
                skipped.append(
                    {"chapter": ci, "segment_index": seg_idx, "reason": "segment_not_found"}
                )
                continue
            if segment.target != plan["expected"]:
                # Changed since the review snapshot: never clobber it.
                skipped.append(
                    {"chapter": ci, "segment_index": seg_idx, "reason": "target_changed"}
                )
                continue
            segment.target = plan["target"]
            changed = True
            adopted.append({"chapter": ci, "segment_index": seg_idx})
        if changed:
            chapter.meta.pop("review_passed", None)
            chapter.meta["review_invalidated_at"] = datetime.now(timezone.utc).isoformat()
            with storage.state_lock():
                # Not revision_kind="manual": that reads as a hand edit, which
                # would mark opinion-only items on the same paragraphs fixed
                # and make the force-fix pass skip them unaddressed. The
                # revision is still recorded (kind "update"); the event log
                # below carries the provenance. Run adopt-all before force-fix
                # so the model then works on the adopted text.
                storage.save_chapter(chapter)
                storage.log_event(
                    "review_suggestions_bulk_adopted",
                    chapter=ci,
                    review_id=rid,
                    segments=[
                        entry["segment_index"] for entry in adopted if entry["chapter"] == ci
                    ],
                )
    return {
        "ok": True,
        "adopted": len(adopted),
        "skipped": len(skipped),
        "no_suggestion": no_suggestion,
        "adopted_items": adopted,
        "skipped_items": skipped,
    }
