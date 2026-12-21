"""Re-derive every published measurement and verdict from the frozen experiment."""

import itertools
import math
import re
import sys
import time
from pathlib import Path

from common import (
    BLOCK,
    BOUND,
    DIFF,
    ENV,
    INV,
    MISSING,
    PLAN,
    RUN,
    TAX,
    ErrorAccumulator,
    TraceLogger,
    arr,
    bounded_print,
    check_schema,
    clauses,
    has_placeholder,
    hashfile,
    load,
    locate,
    lock_errors,
    number,
    obj,
    page_items,
    parser,
    quote_in_text,
    readlines,
    rows,
    run_cli,
    signature,
    spec_hash,
    string,
    strip_guide_keys,
    unique,
    write,
    write_partial_diagnostics,
)
from method_runner import aggregate


def factor(t):
    u = t["unit"]
    v = t.get("measured_unit") or u
    if u == v:
        return t.get("unit_scale") or 1
    for group in TAX.get("unit_groups", [["ratio", "percent", "%", "permille", "bps"], ["s", "ms"]]):
        if u in group and v in group:
            scale = TAX["units"][v] / TAX["units"][u]
            if t.get("unit_scale") is not None and not math.isclose(t["unit_scale"], scale):
                raise ValueError("conflicting unit_scale")
            return scale
    if not t.get("unit_scale"):
        raise ValueError("unverified unit conversion")
    return t["unit_scale"]


def compare(mid, t, stat):
    b = t["baseline_value"]
    rule = t["comparison_rule"]
    scale = factor(t)
    v = stat["mean"] * scale if stat else None
    d = rel = ok = None
    status = "execution_failed" if v is None else "uncomparable_missing_baseline"
    if v is not None and b != "missing_in_paper" and rule != "uncomparable_missing_baseline":
        lo, hi = b if isinstance(b, list) else [b, b]
        target = min(max(v, lo), hi)
        d = abs(v - target)
        eps = 1e-12
        rel = 0.0 if d <= eps else (d / abs(target) if target else None)
        a = d <= (t.get("abs_tol") or 0) + eps
        r = rel is not None and rel <= (t.get("rel_tol") or 0) + eps
        ok = {
            "abs_tol": a,
            "rel_tol": r,
            "abs_and_rel_tol": a and r,
            "ci_overlap": lo <= v <= hi,
            "direction_only": v >= lo if t.get("direction") == "higher" else v <= hi,
        }[rule]
        status = "pass" if ok else "fail_exceeds_tolerance"
    return dict(
        method_id=mid,
        metric_id=t["metric_id"],
        baseline_value=b,
        unit=t["unit"],
        unit_scale=scale,
        raw_value=stat.get("mean"),
        measured_value=v,
        source=stat.get("source"),
        abs_diff=d,
        rel_diff=rel,
        within_tolerance=ok,
        status=status,
        comparison_rule=rule,
        abs_tol=t.get("abs_tol"),
        rel_tol=t.get("rel_tol"),
        baseline_anchor=t.get("baseline_anchor"),
    )


def recompute_comparisons(plan, agg):
    table = []
    cross = []
    for t in plan["tolerance_contract"]:
        k = t["metric_id"]
        for mid in sorted(t.get("target_methods") or agg):
            table.append(compare(mid, t, agg[mid].get(k) or {}))
    for a, b in itertools.combinations(table, 2):
        if (
            a["metric_id"] != b["metric_id"]
            or None in (a["measured_value"], b["measured_value"])
            or a["unit"] != b["unit"]
        ):
            continue
        d = abs(a["measured_value"] - b["measured_value"])
        threshold = max(a["abs_tol"] or 0, abs(a["measured_value"]) * (a["rel_tol"] or 0), 1e-9 * max(1.0, abs(a["measured_value"]), abs(b["measured_value"])))
        cross.append(
            dict(
                pair="~".join(sorted([a["method_id"], b["method_id"]])),
                metric_id=a["metric_id"],
                abs_diff=d,
                unit=a["unit"],
                significant=d > threshold,
            )
        )
    return table, cross


def verdict(table):
    statuses = [x["within_tolerance"] for x in table]
    rules = TAX["rules"]
    if not any(x is not None for x in statuses):
        return rules["no_comparable"]
    if all(statuses):
        return rules["all_pass"]
    return rules["mixed"] if any(statuses) or None in statuses else rules["all_fail"]


