"""AI commands delegated by Genesis; all operational actions are explicit."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import providers


def inference_options(parser: argparse.ArgumentParser, *, required: bool = False) -> None:
    parser.add_argument("--config", type=Path, required=required)
    parser.add_argument("--provider", required=required)


def configure(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="ai_family", required=True)
    provider = commands.add_parser("providers").add_subparsers(dest="operation", required=True)
    for name in ("list", "check"):
        child = provider.add_parser(name)
        child.set_defaults(curation_handler=execute)
        child.add_argument("--json", action="store_true")
        child.add_argument("--config", type=Path, required=True)
        if name == "check":
            child.add_argument("directory", type=Path)
            child.add_argument("--provider", required=True)


def execute(args: argparse.Namespace) -> tuple[Any, int]:
    if args.ai_family == "providers":
        if args.operation == "list":
            return {
                "providers": [
                    {
                        key: value
                        for key, value in item.items()
                        if key not in {"credential", "mock_response"}
                    }
                    for item in providers.configurations(args.config)
                ]
            }, 0
        result = providers.probe(args.directory, providers.select(args.config, args.provider))
        return result, 3 if any(
            result.get(name) == "FAIL" for name in ("tools", "streaming")
        ) else 0
    raise ValueError("Unknown model command")
