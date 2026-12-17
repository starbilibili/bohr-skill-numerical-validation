"""Offline publication checks. All probes stay in a private temporary directory."""

import argparse
import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from common import (
    ROOT,
    bounded_json,
    extract_pdf,
    has_placeholder,
    load,
    make_brief,
    mkdir,
    paginate_text,
    project_to_contract,
    unwrap_contract,
    validate,
    write,
)
from method_runner import sandbox_safety_check
from repro_inventory import scan


def check_skill(root):
    text = (root / "SKILL.md").read_text()
    lines = text.splitlines()
    assert 185 <= len(lines) <= 220, len(lines)
    assert lines[0] == "---" and lines[1] == "name: numerical-paper-validation"
    assert lines[2].startswith('description: "') and lines[2].endswith('"')
    assert ": " not in lines[2][len('description: "'):-1]
    assert "Use when" in lines[2] and "Do not use" in lines[2]
    assert lines[3] == "---"
    assert "16384" not in text and "16,384" not in text
    assert not re.search(r"(?m)^\s*cd\s", text)
    assert "set -e" not in text and "set -euo" not in text
    assert not re.search(r"\bcat\s", text)
    assert not re.search(r'\|\|\s*S="\$\(pwd\)"', text)
    blocks = re.findall(r"(?ms)^~~~sh\n(.*?)^~~~", text) + re.findall(
        r"(?ms)^```sh\n(.*?)^```", text
    )
    assert blocks
    for block in blocks:
        assert block.startswith("export PYTHONDONTWRITEBYTECODE=1\n"), block[:80]
        assert 'S="${SKILL_DIR:-/skills/weekly-skill}"' in block
        assert '[ -d "$S/scripts" ]' in block and "exit 2" in block
        assert 'I="${INPUT_DIR:-/input}"' in block
        assert 'W="${WORK_DIR:-/app/work}"' in block
        assert 'O="${OUTPUT_DIR:-/app/output}"' in block
        assert 'mkdir -p "$W" "$O"' in block
    for term in ["4096", "< 3000 tokens", "contract_compiler.py", "/app/output/", "7 章"]:
        assert term in text, term


def check_submission(root):
    doc = (root / "SUBMISSION.md").read_text()
    assert re.findall("^## (.+)$", doc, re.M) == ["好任务", "好作品", "好效果"]
    assert 55 <= len(doc.splitlines()) <= 68, len(doc.splitlines())
    tail = doc.split("## 好效果")[1].strip().splitlines()
    first = next(x for x in tail if x.strip())
    assert first.startswith("**") and "不代表官方测试集得分" in first
    assert "local_tests" not in doc
    assert "67.00" not in doc and "74.00" not in doc


def package(root, td, strict=False):
    paths = list(root.rglob("*"))
    assert not any(
        p.is_symlink() or p.name in ["__py" + "cache__", ".DS" + "_Store", ".git"] for p in paths
    )
    files = [p for p in paths if p.is_file()]
    github = root / "GITHUB_URL.txt"
    assert len(files) == 38 + int(github.is_file()), len(files)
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
    check_skill(root)
    check_submission(root)
    assert (
        load(root / "examples/sample_outputs/expected_result_example.json")["_example_notice"]
        == "ILLUSTRATIVE_SYNTHETIC_EXAMPLE_ONLY"
    )
    for name in ("expected_report_excerpt.md", "expected_brief_excerpt.md"):
        excerpt = (root / "examples/sample_outputs" / name).read_text()
        assert excerpt.startswith("<!-- ILLUSTRATIVE_EXAMPLE_ONLY"), name
    if github.exists() or strict:
        urls = github.read_text().splitlines()
        assert len(urls) == 1, "GITHUB_URL.txt must be exactly one line"
        assert re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", urls[0]), urls[0]
    return len(files), size


