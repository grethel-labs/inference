#!/usr/bin/env python3
"""Fetch every file of the model table from its source and compare size and SHA-256,
and compare the licence with what the source says. Nothing is stored: the files are
hashed while they pass. The whole table is tens of gigabytes; `--only ID` takes one.

    scripts/check_table.py [--only ID] [--metadata-only]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from inference import table  # noqa: E402
from inference.config import parse_model  # noqa: E402


def get(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"user-agent": "inference-service"})  # noqa: S310


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only")
    parser.add_argument("--metadata-only", action="store_true", help="ask the source for size and checksum, download nothing")
    args = parser.parse_args()
    failed = 0
    checked: dict[str, tuple[int, str]] = {}
    for entry in table.load().values():
        if args.only and entry["id"] != args.only:
            continue
        with urllib.request.urlopen(get(f"{table.SOURCE}/api/models/{entry['repository']}"), timeout=60) as answer:  # noqa: S310
            licence = (json.load(answer).get("cardData") or {}).get("license")
        for file in parse_model(table.model(entry), table.SOURCE).files():
            name, size, checksum = file.name, file.size, file.sha256
            url = file.url
            if url in checked:
                found = checked[url]
            elif args.metadata_only:
                request = get(url)
                request.add_header("range", "bytes=0-0")
                with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as answer:
                    found = (int(answer.headers.get("x-linked-size", -1)), answer.headers.get("x-linked-etag", "").strip('"'))
            else:
                digest, length = hashlib.sha256(), 0
                with urllib.request.urlopen(get(url), timeout=120) as answer:  # noqa: S310
                    while block := answer.read(8 * 1024 * 1024):
                        digest.update(block)
                        length += len(block)
                found = (length, digest.hexdigest())
            checked[url] = found
            ok = found == (size, checksum) and licence == entry["license"]
            failed += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {entry['id']}: {name} {found[0]} bytes, sha256 {found[1]}, licence {licence}", flush=True)
    return 1 if failed else 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The source answers with the file's size and checksum before it redirects."""

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[no-untyped-def]
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_302


if __name__ == "__main__":
    sys.exit(main())
