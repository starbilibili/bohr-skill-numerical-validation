"""Offline publication checks. All probes stay in a private temporary directory."""

import argparse
import py_compile
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from common import ROOT, extract_pdf, load, mkdir, safe, write
from method_runner import sandbox_safety_check
from repro_inventory import scan


def package(root, td, strict=False):
    paths = list(root.rglob("*"))
    assert not any(
        p.is_symlink() or p.name in ["__py" + "cache__", ".DS" + "_Store", ".git"] for p in paths
    )
    files = [p for p in paths if p.is_file()]
    github = root / "GITHUB_URL.txt"
    assert len(files) == 35 + int(github.is_file()), len(files)
    size = 0
    banned = [
        "/Us" + "ers/",
        "/ho" + "me/",
        "C" + ":" + chr(92),
        "__py" + "cache__",
        "." + "pyc",
        ".DS" + "_Store",
    ]
    for i, p in enumerate(files):
        b = p.read_bytes()
        size += len(b)
        assert p.suffix in (".md", ".py", ".json", ".txt", ".yaml", ".csv") or p.name == "LICENSE", p
        assert len(b) <= 500000 and b"\0" not in b, p
        s = b.decode("utf8")
        assert not any(x in s for x in banned), p
        assert not re.search(
            r'(?i)(?:sk-|ghp_|github_pat_|AKIA)[a-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY|(?:api[_-]?key|token|password)\s*[:=]\s*["\x27]?[a-z0-9_/-]{12,}|[\w.-]+@[\w-]+\.\w{2,}',
            s,
        ), p
        if p.suffix == ".py":
            py_compile.compile(str(p), cfile=str(td / str(i)), doraise=True)
        if p.suffix in (".json", ".yaml"):
            load(p)
    assert size <= 2000000
    s = (root / "SKILL.md").read_text()
    assert (
        re.match(r"^---\nname: numerical-paper-validation\ndescription: .+\n---", s)
        and 175 <= len(s.splitlines()) <= 195
    )
    doc = (root / "SUBMISSION.md").read_text()
    assert (
        re.findall("^## (.+)$", doc, re.M) == ["好任务", "好作品", "好效果"]
        and 50 <= len(doc.splitlines()) <= 70
    )
    assert (
        load(root / "examples/sample_outputs/expected_result_example.json")["_example_notice"]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY"
    )
    if github.exists() or strict:
        urls = github.read_text().splitlines()
        assert 1 <= len(urls) <= 2 and re.fullmatch(
            r"https://github\.com/[\w.-]+/[\w.-]+(?:/[^ \n]*)?", urls[0]
        )
        if len(urls) == 2:
            safe(root, urls[1])
    return len(files), size


def pdf(scan_layer=False, locked=False):
    stream = (
        b"q 50 0 0 50 0 0 cm /Im Do Q"
        if scan_layer
        else b"BT /F 12 Tf 1 0 0 1 30 700 Tm (Left One) Tj 0 -30 Td (Left Two) Tj 1 0 0 1 320 700 Tm (Right One) Tj 0 -30 Td (Right Two) Tj ET"
    )
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F 5 0 R >> /XObject << /Im 7 0 R >> >> /Contents 4 0 R >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 2 /Kids [3 0 R 6 0 R] >>",
        page,
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        page,
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 1 >>\nstream\nX\nendstream",
    ]
    data = b"%PDF-1.5\n"
    refs = b"xref\n0 8\n0000000000 65535 f \n"
    for i, v in enumerate(objects, 1):
        refs += b"%010d 00000 n \n" % len(data)
        data += b"%d 0 obj\n" % i + v + b"\nendobj\n"
    return (
        data
        + refs
        + b"trailer\n<< /Size 8 /Root 1 0 R "
        + (b"/Encrypt 99 0 R" if locked else b"")
        + b" >>\nstartxref\n%d\n" % len(data)
        + b"%%EOF\n"
    )


def probes(td, stdlib):
    d = mkdir(td / "probe")
    p = d / "sample.pdf"
    for data, expected in [
        (pdf(), "ok"),
        (pdf(True), "unextractable_scan_layer"),
        (pdf(True, True), "corrupt_or_encrypted"),
    ]:
        write(p, data)
        assert extract_pdf(p, stdlib)["status"] == expected
    try:
        p.chmod(0)
        errors = []
        assert not any(x == p for _, x, _ in scan(d, [], errors, [])) and errors
    finally:
        p.chmod(0o644)
    for code in ["import urllib.request", "open('../outside.txt','w')"]:
        write(d / "unsafe.py", code)
        try:
            sandbox_safety_check(d / "unsafe.py")
        except ValueError:
            continue
        raise AssertionError("unsafe script passed")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--strict-github", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        td = Path(tmp)
        print("files, bytes", package(ROOT, td, a.strict_github))
        probes(td, a.stdlib_only)
        results = []
        for flags in [[], ["--stdlib-only"]]:
            out = subprocess.check_output(
                [sys.executable, "-B", ROOT / "examples/run_minimal_demo.py", *flags], text=True
            )
            results.append(out.splitlines()[-1])
        assert results[0] == results[1]
        print("PASS", results[0])


if __name__ == "__main__":
    main()
