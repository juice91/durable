#!/usr/bin/env python3
"""The test files of one shard of a test directory, one per line.

The files (`test_*.py`, `*_test.py`, any depth) are taken in turn in path order, so every file is in exactly
one shard and neighbouring files, which tend to cost alike, are spread. Used by CI Heavy's nightly worker suite.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def shard(directory: Path, index: int, total: int) -> list[Path]:
    """Shard `index` (1-based) of `total`."""
    files = sorted({*directory.rglob("test_*.py"), *directory.rglob("*_test.py")})
    return files[index - 1 :: total]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--index", type=int, required=True, help="1-based")
    parser.add_argument("--total", type=int, required=True)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    if not 1 <= args.index <= args.total:
        parser.error("--index must be between 1 and --total")
    files = shard(args.directory, args.index, args.total)
    if not files:
        # `pytest` with no path would run the whole repository.
        print(f"shard {args.index}/{args.total} of {args.directory} has no test file", file=sys.stderr)
        return 1
    print("\n".join(str(f) for f in files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
