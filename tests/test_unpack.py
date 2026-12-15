# SPDX-FileCopyrightText: 2026 nikidimitrow
# SPDX-License-Identifier: GPL-3.0-or-later
"""Malicious, damaged and unsuitable ZIP files."""
import contextlib
import random
import stat
import struct
import zipfile

import convert as cv
import pytest
from conftest import RawName, zip_folder


def make(path, entries, compression=zipfile.ZIP_DEFLATED):
    """entries: (name or ZipInfo, data). The name is stored exactly as given."""
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries:
            info = name if isinstance(name, zipfile.ZipInfo) else zipfile.ZipInfo("x")
            if not isinstance(name, zipfile.ZipInfo):
                info.filename = name
            z.writestr(info, data, compression)
    return path


def files_below(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def rejected(zip_path, tmp_path, match):
    """The ZIP is refused and nothing is written outside the target folder."""
    before = files_below(tmp_path)
    with pytest.raises(cv.Rejected, match=match) as error:
        cv.unpack(zip_path, tmp_path / "in" / "target")
    assert [f for f in files_below(tmp_path) if not f.startswith("in/target/")] == before
    return str(error.value)


@pytest.fixture(autouse=True)
def parent(tmp_path):
    (tmp_path / "in").mkdir()


@pytest.mark.parametrize("name, why", [
    ("../evil.txt", r"'\.\.'"),
    ("a/../../evil.txt", r"'\.\.'"),
    ("a/b/..", r"'\.\.'"),
    ("..\\evil.txt", r"'\.\.'"),
    ("a\\..\\..\\evil.txt", r"'\.\.'"),
    ("/evil.txt", "absolute"),
    ("\\evil.txt", "absolute"),
    ("//server/share/evil.txt", "absolute"),
    ("\\\\server\\share\\evil.txt", "absolute"),
    ("C:/evil.txt", "absolute"),
    ("C:\\evil.txt", "absolute"),
    ("c:evil.txt", "absolute"),
    ("a/.. /evil.txt", "not allowed"),
    ("a/.../evil.txt", "not allowed"),
    ("a/./evil.txt", "not allowed"),
    ("a//evil.txt", "not allowed"),
    ("evil.txt:stream", "not allowed"),
    ("evil\x00.txt", "not allowed"),
    ("evil\n.txt", "not allowed"),
    ("NUL", "not allowed"),
    ("a/com1.txt", "not allowed"),
    ("x" * 300, "not allowed"),
    ("d/" * 30 + "evil.txt", "not allowed"),
])
def test_unsafe_names(tmp_path, name, why):
    message = rejected(make(tmp_path / "u.zip", [("s/a.asw", b"x"), (name, b"x")]), tmp_path, why)
    assert "evil" not in message
    assert files_below(tmp_path / "in") == []       # all names are checked before the first write


@pytest.mark.parametrize("raw, why", [
    (b"..\\evil.txt", r"'\.\.'"),
    (b"\x95\x5c/../../evil.txt", r"'\.\.'"),             # Shift-JIS, with a backslash as second byte
    (b"\x95\x5c\\..\\..\\evil.txt", r"'\.\.'"),
    (b"\xe8\xa1\xa8/../../evil.txt", r"'\.\.'"),         # UTF-8
    (b"\xff\xfe/../../evil.txt", r"'\.\.'"),             # neither
    (b"\\\x95\x5c\\evil.txt", "absolute"),
    (b"C:\\\x95\x5c\\evil.txt", "absolute"),
])
def test_unsafe_names_in_other_encodings(tmp_path, raw, why):
    rejected(make(tmp_path / "u.zip", [("s/a.asw", b"x"), (RawName(raw), b"x")]), tmp_path, why)
    assert files_below(tmp_path / "in") == []


@pytest.mark.parametrize("codec", ["utf-8", "cp932"])
def test_japanese_names_without_the_utf8_flag(tmp_path, codec):
    names = ["\u8868\u9762/p.asw", "\u8868\u9762/\u30bd\u30fc\u30b9.SP3"]      # both contain 0x5C in Shift-JIS
    assert all(b"\\" in n.encode("cp932") for n in names)
    folder = cv.unpack(make(tmp_path / "u.zip", [(RawName(n.encode(codec)), b"x") for n in names]),
                       tmp_path / "in" / "target")
    assert files_below(tmp_path / "in" / "target") == sorted(names) and folder.name == "\u8868\u9762"


@pytest.mark.parametrize("kind", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR])
def test_links_and_special_files(tmp_path, kind):
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = (kind | 0o777) << 16
    rejected(make(tmp_path / "u.zip", [("a.asw", b"x"), (info, b"/etc/passwd")]), tmp_path, "link")


def test_unpacked_size_is_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_UNPACKED_BYTES", 5 * cv.MB)
    z = make(tmp_path / "u.zip", [("a.asw", b"x"), ("b", bytes(3 * cv.MB)), ("c", bytes(3 * cv.MB))])
    assert z.stat().st_size < 10_000
    rejected(z, tmp_path, "unpacks to more than 5 MB")


