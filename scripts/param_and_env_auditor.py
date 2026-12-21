import math
import os
import platform
import re
import sys
import time
from importlib import metadata
from pathlib import Path

from common import (
    ENV,
    INV,
    LOCK,
    PLAN,
    POL,
    TAX,
    ErrorAccumulator,
    TraceLogger,
    arr,
    bounded_print,
    check_schema,
    has_placeholder,
    hashfile,
    load,
    locate,
    normalize,
    number,
    obj,
    page_items,
    parser,
    readlines,
    rows,
    run_cli,
    spec_hash,
    string,
    strip_guide_keys,
    unique,
    write,
    write_partial_diagnostics,
)
from repro_inventory import DATA, METHOD, PAPER


def capture_env_snapshot():
    d = dict(
        os=platform.system(),
        kernel=platform.release(),
        hardware=platform.machine(),
        cpu_count=os.cpu_count(),
        python=platform.python_version(),
        build=sys.version,
        architecture=platform.architecture()[0],
        variables={
            k: os.getenv(k)
            for k in "PYTHONHASHSEED OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS CUDA_VISIBLE_DEVICES TZ LC_ALL".split()
        },
    )
    for k in POL["probe"]:
        try:
            d[k] = metadata.version(k)
        except metadata.PackageNotFoundError:
            d[k] = "not_installed"
    return d


def compare_env(d, plan):
    declared = obj(plan.get("declared_environment")).copy()
    declared.update(obj(declared.pop("packages", None)))
    d["seeds"] = {m.get("method_id"): m.get("seeds") or [0] for m in rows(plan.get("methods"))}
    out = []
    for i, k in enumerate(sorted(set(d) | set(declared))):
        x = declared.get(k)
        y = d.get(k)
        if k == "seed":
            y = unique([v for vs in d["seeds"].values() for v in vs])
        status = (
            "unspecified_in_paper"
            if x in (None, [], {})
            else "missing_dependency"
            if y in ("not_installed", None)
            else "match"
            if x == y or (k == "seed" and y == [x]) or (isinstance(x, str) and isinstance(y, str) and y.startswith(x.strip() + "."))
            else "hardware_mismatch"
            if k in ("hardware", "cpu_count", "architecture")
            else "version_mismatch"
        )
        out.append(dict(env_id=f"E{i + 1:02}", name=k, declared=x, actual=y, status=status))
    return out


def per(v, mid):
    return v.get(mid) if isinstance(v, dict) else v


def _extract_numeric_tokens(text):
    norm = normalize(text).replace(",", "")
    vals = []
    for m in re.finditer(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:\\times|\*|x|\u00d7)?\s*10\s*\^\s*\{?\s*([-+]?\d+)\s*\}?", norm, re.I):
        try:
            vals.append(float(m.group(1)) * (10.0 ** int(m.group(2))))
        except (ValueError, OverflowError):
            pass
    for m in re.finditer(r"(?<![\w.])10\s*\^\s*\{?\s*([-+]?\d+)\s*\}?", norm):
        try:
            vals.append(10.0 ** int(m.group(1)))
        except (ValueError, OverflowError):
            pass
    for m in re.finditer(r"(?<![\w.])([-+]?\d+(?:\.\d+)?)\s*/\s*([-+]?\d+(?:\.\d+)?)(?![\w.])", norm):
        try:
            den = float(m.group(2))
            if den:
                vals.append(float(m.group(1)) / den)
        except (ValueError, ZeroDivisionError):
            pass
    for m in re.finditer(r"(?<![\w.])([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?)\s*(%|\bpercent\b)?", norm, re.I):
        try:
            v = float(m.group(1))
            vals.append(v)
            if m.group(2):
                vals.append(v * 0.01)
        except (ValueError, OverflowError):
            pass
    return vals


def contains_value(val, text):
    if number(val):
        return any(
            math.isclose(x, float(val), rel_tol=1e-4, abs_tol=1e-9)
            for x in _extract_numeric_tokens(text)
            if math.isfinite(x)
        )
    return str(val).lower() in text.lower()


def matches_default(value, known):
    # Arithmetic defaults are numbers. Keep booleans and unevaluated source distinct.
    return any(
        value == x and (type(value) is type(x) or type(value) in (int, float) and type(x) in (int, float))
        for x in known
    )