def overclaim(text, boundary):
    if isinstance(text, dict):
        return any(
            overclaim(value, boundary) for key, value in text.items()
            if not key.startswith(("missing_", "unavailable_"))
            and key not in (
                MISSING, "forbidden_overclaims", "quotes", "citations", "sources",
                "paper_quote", "baseline_quote", "declared_quote", "code_quote",
            )
        )
    if isinstance(text, list):
        return any(overclaim(value, boundary) for value in text)
    for clause in clauses(text):
        if re.search(
            r"未提供|尚未|未验证|未开展|未实施|未做|未进行|未执行|未运行|未采用|不属于|不视为|不在[^，,。；;!\n]{0,12}范围内|不涉及|并未|不是|不代表|不构成|不等于|并非|不能|未能|无法|未复现|"
    r"不对|不作|不做|不宣称|不声称|不声明|未宣称|未声明|未取得|未获得|未获取|未拿到|未包含|不包含|不包括|不含有|不具备|不证明|不确认|不证实|不保证|不涵盖|无原始|无物理|无全量|无原|未见|未发现|不存在|未随包|无从|"
            r"缺少|缺失|没有|禁止|不得|仅限|非原作者|非物理|非全量|需另行获取|待补充|超出范围|是否|可能|尚待|仍待|"
            r"\b(?:no|not|never|cannot|missing|without|unavailable|absent|omitted|lacks|"
            r"limited to|only synthetic|cannot prove|not equivalent|"
            r"nor|neither|unable|whether|potential|may|might|remain|remains|unclear|unverified)\b|n['’]t\b",
            clause,
            re.I,
        ):
            continue
        for key, pat in zip(
            ["is_original_author_code", "is_physical_experiment", "is_full_pmlb_benchmark"],
            [
                r"原作者(?:的|原始)?(?:代码|仓库|运行|实验)|原作复现|original.author|author.s (?:code|repo)",
                r"(?:真实)?物理(?:实|试)验|physical (?:test|experiment)",
                r"(?:全量|完整|全部)\s*PMLB|(?:full|entire)\s*PMLB|PMLB\s*全量",
            ],
        ):
            if not boundary[key] and re.search(pat, clause, re.I):
                return True
        if re.search(
            r"原作者.*(?:已复现|复现成功)|复现了?原作者|物理实验.*(?:验证|成功)|PMLB.*(?:全部|完整|全量)|reproduced.*(?:authors?|physical|full benchmark)",
            clause,
            re.I,
        ):
            return True
    return False


def verify_attrs(payload, env, inv, runs, chunks, table, cross, errors):
    needed = {x["method_id"] + ":" + x["metric_id"] for x in table if x["status"] != "pass"}
    needed.update(x["pair"] + ":" + x["metric_id"] for x in cross if x["significant"])
    needed.update(
        r["method_id"] + ":" + k + ":mismatch"
        for r in runs["runs"]
        for k in r.get("mismatch_details") or {}
    )
    evidence = [
        {
            x["env_id"]
            for x in env["env_comparison"]
            if x["status"] not in ("match", "unspecified_in_paper")
        },
        {x["param_id"] for x in env["param_alignment"] if x["conflict_status"] != "aligned"},
        {x["asset_id"] for x in inv["assets"] if x["kind"] == "dataset_or_baseline_table"}
        | {x["item_id"] for x in inv[MISSING]},
        {x["path"] + ":" + str(x["line"]) for x in chunks if x["kind"] == "candidate_method"},
        {x["anchor"] for x in chunks if x["kind"] == "paper_or_supplement" and not x["in_references"]},
        {
            "runs:" + m + ":" + k
            for m, g in runs["aggregates"].items()
            for k, v in g.items()
            if v["n"] > 1 and v["std"] > 0
        }
        | {
            "runs:" + x["method_id"] + ":" + x["metric_id"]
            for x in table
            if x["abs_tol"] and x["abs_diff"] and math.isclose(x["abs_tol"], x["abs_diff"], rel_tol=1e-6)
        },
    ]
    allowed = dict(zip(TAX["categories"], evidence))
    ids = set()
    for a in rows(payload.get("attributions")):
        aid = a["attr_id"]
        refs = set(a["evidence_refs"])
        cats = [a["primary_category"], *arr(a.get("secondary_categories"))]
        valid_run_refs = {
            "runs:" + m + ":" + k
            for m, g in runs["aggregates"].items()
            for k in g
        }
        bad_refs = sorted(refs - (set.union(*evidence) | valid_run_refs))
        if aid in ids or len(string(a["explanation"])) < 8 or bad_refs:
            detail = f" (invalid_refs={bad_refs[:5]})" if bad_refs else ""
            errors.append(aid + " weak or invalid evidence" + detail)
        ids.add(aid)
        for cat in cats:
            if not refs & allowed.get(cat, set()):
                sample = sorted(allowed.get(cat, set()))[:4]
                errors.append(f"{aid} missing evidence {cat} (expected e.g. {sample})")
            if cat == "insufficient_paper_spec" and not (
                string(a.get("missing_detail")) and string(a.get("search_scope"))
            ):
                errors.append(aid + " no search log")
        needed.difference_update(a["covers"])
    if needed:
        errors.append("missing attribution " + str(sorted(needed)))


