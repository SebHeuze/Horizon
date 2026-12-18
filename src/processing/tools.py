"""Built-in tools available to enrichment blocks."""

import asyncio
from dataclasses import dataclass
from datetime import timezone
import logging
from pathlib import Path
from typing import Any

from ddgs import DDGS

from ..models import ContentItem
from .domain_age import DomainAgeChecker
from .history import HistorySearchTool

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolResult:
    request_id: str
    block_id: str
    tool: str
    results: list[dict[str, str]]


class WebSearchTool:
    name = "web_search"

    DEFAULT_MAX_RESULTS = 3
    RESULT_LIMIT = 50

    def __init__(self, domain_age: DomainAgeChecker | None = None):
        self.domain_age = domain_age

    def _max_results(self, arguments: dict[str, Any]) -> int:
        """Clamp a caller-provided result count into a sane range."""
        try:
            requested = int(arguments.get("max_results", self.DEFAULT_MAX_RESULTS))
        except (TypeError, ValueError):
            return self.DEFAULT_MAX_RESULTS
        return max(1, min(requested, self.RESULT_LIMIT))

    async def execute(self, arguments: dict[str, Any]) -> list[dict[str, str]]:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("web_search requires a non-empty query")
        try:
            raw = await asyncio.to_thread(
                DDGS().text, query.strip(), max_results=self._max_results(arguments)
            )
        except Exception as exc:
            logger.warning("web_search failed for %r: %s", query, exc)
            return []
        results = [
            {
                "title": str(result.get("title", "")),
                "url": str(result.get("href", "")),
                "text": str(result.get("body", "")),
            }
            for result in (raw or [])
            if result.get("href")
        ]
        if self.domain_age is not None:
            results = await self.domain_age.filter_results(results)
        return results


class ToolRegistry:
    """Small allowlisted registry for executable profile tools."""

    def __init__(
        self,
        summaries_dir: Path | None = None,
        domain_age: DomainAgeChecker | None = None,
        history_language: str | None = None,
    ):
        self._tools = {
            WebSearchTool.name: WebSearchTool(domain_age),
            HistorySearchTool.name: HistorySearchTool(summaries_dir, history_language),
        }

    @property
    def names(self) -> set[str]:
        return set(self._tools)

    async def execute(
        self,
        request_id: str,
        block_id: str,
        tool: str,
        arguments: dict[str, Any],
        current_item: ContentItem | None = None,
    ) -> ToolResult:
        try:
            implementation = self._tools[tool]
        except KeyError as exc:
            raise ValueError(f"Unknown enrichment tool: {tool}") from exc
        if isinstance(implementation, HistorySearchTool) and current_item is not None:
            results = await implementation.execute(
                arguments,
                before=current_item.published_at.astimezone(timezone.utc).date(),
                exclude_url=str(current_item.url),
            )
        else:
            results = await implementation.execute(arguments)
        return ToolResult(
            request_id=request_id,
            block_id=block_id,
            tool=tool,
            results=results,
        )
