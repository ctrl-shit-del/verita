"""`verita` command line with the dispute tools added. Everything else goes to the gateway's own commands.

    verita parsers list
    verita parsers check settlement.csv [--kind settlement] [--format my-bank --format-version 2]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from verita_gateway import cli as gateway_cli

from .formats import default_registry
from .parsers import FileRejected, Kind, ParserRegistry, SourceFile, label


def _list(registry: ParserRegistry) -> int:
    for p in registry.all():
        print(f"{p.kind.value:<15} {label(p)}")
    return 0


def _check(registry: ParserRegistry, args: argparse.Namespace) -> int:
    """0: every row was read. 1: the file was rejected, or some rows were quarantined."""
    path = Path(args.file)
    try:
        file = SourceFile(path.name, path.read_bytes())
    except OSError as exc:
        print(f"{path}: {exc.strerror}")
        return 1
    try:
        file.text  # noqa: B018 (raises if it isn't text)
        for p in registry.all():
            if (sure := p.detect(file)) > 0:
                print(f"  {label(p):<28} {p.kind.value:<15} confidence {sure:.2f}")
        parser, parsed = registry.parse(file, kind=Kind(args.kind) if args.kind else None, format_id=args.format,
                                        version=args.format_version)
    except FileRejected as exc:
        print(f"REJECTED: {exc}")
        return 1
    print(f"{file.name}: {label(parser)} ({parser.kind.value})\nSHA-256 {file.sha256}")
    print(f"{len(parsed.records)} lines read, {len(parsed.quarantined)} quarantined, {parsed.skipped} skipped")
    for r in parsed.records[:3]:
        print(f"  #{r.line}: {r.utr or r.rrn} {r.status} {r.amount_paise / 100:,.2f} {r.at}")
    for q in parsed.quarantined[:20]:
        print(f"  #{q.line} quarantined: {q.reason}")
    if len(parsed.quarantined) > 20:
        print(f"  ... and {len(parsed.quarantined) - 20} more")
    return 1 if parsed.quarantined else 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ["parsers"]:
        if argv[:1] in ([], ["-h"], ["--help"]):
            print("also: verita parsers list | verita parsers check FILE\n")
        return gateway_cli.main(argv)
    parser = argparse.ArgumentParser(prog="verita parsers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="the file layouts that can be read")
    c = sub.add_parser("check", help="see how one file would be read; loads nothing")
    c.add_argument("file")
    c.add_argument("--kind", choices=[k.value for k in Kind])
    c.add_argument("--format", help="insist on this format id")
    c.add_argument("--format-version")
    args = parser.parse_args(argv[1:])
    return _list(default_registry()) if args.cmd == "list" else _check(default_registry(), args)


if __name__ == "__main__":
    sys.exit(main())