def alignment(plan, inv, chunks, err):
    assets = {a["asset_id"]: a for a in inv["assets"] if a["kind"] == METHOD}
    method_rows = rows(plan.get("methods"))
    methods = {m.get("method_id"): m for m in method_rows}
    unplanned = {a["asset_id"] for a in assets.values() if a.get("declared_method")} - {
        m.get("asset_id") for m in methods.values()
    }
    if unplanned:
        err.append("missing planned methods " + str(sorted(unplanned)))
    if len(methods) != len(method_rows):
        err.append("duplicate method")
    for mid, m in methods.items():
        if m.get("asset_id") not in assets:
            err.append("unknown method " + str(mid))
        if m.get("runner_mode") == "python_callable" and not string(m.get("entrypoint")).isidentifier():
            err.append("missing callable " + str(mid))
        seeds = arr(m.get("seeds"))
        if len(set(seeds)) != len(seeds) or any(type(x) != int or not 0 <= x < 2**32 for x in seeds):
            err.append("invalid seeds")
    seen = set()
    bindings = set()
    for index, p in enumerate(rows(plan.get("parameters"))):
        pid = p.get("param_id") or f"parameters[{index}]"
        name = p.get("name") or ""
        how = p.get("source_classification") or ""
        why = string(p.get("override_rationale"))
        paper = p.get("paper_value")
        if pid in seen:
            err.append("duplicate " + pid)
        seen.add(pid)
        if how == "explicit_in_paper":
            if (
                paper is None
                or not locate(chunks, p.get("paper_anchor"), p.get("paper_quote"), [PAPER])
                or not contains_value(paper, string(p.get("paper_quote")))
            ):
                err.append(pid + " unverified paper_quote")
        elif how == "inferred_from_code":
            if p.get("paper_quote"):
                err.append(pid + " invalid code evidence: inferred_from_code requires empty paper_quote (use explicit_in_paper if paper declares value)")
            elif not locate(chunks, p.get("code_anchor"), p.get("code_quote"), [METHOD]):
                err.append(pid + " invalid code evidence: code_anchor/code_quote mismatch")
        elif not why:
            err.append(pid + " missing override_rationale")
        for mid in arr(p.get("target_methods")):
            if mid not in methods:
                err.append(pid + " unknown target")
                continue
            if (name, mid) in bindings:
                err.append(pid + " conflicting bindings")
            bindings.add((name, mid))
            m = methods[mid]
            item = assets.get(m.get("asset_id"), {})
            actual = per(p.get("actual_run_value"), mid)
            default = per(p.get("code_default_value"), mid)
            flag = p.get("conflict_status") or ""
            if actual is None:
                err.append(pid + " missing actual")
            def _same_v(a, b):
                if number(a) and number(b):
                    return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)
                return a == b
            if paper is not None and not _same_v(actual, paper) and not (why and flag in TAX["conflicts"][2:4]):
                err.append(pid + " silent_param_substitution")
            if (
                paper is not None
                and default is not None
                and not _same_v(default, paper)
                and flag not in TAX["conflicts"][1:4]
            ):
                err.append(pid + " paper_vs_code_default_mismatch")
            known = [x["value"] for x in item.get("defaults") or [] if x["name"] == name]
            if how == "inferred_from_code" and known and not matches_default(actual, known) and not why:
                err.append(pid + " unverified inferred value")
            if known and not matches_default(default, known):
                err.append(pid + " wrong code default")
            if how == "inferred_from_code" and not string(p.get("code_anchor")).startswith(
                item.get("path", "") + ":"
            ):
                err.append(pid + " wrong code source")
            val = "{param:" + name + "}"
            args = arr(m.get("args"))
            kw = obj(m.get("kwargs"))
            flagname = string(p.get("cli_flag")) or "--" + name.replace("_", "-")
            if m.get("runner_mode") == "python_callable":
                bound = kw.get(name, default if known else None)
            else:
                found = [
                    args[j + 1] if x == flagname and j + 1 < len(args) else x.split("=", 1)[1]
                    for j, x in enumerate(args)
                    if x.startswith(flagname + "=") or x == flagname and j + 1 < len(args)
                ]
                bound = found[-1] if found else default if known else None
                if not found and val in args:
                    bound = val
            if name == "seed" and bound is None and (m.get("seeds") or [0]) == [actual]:
                bound = actual
            def _bound_eq(bval, aval):
                if bval == val or str(bval) == str(aval):
                    return True
                try:
                    fb, fa = float(bval), float(aval)
                    return math.isfinite(fb) and math.isfinite(fa) and math.isclose(fb, fa, rel_tol=1e-9, abs_tol=1e-12)
                except (TypeError, ValueError):
                    return False
            if not _bound_eq(bound, actual):
                err.append(pid + " silent_param_substitution in invocation " + mid)
    seen = set()
    try:
        case = obj(load(inv["case_path"]))
    except Exception:
        case = {}
    for t in rows(plan.get("tolerance_contract")):
        b = t.get("baseline_value")
        rule = t.get("comparison_rule") or ""
        metric = t.get("metric_id") or ""
        for given in rows(case.get("tolerance_contract")):
            if given.get("metric_id") == metric and given.get("target_methods") == t.get(
                "target_methods"
            ):
                for k in ("abs_tol", "rel_tol", "unit", "comparison_rule", "baseline_value"):
                    if k in given and given[k] != t.get(k):
                        err.append("conflicts with case protocol " + metric + " " + k)
        for target in t.get("target_methods") or methods:
            if target not in methods or (target, metric) in seen:
                err.append("invalid/duplicate metric " + metric)
            seen.add((target, metric))
        if b != "missing_in_paper":
            vals = b if isinstance(b, list) else [b]
            if not (
                all(map(number, vals))
                and (number(b) or len(vals) == 2 and vals[0] <= vals[1])
                and locate(
                    chunks, t.get("baseline_anchor"), t.get("baseline_quote"), [PAPER, DATA, "task"]
                )
                and all(contains_value(x, string(t.get("baseline_quote"))) for x in vals)
            ):
                err.append(metric + " invalid baseline evidence")
        for key in ("abs_tol", "rel_tol"):
            if rule in (key, "abs_and_rel_tol") and not (number(t.get(key)) and t[key] > 0):
                err.append(metric + " invalid " + key)
        if rule == "direction_only" and t.get("direction") not in ("higher", "lower"):
            err.append("direction required")
        if t.get("unit_scale") is not None and (not number(t["unit_scale"]) or t["unit_scale"] <= 0):
            err.append("bad unit scale")
    if set(methods) - {x[0] for x in seen}:
        err.append("method without tolerance")