def test_false_declared_size_does_not_help(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_UNPACKED_BYTES", 5 * cv.MB)
    z = make(tmp_path / "u.zip", [("a.asw", bytes(6 * cv.MB))])
    data = z.read_bytes().replace(struct.pack("<I", 6 * cv.MB), struct.pack("<I", 10))
    z.write_bytes(data)
    rejected(z, tmp_path, "damaged|unpacks to more")
    assert sum(p.stat().st_size for p in (tmp_path / "in").rglob("*") if p.is_file()) <= 5 * cv.MB


def test_number_of_entries_is_limited(tmp_path):
    rejected(make(tmp_path / "u.zip", [(f"f{i}", b"") for i in range(cv.MAX_ENTRIES + 1)]), tmp_path, "too many")


def test_false_declared_count_does_not_help(tmp_path):
    z = make(tmp_path / "u.zip", [(f"f{i}", b"") for i in range(cv.MAX_ENTRIES + 1)])
    data = bytearray(z.read_bytes())
    data[-22 + 8:-22 + 12] = struct.pack("<HH", 1, 1)
    z.write_bytes(data)
    rejected(z, tmp_path, "too many")


def test_large_directory_is_refused_before_it_is_read(tmp_path, monkeypatch):
    z = make(tmp_path / "u.zip", [("n" * 60_000 + str(i), b"") for i in range(10)])
    monkeypatch.setattr(zipfile, "ZipFile", None)
    rejected(z, tmp_path, "too many")


def test_zip64_directory_is_refused(tmp_path):
    z = make(tmp_path / "u.zip", [("a.asw", b"x")])
    data = z.read_bytes()
    z.write_bytes(data[:-22] + b"PK\x06\x07" + bytes(16) + data[-22:])
    rejected(z, tmp_path, "ZIP64")


def test_upload_size_is_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(cv, "MAX_ZIP_BYTES", 100)
    rejected(make(tmp_path / "u.zip", [("a.asw", b"x")]), tmp_path, "larger than")


def test_password(tmp_path):
    z = make(tmp_path / "u.zip", [("a.asw", b"x")])
    data = bytearray(z.read_bytes())
    for signature, flags in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        data[data.index(signature) + flags] |= 1
    z.write_bytes(data)
    rejected(z, tmp_path, "password")


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_unusual_compression(tmp_path, method):
    rejected(make(tmp_path / "u.zip", [("a.asw", b"x")], method), tmp_path, "compression")


@pytest.mark.parametrize("second", ["A.ASW", "a.asw"])
def test_same_name_twice(tmp_path, second):
    with pytest.warns(UserWarning) if second == "a.asw" else contextlib.nullcontext():
        z = make(tmp_path / "u.zip", [("a.asw", b"x"), (second, b"y")])
    rejected(z, tmp_path, "twice")


def test_file_and_folder_with_the_same_name(tmp_path):
    rejected(make(tmp_path / "u.zip", [("a", b"x"), ("a/b.asw", b"x")]), tmp_path, "damaged or could not")


@pytest.mark.parametrize("data", [b"", b"PK", b"hello" * 100, b"PK\x05\x06", b"PK\x05\x06" + b"\xff" * 18])
def test_not_a_zip(tmp_path, data):
    (tmp_path / "u.zip").write_bytes(data)
    rejected(tmp_path / "u.zip", tmp_path, "ZIP")


def test_damaged_zips_never_escape(session, tmp_path):
    """Random damage: either Rejected or a normal result, no other exception."""
    good = zip_folder(session, tmp_path / "good.zip").read_bytes()
    rng = random.Random(1)
    for i in range(150):
        data = bytearray(good)
        for _ in range(rng.randint(1, 4)):
            # mostly in the directory at the end, where the names and sizes are
            at = rng.randrange(len(data)) if rng.random() < 0.3 else rng.randrange(len(data) - 700, len(data))
            data[at] = rng.randrange(256)
        if rng.random() < 0.2:
            data = data[:rng.randrange(len(data))]
        (tmp_path / "u.zip").write_bytes(data)
        try:
            cv.unpack(tmp_path / "u.zip", tmp_path / "in" / str(i))
        except cv.Rejected:
            pass


@pytest.mark.parametrize("names, count", [(["readme.txt"], 0), (["a.asw", "b/b.ASW"], 2)])
def test_exactly_one_project(tmp_path, names, count):
    message = rejected(make(tmp_path / "u.zip", [(n, b"x") for n in names]), tmp_path, "exactly one .asw")
    assert str(count) in message


def test_ordinary_variants_are_accepted(tmp_path):
    z = make(tmp_path / "u.zip", [("S\\", b""), ("S\\p.ASW", b"x"), ("S/A/", b""), ("S/A/1.SP3", b"y"),
                                  ("S/A/\u041f\u0440\u043e\u0431\u0430 \u03bcm.SP3", b"z"),
                                  ("__MACOSX/S/._p.ASW", b"m"), ("S/._p.ASW", b"m"), ("S/.DS_Store", b"m")])
    folder = cv.unpack(z, tmp_path / "in" / "target")
    assert folder == tmp_path / "in" / "target" / "S"
    assert files_below(folder) == ["A/1.SP3", "A/\u041f\u0440\u043e\u0431\u0430 \u03bcm.SP3", "p.ASW"]
