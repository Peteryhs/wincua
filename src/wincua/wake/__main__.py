"""Entry point for `python -m wincua.wake`."""

from __future__ import annotations

import logging
import sys

from .runtime import WakeRuntime


def main() -> int:
    # Logs go to stderr only; stdout carries the UTF-8 JSON-lines protocol.
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="wake: %(levelname)s: %(message)s",
    )
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass
    return WakeRuntime().run()


if __name__ == "__main__":
    raise SystemExit(main())
