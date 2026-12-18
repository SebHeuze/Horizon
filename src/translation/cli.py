"""CLI entry point filling in the digests missing in a configured language."""

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console

from .._cli import add_data_dir_arguments, add_log_level_argument
from ..ai.client import create_ai_client
from ..ai.tokens import get_usage_snapshot
from ..console_icons import get_icons
from ..logging_config import configure_logging
from ..models import Config
from ..processing.profiles import ProfileRegistry
from ..storage.manager import ConfigError, StorageManager
from .digest import DigestTranslator

console = Console(stderr=True)

_FILENAME = re.compile(r"horizon-(\d{4}-\d{2}-\d{2})-([A-Za-z0-9_-]+)\.md")


@dataclass(frozen=True)
class MissingDigest:
    date: str
    source: str
    target: str


def missing_digests(summaries_dir: Path, languages: list[str]) -> list[MissingDigest]:
    """Digests to translate, newest day first.

    The source is the first configured language available that day: a digest
    in a language no longer configured is not a source.
    """
    available: dict[str, set[str]] = {}
    for path in summaries_dir.glob("horizon-*.md"):
        match = _FILENAME.fullmatch(path.name)
        if match:
            available.setdefault(match[1], set()).add(match[2])
    missing = []
    for date in sorted(available, reverse=True):
        source = next((lang for lang in languages if lang in available[date]), None)
        if source is None:
            continue
        missing.extend(
            MissingDigest(date, source, target)
            for target in languages
            if target not in available[date]
        )
    return missing


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="horizon-translate",
        description="Translate past digests into the ai.languages they are missing",
    )
    parser.add_argument(
        "--limit", type=int, metavar="N", help="Translate at most N digests, newest first"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="List the missing digests and stop"
    )
    add_data_dir_arguments(parser)
    add_log_level_argument(parser)
    return parser


async def translate_missing(
    storage: StorageManager,
    translator: DigestTranslator,
    missing: list[MissingDigest],
    icons: dict,
) -> int:
    """Translate and save each digest; return the number of failures.

    A digest is written whole or not at all, so a later run retries it.
    """
    failures = 0
    for digest in missing:
        path = storage.summaries_dir / f"horizon-{digest.date}-{digest.source}.md"
        label = f"{digest.date} {digest.source} → {digest.target}"
        try:
            markdown = await translator.translate(
                path.read_text(encoding="utf-8"), digest.source, digest.target
            )
            storage.save_daily_summary(digest.date, markdown, language=digest.target)
        except Exception as exc:
            failures += 1
            console.print(f"[yellow]{icons['warning']} {label} failed: {exc}[/yellow]")
        else:
            console.print(f"{icons['save']} {label}")
    return failures


async def _run(
    config: Config, storage: StorageManager, missing: list[MissingDigest], icons: dict
) -> int:
    profiles = ProfileRegistry.load(
        Path(config.processing.profiles_dir), config.processing.default_profile
    )
    translator = DigestTranslator(
        create_ai_client(config.ai),
        group_names=profiles.names,
        concurrency=config.ai.enrichment_concurrency,
    )
    return await translate_missing(storage, translator, missing, icons)


def main() -> None:
    """Main CLI entry point."""
    configure_logging(console)
    args = _build_parser().parse_args()
    configure_logging(console, level=args.log_level)

    load_dotenv()

    storage = StorageManager(data_dir=args.data_dir, config_path=args.config)
    icons = get_icons()
    try:
        config = storage.load_config()
    except (FileNotFoundError, ConfigError) as exc:
        console.print(f"[bold red]{icons['error']} {exc}[/bold red]")
        sys.exit(1)
    icons = get_icons(config.display.icon_style)

    missing = missing_digests(storage.summaries_dir, config.ai.languages)
    if args.limit is not None:
        missing = missing[: max(args.limit, 0)]
    console.print(f"{icons['start']} {len(missing)} digest(s) to translate")
    if args.dry_run:
        for digest in missing:
            console.print(
                f"{icons['detail']} {digest.date} {digest.source} → {digest.target}"
            )
        return
    if not missing:
        return

    failures = asyncio.run(_run(config, storage, missing, icons))
    usage = get_usage_snapshot()
    console.print(
        f"\n{icons['tokens']} Token usage this run: {usage.total_tokens} tokens "
        f"(input: {usage.total_input_tokens}, output: {usage.total_output_tokens})"
    )
    if failures:
        console.print(
            f"[bold red]{icons['error']} {failures} digest(s) failed, "
            "run again to retry them[/bold red]"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
