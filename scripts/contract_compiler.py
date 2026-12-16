import copy
import json
import sys
from pathlib import Path

from common import (
    ADV,
    BLOCK,
    BOUND,
    DIFF,
    ENV,
    INV,
    LOCK,
    MISSING,
    PLAN,
    RUN,
    TraceLogger,
    compact,
    compact_anchors,
    csv_text,
    dump,
    get_contract,
    hashfile,
    load,
    obj,
    parser,
    run_cli,
    set_status,
    spec_hash,
    write,
)
from diff_and_attribution import claim_line

PARAMS = "param_id name target_methods paper_value code_default_value actual_run_value source_classification conflict_status override_rationale paper_anchor paper_quote code_anchor".split()
METRICS = "method_id metric_id baseline_value measured_value unit raw_value unit_scale source abs_diff rel_diff comparison_rule abs_tol rel_tol within_tolerance status baseline_anchor".split()
REPORT = "repro_report.md"
BRIEF = "final_reply_brief.md"
TRACE = "tool_trace.json"


def csvs(env, d):
    return {
        "param_alignment_matrix.csv": csv_text(env["param_alignment"], PARAMS),
        "metric_comparison.csv": csv_text(d["comparisons"], METRICS),
    }


def table(rows, fields):
    keys = fields.split()

    def cell(x):
        return compact_anchors(str(x)).replace("|", "\\|").replace("\n", " ")

    return "\n".join(
        [
            "| " + " | ".join(keys) + " |",
            "|" + "---|" * len(keys),
            *["| " + " | ".join(cell(r.get(k, "")) for k in keys) + " |" for r in rows],
        ]
    )


def format_report(base, draft, append):
    b = base
    v = b["reproducibility_verdict"]
    parts = [
        "# 数值方法验算 · " + str(b["case_id"]),
        "## 1. 范围和来源",
        str(v["summary"]),
        draft,
        dump(b[BOUND]),
        table(b["inventory_summary"], "asset_id kind sha256 status"),
        table(b[MISSING], "item_id name_or_ref declared_in_anchor impact_on_reproducibility"),
        "## 2. 环境",
        table(b["env_comparison"], "env_id name declared actual status"),
        "## 3. 三源参数",
        table(
            b["param_alignment"],
            "param_id name target_methods paper_value code_default_value actual_run_value conflict_status override_rationale paper_anchor",
        ),
        "## 4. 执行与重跑",
        table(
            b["method_runs"],
            "method_id seed run_status returncode wall_time_sec stdout stderr replay_cmd",
        ),
        "~~~mermaid",
        "flowchart LR",
    ]
    for i, (mid, state) in enumerate(v["method_verdicts"].items()):
        ids = ",".join(x["param_id"] for x in b["param_alignment"] if mid in x["target_methods"])
        parts.append(f'  P{i}["{ids}"] --> M{i}["{mid}"] --> V{i}["{state}"]')
    parts += [
        "~~~",
        "## 5. 事前容差与独立复算",
        table(
            b["metric_comparisons"],
            "method_id metric_id baseline_value measured_value unit abs_diff rel_diff comparison_rule abs_tol rel_tol source status",
        ),
        table(b["method_a_vs_method_b_diff"], "pair metric_id abs_diff unit significant"),
        table(b["method_runs"], "run_id self_reported_metrics recomputed_metrics mismatch_details"),
        "## 6. 差异归因",
        table(
            b["attributions"],
            "attr_id covers primary_category secondary_categories evidence_refs explanation",
        ),
        "## 7. 结论与不确定性",
        v["overall_verdict"],
        *map(str, b["uncertainty"]),
    ]
    if append:
        for c in b["claims"]:
            try:
                line = claim_line(c)
                if line not in draft:
                    parts.append(line)
            except (KeyError, TypeError):
                continue
    return compact("\n\n".join(parts)) + "\n"


def material(inv, env, r, d, notes):
    return dict(
        case_id=inv["case_id"],
        summary=d["reproducibility_verdict"]["summary"],
        inventory_summary=inv["assets"],
        missing_declared_items=inv[MISSING],
        synthetic_vs_original_boundary=inv[BOUND],
        provenance_and_scope_boundary=inv[BOUND],
        environment_snapshot=env["environment_snapshot"],
        env_comparison=env["env_comparison"],
        param_alignment=env["param_alignment"],
        param_spec_sha256=env["param_spec_sha256"],
        method_runs=r["runs"],
        aggregates=r["aggregates"],
        metric_comparisons=d["comparisons"],
        method_a_vs_method_b_diff=d["method_a_vs_method_b_diff"],
        reproducibility_verdict=d["reproducibility_verdict"],
        attributions=d["attributions"],
        claims=d["claims"],
        sources=[
            dict(path=x["path"], asset_id=x["asset_id"], sha256=x["sha256"]) for x in inv["assets"]
        ],
        uncertainty=d["uncertainty"] + notes,
        change_records=[
            "Inventory checkpoint",
            "Reviewed frozen plan and run artifacts",
            "Recomputed comparisons",
        ],
    )


def project(schema, base, extra, projection):
    props = obj(schema.get("properties"))
    combined = {**extra, **base}
    for key, path in projection.items():
        val = combined
        for bit in path.removeprefix("$.").split("."):
            val = val[int(bit)] if isinstance(val, list) else val[bit]
        combined[key] = val
    result = {}
    for k, v in combined.items():
        if schema.get("additionalProperties") is False and k not in props:
            continue
        s = obj(props.get(k))
        if k == "summary" and isinstance(v, str):
            if s.get("type") == "array":
                v = [v]
            if s.get("type") == "object":
                v = {"text": v}
        if k == "reproducibility_verdict" and s.get("type") == "string":
            v = v["overall_verdict"]
        if v is not None or k in (schema.get("required") or []):
            result[k] = v
    set_status(result, schema)
    return result


def fingerprints(w, inv):
    return dict(
        case_id=inv["case_id"],
        case_sha256=inv["case_sha256"],
        task_sha256=inv["task_sha256"],
        inventory_sha256=hashfile(w / INV),
        param_env_sha256=hashfile(w / ENV),
        runs_sha256=hashfile(w / RUN),
        diff_audit_sha256=hashfile(w / DIFF),
        lock_sha256=hashfile(w / LOCK),
        param_spec_sha256=spec_hash(load(w / PLAN)),
    )


def main(a):
    w = a.work
    o = a.output
    inv, env, r, d = [load(w / k) for k in (INV, ENV, RUN, DIFF)]
    notes = list(inv[ADV])
    errors = sum([x[BLOCK] for x in (inv, env, r, d)], [])
    schema = get_contract(load(a.case), notes)
    draft = a.draft_report.read_text(encoding="utf8") if a.draft_report else ""
    base = material(inv, env, r, d, notes)
    projection = {}
    try:
        if a.projection:
            projection = (
                json.loads(a.projection) if a.projection.lstrip().startswith("{") else load(a.projection)
            )
        result = project(schema, base, d["contract_values"], projection)
    except Exception as e:
        errors.append("projection " + str(e))
        projection = {}
        result = project(schema, base, {}, projection)
    report = format_report(base, draft, a.append_missing_claims)
    brief = "\n\n".join(
        [
            str(base["summary"]),
            d["reproducibility_verdict"]["overall_verdict"],
            *map(str, base["uncertainty"]),
            "详见 repro_report.md 与两份 CSV。",
        ]
    )
    candidate = dict(
        result=result,
        report=report,
        brief=brief,
        projection=projection,
        draft=draft,
        append=a.append_missing_claims,
        blocking_issues=errors,
        advisory_issues=notes,
        **fingerprints(w, inv),
    )
    write(w / "candidate.json", candidate)
    pending = copy.deepcopy(result)
    set_status(pending, schema, True)
    write(o / "result.json", pending)
    for k, v in {**csvs(env, d), REPORT: report, BRIEF: brief}.items():
        write(o / k, v)
    log = TraceLogger(w)
    log.log("contract_compiler", input_sha256=hashfile(w / DIFF), sha256=hashfile(w / "candidate.json"))
    write(o / TRACE, log.read())
    print("Pending gates", errors)


if __name__ == "__main__":
    p = parser(True)
    p.add_argument("--draft-report", type=Path)
    p.add_argument("--append-missing-claims", action="store_true")
    p.add_argument("--projection")
    sys.exit(run_cli(main, p.parse_args()))
