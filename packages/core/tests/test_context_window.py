"""Local context-window budgets: prompt blocks fit a small loaded model.

Regression coverage for running Wenyi against a local 14B model (LM Studio,
16k context): batch/segment budgets alone never bounded the synopsis, chapter
digests, style brief or the full glossary, so requests reached ~30k tokens
and the provider answered HTTP 400.
"""

import json

import pytest
from wenyi_core.config import Config
from wenyi_core.errors import WenyiError
from wenyi_core.glossary.rendering import render_glossary
from wenyi_core.llm.configuration import LLMConfig
from wenyi_core.llm.providers.fake import FakeClient
from wenyi_core.llm.router import RoutedLLMClient
from wenyi_core.models.glossary import GlossaryTerm
from wenyi_core.steps.agents.analyzer import Analyzer
from wenyi_core.steps.agents.synopsis import Synopsizer
from wenyi_core.steps.agents.translator import Translator
from wenyi_core.text.tokens import count_tokens, truncate_to_tokens

WINDOW = 16384


def _config(window=WINDOW):
    return Config.from_dict(
        {
            "language": {"source": "en", "target": "zh"},
            "llm": {"preset": "fake"},
            "segment": {"max_tokens_per_batch": 800, "max_tokens_per_segment": 600},
            "pipeline": {"context_window_tokens": window},
        }
    )


def _prompt_tokens(call):
    return sum(count_tokens(m["content"]) for m in call["messages"])


def test_context_window_defaults_to_unlimited():
    config = _config(window=0)
    assert config.pipeline.context_cap(12000, 0.18) == 12000
    assert config.pipeline.context_budget(0.09) == 0
    capped = _config()
    assert capped.pipeline.context_cap(12000, 0.18) == int(WINDOW * 0.18)
    assert capped.pipeline.context_cap(100, 0.18) == 100
    assert capped.pipeline.context_budget(0.09) == int(WINDOW * 0.09)


def test_truncate_to_tokens():
    text = "word " * 5000
    assert truncate_to_tokens(text, 0) == text
    assert count_tokens(truncate_to_tokens(text, 100)) <= 100
    assert truncate_to_tokens("short", 100) == "short"


def test_render_glossary_budget_keeps_relevant_terms_first():
    terms = [GlossaryTerm(source=f"Term{i}", target=f"译{i}") for i in range(2000)]
    terms.append(GlossaryTerm(source="Needle", target="针", type="person"))
    rendered = render_glossary(
        terms, source_lang="en", max_tokens=300, relevant_source="The Needle appears."
    )
    assert count_tokens(rendered) <= 340
    assert "Needle → 针" in rendered
    assert "omitted to fit the context window" in rendered
    # No budget: the historical full rendering, unchanged.
    full = render_glossary(terms, source_lang="en")
    assert "Term1999" in full and "omitted" not in full


def test_translator_prompt_fits_local_window():
    def handler(messages, tier, json_mode):
        return json.dumps({"translations": ["译文"]})

    client = FakeClient(handler=handler)
    terms = [GlossaryTerm(source=f"Term{i}", target=f"译{i}") for i in range(3000)]
    terms.append(GlossaryTerm(source="Needle", target="针", type="person"))
    huge = "context " * 20000
    Translator(client, _config()).translate_batch(
        ["The Needle appears here."],
        glossary_terms=terms,
        style=huge,
        context=huge,
        book_synopsis=huge,
        chapter_digest=huge,
        next_source=huge,
    )
    assert len(client.calls) == 1
    assert _prompt_tokens(client.calls[0]) < WINDOW // 2
    assert "Needle → 针" in client.calls[0]["messages"][-1]["content"]


def test_analyzer_digests_are_bounded():
    def handler(messages, tier, json_mode):
        return json.dumps({"genre": "g", "tone": "t", "style_guide": "s", "characters": []})

    client = FakeClient(handler=handler)
    digests = ["digest " * 2000 for _ in range(100)]
    Analyzer(client, _config()).analyze("sample " * 5000, digests)
    assert _prompt_tokens(client.calls[0]) < WINDOW // 2


def test_synopsis_requests_are_bounded():
    def handler(messages, tier, json_mode):
        return "short summary"

    client = FakeClient(handler=handler)
    synopsizer = Synopsizer(client, _config())
    digests = ["digest " * 2000 for _ in range(50)]
    # Upstream v1.11 removed the glossary-mappings injection from _synth,
    # so book_synopsis no longer takes terms.
    assert synopsizer.book_synopsis(digests, "style " * 20000)
    assert synopsizer.digest_chapter("source " * 30000)
    assert client.calls
    for call in client.calls:
        assert _prompt_tokens(call) < WINDOW // 2, call["operation"]


def test_review_fixer_and_polisher_prompts_fit_local_window():
    from wenyi_core.steps.agents.polisher import Polisher
    from wenyi_core.steps.agents.review_fixer import ReviewFixer

    huge = "context " * 20000
    terms = [GlossaryTerm(source=f"Term{i}", target=f"译{i}") for i in range(3000)]

    def fixer_handler(messages, tier, json_mode):
        return json.dumps(
            {
                "segment_ref": "ch0-seg0",
                "before_hash": ReviewFixer.target_hash("旧译文"),
                "issue_ids": ["i1"],
                "replacement": "新译文",
                "complete": True,
            }
        )

    client = FakeClient(handler=fixer_handler)
    ReviewFixer(client, _config()).propose(
        1,
        "ch0-seg0",
        0,
        0,
        "Source text.",
        "旧译文",
        [{"issue_id": "i1", "type": "term", "detail": "d", "suggestion": "s"}],
        style=huge,
        book_synopsis=huge,
        chapter_digest=huge,
        relevant_glossary=terms,
    )
    assert _prompt_tokens(client.calls[0]) < WINDOW // 2

    def polish_handler(messages, tier, json_mode):
        return json.dumps({"polished": ["润色后"]})

    client = FakeClient(handler=polish_handler)
    Polisher(client, _config()).polish(
        ["译文"], glossary_terms=terms, style=huge, next_source=huge, sources=["Source."]
    )
    assert _prompt_tokens(client.calls[0]) < WINDOW // 2


def test_router_rejects_oversized_request_naming_operation():
    config = LLMConfig.model_validate({"preset": "fake"})
    client = RoutedLLMClient(config, context_window_tokens=WINDOW)
    with pytest.raises(WenyiError) as caught:
        client.complete(
            [{"role": "user", "content": "word " * 30000}],
            operation="translation.body",
        )
    assert caught.value.code == "context_window_exceeded"
    assert "translation.body" in str(caught.value)

    # No window configured: the same request goes through untouched.
    unlimited = RoutedLLMClient(config)
    unlimited.complete(
        [{"role": "user", "content": "word " * 30000}],
        operation="translation.body",
    )


def test_chapter_extraction_chunks_fit_local_window():
    from wenyi_core.text.tokens import chunk_text_pairs

    pairs = [("source " * 400, "译文 " * 400) for _ in range(80)]
    chunks = chunk_text_pairs(pairs, int(WINDOW * 0.35))
    assert len(chunks) > 1
    for source, target in chunks:
        assert count_tokens(source) + count_tokens(target) <= int(WINDOW * 0.35) + 900
    assert chunk_text_pairs(pairs, 0)[0][0].count("source") == 80 * 400
