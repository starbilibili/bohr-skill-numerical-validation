import copy
import json
import sys
import time
from pathlib import Path

from harness_core.bounded_io import estimate_tokens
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
    RESULT_HARD_MAX_BYTES,
    bounded_print,
    compact,
    compact_anchors,
    compact_result_to_budget,
    csv_text,
    dump,
    get_contract,
    result_serialized_bytes,
    hashfile,
    load,
    make_brief,
    md_bullets,
    md_table,
    obj,
    page_items,
    parser,
    project_to_contract,
    run_cli,
    set_status,
    spec_hash,
    unique,
    write,
    write_partial_diagnostics,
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


def table(rows, fields, max_rows=6):
    all_rows = list(rows or [])
    if not all_rows:
        return "_无_"
    shown = all_rows[:max_rows]
    keys = fields.split()

    def cell(x):
        s = compact_anchors(str(x)).replace("|", "\\|").replace("\n", " ")
        return s if len(s) <= 160 else s[:157] + "..."

    out_lines = [
        "| " + " | ".join(keys) + " |",
        "|" + "---|" * len(keys),
        *["| " + " | ".join(cell(r.get(k, "")) for k in keys) + " |" for r in shown],
    ]
    if len(all_rows) > max_rows:
        out_lines.append(f"_(Truncated to {max_rows}/{len(all_rows)} rows; full data in result.json / _index/result_full.json)_")
    return "\n".join(out_lines)


