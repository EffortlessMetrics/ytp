"""Internal, bounded background updater. This module is not a daemon."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .common import LockError
from .engine import EngineError, EngineManager, _fetch_latest_version


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--home", type=Path)
    parser.add_argument("--channel", choices=("stable", "nightly"), required=True)
    parser.add_argument("--check-version", action="store_true")
    parser.add_argument("--python", default="3.15")
    parser.add_argument("--interval", type=float, default=86400)
    parser.add_argument("--plugin", action="append", default=[])
    parser.add_argument("--system-certs", action="store_true")
    args = parser.parse_args()
    if not args.check_version and args.home is None:
        parser.error("--home is required for background updates")
    try:
        if args.check_version:
            print(_fetch_latest_version(args.channel))
            return 0
        EngineManager(
            args.home,
            channel=args.channel,
            python=args.python,
            update_interval=args.interval,
            plugins=tuple(args.plugin),
            system_certs=args.system_certs,
        ).background_update()
    except (EngineError, OSError, LockError) as error:
        if args.check_version:
            print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
