"""Global analysis agent using the style analysis route.
Read samples of the source to produce a style guide. People, their names and genders belong to
the translation glossary workflow, which has evidence from every passage.
"""

from __future__ import annotations

from typing import Any

from ...text.tokens import count_tokens, truncate_to_tokens
from .base import Agent


def _text(value: Any, default: str = "") -> str:
    """Normalize model fields to text; fall back for non-scalar values such as nested objects."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


_FIELDS = (
    "genre",
    "tone",
    "style_guide",
    "narration",
    "pacing",
    "register",
    "dialogue_style",
    "rhetoric",
)


class Analyzer(Agent):
    policy_phase = "analysis"

    def analyze(self, sample_text: str, chapter_digests: list[str] | None = None) -> dict[str, Any]:
        """Analyze samples and return type-checked style guidance."""
        pipeline = self.config.pipeline
        system = self.render("analyzer_system", src=self.src, tgt=self.tgt)
        user = self.render(
            "analyzer_user",
            src=self.src,
            tgt=self.tgt,
            sample=truncate_to_tokens(sample_text, pipeline.context_budget(0.18)),
        )
        if chapter_digests:
            # Every chapter digest was joined unbounded: on a long book this one
            # block alone exceeded a local model's whole context window. Keep a
            # bounded, evenly spread selection when a window is configured.
            budget = pipeline.context_budget(0.18)
            digests = chapter_digests
            if budget:
                per_digest = max(64, budget // max(1, len(digests)))
                digests = [truncate_to_tokens(d, per_digest) for d in digests]
                while digests and count_tokens("\n".join(digests)) > budget:
                    digests = (
                        digests[::2]
                        if len(digests) > 1
                        else [truncate_to_tokens(digests[0], budget)]
                    )
            user += "\n\n[Draft chapter digests: factual context, not naming authority]\n"
            user += "\n".join(f"[{i}] {digest}" for i, digest in enumerate(digests))
        # No default: propagate analysis failures for the caller to handle, including preparation failures.
        data = self._ask_json(system, user, operation="analysis.style")
        if not isinstance(data, dict):
            data = {}
        # Accept a list of prose bullets as well as the requested string. Never stringify objects.
        if isinstance(data.get("style_guide"), list):
            data["style_guide"] = "\n".join(
                item.strip()
                for item in data["style_guide"]
                if isinstance(item, str) and item.strip()
            )
        for key in _FIELDS:
            data[key] = _text(data.get(key))
        # Ignore unsolicited fields, including the people and terms of former schemas.
        return {key: data[key] for key in _FIELDS}

    def style_brief(self, analysis: dict[str, Any]) -> str:
        """Condense the style guidance; people and names belong to the glossary."""
        lines = []
        if analysis.get("genre"):
            lines.append(f"Genre: {analysis['genre']}")
        if analysis.get("tone"):
            lines.append(f"Tone: {analysis['tone']}")
        if analysis.get("style_guide"):
            lines.append(f"Style guide: {analysis['style_guide']}")
        # Include only style dimensions supported by the model's analysis.
        for key, tag in (
            ("narration", "Narration"),
            ("pacing", "Pacing"),
            ("register", "Register"),
            ("dialogue_style", "Dialogue style"),
            ("rhetoric", "Rhetoric"),
        ):
            if analysis.get(key):
                lines.append(f"{tag}: {analysis[key]}")
        return "\n".join(lines)
