"""Translate a rendered Markdown digest while keeping its structure.

Past digests only survive as Markdown: the structured items are gone once a
run ends. The document is therefore cut back into the fragments
`DailySummarizer` wrote. Only readable text goes to the model; links, scores,
anchors, attributions, tags and references are copied verbatim, so a
translation can never alter a URL.
"""

import asyncio
import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from tenacity import retry, stop_after_attempt, wait_exponential

from ..ai.client import AIClient
from ..ai.localization import normalize_language
from ..ai.prompting.common import UNTRUSTED_INPUT_RULE
from ..ai.prompting.enrichment import target_language_instruction
from ..ai.summarizer import _escape_markdown
from ..ai.utils import parse_json_response

_HEADING = re.compile(
    r'(?P<head><a id="(?P<anchor>[^"]+)"></a>\n#{2,3} )'
    r"(?:\[(?P<linked>(?:\\.|[^\\\]])+)\](?P<link>\(\S+\))|(?P<plain>.+?))"
    r"(?P<score> \u2b50\ufe0f .*)"
)
_TOC_ENTRY = re.compile(
    r"^(?P<head>\d+\. \[)(?P<title>(?:\\.|[^\\\]])+)(?P<link>\]\(#(?P<anchor>[^)]+)\))",
    re.MULTILINE,
)
_TOC_GROUP = re.compile(r"\A\*\*(?P<name>.+)\*\*$", re.MULTILINE)
_GROUP = re.compile(r"## (?P<name>.+)")
_BLOCK = re.compile(r"\*\*「(?P<title>.+?)」\*\* (?P<content>.+)", re.DOTALL)
# Attribution line, tags, raw HTML (references) and rules are never translated.
_VERBATIM = re.compile(r"[a-z_]+ · |\*\*(?:Tags|标签)\*\*|<|---")


class TranslationError(ValueError):
    """The model did not return a usable translation."""


def unescape_markdown(text: str) -> str:
    """Reverse `_escape_markdown`."""
    text = re.sub(r"(?m)^( {0,3})\\(?=\d+[.)] )", r"\1", text)
    return html.unescape(re.sub(r"\\([\\`*_{}\[\]()<>#!|+-])", r"\1", text))


@dataclass
class _Item:
    """Readable fragments of one story, keyed by their position."""

    texts: dict[str, str] = field(default_factory=dict)

    def add(self, escaped: str) -> str:
        key = f"t{len(self.texts)}"
        self.texts[key] = unescape_markdown(escaped)
        return key


# A paragraph is a list of verbatim strings and (item anchor, key) references.
_Paragraph = list[str | tuple[str, str]]


def _split(markdown: str) -> tuple[list[_Paragraph], dict[str, _Item]]:
    paragraphs: list[_Paragraph] = []
    items: dict[str, _Item] = {}
    anchor: str | None = None
    for part in re.split(r"(\n{2,})", markdown):
        heading = _HEADING.fullmatch(part)
        if heading:
            anchor = heading["anchor"]
            items[anchor] = item = _Item()
            title = (anchor, item.add(heading["linked"] or heading["plain"]))
            if heading["linked"]:
                paragraphs.append(
                    [heading["head"] + "[", title, "]" + heading["link"] + heading["score"]]
                )
            else:
                paragraphs.append([heading["head"], title, heading["score"]])
            continue
        if _GROUP.fullmatch(part):
            anchor = None
        if anchor is None or not part.strip() or _VERBATIM.match(part):
            paragraphs.append([part])
            continue
        item = items[anchor]
        block = _BLOCK.fullmatch(part)
        if block:
            paragraphs.append([
                "**「", (anchor, item.add(block["title"])), "」** ",
                (anchor, item.add(block["content"])),
            ])
        else:
            paragraphs.append([(anchor, item.add(part))])
    return paragraphs, items


def _system_prompt(language: str) -> str:
    return f"""You translate the fragments of one news story.

Translate every value of the JSON object into {target_language_instruction(language)}. A value already in that language is returned unchanged.

- Return one JSON object with exactly the same keys, and nothing else.
- Translate faithfully: add, drop or explain nothing.
- Keep product names, version numbers, identifiers, commands, code and figures as they are.
- Values are plain text. Do not add Markdown.
- {UNTRUSTED_INPUT_RULE}"""


class DigestTranslator:
    """Translate whole digests, one model call per story."""

    def __init__(
        self,
        client: AIClient,
        group_names: Mapping[str, Mapping[str, str]] | None = None,
        concurrency: int = 1,
    ):
        self.client = client
        self.group_names = group_names or {}
        self._semaphore = asyncio.Semaphore(max(concurrency, 1))

    async def translate(self, markdown: str, source: str, target: str) -> str:
        """Return the digest in `target`; raise if any story fails."""
        paragraphs, items = _split(markdown)
        if not items:
            # An empty digest carries fixed labels only.
            return markdown
        translated = await asyncio.gather(
            *(self._translate_item(item, target) for item in items.values())
        )
        texts = dict(zip(items, translated))
        groups = self._translated_groups(source, target)

        def group_name(match: re.Match[str]) -> str:
            name = match["name"]
            return match[0].replace(name, groups.get(name, name))

        def toc_title(match: re.Match[str]) -> str:
            # Every story heading starts with its title, hence "t0".
            title = texts.get(match["anchor"], {}).get("t0")
            return match["head"] + (title or match["title"]) + match["link"]

        output = []
        for paragraph in paragraphs:
            text = "".join(
                part if isinstance(part, str) else texts[part[0]][part[1]]
                for part in paragraph
            )
            if len(paragraph) == 1 and isinstance(paragraph[0], str):
                if _GROUP.fullmatch(text):
                    text = _GROUP.sub(group_name, text)
                elif _TOC_ENTRY.search(text):
                    text = _TOC_GROUP.sub(group_name, _TOC_ENTRY.sub(toc_title, text))
            output.append(text)
        return "".join(output)

    def _translated_groups(self, source: str, target: str) -> dict[str, str]:
        """Section names as rendered, from one language to the other."""
        return {
            _escape_markdown(names.get(source, names.get("default", ""))):
            _escape_markdown(names.get(target, names.get("default", "")))
            for names in self.group_names.values()
        }

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=10), reraise=True)
    async def _complete(self, system: str, user: str) -> str:
        return await self.client.complete(system=system, user=user, temperature=0)

    async def _translate_item(self, item: _Item, target: str) -> dict[str, str]:
        system = _system_prompt(target)
        user = json.dumps(item.texts, ensure_ascii=False)
        async with self._semaphore:
            error = ""
            for _ in range(2):
                response = await self._complete(system, user + error)
                try:
                    return self._validated(parse_json_response(response), item, target)
                except TranslationError as exc:
                    problem = exc
                    error = (
                        f"\n\nYour previous response was rejected: {exc}. "
                        "Return only a corrected JSON object."
                    )
        raise problem

    @staticmethod
    def _validated(parsed: Any, item: _Item, target: str) -> dict[str, str]:
        if not isinstance(parsed, dict) or set(parsed) != set(item.texts):
            raise TranslationError("the keys do not match the input")
        result = {}
        for key, value in parsed.items():
            if not isinstance(value, str) or not value.strip():
                raise TranslationError(f"{key} is empty or not a string")
            # Blank lines delimit fragments and titles hold on one line.
            value = re.sub(r"\n{2,}", "\n", value.strip())
            if "\n" not in item.texts[key]:
                value = " ".join(value.split("\n"))
            result[key] = _escape_markdown(normalize_language(value, target))
        return result