def referenced_param_names(plan):
    names = set()
    for m in rows(plan.get("methods")):
        tokens = list(arr(m.get("args"))) + list(obj(m.get("kwargs")).values())
        for token in tokens:
            for hit in re.findall(r"\{param:([\w.-]+)\}", str(token)):
                names.add(hit)
    return names


def empty_decision_fields(p):
    return (
        p.get("paper_value") is None
        and p.get("actual_run_value") is None
        and string(p.get("source_classification")) == ""
        and string(p.get("conflict_status")) == ""
        and string(p.get("paper_anchor")) == ""
        and string(p.get("paper_quote")) == ""
        and string(p.get("override_rationale")) == ""
    )


def normalize_skeleton_params(raw_plan, plan, advisory):
    referenced = referenced_param_names(plan)
    raw_params = rows(raw_plan.get("parameters"))
    kept = []
    skipped = []
    params = rows(plan.get("parameters"))
    for i, p in enumerate(params):
        raw_p = raw_params[i] if i < len(raw_params) else {}
        optional = raw_p.get("_optional") is True or p.get("name") not in referenced
        if (
            empty_decision_fields(p)
            and optional
            and p.get("name") not in referenced
            and len(params) - len(skipped) > 1
        ):
            skipped.append(p.get("name"))
            advisory.append("skipped_unfilled_optional_param:" + str(p.get("name")))
            continue
        kept.append(p)
    if skipped:
        plan["parameters"] = kept
    return skipped


def fix_hints_for(errors):
    hints = []
    for err in errors[:10]:
        err = str(err)
        if "placeholder" in err:
            hints.append("删除 TODO/TBD/占位符，改为核实后的真实值或删除该可选槽")
        elif "paper_quote" in err or "baseline evidence" in err:
            hints.append("用 inspect_repro.py 翻页核对非参考区原文锚点与逐字引句")
        elif "silent_param_substitution" in err:
            hints.append("args/kwargs 用 {param:名称} 绑定，勿硬编码偏离值")
        elif "code evidence" in err:
            hints.append("inferred_from_code 须清空 paper_quote（若论文有声明请改用 explicit_in_paper + paper_vs_code_conflict_tested）并核对 code_anchor/code_quote")
        elif "code default" in err or "code source" in err:
            hints.append("对照 run_plan_skeleton.json 的 code_anchor/code_quote 真实源码行")
        elif "protocol" in err:
            hints.append("容差字段不得违背 case.json 给定协议")
        elif "missing actual" in err:
            hints.append("为每个参数填写 actual_run_value（可按方法分列 dict）")
        elif "invalid seeds" in err:
            hints.append("seeds 须为不重复的非负整数列表")
        elif "missing planned methods" in err or "unknown method" in err:
            hints.append("methods 覆盖全部声明候选方法并引用真实 asset_id")
        elif "invalid abs_tol" in err or "invalid rel_tol" in err:
            hints.append("容差阈值须为正数且与 comparison_rule 匹配")
        elif "missing override_rationale" in err:
            hints.append("override 参数须写明授权与敏感性目的")
        elif "expected" in err or "missing" in err or "unexpected" in err:
            hints.append("按 schemas/run_plan.schema.json 补齐缺失字段并修正类型")
    return unique(hints) or ["按 blocking_details 逐项修复后重跑本审计"]


