#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Copy one tagged release of jeol-sp3-export into vendor/jeol-sp3-export.

    python tools/vendor_exporter.py TAG         download, write files + VENDOR.json
    python tools/vendor_exporter.py --check     compare the files with VENDOR.json

The tag is resolved to a commit first and every file is fetched by that commit,
so a tag that is moved later does not change what is here. Standard library only.
"""

import hashlib
import json
import sys
import urllib.request
from pathlib import Path

REPO = "nikidimitrow/jeol-sp3-export"
FILES = [
    "parse_jeol_sp3.py",
    "requirements.txt",
    "LICENSE",
    "LICENSES/Apache-2.0.txt",
    "examples/expectations.example.json",
    "tests/synthetic_session.py",
]
TARGET = Path(__file__).resolve().parents[1] / "vendor" / "jeol-sp3-export"


def fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "vendor-exporter"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def vendor(tag: str) -> None:
    commit = json.loads(fetch(f"https://api.github.com/repos/{REPO}/commits/{tag}"))["sha"]
    data = {name: fetch(f"https://raw.githubusercontent.com/{REPO}/{commit}/{name}") for name in FILES}
    for name, content in data.items():
        path = TARGET / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    record = {"repository": f"https://github.com/{REPO}", "tag": tag, "commit": commit,
              "sha256": {name: hashlib.sha256(content).hexdigest() for name, content in data.items()}}
    (TARGET / "VENDOR.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"vendored {tag} = {commit}")


def changed() -> list[str]:
    """Names of vendored files that differ from VENDOR.json."""
    record = json.loads((TARGET / "VENDOR.json").read_text(encoding="utf-8"))
    return [name for name, digest in record["sha256"].items()
            if hashlib.sha256((TARGET / name).read_bytes()).hexdigest() != digest]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    if sys.argv[1] == "--check":
        bad = changed()
        sys.exit(f"changed: {', '.join(bad)}" if bad else 0)
    vendor(sys.argv[1])