def claim_line(c):
    return (
        "["
        + c["claim_id"]
        + "] "
        + c["text"]
        + " "
        + " ".join("[" + x["anchor"] + "]" for x in c["citations"][:12])
    )


def check_text_numbers(text, table, errors):
    # Reject explicit scalar assertions attached to a measured metric, even in prose.
    reference = re.compile(
        r"基线|阈值|自报|参考文献|参考区|书目|不采纳|忽略|标准输出|stdout|脚本(?:打印|报告|输出)|打印(?:的)?|输出(?:为|的)?|原文|论文(?:报告|表|中|给出)|表\s*\d+|"
        r"\b(?:baseline|tolerance|stdout|self[-_ ]?reported|print(?:s|ed|ing)?|reported|reports?|output(?:s|ted)?|logs?|emits?|table\s*\d+|paper reports?|published|references)\b", re.I
    )
    measured = re.compile(
        r"实测|本次|本轮|运行结果|复算|测得|重跑|\b(?:our run|we measured|measured|observed|rerun|this run)\b", re.I
    )
    metrics = {row["metric_id"].lower(): row["metric_id"] for row in table}
    if not metrics:
        return
    pattern = re.compile(
        r"(?<![a-zA-Z_])(" + "|".join(map(re.escape, metrics)) + r")"
        r"\s*(?:约为|为|=|:|：|is|was|达到)\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)",
        re.I,
    )
    for clause in re.split(
        r"[。；;!\n]|(?<!\d)(?<!\bFig)(?<!\bFigs)(?<!\bvs)(?<!\bal)(?<!\bDr)(?<!\bNo)"
        r"(?<!\be\.g)(?<!\bi\.e)\.(?!\d)(?=\s|$)|但|(?<!从而)(?<!进而)(?<!而且)而(?![且])|"
        r"\b(?:but|whereas|while)\b",
        string(text),
        flags=re.I,
    ):
        # A citation applies to its own assertion, never to the next measured value.
        matches = list(pattern.finditer(clause))
        start = 0
        for i, match in enumerate(matches):
            k = metrics[match.group(1).lower()]
            val = float(match.group(2))
            context = clause[start:match.start()]
            start = match.end()
            if i == len(matches) - 1 and re.match(r"\s*(?:[（(【\[]|in Table\b|见表)", clause[start:], re.I):
                context += re.split("[，,]", clause[start:], 1)[0]
            if reference.search(context) and not measured.search(context):
                continue
            ids = {
                r["method_id"]
                for r in table
                if re.search(
                    r"(?<![A-Za-z0-9_])" + re.escape(r["method_id"]) + r"(?![A-Za-z0-9_])", context
                )
            }
            if not any(
                r["metric_id"] == k
                and (not ids or r["method_id"] in ids)
                and any(same(val, r[col]) for col in ["raw_value", "measured_value"])
                for r in table
            ):
                errors.append("fabricated metric in text " + k)


def same(x, y):
    if number(x) and number(y):
        return math.isclose(float(x), float(y), rel_tol=1e-9, abs_tol=1e-9)
    return type(x) == type(y) and x == y


def verify_claims(payload, chunks, runs, errors):
    claims = payload["claims"]
    if set(TAX["claims"]) != {x["category"] for x in claims}:
        errors.append("claim coverage")
    if len({x["claim_id"] for x in claims}) != len(claims):
        errors.append("duplicate claim")
    for c in claims:
        if c["kind"] == "unknown" and c["strength"] != "low":
            errors.append("unknown strength")
        for cite in c["citations"]:
            anchor = cite["anchor"]
            q = cite["quote"]
            if anchor.startswith("runs:"):
                parts = anchor.split(":")
                stat = runs["aggregates"].get(parts[1], {}).get(parts[-1], {})
                valid = len(parts) == 3 and stat and quote_in_text(q, str(stat["mean"]))
            else:
                valid = locate(chunks, anchor, q)
            if not valid:
                hit = next((ch for ch in chunks if ch.get("anchor") == anchor), None)
                hint = f" (line text: {hit['text'][:80]})" if hit else ""
                errors.append(c["claim_id"] + " unverified quote " + anchor + hint)


