"""Run the supported API under the network guard, for paired smoke tests only.

usage: python -m tests_datamatic.guarded_serve <attempt-log.jsonl> <uvicorn arguments...>

The API process needs no outbound connection, so every attempt it makes is refused and
written to the log as one JSON line; the first line marks that the guard is loaded. The
module lives with the tests and is never packaged.
"""

from __future__ import annotations

import sys

from tests_datamatic import egress_guard


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(__doc__.splitlines()[2], file=sys.stderr)
        return 2
    egress_guard.install(log_path=args[0])
    from uvicorn.main import main as uvicorn_main

    uvicorn_main.main(args=args[1:], prog_name="uvicorn", standalone_mode=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
