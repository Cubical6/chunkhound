"""Map command argument parser for ChunkHound CLI."""

import argparse
from pathlib import Path
from typing import Any, cast

from .common_arguments import (
    _parse_audience,
    add_common_arguments,
    add_config_arguments,
)
from .doc_metadata import add_documented_argument, set_command_docs


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return parsed


def add_map_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Add map command subparser to the main parser.

    Args:
        subparsers: Subparsers object from the main argument parser

    Returns:
        The configured map subparser
    """
    map_parser = subparsers.add_parser(
        "map",
        help="Generate agent-facing docs for a folder",
        description=(
            "Generate agent-facing documentation for a folder using a two-phase "
            "pipeline: plan points of interest, then run deep research per point "
            "and write topic artifacts plus an index, a C4 model and evidence."
        ),
        epilog=(
            "C4 files: <scope>_c4_model.json (contract for AutoDoc, full runs "
            "only), <scope>_c4_map_model.json and <scope>_c4_map_evidence.json "
            "(internal model and evidence). "
            "Reusable decisions and manual overrides live in "
            "<project-root>/.chunkhound/map.lock.json, independently of --out. "
            "To version the lock, add .chunkhound/* then "
            "!.chunkhound/map.lock.json to .gitignore; map never edits it. "
            "Trial runs do not update the lock. Concurrent runs are not locked."
        ),
    )

    set_command_docs(
        map_parser,
        examples=(
            "chunkhound map /path/to/project --out docs/",
            "chunkhound map /path/to/project --out docs/ --plan",
            "chunkhound map /path/to/project --out docs/ --high -j 4",
        ),
        notes=(
            "Full topic research needs a database, an embedding provider for "
            "reranking, and an LLM provider. Set them in the configuration file, or "
            "with the flags on the configuration page.",
            "`path` must be inside the project that was indexed. Paths are resolved "
            "relative to the project root used for indexing.",
        ),
    )

    # Optional positional argument with default to current directory
    map_parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=Path("."),
        help="Directory to document (default: current directory)",
    )

    # Add common arguments
    add_common_arguments(map_parser)

    # Full research needs database, embedding and LLM configuration.
    add_config_arguments(map_parser, ["database", "embedding", "llm"])

    # Optional flag: stop after overview/points-of-interest phase
    add_documented_argument(
        map_parser,
        "--plan",
        "--overview-only",
        dest="overview_only",
        action="store_true",
        help=(
            "Run only the planning pass and a deterministic C4 trial. "
            "With --no-markdown, skip planning too (no database or LLM needed)."
        ),
        examples=("--plan --out docs/",),
    )

    add_documented_argument(
        map_parser,
        "--dev-cache",
        action="store_true",
        help="Reuse the HyDE plan during development, even after code changes.",
    )
    add_documented_argument(
        map_parser,
        "--refresh-plan",
        action="store_true",
        help="Generate and store a fresh HyDE plan (requires --dev-cache).",
    )

    add_documented_argument(
        map_parser,
        "--audience",
        type=_parse_audience,
        default="balanced",
        help=(
            "Audience the generated topics are written for: technical, balanced "
            "(default), or end-user. 1, 2, and 3 also work"
        ),
        examples=("--audience end-user",),
    )

    add_documented_argument(
        map_parser,
        "--context",
        type=Path,
        default=None,
        help=(
            "Markdown or text file to use as the only planning context. When set, "
            "it replaces the context ChunkHound builds from the code (file lists "
            "and code snippets)"
        ),
    )

    # Mandatory destination for the selected output formats.
    add_documented_argument(
        map_parser,
        "--out",
        type=Path,
        required=True,
        dest="out",
        help=(
            "Directory for C4 JSON, topic Markdown and the topics index. "
            "Select formats with --no-c4 or --no-markdown. Use --combined to "
            "also write a combined Markdown file (or set "
            "CH_CODE_MAPPER_WRITE_COMBINED=1 for backward compatibility)."
        ),
        examples=("--out docs/",),
    )

    add_documented_argument(
        map_parser,
        "--c4-only",
        action="store_true",
        help=(
            "Run full C4 analysis without planning or topic research "
            "(no database or embeddings needed). Existing topic files are kept."
        ),
    )

    # Optional output formats; combined CLI overrides the environment when set.
    try:
        boolean_optional_action = argparse.BooleanOptionalAction
    except AttributeError:  # pragma: no cover - older Python
        boolean_optional_action = None

    for name, help_text in (
        ("c4", "Write a C4 model and evidence alongside the topic artifacts."),
        (
            "markdown",
            "Write Markdown topics and an index (research still runs without it).",
        ),
    ):
        if boolean_optional_action is not None:
            map_parser.add_argument(
                f"--{name}",
                action=boolean_optional_action,
                default=True,
                help=help_text,
            )
        else:
            map_parser.add_argument(
                f"--{name}",
                dest=name,
                action="store_true",
                default=True,
                help=help_text,
            )
            map_parser.add_argument(
                f"--no-{name}",
                dest=name,
                action="store_false",
                help=f"Disable {name} output.",
            )

    if boolean_optional_action is not None:
        map_parser.add_argument(
            "--combined",
            action=boolean_optional_action,
            default=None,
            help=(
                "Also write one combined markdown file. Without this flag, the "
                "CH_CODE_MAPPER_WRITE_COMBINED environment variable decides"
            ),
        )
    else:
        map_parser.add_argument(
            "--combined",
            action="store_true",
            default=None,
            help=(
                "Also write one combined markdown file. Without this flag, the "
                "CH_CODE_MAPPER_WRITE_COMBINED environment variable decides"
            ),
        )

    map_parser.add_argument(
        "-j",
        "--jobs",
        type=_positive_int,
        default=None,
        help=(
            "Number of points of interest researched in parallel (default: from "
            "CH_CODE_MAPPER_POI_CONCURRENCY, or a built-in default)"
        ),
    )

    map_parser.set_defaults(comprehensiveness="medium")
    level_group = map_parser.add_mutually_exclusive_group()
    level_group.add_argument(
        "--minimal",
        action="store_const",
        const="minimal",
        dest="comprehensiveness",
        help="Same as --comprehensiveness minimal: 1 point of interest",
    )
    level_group.add_argument(
        "--low",
        action="store_const",
        const="low",
        dest="comprehensiveness",
        help="Same as --comprehensiveness low: 5 points of interest",
    )
    level_group.add_argument(
        "--medium",
        action="store_const",
        const="medium",
        dest="comprehensiveness",
        help="Same as --comprehensiveness medium: 10 points of interest (default)",
    )
    level_group.add_argument(
        "--high",
        action="store_const",
        const="high",
        dest="comprehensiveness",
        help="Same as --comprehensiveness high: 15 points of interest",
    )
    level_group.add_argument(
        "--ultra",
        action="store_const",
        const="ultra",
        dest="comprehensiveness",
        help="Same as --comprehensiveness ultra: 20 points of interest",
    )
    level_group.add_argument(
        "--comprehensiveness",
        choices=["minimal", "low", "medium", "high", "ultra"],
        help=(
            "How many points of interest to plan and how much code to sample: "
            "minimal, low, medium (default), high, or ultra"
        ),
    )

    return cast(argparse.ArgumentParser, map_parser)


__all__: list[str] = ["add_map_subparser"]
