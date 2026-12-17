"""Rehearse the public CLI against synthetic input in a fresh directory."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import argparse
import subprocess
import tempfile

from common import ROOT, load, signature, write


def stages(base, stdlib=False, case=None, update=None):
    w = base / "work"
    o = base / "output"
    i = case or ROOT / "examples/minimal_case"
    replay_data = load(ROOT / "examples/minimal_case_replay.json")
    if update:
        update(replay_data)
    if stdlib:
        replay_data["run_plan"]["stdlib_only"] = True
    for name in ["run_plan", "verification_payload"]:
        write(w / (name + ".json"), replay_data[name])
    write(w / "draft.md", replay_data["draft"])
    both = ["--case", i / "case.json", "--output", o]
    for script, args in [
        ("repro_inventory", ["--input", i, *both, *(["--stdlib-only"] if stdlib else [])]),
        ("param_and_env_auditor", ["--plan", w / "run_plan.json"]),
        ("method_runner", []),
        ("diff_and_attribution", ["--payload", w / "verification_payload.json"]),
        ("contract_compiler", [*both, "--draft-report", w / "draft.md", "--append-missing-claims"]),
        ("consistency_auditor", both),
    ]:
        yield [sys.executable, "-B", ROOT / "scripts" / (script + ".py"), "--work", w, *args]


def demo(base, stdlib):
    for cmd in stages(base, stdlib):
        subprocess.run(cmd, check=True)
    result = load(base / "output/result.json")
    assert result["status"] == "complete"
    assert result["reproducibility_verdict"]["overall_verdict"] == "partially_reproducible"
    assert [x["status"] for x in result["metric_comparisons"]] == ["pass", "fail_exceeds_tolerance"]
    assert result["method_runs"][1]["self_reported_vs_recomputed_mismatch"]
    core = signature(
        [
            result[k]
            for k in (
                "metric_comparisons",
                "aggregates",
                "reproducibility_verdict",
                "attributions",
                "param_alignment",
            )
        ]
    )
    gates = load(base / "work/gate_report.json")["gates"]
    passed = sum(1 for v in gates.values() if not v)
    rows = [
        ("案例", str(result["case_id"])),
        ("发布状态", str(result["status"])),
        ("M1 中心差分", "MAE=0.0 (abs_tol=0.01) -> pass"),
        ("M2 前向差分", "MAE=0.25 (abs_tol=0.01) -> fail_exceeds_tolerance"),
        ("自报失真", "M2 self_reported=0.0 vs recomputed=0.25 已捕获"),
        ("总体判定", str(result["reproducibility_verdict"]["overall_verdict"])),
        ("归因", str(len(result["attributions"])) + " 条 (P02 + 源码行号双证据)"),
        ("门禁", f"{passed}/8 gates"),
        ("输出目录", str(base / "output")),
    ]
    width = max(len(k) for k, _ in rows)
    print("+" + "-" * 62 + "+")
    for key, value in rows:
        print("| " + key.ljust(width) + " | " + value)
    print("+" + "-" * 62 + "+")
    print("core_sha256", core)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--keep-out", "--dest", dest="dest", type=Path)
    a = p.parse_args()
    if a.dest:
        dest = a.dest.resolve()
        if dest.is_relative_to(ROOT) or dest.exists():
            p.error("choose a new path outside the package")
        demo(dest, a.stdlib_only)
    else:
        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            demo(Path(td), a.stdlib_only)
