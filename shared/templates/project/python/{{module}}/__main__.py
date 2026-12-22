"""Entry point: ``python3 -m {{module}}``."""

from . import greet


def main() -> int:
    print(greet())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
