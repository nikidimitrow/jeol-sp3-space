# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""Every input is synthetic and is generated here."""
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "vendor" / "jeol-sp3-export" / "tests")]

import synthetic_session as syn  # noqa: E402


def zip_folder(folder, target, top=""):
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(q for q in folder.rglob("*") if q.is_file()):
            z.write(p, top + p.relative_to(folder).as_posix())
    return target


class RawName(zipfile.ZipInfo):
    """A ZIP entry whose name is stored as the given bytes, without the UTF-8 flag."""

    def __init__(self, raw):
        super().__init__(raw.decode("cp437"))
        self.raw = raw

    def _encodeFilenameFlags(self):
        return self.raw, self.flag_bits & ~0x800


@pytest.fixture
def session(tmp_path):
    return syn.write_session(tmp_path / "source")


@pytest.fixture
def results(tmp_path):
    folder = tmp_path / "results"
    folder.mkdir()
    return folder


@pytest.fixture
def private_tmp(tmp_path, monkeypatch):
    """System temp folder of this test: lets a test see what is left behind."""
    import tempfile
    folder = tmp_path / "systemp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder
