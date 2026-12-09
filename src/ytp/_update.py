"""Internal, bounded background updater. This module is not a daemon."""

from __future__ import annotations

import argparse
from pathlib import Path

from .common import LockError
from .engine import EngineError, EngineManager


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--channel", choices=("stable", "nightly"), required=True)
    parser.add_argument("--python", default="3.15")
    parser.add_argument("--interval", type=float, default=86400)
    parser.add_argument("--plugin", action="append", default=[])
    parser.add_argument("--system-certs", action="store_true")
    args = parser.parse_args()
    try:
        EngineManager(
            args.home,
            channel=args.channel,
            python=args.python,
            update_interval=args.interval,
            plugins=tuple(args.plugin),
            system_certs=args.system_certs,
        ).background_update()
    except EngineError, OSError, LockError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