def strict_github(root):
    import urllib.request

    urls = (root / "GITHUB_URL.txt").read_text().splitlines()
    assert len(urls) == 1 and re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", urls[0])
    owner, repo = urls[0].rsplit("/", 2)[1:]
    for url in (urls[0], f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md"):
        with urllib.request.urlopen(url, timeout=10) as response:
            assert response.status == 200, url
            body = response.read().decode("utf8", errors="replace")
        if url != urls[0]:
            assert "name: numerical-paper-validation" in body
    return "strict-github HTTP 200 x2"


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


def v2_probes(td):
    for text in ["todo el mundo", "sobre todo", "de todo tipo", "肝右叶占位性病变", "颅内占位性病变边界分析"]:
        assert has_placeholder(text) is None, text
    for text in ["todo", "TODO", "TODO: check", "TBD", "to be determined TBD", "placeholder", "待填", "请填写参数", "占位符"]:
        assert has_placeholder(text), text
    assert has_placeholder({"_guide": {"x": "TODO"}, "ok": "fine"}) is None
    nested = {"items": [{"k": list(range(40)), "d": {"x": i}} for i in range(30)], "s": "x" * 9000}
    for cap in (3500, 300, 60):
        out = bounded_json(nested, cap)
        assert len(out) <= cap and isinstance(json.loads(out), (dict, list))
    text = "".join(f"line {i} " + "y" * 130 + "\n" for i in range(60)) + "z" * 9000
    offset, consumed, pages = 0, 0, 0
    while True:
        page = paginate_text(text, offset, 3500)
        assert page["consumed"] > 0
        consumed += page["consumed"]
        pages += 1
        assert pages < 100
        if not page["has_more"]:
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert consumed == len(text)
    schema = unwrap_contract({
        "$defs": {"base": {"properties": {"a": {"type": "string"}}, "required": ["a"]}},
        "allOf": [
            {"$ref": "#/$defs/base"},
            {"properties": {"summary": {"type": ["string", "null"]}}, "additionalProperties": False},
        ],
    })
    assert validate({"a": "x", "summary": None}, schema, []) == []
    assert validate({"a": "x", "extra": 1}, schema, [])
    projected = project_to_contract(
        schema, {"a": "x", "summary": "s", "case_id": "c", "status": "partial"}, {}, {}
    )
    assert "case_id" not in projected and "status" not in projected
    brief = make_brief(
        "self-check", "partial",
        verdict={"overall_verdict": "partially_reproducible", "method_verdicts": {"M1": "reproducible"}},
        gates={str(i): ([] if i < 8 else ["brief empty"]) for i in range(1, 9)},
        uncertainty=[f"u{i}" + "x" * 200 for i in range(40)],
        partial_diag_hint=True,
    )
    assert len(brief) <= 1100
    for token in ["数值验算简报", "总体结论", "门禁:", "产物:", "Gate 8"]:
        assert token in brief, token
    boot = mkdir(td / "boot")
    mkdir(boot / "input")
    result = subprocess.run(
        [sys.executable, "-B", ROOT / "scripts/repro_inventory.py", "--bootstrap",
         "--input", boot / "input", "--work", boot / "work", "--output", boot / "output"],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2, result.stderr
    for name in ["scan_bootstrap.json", "run_plan_skeleton.json", "partial_diagnostics.json"]:
        assert (boot / "work" / name).is_file(), name
    for name in ["result.json", "final_reply_brief.md"]:
        assert (boot / "output" / name).is_file(), name
    assert len((boot / "output/final_reply_brief.md").read_text()) <= 1100
    return "v2-probes ok"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--strict-github", action="store_true")
    a = p.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        td = Path(tmp)
        files, size = package(ROOT, td, a.strict_github)
        probes(td, a.stdlib_only)
        v2_probes(td)
        demo = ROOT / "examples/run_minimal_demo.py"
        env_default = dict(os.environ)
        env_default.pop("S8_STDLIB_ONLY", None)
        env_stdlib = dict(os.environ, S8_STDLIB_ONLY="1")
        runs = [
            ([sys.executable, "-B", demo], env_default),
            ([sys.executable, "-B", "-S", demo, "--stdlib-only"], env_stdlib),
        ]
        results = []
        for cmd, env in runs:
            out = subprocess.check_output(cmd, text=True, env=env, timeout=120)
            last = out.splitlines()[-1]
            assert re.fullmatch(r"core_sha256 [0-9a-f]{64}", last), last
            results.append(last.split()[-1])
        assert results[0] == results[1], results
        summary = dict(files=files, bytes=size, modes=["default", "-S --stdlib-only"],
                       core_sha256=results[0])
        if a.strict_github:
            summary["github"] = strict_github(ROOT)
        print(json.dumps(summary, ensure_ascii=False))
        print("PASS core_sha256", results[0])


if __name__ == "__main__":
    main()
