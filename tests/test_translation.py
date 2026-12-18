import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.ai.summarizer import DailySummarizer, _escape_markdown
from src.models import (
    ArtifactSource,
    ClassificationResult,
    ContentAnalysis,
    ContentArtifact,
    ContentBlock,
    ContentItem,
    ProcessingResult,
    SourceType,
)
from src.storage.manager import StorageManager
from src.translation import cli
from src.translation.cli import MissingDigest, missing_digests, translate_missing
from src.translation.digest import DigestTranslator, TranslationError, unescape_markdown

NAMES = {
    "tech-news": {"default": "Technology News", "fr": "Actualité tech"},
    "homelab": {"default": "Homelab & Self-hosted", "fr": "Homelab & auto-hébergement"},
}


class FakeClient:
    """Answers with `transform` applied to each fragment it receives."""

    def __init__(self, transform):
        self.transform = transform
        self.requests = []

    async def complete(self, *, system, user, temperature=None, max_tokens=None):
        self.requests.append((system, user))
        texts, _ = json.JSONDecoder().raw_decode(user)
        answer = self.transform(texts)
        return answer if isinstance(answer, str) else json.dumps(answer)


def make_item(index, profile, title, content, **metadata):
    return ContentItem(
        id=f"rss:example:{index}",
        source_type=SourceType.RSS,
        title="Original",
        url=f"https://example.com/story_({index})?a=1&b=2",
        author="Author",
        published_at=datetime(2026, 9, 1, 8, tzinfo=timezone.utc),
        metadata=metadata,
        processing=ProcessingResult(
            classification=ClassificationResult(profile=profile, method="source_override"),
            analysis=ContentAnalysis(score=8, reason="r", summary="s", tags=["c#", "IA"]),
            artifacts={"fr": ContentArtifact(
                language="fr",
                title=title,
                blocks=[
                    ContentBlock(id="summary", title="Résumé", content=content, primary=True),
                    ContentBlock(id="background", title="Contexte", content="Un [lien] & l'autre."),
                ],
                sources=[ArtifactSource(id="tool-1-1", title="Réf", url="https://ref.example/x")],
            )},
        ),
    )


@pytest.fixture
def digest():
    items = [
        make_item(1, "tech-news", "Sortie de `foo_bar` [v2]", "Ligne <b>une</b>.\n\n1. Point\n- tiret + a*b",
                  discussion_url="https://talk.example/1"),
        make_item(2, "homelab", "Un NAS \\ deux", "Phrase.\nSuite."),
    ]
    return asyncio.run(
        DailySummarizer(profile_names=NAMES).generate_summary(items, "2026-09-01", 99, language="fr")
    )


def translate(markdown, transform, **kwargs):
    client = FakeClient(transform)
    translator = DigestTranslator(client, group_names=NAMES, **kwargs)
    return asyncio.run(translator.translate(markdown, "fr", "en")), client


@pytest.mark.parametrize("text", [
    "a_b *c* `d` [e](f) #g !h |i| <j> \\k & \"l\" 'm'", "1. un\n- deux\n+ trois\n> q",
])
def test_unescape_reverses_the_renderer(text):
    assert unescape_markdown(_escape_markdown(text)) == text


def test_unchanged_fragments_rebuild_the_same_document(digest):
    result, client = translate(digest, lambda texts: texts)

    expected = digest.replace("Actualité tech", "Technology News").replace(
        "Homelab &amp; auto-hébergement", "Homelab &amp; Self-hosted"
    )
    assert result == expected
    assert len(client.requests) == 2


def test_only_readable_text_is_sent_and_translated(digest):
    result, client = translate(
        digest, lambda texts: {key: f"EN {value}" for key, value in texts.items()}
    )

    sent = " ".join(user for _, user in client.requests)
    assert "http" not in sent and "item-" not in sent and "Author" not in sent
    assert "Sortie de `foo_bar` [v2]" in sent
    # Title translated in the heading and in the table of contents alike.
    assert result.count(r"EN Sortie de \`foo\_bar\` \[v2\]") == 2
    assert r"**「EN Contexte」** EN Un \[lien\]" in result
    # Links, references and tags are untouched.
    assert "(https://example.com/story_%281%29?a=1&amp;b=2)" in result
    assert "https://talk.example/1" in result
    assert '<a href="https://ref.example/x">Réf</a>' in result
    assert r"`#c\#`" in result


def test_model_output_cannot_inject_markup(digest):
    result, _ = translate(
        digest, lambda texts: {key: "<script>x</script>\n\n## [a](http://evil)" for key in texts}
    )

    assert "<script>" not in result
    assert "## [a](http://evil)" not in result


def test_invalid_answer_is_retried_once_then_fails(digest):
    answers = iter([{"t0": "seul"}])

    def once(texts):
        return next(answers, texts)

    result, client = translate(digest, once, concurrency=1)
    assert "Technology News" in result
    assert len(client.requests) == 3
    assert "keys do not match" in client.requests[1][1]

    with pytest.raises(TranslationError):
        translate(digest, lambda texts: "not json")


def test_empty_digest_needs_no_call():
    empty = asyncio.run(DailySummarizer().generate_summary([], "2026-09-01", 12, language="fr"))

    result, client = translate(empty, lambda texts: texts)

    assert result == empty
    assert client.requests == []


def test_missing_digests_in_both_directions(tmp_path):
    for name in (
        "horizon-2026-08-12-en.md", "horizon-2026-08-14-fr.md",
        "horizon-2026-08-15-fr.md", "horizon-2026-08-15-en.md",
        "horizon-2026-08-16-zh.md", "notes.md",
    ):
        (tmp_path / name).write_text("x", encoding="utf-8")

    assert missing_digests(tmp_path, ["fr", "en"]) == [
        MissingDigest("2026-08-14", "fr", "en"),
        MissingDigest("2026-08-12", "en", "fr"),
    ]


def test_a_failed_digest_is_not_written_and_does_not_stop_the_others(tmp_path):
    storage = StorageManager(data_dir=str(tmp_path))
    for day in ("01", "02"):
        storage.save_daily_summary(f"2026-09-{day}", day, language="fr")

    async def fake_translate(markdown, source, target):
        if markdown == "02":
            raise TranslationError("boom")
        return "translated"

    failures = asyncio.run(translate_missing(
        storage,
        SimpleNamespace(translate=fake_translate),
        missing_digests(storage.summaries_dir, ["fr", "en"]),
        cli.get_icons(),
    ))

    assert failures == 1
    assert (storage.summaries_dir / "horizon-2026-09-01-en.md").read_text() == "translated"
    assert not (storage.summaries_dir / "horizon-2026-09-02-en.md").exists()
