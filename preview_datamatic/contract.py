"""Export and check the preview harness contract, offline, from the same factory.

    python -m preview_datamatic.contract export --out FILE [--pinned FILE]
    python -m preview_datamatic.contract check --pinned FILE

Separate from the production contract (contracts/openapi/datamatic-api.json), which
the preview never changes. Same canonical form, checksum and breaking-change rule.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from app.datamatic import contract


def export_document() -> dict[str, Any]:
    from preview_datamatic.app import create_preview_app

    return create_preview_app().openapi()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m preview_datamatic.contract")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export")
    exp.add_argument("--out", type=Path, required=True)
    exp.add_argument("--pinned", type=Path)
    chk = sub.add_parser("check")
    chk.add_argument("--pinned", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "export":
        print("\n".join(contract.write(args.out, args.pinned, exporter=export_document)))
        return 0
    ok, lines = contract.check(args.pinned, exporter=export_document)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