def check_numbers(d, table, errors):
    if isinstance(d, dict):
        if "measured_value" in d:
            if not any(
                all(k in d and same(d[k], x[k]) for k in ("method_id", "metric_id", "measured_value"))
                for x in table
            ):
                errors.append("fabricated measured_value")
        for value in d.values():
            check_numbers(value, table, errors)
    elif isinstance(d, list):
        for v in d:
            check_numbers(v, table, errors)


def evaluate(w, payload):
    inv, env, plan, runs = [load(w / k) for k in (INV, ENV, PLAN, RUN)]
    chunks = readlines(w / "chunks.jsonl")
    errors = lock_errors(w)
    placeholder = has_placeholder(payload)
    if placeholder:
        errors.append(f"placeholder text rejected at {placeholder[1]}: {placeholder[2]}")
    raw_payload = payload
    payload = strip_guide_keys(payload)
    hashes = dict(
        param_spec_sha256=spec_hash(plan),
        inventory_sha256=hashfile(w / INV),
        param_env_sha256=hashfile(w / ENV),
        runs_sha256=hashfile(w / RUN),
    )
    for k, v in hashes.items():
        for d in [payload, runs, env]:
            if k in d and d[k] != v:
                errors.append("drift " + k)
    if not any(
        x["tool"] == "method_runner" and x.get("sha256") == hashes["runs_sha256"]
        for x in TraceLogger(w).read()
    ):
        errors.append("runs_sha256 mismatch")
    agg = aggregate(runs["runs"])
    if agg != runs["aggregates"]:
        errors.append("aggregate drift")
    try:
        table, cross = recompute_comparisons(plan, agg)
    except ValueError as exc:
        table, cross = [], []
        errors.append(str(exc))
    overall = verdict(table)
    per = {m: verdict([x for x in table if x["method_id"] == m]) for m in agg}
    err = check_schema(payload, "verification_report")
    errors += err
    v = obj(payload.get("reproducibility_verdict"))
    if overall != v.get("overall_verdict") or per != v.get("method_verdicts"):
        errors.append("verdict contradiction")
    if not err:
        submitted = payload["comparisons"]
        if len(submitted) != len(table) or any(
            not any(all(k in x and same(x[k], val) for k, val in row.items()) for row in submitted)
            for x in table
        ):
            errors.append("comparison mismatch")
        check_numbers(payload, table, errors)
        verify_attrs(payload, env, inv, runs, chunks, table, cross, errors)
        verify_claims(payload, chunks, runs, errors)
    text_diag = []
    for label, text in [("summary", v.get("summary")), *[(c.get("claim_id") or "claim", c.get("text")) for c in rows(payload.get("claims"))]]:
        before = len(errors)
        check_text_numbers(text, table, errors)
        if len(errors) > before:
            text_diag.append(f"{label}: {str(text)[:90]!r}")
    def _find_overclaim_snippet(val):
        if isinstance(val, dict):
            for k, vv in val.items():
                if k not in ("missing_declared_items", "forbidden_overclaims", "quotes", "citations", "sources", "paper_quote", "baseline_quote", "declared_quote", "code_quote"):
                    hit = _find_overclaim_snippet(vv)
                    if hit:
                        return hit
        elif isinstance(val, list):
            for vv in val:
                hit = _find_overclaim_snippet(vv)
                if hit:
                    return hit
        elif isinstance(val, str):
            for cl in clauses(val):
                if overclaim(cl, inv[BOUND]):
                    return cl.strip()[:80]
        return ""
    for s in [
        v.get("summary"),
        *[c.get("text") for c in rows(payload.get("claims"))],
        obj(payload.get("contract_values")),
    ]:
        if overclaim(s, inv[BOUND]):
            snip = _find_overclaim_snippet(s)
            errors.append("boundary overclaim" + (f": {snip!r}" if snip else ""))
    return dict(
        **hashes,
        payload_sha256=signature(raw_payload),
        comparisons=table,
        method_a_vs_method_b_diff=cross,
        reproducibility_verdict=dict(
            overall_verdict=overall, method_verdicts=per, summary=v.get("summary")
        ),
        claims=rows(payload.get("claims")),
        attributions=rows(payload.get("attributions")),
        uncertainty=arr(payload.get("uncertainty")),
        contract_values=obj(payload.get("contract_values")),
        text_number_diagnostics=text_diag,
        blocking_issues=unique(errors),
    )


