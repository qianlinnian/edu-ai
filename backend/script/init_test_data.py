"""Retired M4 fixture loader; it does not match the current course/Agent model."""

import sys


def main() -> int:
    print(
        "This legacy initializer is retired. Run python -m seed from backend for "
        "development users/courses, then create and publish course Agents through "
        "the Agent API. This script no longer writes duplicate active Agents.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