def _cap_tokens(text, max_tok=2800):
    s = str(text or "")
    if estimate_tokens(s) <= max_tok:
        return s
    lo, hi = 0, len(s)
    note = "\n\n_(Truncated to <3000 tokens; full details in result.json / _index/result_full.json)_"
    budget = max(128, max_tok - estimate_tokens(note) - 10)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(s[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    cut = s[:lo].rsplit("\n", 1)[0] if "\n" in s[:lo] else s[:lo]
    return cut + note


def _auto_draft_synthesis(base):
    v = base["reproducibility_verdict"]
    m_verdicts = ", ".join(f"{m}={s}" for m, s in (v.get("method_verdicts") or {}).items())
    conflicts = [p["param_id"] + ":" + p["name"] + "(" + str(p.get("conflict_status")) + ")"
                 for p in base.get("param_alignment") or [] if p.get("conflict_status") not in ("aligned", None, "")]
    mismatches = [
        f"{r['method_id']}({r['run_id']}) self-reported vs recomputed mismatch: {r.get('mismatch_details')}"
        for r in base.get("method_runs") or [] if r.get("self_reported_vs_recomputed_mismatch")
    ]
    def _cap(items, lim=8):
        if not items:
            return "无"
        head = "; ".join(items[:lim])
        return head + (f" ... (+{len(items) - lim} more)" if len(items) > lim else "")

    lines = [
        f"本验算基于供给材料执行（参考区文献仅作背景，不采纳为实测结论）：总体判定 `{v.get('overall_verdict')}`。",
        "方法级判定：" + _cap([f"{m}={s}" for m, s in (v.get("method_verdicts") or {}).items()], 10) + "。",
        "参数冲突项：" + _cap(conflicts, 8) + "。",
        "自报与独立复算偏差：" + _cap(mismatches, 8) + "。",
    ]
    if base.get("convergence_summary"):
        conv_items = [
            f"{c['method_id']}({c['param']}) mean_order={c.get('mean_order')}"
            for c in base["convergence_summary"]
        ]
        lines.append("网格收敛阶摘要：" + _cap(conv_items, 8) + "。")
    return _cap_tokens("\n".join(lines), max_tok=1200)


def format_report(base, draft, append):
    b = base
    v = b["reproducibility_verdict"]
    effective_draft = draft if str(draft).strip() else _auto_draft_synthesis(b)
    parts = [
        "# 数值方法验算 · " + str(b["case_id"]),
        "## 1. 范围和来源",
        str(v["summary"]),
        effective_draft,
        md_bullets(
            [f"{k}: {val}" for k, val in b[BOUND].items() if k != "forbidden_overclaims"]
            + ["forbidden_overclaims: " + ", ".join(b[BOUND].get("forbidden_overclaims") or [])]
        ),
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
    for i, (mid, state) in enumerate(list(v["method_verdicts"].items())[:12]):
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
        *[str(u) for u in list(b["uncertainty"] or [])[:8]],
    ]
    claim_parts = []
    if append:
        for c in b["claims"]:
            try:
                line = claim_line(c)
                if line not in draft:
                    claim_parts.append(line)
            except (KeyError, TypeError):
                continue
    claims_block = compact("\n\n".join(claim_parts))
    claims_tok = estimate_tokens(claims_block) + 12 if claims_block else 0
    body_budget = max(800, 2900 - claims_tok)
    body = _cap_tokens(compact("\n\n".join(parts)), max_tok=body_budget)
    full = body + ("\n\n" + claims_block if claims_block else "")
    return full + "\n"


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
        **({"convergence_summary": r["convergence_summary"]} if r.get("convergence_summary") else {}),
        change_records=[
            "Inventory checkpoint",
            "Reviewed frozen plan and run artifacts",
            "Recomputed comparisons",
        ],
    )


project = project_to_contract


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
    strict_omitted = schema.get("additionalProperties") is False and "status" not in obj(
        schema.get("properties")
    )
    brief = make_brief(
        inv["case_id"],
        "partial",
        strict_omitted_status=strict_omitted,
        boundary=inv[BOUND],
        verdict=d["reproducibility_verdict"],
        comparisons=d["comparisons"],
        attributions=d["attributions"],
        sandbox_backends=unique([r.get("sandbox_backend") for r in r["runs"]]),
        missing_items=inv[MISSING],
        uncertainty=base["uncertainty"],
        stage="compiled_pending",
        partial_diag_hint=bool(errors),
    )
    full_result = copy.deepcopy(result)
    result, did_compact = compact_result_to_budget(result, schema, max_bytes=RESULT_HARD_MAX_BYTES)
    full_bytes = result_serialized_bytes(full_result)
    pending = copy.deepcopy(result)
    set_status(pending, schema, True)
    if result_serialized_bytes(pending) > RESULT_HARD_MAX_BYTES:
        pending, _ = compact_result_to_budget(pending, schema, max_bytes=RESULT_HARD_MAX_BYTES)
    if did_compact or full_bytes > RESULT_HARD_MAX_BYTES:
        full_pending = copy.deepcopy(full_result)
        set_status(full_pending, schema, True)
        write(o / "_index" / "result_full.json", full_pending)
    candidate = dict(
        result=result,
        full_result=full_result if (did_compact or full_bytes > RESULT_HARD_MAX_BYTES) else None,
        compacted=did_compact,
        full_result_bytes=full_bytes,
        result_bytes=result_serialized_bytes(pending),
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
    write(o / "result.json", pending)
    for k, v in {**csvs(env, d), REPORT: report, BRIEF: brief}.items():
        write(o / k, v)
    write_partial_diagnostics(
        w,
        dict(
            case_id=inv["case_id"] or "unknown",
            stage="compiled_pending",
            internal_status="partial",
            blocking_issues=errors,
            advisory_issues=notes,
            next_actions=["运行 consistency_auditor.py 完成 8 项门禁签发"],
            contract_status="pending_gates",
            strict_contract_omitted_keys=[
                k for k in ("case_id", "status")
                if schema.get("additionalProperties") is False
                and k not in obj(schema.get("properties"))
            ],
            result_keys=sorted(result),
            timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        ),
    )
    log = TraceLogger(w)
    log.log("contract_compiler", input_sha256=hashfile(w / DIFF), sha256=hashfile(w / "candidate.json"))
    write(o / TRACE, log.read())
    details, next_offset, has_more, _ = page_items(
        errors, getattr(a, "offset", 0), getattr(a, "limit", 20), getattr(a, "max_chars", 3500)
    )
    bounded_print(
        dict(
            status="pending_gates",
            artifacts=[REPORT, BRIEF, TRACE, "result.json", "param_alignment_matrix.csv", "metric_comparison.csv"],
            result_keys=sorted(result),
            brief_chars=len(brief),
            blocking_issues=details,
            blocking_count=len(errors),
            offset=getattr(a, "offset", 0),
            next_offset=next_offset,
            has_more=has_more,
        ),
        getattr(a, "max_chars", 3500),
        trim_list_keys=("artifacts",),
    )


if __name__ == "__main__":
    p = parser(True)
    p.add_argument("--draft-report", type=Path)
    p.add_argument("--append-missing-claims", action="store_true")
    p.add_argument("--projection")
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    sys.exit(run_cli(main, p.parse_args()))
