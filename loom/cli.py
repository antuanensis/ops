"""Command line entry point for LOOM."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import engine


def _emit(data: dict) -> None:
    print(json.dumps(data, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loom", description="LOOM local daily channel engine"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="produce one edition from an approved brief")
    run.add_argument("--brief", required=True, type=Path)
    run.add_argument("--out", default=Path("out"), type=Path)

    for name, help_text in (
        ("verify", "verify a stored edition package"),
        ("replay", "rebuild a stored edition and compare digests"),
        ("inspect", "inspect a stored edition"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--out", default=Path("out"), type=Path)
        cmd.add_argument("--channel", required=True)
        cmd.add_argument("--date", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            result = engine.run_edition(args.brief, args.out)
        elif args.command == "verify":
            result = engine.verify_edition(args.out, args.channel, args.date)
        elif args.command == "replay":
            result = engine.replay_edition(args.out, args.channel, args.date)
        else:
            result = engine.inspect_edition(args.out, args.channel, args.date)
    except engine.PolicyStop as exc:
        _emit({"decision": exc.decision, "reasons": exc.reasons})
        return 3 if exc.decision == "HOLD" else 4
    except (
        engine.VerifyError,
        engine.RenderError,
        engine.ValidationError,
        OSError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _emit(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