def audit(a):
    w = a.work
    raw_plan = load(a.plan)
    inv = load(w / INV)
    advisory = []
    err = []
    placeholder = has_placeholder(raw_plan)
    if placeholder:
        err.append(f"placeholder text rejected at {placeholder[1]}: {placeholder[2]}")
    plan = strip_guide_keys(raw_plan)
    skipped = normalize_skeleton_params(raw_plan, plan, advisory)
    err += check_schema(plan, "run_plan")
    d = capture_env_snapshot()
    try:
        alignment(plan, inv, readlines(w / "chunks.jsonl"), err)
    except Exception as exc:
        err.append("alignment incomplete: " + type(exc).__name__ + " " + str(exc)[:160])
    try:
        env_comparison = compare_env(d, plan)
    except Exception as exc:
        env_comparison = []
        err.append("env comparison incomplete: " + type(exc).__name__ + " " + str(exc)[:160])
    err = unique(err)
    h = spec_hash(plan)
    data = dict(
        environment_snapshot=d,
        env_comparison=env_comparison,
        param_alignment=plan.get("parameters") or [],
        param_spec_sha256=h,
        inventory_sha256=hashfile(w / INV),
        blocking_issues=err,
        advisory_issues=advisory,
    )
    write(w / ENV, data)
    acc = ErrorAccumulator("param_and_env_auditor")
    for msg in err:
        acc.add("PLAN_BLOCKED", str(msg), path="$", fix_hint=fix_hints_for([msg])[0])
    if err:
        write(w / "blocking_issues.json", acc.to_dict())
    else:
        (w / "blocking_issues.json").unlink(missing_ok=True)
    if not err:
        write(w / PLAN, plan)
        write(
            w / LOCK,
            dict(
                param_spec_sha256=h,
                inventory_sha256=hashfile(w / INV),
                param_env_sha256=hashfile(w / ENV),
                plan_path=str(a.plan.resolve()),
                source_plan_sha256=hashfile(a.plan),
            ),
        )
    if err:
        write_partial_diagnostics(
            w,
            dict(
                case_id=inv.get("case_id") or "unknown",
                stage="param_env_audit",
                internal_status="partial",
                blocking_issues=err,
                advisory_issues=advisory,
                next_actions=["按 fix_hints 修复 run_plan.json 后重跑 param_and_env_auditor.py"],
                blocking_details=err,
                error_details=acc.errors,
                fix_hints=fix_hints_for(err),
                timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
    TraceLogger(w).log(
        "param_and_env_auditor",
        input_sha256=hashfile(a.plan),
        sha256=hashfile(w / ENV),
        param_spec_sha256=h,
        status="blocked" if err else "ok",
    )
    details, next_offset, has_more, _ = page_items(
        err, getattr(a, "offset", 0), getattr(a, "limit", 20), getattr(a, "max_chars", 3500)
    )
    bounded_print(
        dict(
            status="blocked" if err else "ok",
            param_spec_sha256=h,
            env_mismatches=[
                x for x in data["env_comparison"]
                if x["status"] not in ("match", "unspecified_in_paper")
            ],
            params_count=len(data["param_alignment"]),
            skipped_optional_params=skipped,
            advisory_issues=advisory,
            blocking_count=len(err),
            blocking_details=details,
            offset=getattr(a, "offset", 0),
            next_offset=next_offset,
            has_more=has_more,
            fix_hints=fix_hints_for(err) if err else [],
        ),
        getattr(a, "max_chars", 3500),
        trim_list_keys=("env_mismatches",),
    )
    return 2 if err else 0


if __name__ == "__main__":
    p = parser()
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    sys.exit(run_cli(audit, p.parse_args()))