def diff_fix_hint(msg):
    text = str(msg)
    for key, hint in [
        ("placeholder", "删除 TODO/TBD/占位符，改为核实后的真实值"),
        ("drift", "输入或上游产物已变更，从变更源头重跑对应脚本"),
        ("fabricated", "measured_value 必须等于复算 aggregates 均值乘单位因子，不得借用数字"),
        ("comparison mismatch", "comparisons 逐行对齐 verification_payload_skeleton.json 的机器复算值"),
        ("overclaim", "删除越界断言或补全否定边界；不得宣称原作者代码/物理实验/全量 PMLB"),
        ("unverified quote", "用 inspect_repro.py 分页核对非参考区锚点与逐字引句"),
        ("missing attribution", "attributions.covers 覆盖每个失败/不可比/自报失真/显著横向差异"),
        ("weak or invalid evidence", "evidence_refs 中 implementation_detail_diff 用 path:line（无 :p1:l），或使用 Pxx/Exx/Dxx/asset_id；见 error_details 中 invalid_refs"),
        ("missing evidence", "按归因类别绑定对应证据集合（见 error_details 推荐示例）"),
        ("verdict contradiction", "采用机器复算的 overall_verdict 与 method_verdicts"),
        ("unknown strength", "kind=unknown 时 strength 只能为 low"),
        ("claim coverage", "claims 覆盖六类 category 各一条"),
        ("no search log", "insufficient_paper_spec 须补 missing_detail 与 search_scope"),
    ]:
        if key in text:
            return hint
    return "按 blocking_details 逐项修复后重跑 diff_and_attribution.py"


def main(a):
    w = a.work
    payload = load(a.payload)
    audit = evaluate(w, payload)
    write(w / "verified_payload.json", payload)
    write(w / "payload_source.json", dict(path=str(a.payload.resolve())))
    write(w / DIFF, audit)
    errors = audit[BLOCK]
    acc = ErrorAccumulator("diff_and_attribution")
    for msg in errors:
        hint = diff_fix_hint(msg)
        if "fabricated metric in text" in str(msg) and audit.get("text_number_diagnostics"):
            hint += " | 命中文本: " + "; ".join(audit["text_number_diagnostics"][:3])
        acc.add("DIFF_BLOCKED", str(msg), path="$", fix_hint=hint)
    if errors:
        write(w / "blocking_issues.json", acc.to_dict())
    else:
        (w / "blocking_issues.json").unlink(missing_ok=True)
    write(
        w / "verified_verification_snippet.md",
        "\n".join(claim_line(c) for c in audit["claims"]) if not errors else "Pending verification",
    )
    if errors:
        write_partial_diagnostics(
            w,
            dict(
                case_id=load(w / INV).get("case_id") or "unknown",
                stage="diff_audit",
                internal_status="partial",
                blocking_issues=errors,
                advisory_issues=[],
                next_actions=["核对引句、归因证据与实测值后重跑 diff_and_attribution.py"],
                blocking_details=errors,
                error_details=acc.errors,
                fix_hints=acc.fix_hints() or ["占位符须替换为核实值", "失败运行不得填零或借用数字", "不得修改基线以求通过"],
                timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
    TraceLogger(w).log(
        "diff_and_attribution",
        input_sha256=hashfile(a.payload),
        sha256=hashfile(w / DIFF),
        status="blocked" if errors else "ok",
    )
    details, next_offset, has_more, _ = page_items(
        errors, getattr(a, "offset", 0), getattr(a, "limit", 20), getattr(a, "max_chars", 3500)
    )
    bounded_print(
        dict(
            status="blocked" if errors else "ok",
            reproducibility_verdict=audit["reproducibility_verdict"],
            comparisons_count=len(audit["comparisons"]),
            blocking_count=len(errors),
            blocking_details=details,
            fix_hints=acc.fix_hints(),
            offset=getattr(a, "offset", 0),
            next_offset=next_offset,
            has_more=has_more,
        ),
        getattr(a, "max_chars", 3500),
    )
    return 2 if errors else 0


if __name__ == "__main__":
    p = parser()
    p.add_argument("--payload", type=Path, required=True)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    sys.exit(run_cli(main, p.parse_args()))
