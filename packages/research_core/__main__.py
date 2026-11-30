"""Run document ingest in a worker process that the API can stop."""

import argparse
import sys
from pathlib import Path

from .library import Library, LibraryError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest")
    ingest.add_argument("--root", type=Path, required=True)
    ingest.add_argument("--document-id", required=True)
    ingest.add_argument("--attempt-id")
    ingest.add_argument("--reindex", action="store_true")
    ingest.add_argument("--reuse-parse", action="store_true")
    args = parser.parse_args()
    try:
        library = Library.from_env(args.root)
        document = library.ingest(
            args.document_id, reindex=args.reindex, attempt_id=args.attempt_id, reuse_parse=args.reuse_parse,
        )
    except LibraryError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    except Exception:
        print("文档入库失败。", file=sys.stderr)
        return 1
    print(document.model_dump_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
