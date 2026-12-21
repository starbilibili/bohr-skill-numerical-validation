"""Read-only inventory. Never import an input module."""

import argparse
import ast
import copy
import json
import math
import operator
import os
import re
import sys
import time
from pathlib import Path

from common import (
    BODY_HEADING,
    INV,
    ROOT,
    TAX,
    TraceLogger,
    arr,
    bounded_print,
    decode_text,
    digest,
    dump,
    extract_pdf,
    fallback_base,
    get_contract,
    hashfile,
    lines,
    load,
    make_brief,
    mkdir,
    md_bullets,
    md_table,
    obj,
    page_items,
    parse_structured_doc,
    project_to_contract,
    rows,
    run_cli,
    set_status,
    truncate_text_bounded,
    unique,
    write,
    write_partial_diagnostics,
)

SKIP = set("rubric criteria weights output_contract examples schema gold scoring evaluation".split())
PAPER = "paper_or_supplement"
DATA = "dataset_or_baseline_table"
METHOD = "candidate_method"


def facts(d, key="case"):
    if isinstance(d, dict):
        for k, v in d.items():
            if k.lower() not in SKIP:
                yield from facts(v, key + "." + k)
    elif isinstance(d, list):
        for i, v in enumerate(d):
            yield from facts(v, key + "." + str(i))
    elif isinstance(d, str):
        yield key, d


ARITHMETIC = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}


def arithmetic(node, depth=0):
    if depth > 32:
        raise ValueError("expression too deep")
    if isinstance(node, ast.Constant):
        value = node.value
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = arithmetic(node.operand, depth + 1)
        value = -operand if isinstance(node.op, ast.USub) else operand
    elif isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        left = arithmetic(node.left, depth + 1)
        right = arithmetic(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and abs(right) > 1024:
            raise ValueError("exponent too large")
        value = ARITHMETIC[type(node.op)](left, right)
    else:
        raise ValueError("not constant arithmetic")
    if type(value) is int and value.bit_length() <= 4096:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("unsupported numeric constant")


def defaults(text):
    tree = ast.parse(text)
    result = []
    entries = []
    constants = {}
    source_lines = text.splitlines()

    def add(name, n, kind, cli_flag=None):
        if not n:
            return
        if isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in (
            "ArgumentParser", "parse_args", "parse_known_args",
        ):
            return
        if isinstance(n, ast.Attribute) and ast.unparse(n).split(".")[0] == "args":
            return
        try:
            val = arithmetic(n) if isinstance(n, (ast.BinOp, ast.UnaryOp)) else ast.literal_eval(n)
            dump(val)
        except Exception:
            val = constants.get(ast.unparse(n), ast.unparse(n))
        quote = (
            source_lines[n.lineno - 1].strip()
            if 0 < n.lineno <= len(source_lines)
            else ""
        )
        item = dict(name=name, value=val, line=n.lineno, kind=kind, code_quote=quote)
        if cli_flag:
            item["cli_flag"] = cli_flag
        result.append(item)
        if kind == "constant":
            constants[name] = val

    for node in tree.body:
        for x in node.body if isinstance(node, ast.ClassDef) else [node]:
            if isinstance(x, (ast.Assign, ast.AnnAssign)):
                for t in x.targets if isinstance(x, ast.Assign) else [x.target]:
                    add(ast.unparse(t), x.value, "constant" if x is node else "field")
    returns = {id(x.value) for x in ast.walk(tree) if isinstance(x, ast.Return)}
    for n in ast.walk(tree):
        if isinstance(n, ast.FunctionDef):
            a = n.args
            entries.append(dict(function=n.name, line=n.lineno, signature=ast.unparse(a)))
            for key, val in zip(reversed(a.posonlyargs + a.args), reversed(a.defaults)):
                add(key.arg, val, "signature")
            for key, val in zip(a.kwonlyargs, a.kw_defaults):
                add(key.arg, val, "signature")
        if isinstance(n, ast.Dict) and id(n) not in returns:
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant):
                    add(str(k.value), v, "dict")
        if isinstance(n, ast.Call) and n.args:
            f = ast.unparse(n.func).split(".")[-1]
            if f in ("seed", "manual_seed", "default_rng"):
                add("seed", n.args[0], "seed")
            if f == "add_argument":
                flag = next(
                    (
                        x.value
                        for x in n.args
                        if isinstance(x, ast.Constant) and str(x.value).startswith("--")
                    ),
                    ast.unparse(n.args[0]).strip("'"),
                )
                entries.append(dict(cli=flag, line=n.lineno))
                for kw in n.keywords:
                    if kw.arg == "default":
                        add(str(flag).lstrip("-").replace("-", "_"), kw.value, "cli", cli_flag=str(flag))
    csv_hits = re.findall(
        r"""open\(\s*['\"]([^'\"]+\.(?:csv|tsv|json))['\"]\s*,\s*['\"]w|\.to_(?:csv|json)\(\s*['\"]([^'\"]+\.(?:csv|tsv|json))['\"]""",
        text,
    )
    out_csvs = [a or b for a, b in csv_hits if (a or b) and ".." not in (a or b) and not (a or b).startswith("/")]
    return dict(defaults=result, entrypoints=entries, output_csvs=unique(out_csvs))


def chunks_for(rel, kind, pages):
    refs = Path(rel).suffix in (".ris", ".bib", ".nbib")
    section = "body"
    para = 0
    for page, ls in pages:
        blank = True
        for line, s in enumerate(ls, 1):
            t = s.strip().strip("#* ").rstrip(":：")
            if not t:
                blank = True
                continue
            if blank:
                para += 1
            blank = False
            if re.fullmatch(r"(?:[\d.IVX ]+)?(?:References|Bibliography|Works Cited|参考文献)", t, re.I):
                refs = True
                section = t
            elif (
                len(t) <= 80
                and not re.search(r"[.。]$|https?://|doi|10\.\d{4}|(?:19|20)\d{2}", t, re.I)
                and (
                    BODY_HEADING.fullmatch(t) or re.fullmatch(r"(?:Appendix [A-Z]|附录\w?)\s+[^.,]+", t)
                )
            ):
                refs = False
                section = t
            elif not refs and s.startswith("#"):
                section = t
            yield dict(
                path=rel,
                kind=kind,
                page=page,
                line=line,
                paragraph=para,
                section=section,
                text=s,
                in_references=refs,
                anchor=f"{rel}:p{page}:l{line}",
            )


def classify(p, rel, decl):
    ext = p.suffix.lower()
    if (
        rel in decl
        or ext == ".py"
        and not re.search(r"(^|/)(tests?/|test_|setup\.py|conftest\.py)|_test\.py$", rel)
    ):
        return METHOD
    if re.match(r"requirements|environment|pyproject|setup\.cfg|licen[sc]e|pipfile", p.name, re.I):
        return "env_or_license_manifest"
    if (
        ext in (".csv", ".tsv", ".json", ".jsonl", ".npy", ".npz", ".dat", ".parquet")
        or ext == ".txt"
        and re.search("data|baseline|grid", rel, re.I)
    ):
        return DATA
    if ext in ".md .markdown .txt .pdf .docx .tex .html .htm .xml .bib .ris .nbib .yaml .yml".split():
        return PAPER
    return "noise"


def scan(root, exclude, block, notes):
    def bad(e):
        block.append(str(e))

    for base, dirs, files in os.walk(root, onerror=bad, followlinks=False):
        for name in sorted(files + dirs):
            p = Path(base) / name
            rel = p.relative_to(root).as_posix()
            m = p.lstat().st_mode
            if rel in exclude or p.is_symlink() or not (m & 0o444) or name in dirs and not (m & 0o111):
                if name in dirs:
                    dirs.remove(name)
                (notes if rel in exclude else block).append("excluded or inaccessible " + rel)
            elif name in files and p.is_file():
                yield rel, p, m & 0o777
        dirs.sort()


def boundaries(source, assets, case_missing=()):
    present = {a["path"] for a in assets}
    missing = {}
    lowered = set()
    synth = False
    for anchor, s in source:
        synth |= bool(re.search(r"synthetic|合成", s, re.I))
        for kind, pat in [
            (
                "repository",
                r"https?://(?:www\.)?(?:github|gitlab|bitbucket)\.[^\s,，)]+|(?:commit|revision)[:= ]+[0-9a-f]{7,40}|原作者仓库|original (?:author )?(?:repo|code)\w*",
            ),
            (
                "dataset",
                r"(?:原始|真实)(?:物理)?(?:实验|试验)?数据集?|(?:original|raw|physical)(?: physical)?(?: experiment(?:al)?)? data(?:set)?|(?:full\s*)?PMLB",
            ),
            ("evaluation", r"专有评[价测]脚本|proprietary evaluation script"),
            ("asset", r"[\w./-]+\.(?:py|csv|tsv|npz|npy|dat|zip|json|pdf)\b"),
        ]:
            for hit in re.findall(pat, s, re.I):
                if (
                    hit in present
                    or hit in ("case.json", "result.json", "task.md", "tool_trace.json")
                    or any(x.endswith("/" + hit) for x in present)
                    or hit.lower() in lowered
                ):
                    continue
                lowered.add(hit.lower())
                missing.setdefault(
                    hit,
                    dict(
                        item_id=f"D{len(missing) + 1:02}",
                        item_type=kind,
                        name_or_ref=hit,
                        declared_in_anchor=anchor,
                        declared_quote=s,
                        status="missing_in_input",
                        impact_on_reproducibility="Unverified original asset. Limit inference to supplied inputs.",
                    ),
                )
    for item in case_missing if isinstance(case_missing, (list, tuple)) else [case_missing]:
        name = str(item).strip()
        if not name or name.lower() in lowered or name in present:
            continue
        lowered.add(name.lower())
        kind = (
            "repository" if re.search(r"repo|仓库|github|gitlab|原作者代码|author.*code", name, re.I)
            else "evaluation" if re.search(r"eval|评[价测]|proprietary", name, re.I)
            else "dataset" if re.search(r"data|数据|benchmark|PMLB|experiment", name, re.I)
            else "asset"
        )
        missing.setdefault(
            name,
            dict(
                item_id=f"D{len(missing) + 1:02}",
                item_type=kind,
                name_or_ref=name,
                declared_in_anchor="case.json:missing",
                declared_quote=name,
                status="missing_in_input",
                impact_on_reproducibility="Unverified original asset. Limit inference to supplied inputs.",
            ),
        )
    boundary = dict(
        provenance_class="synthetic_package_trial" if synth else "partial_repo_plus_paper",
        is_original_author_code=False,
        is_physical_experiment=False,
        is_full_pmlb_benchmark=False,
        forbidden_overclaims=[
            "original_author_code_reproduction",
            "physical_experiment_reproduction",
            "full_pmlb_reproduction",
        ],
    )
    return list(missing.values()), boundary


def declared_methods(case):
    return {
        s
        for k, s in facts(case)
        if re.search(r"\.(methods|candidate_methods|implementations|scripts|solvers|models)\.", k)
        and s.endswith(".py")
    }


def build_run_plan_skeleton(case, assets=(), top_py=(), data_candidates=(), env_manifests=()):
    case = obj(case)
    declared = declared_methods(case)
    method_assets = sorted(
        [a for a in assets if a.get("kind") == METHOD],
        key=lambda a: (not a.get("declared_method"), a["path"]),
    )
    if not method_assets:
        method_assets = [
            dict(
                path=p,
                asset_id=p + "@" + digest(p.encode())[:8],
                kind=METHOD,
                declared_method=p in declared,
                defaults=[],
                entrypoints=[],
            )
            for p in unique(sorted(declared) + list(top_py))
        ]
    methods = []
    parameters = []
    seen = set()
    data_list = list(data_candidates)
    data_assets_map = {a["path"]: a for a in assets if a.get("kind") == DATA}
    def _rank_data(path):
        a = data_assets_map.get(path, {})
        prev = " ".join(arr(a.get("preview"))).lower()
        is_base = bool(re.search(r"baseline", path, re.I) or "metric,baseline" in prev)
        has_truth = "truth" in prev or bool(re.search(r"grid|valid|sample|eval", path, re.I))
        return (is_base, not has_truth, path)
    ranked_data = sorted(data_list, key=_rank_data)
    first_data = ranked_data[0] if ranked_data else None
    truth_candidates = [
        p for p in ranked_data
        if any("truth" in str(ln).lower() for ln in arr(data_assets_map.get(p, {}).get("preview")))
    ]
    tol_metrics = [t.get("metric_id") for t in rows(case.get("tolerance_contract")) if t.get("metric_id") in TAX["metrics"]]
    path_like = re.compile(r"grid|data|input|path|file|csv|dataset|truth", re.I)
    for i, asset in enumerate(method_assets, 1):
        mid = f"M{i}"
        entries = arr(asset.get("entrypoints"))
        funcs = [e["function"] for e in entries if "function" in e]
        cli_entries = [e for e in entries if "cli" in e]
        defs = arr(asset.get("defaults"))
        cli_mode = bool(cli_entries)
        inputs = []
        args = []
        kwargs = {}
        extractors = []
        if cli_mode:
            defaulted_flags = {d.get("cli_flag") for d in defs if d.get("kind") == "cli"}
            for e in cli_entries:
                flag = str(e.get("cli"))
                if flag in defaulted_flags:
                    continue
                if path_like.search(flag) and first_data:
                    args += [flag, "{input}/" + first_data]
                    inputs.append(first_data)
            for d in defs:
                if d.get("kind") == "cli" and d.get("cli_flag"):
                    args += [str(d["cli_flag"]), "{param:" + d["name"] + "}"]
            extractors = [dict(path="stdout")]
        elif funcs:
            entry = next((e for e in entries if e.get("function") == funcs[0]), {})
            sig_defaults = {d["name"] for d in defs if d.get("kind") == "signature"}
            for tok in str(entry.get("signature", "")).split(","):
                name = tok.split("=")[0].strip().lstrip("*")
                if not name.isidentifier() or name in ("self", "cls", "args", "kwargs"):
                    continue
                if path_like.search(name) and first_data:
                    kwargs[name] = "{input}/" + first_data
                    inputs.append(first_data)
                elif name in sig_defaults:
                    kwargs[name] = "{param:" + name + "}"
        methods.append(
            dict(
                method_id=mid,
                asset_id=asset["asset_id"],
                runner_mode="cli_script" if cli_mode else "python_callable",
                entrypoint=funcs[0] if funcs else None,
                args=args,
                kwargs=kwargs,
                inputs=unique(inputs),
                seeds=[42],
                output_extractors=extractors,
                recompute_spec=(
                    dict(
                        path=("callable_output.json" if not cli_mode else arr(asset.get("output_csvs"))[0]),
                        prediction="pred",
                        truth_path=truth_candidates[0],
                        truth="truth",
                        metrics={k: k for k in tol_metrics},
                    )
                    if (truth_candidates and tol_metrics and (not cli_mode or arr(asset.get("output_csvs"))))
                    else None
                ),
            )
        )
        preferred = {
            d["name"] for d in defs if d.get("kind") in ("cli", "signature", "dict", "seed")
        }
        for d in defs:
            key = (d["name"], mid)
            if key in seen:
                continue
            if d["name"] in preferred and d.get("kind") not in ("cli", "signature", "dict", "seed"):
                continue
            seen.add(key)
            parameters.append(
                dict(
                    param_id=f"P{len(parameters) + 1:02}",
                    name=d["name"],
                    target_methods=[mid],
                    code_default_value=d.get("value"),
                    code_anchor=f"{asset['path']}:{d.get('line')}",
                    code_quote=d.get("code_quote", ""),
                    **({"cli_flag": d["cli_flag"]} if d.get("cli_flag") else {}),
                    paper_value=None,
                    paper_anchor="",
                    paper_quote="",
                    actual_run_value=None,
                    source_classification="",
                    conflict_status="",
                    override_rationale="",
                    _optional=True,
                )
            )
    tolerance = []
    for t in rows(case.get("tolerance_contract")):
        slot = dict(
            metric_id=t.get("metric_id"),
            baseline_value=None,
            baseline_anchor="",
            baseline_quote="",
            unit="",
            comparison_rule="",
            tol_source=("case_specification" if ("abs_tol" in t or "rel_tol" in t) else ""),
        )
        for k in ("abs_tol", "rel_tol", "target_methods", "unit", "comparison_rule"):
            if k in t:
                slot[k] = t[k]
        tolerance.append(slot)
    return dict(
        declared_environment={"python": None, "seed": None, "packages": {}},
        methods=methods,
        parameters=parameters,
        tolerance_contract=tolerance,
        _guide=dict(
            source_classification=["explicit_in_paper", "inferred_from_code", "user_or_default_override"],
            conflict_status=[
                "aligned", "paper_vs_code_default_mismatch", "intentional_sensitivity_override",
                "paper_vs_code_conflict_tested", "unspecified",
            ],
            comparison_rule=[
                "abs_tol", "rel_tol", "abs_and_rel_tol", "ci_overlap", "direction_only",
                "uncomparable_missing_baseline",
            ],
            data_candidates=list(data_candidates),
            env_manifests=list(env_manifests),
            notice="骨架只读参考：_ 前缀键不参与锁校验；裁决与引句字段须核对原文后填写；严禁 TODO/TBD/占位符；未填可选空参数槽会被安全跳过并记 advisory。",
        ),
    )


def build_skeleton_hints(case, assets, chunks, skeleton):
    paper_candidates = [
        dict(anchor=c["anchor"], path=c["path"], line=c["line"], page=c.get("page"), text=c["text"])
        for c in chunks
        if c["kind"] in (PAPER, "task") and not c["in_references"]
    ][:60]
    code_defaults = [
        dict(
            asset_id=a["asset_id"], path=a["path"],
            **{k: d.get(k) for k in ("name", "value", "line", "kind", "code_quote", "cli_flag") if d.get(k) is not None},
        )
        for a in assets if a.get("kind") == METHOD
        for d in arr(a.get("defaults"))
    ]
    declared_env_candidates = {}
    for c in chunks:
        if "requirements" not in Path(str(c.get("path", ""))).name:
            continue
        hit = re.match(r"^\s*([A-Za-z0-9_.-]+)\s*(?:==|>=|<=|~=|>|<)\s*([\w.*+!-]+)", c["text"])
        if hit:
            declared_env_candidates[hit.group(1)] = hit.group(2)
    data_assets = [a for a in assets if a.get("kind") == DATA]
    truth_candidates = [
        a["path"] for a in data_assets
        if any("truth" in str(line) for line in arr(a.get("preview")))
    ]
    metrics = [t.get("metric_id") for t in rows(obj(case).get("tolerance_contract")) if t.get("metric_id")]
    method_call_hints = []
    for m in rows(skeleton.get("methods")):
        hint = dict(m)
        hint["output_extractors"] = m.get("output_extractors") or [dict(path="stdout")]
        if truth_candidates and metrics:
            hint["recompute_spec_suggestion"] = dict(
                path="callable_output.json" if m.get("runner_mode") == "python_callable" else "<产物相对路径>",
                prediction="pred",
                truth_path=truth_candidates[0],
                truth="truth",
                metrics={k: k for k in metrics},
            )
        method_call_hints.append(hint)
    guide = obj(skeleton.get("_guide"))
    return dict(
        paper_candidates=paper_candidates,
        code_defaults=code_defaults,
        declared_env_candidates=declared_env_candidates,
        method_call_hints=method_call_hints,
        tolerance_hints=dict(
            declared=rows(obj(case).get("tolerance_contract")),
            data_candidates=guide.get("data_candidates", []),
            env_manifests=guide.get("env_manifests", []),
            notice="基线引句必须来自非参考区原文；参考文献与示例数字不得充当基线。",
        ),
        method_line_refs=[
            f"{c['path']}:{c['line']}"
            for c in chunks if c["kind"] == METHOD and re.search(r"def |add_argument|return |\*\*|/|mae", c["text"])
        ][:20],
        valid_enums=dict(
            source_classification=guide.get("source_classification", []),
            conflict_status=guide.get("conflict_status", []),
            comparison_rule=guide.get("comparison_rule", []),
            tol_source=["explicit_in_paper", "case_specification", "pre_registered_protocol"],
            recompute_metrics=TAX["metrics"],
            claim_categories=TAX["claims"],
            attribution_categories=TAX["categories"],
            verdicts=unique(list(TAX["rules"].values())),
            claim_kind=["fact", "inference", "unknown"],
            claim_strength=["low", "moderate", "high"],
        ),
        rules_summary=dict(
            plan_rule="If paper declares param, use explicit_in_paper + exact paper_quote; if actual_run_value!=paper_value set conflict_status=paper_vs_code_conflict_tested + override_rationale. Use inferred_from_code ONLY when paper_quote==''.",
            attribution_rule="implementation_detail_diff evidence_refs MUST use path:line (e.g. methods/m.py:15, NO :p1:l); covers MUST include all non-pass, M1~M2:<metric>, and <mid>:<metric>:mismatch.",
            citation_rule="claims[*].citations MUST use exact chunk anchor (path:p1:lN) + verbatim line text, or runs:<mid>:<metric> with quote=str(mean).",
            draft_rule="Write $W/draft.md (never $O/draft.md) and replace all {{...}} placeholders.",
        ),
    )


def write_draft_scaffold(w, inv, skeleton):
    boundary = obj(inv.get("provenance_and_scope_boundary"))
    lines = [
        "# 验算草稿脚手架",
        "",
        "## 范围与来源",
        "- 案例: " + str(inv.get("case_id")),
        "- 边界类别: " + str(boundary.get("provenance_class")),
        "- 缺失声明资产: " + str(len(arr(inv.get("missing_declared_items")))) + " 项",
        "",
        "## 参数与容差",
        *[
            "- " + str(p.get("param_id")) + " " + str(p.get("name"))
            + " 代码默认=" + str(p.get("code_default_value")) + " 锚点=" + str(p.get("code_anchor"))
            for p in rows(skeleton.get("parameters"))[:12]
        ],
        "",
        "## 待补结论",
        "- 总体结论: {{OVERALL_VERDICT}}",
        "- 方法结论: {{METHOD_VERDICTS}}",
        "- 不确定性: {{UNCERTAINTY}}",
        "",
        "改写本脚手架为 draft.md（< 3000 tokens），补充许可证、数据版本、复跑条件与异常。",
    ]
    write(w / "draft_scaffold.md", "\n".join(lines) + "\n")


def write_fallback_outputs(a, stage, blocking, advisory=(), case=None, scan=None):
    w = mkdir(Path(a.work))
    case = obj(case)
    notes = []
    schema = get_contract(case, notes)
    case_id = case.get("case_id") or "unknown"
    if scan is not None:
        write(w / "scan_bootstrap.json", scan)
    skeleton_path = getattr(a, "skeleton_out", None) or w / "run_plan_skeleton.json"
    if not Path(skeleton_path).exists():
        write(
            skeleton_path,
            build_run_plan_skeleton(case, top_py=(scan or {}).get("top_py", ())),
        )
    next_actions = [
        "修复输入可读性与 case.json 后重跑 repro_inventory.py --bootstrap",
        "检查 partial_diagnostics.json 的 blocking_details 与 fix_hints",
    ]
    write_partial_diagnostics(
        w,
        dict(
            case_id=case_id,
            stage=stage,
            internal_status="partial",
            blocking_issues=list(blocking),
            advisory_issues=list(advisory) + notes,
            next_actions=next_actions,
            blocking_details=list(blocking),
            fix_hints=["确认 --input/--case 路径存在且可读", "case.json 须为合法 UTF-8 JSON"],
            timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        ),
    )
    output = getattr(a, "output", None)
    strict_omitted = schema.get("additionalProperties") is False and "status" not in obj(
        schema.get("properties")
    )
    if output:
        base = fallback_base(
            case_id,
            "启动保底：输入或契约缺损，详见 partial_diagnostics.json。",
            list(blocking) + list(advisory),
        )
        result = project_to_contract(schema, base, {}, {})
        set_status(result, schema, partial=True)
        mkdir(Path(output))
        write(Path(output) / "result.json", result)
        write(
            Path(output) / "final_reply_brief.md",
            make_brief(
                case_id,
                result.get("status") or "partial",
                strict_omitted_status=strict_omitted,
                stage=stage,
                uncertainty=list(blocking) + list(advisory),
                partial_diag_hint=True,
            ),
        )
    return schema


def bootstrap(a):
    w = mkdir(Path(a.work))
    root = Path(a.input) if getattr(a, "input", None) else None
    input_readable = bool(root and root.is_dir() and os.access(root, os.R_OK))
    top_entries = []
    if input_readable:
        try:
            top_entries = sorted(e.name for e in root.iterdir() if not e.is_symlink())[:40]
        except OSError:
            input_readable = False
    case_path = Path(a.case) if getattr(a, "case", None) else (root / "case.json" if root else None)
    case = {}
    case_status = "missing"
    if case_path is not None and case_path.is_file():
        try:
            case = obj(json.loads(case_path.read_text("utf-8-sig")))
            case_status = "ok"
        except OSError:
            case_status = "unreadable"
        except ValueError:
            case_status = "invalid_json"
    elif case_path is not None and case_path.exists():
        case_status = "unreadable"
    task = Path(a.task) if getattr(a, "task", None) else (root / "task.md" if root else None)
    task_status = "missing"
    if task is not None and task.is_file():
        task_status = "ok" if os.access(task, os.R_OK) else "unreadable"
    elif task is not None and task.exists():
        task_status = "unreadable"
    blocking = []
    advisory = []
    if not input_readable:
        blocking.append("input directory missing or unreadable")
    if case_status != "ok":
        blocking.append("case.json " + case_status)
    if task_status != "ok":
        advisory.append("task.md " + task_status)
    scan = dict(
        version="2.0",
        stage="bootstrap",
        case_id=case.get("case_id") or "unknown",
        input=str(root) if root else None,
        case_path=str(case_path) if case_path else None,
        case_status=case_status,
        task_status=task_status,
        input_readable=input_readable,
        top_entries=top_entries,
        top_py=[e for e in top_entries if e.endswith(".py")],
        declared_methods=sorted(declared_methods(case)),
        declared_tolerances=rows(case.get("tolerance_contract")),
        blocking_issues=blocking,
        advisory_issues=advisory,
        timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    skeleton_path = getattr(a, "skeleton_out", None) or w / "run_plan_skeleton.json"
    write(skeleton_path, build_run_plan_skeleton(case, top_py=scan["top_py"]))
    write_fallback_outputs(a, "bootstrap", blocking, advisory, case, scan)
    rc = 0 if input_readable and case_status == "ok" else 2
    TraceLogger(w).log("repro_inventory", stage="bootstrap", status="ok" if rc == 0 else "blocked")
    bounded_print(
        dict(
            stage="bootstrap",
            case_id=scan["case_id"],
            case_status=case_status,
            task_status=task_status,
            input_readable=input_readable,
            blocking_issues=blocking,
            advisory_issues=advisory,
            skeleton_path=str(skeleton_path),
            exit_code=rc,
        ),
        getattr(a, "max_chars", 3500),
    )
    return rc


def summary_payload(inv, a, skeleton_path=None):
    assets = arr(inv.get("assets"))
    offset = getattr(a, "offset", 0)
    limit = getattr(a, "limit", 20)
    max_chars = getattr(a, "max_chars", 3500)
    sliced, next_offset, has_more, truncated = page_items(assets, offset, limit, max_chars)
    counts = {}
    for item in assets:
        counts[item.get("status")] = counts.get(item.get("status"), 0) + 1
    return dict(
        case_id=inv.get("case_id"),
        total_assets=len(assets),
        status_counts=counts,
        missing_count=len(arr(inv.get("missing_declared_items"))),
        blocking_issues=arr(inv.get("blocking_issues")),
        advisory_issues=arr(inv.get("advisory_issues")),
        assets_slice=sliced,
        offset=offset,
        limit=limit,
        next_offset=next_offset,
        has_more=has_more,
        item_truncated=truncated,
        skeleton_path=str(skeleton_path) if skeleton_path else None,
    )


def inventory(a):
    try:
        return inventory_scan(a)
    except Exception as exc:
        blocking = ["inventory failed: " + (str(exc) or type(exc).__name__)]
        case = {}
        case_path = getattr(a, "case", None)
        if case_path:
            try:
                case = obj(load(case_path))
            except Exception:
                pass
        scan = dict(
            version="2.0",
            stage="bootstrap",
            case_id=case.get("case_id") or "unknown",
            input=str(getattr(a, "input", "")),
            case_path=str(case_path) if case_path else None,
            case_status="ok" if case else "missing",
            task_status="missing",
            input_readable=False,
            top_entries=[],
            declared_methods=sorted(declared_methods(case)),
            declared_tolerances=rows(case.get("tolerance_contract")),
            blocking_issues=blocking,
            advisory_issues=[],
            timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        try:
            write_fallback_outputs(a, "inventory", blocking, case=case, scan=scan)
        except Exception:
            pass
        bounded_print(
            dict(stage="inventory", blocking_issues=blocking, exit_code=2),
            getattr(a, "max_chars", 3500),
        )
        return 2


def inventory_scan(a):
    w = a.work
    root = a.input.resolve()
    if a.case.is_symlink() or not (a.case.stat().st_mode & 0o444):
        raise ValueError("inaccessible case")
    case = obj(load(a.case))
    task = a.task or root / "task.md"
    notes = []
    schema = get_contract(case, notes)
    output = getattr(a, "output", None)
    early_base = fallback_base(
        case.get("case_id"), "Inventory in progress", ["Inventory in progress"]
    )
    early = project_to_contract(schema, early_base, {}, {})
    set_status(early, schema, True)
    if output:
        write(output / "result.json", early)
    declared = list(facts(case))
    methods = declared_methods(case)
    block = []
    assets = []
    chunks = []
    digest_rows = []

    def add(rel, kind, data):
        chunks.extend(chunks_for(rel, kind, data["pages"]))

    if task.is_symlink() or task.exists() and not (task.stat().st_mode & 0o444):
        block.append("inaccessible task")
    elif task.is_file():
        add("task.md", "task", parse_structured_doc(task, task.read_bytes()))
    add("case.json", "case", dict(pages=[(1, [k + " " + s for k, s in declared])]))
    for rel, p, bits in scan(root, arr(a.exclude), block, notes):
        if p.resolve() in (a.case.resolve(), task.resolve()):
            continue
        kind = classify(p, rel, methods)
        item = dict(
            asset_id=rel + "@" + digest(rel.encode())[:8],
            path=rel,
            kind=kind,
            declared_method=rel in methods,
            mode=bits,
            sha256=None,
            status="ok",
        )
        assets.append(item)
        if any(Path(x["path"]).name == p.name for x in assets[:-1]):
            notes.append("same name " + rel)
        try:
            item["sha256"] = hashfile(p)
            if kind == "noise":
                notes.append("ignored " + rel)
                item["status"] = "ignored"
            elif p.suffix.lower() in (".npz", ".npy", ".parquet", ".dat"):
                item["status"] = "hash_only"
            else:
                d = (
                    extract_pdf(p, a.stdlib_only)
                    if p.suffix.lower() == ".pdf"
                    else parse_structured_doc(p, p.read_bytes())
                )
                empty_pgs = [pg for pg, ls in arr(d.get("pages")) if not any(str(s).strip() for s in ls)]
                item.update(
                    status=d["status"],
                    encoding=d["extractor"],
                    metadata=d["metadata"],
                    issues=d["issues"],
                    empty_pages=empty_pgs,
                )
                if kind == METHOD:
                    item.update(defaults(decode_text(p.read_bytes())[0]))
                add(rel, kind, d)
                if kind == DATA:
                    item["preview"] = d["pages"][0][1][:5]
                if item["status"] != "ok":
                    block.append(rel + " " + item["status"])
                elif "partial_glyph_loss" in d["issues"]:
                    notes.append(rel + " partial_glyph_loss")
        except Exception as e:
            item.update(status="unreadable", error=str(e))
            block.append(rel + " " + str(e))
        digest_rows.append(
            [
                item["asset_id"],
                kind,
                item["status"],
                len(arr(item.get("defaults"))),
                len(arr(item.get("entrypoints"))),
            ]
        )
    source = [
        (c["anchor"], c["text"])
        for c in chunks
        if not c["in_references"] and c["kind"] in (PAPER, "case", "task")
    ]
    missing, boundary = boundaries(source, assets, case.get("missing") or ())
    for a_item in assets:
        ep = arr(a_item.get("empty_pages"))
        if a_item.get("status") == "unextractable_scan_layer" or ep:
            pages_desc = ",".join(map(str, ep[:12])) if ep else "all"
            missing.append(dict(
                item_id=f"D{len(missing) + 1:02}",
                item_type="scanned_pages",
                name_or_ref=f"{a_item['path']} pages [{pages_desc}] (ocr_required)",
                declared_in_anchor=f"{a_item['path']}:p{ep[0] if ep else 1}",
                declared_quote="unextractable scan layer or empty PDF pages",
                status="ocr_required",
                impact_on_reproducibility="Unreadable scanned/empty PDF pages; limit comparison to extractable pages.",
            ))
    for rel in sorted(methods - {a["path"] for a in assets}):
        block.append("missing candidate " + rel)
    write(w / "chunks.jsonl", lines(chunks))
    inv = dict(
        case_id=case.get("case_id"),
        case_path=str(a.case.resolve()),
        task_path=str(task.resolve()),
        input=str(root),
        case_sha256=hashfile(a.case),
        task_sha256=hashfile(task)
        if task.is_file() and not task.is_symlink() and task.stat().st_mode & 0o444
        else None,
        assets=assets,
        exclude=arr(a.exclude),
        chunks_sha256=hashfile(w / "chunks.jsonl"),
        missing_declared_items=missing,
        provenance_and_scope_boundary=boundary,
        blocking_issues=block,
        advisory_issues=notes,
    )
    write(w / INV, inv)
    digest_parts = [
        "# Inventory",
        md_table(["asset_id", "kind", "status", "defaults", "entrypoints"], digest_rows),
        "## 边界",
        md_bullets(
            [f"{k}: {v}" for k, v in boundary.items() if k != "forbidden_overclaims"]
            + ["forbidden_overclaims: " + ", ".join(boundary["forbidden_overclaims"])]
        ),
        "## 缺失声明资产",
        md_table(
            ["item_id", "item_type", "name_or_ref", "declared_in_anchor"],
            [[x[k] for k in ("item_id", "item_type", "name_or_ref", "declared_in_anchor")] for x in missing],
        ),
    ]
    if block:
        digest_parts += ["## 阻断", md_bullets(block)]
    if notes:
        digest_parts += ["## 提示", md_bullets(notes)]
    write(w / "inventory_digest.md", truncate_text_bounded("\n\n".join(digest_parts), 3200))
    skeleton_path = getattr(a, "skeleton_out", None) or w / "run_plan_skeleton.json"
    skeleton = build_run_plan_skeleton(
        case,
        assets=assets,
        data_candidates=[x["path"] for x in assets if x["kind"] == DATA],
        env_manifests=[x["path"] for x in assets if x["kind"] == "env_or_license_manifest"],
    )
    write(skeleton_path, skeleton)
    write(w / "skeleton_hints.json", build_skeleton_hints(case, assets, chunks, skeleton))
    write_draft_scaffold(w, inv, skeleton)
    early_base.update(
        summary="Inventory complete; verification pending.",
        inventory_summary=assets,
        missing_declared_items=missing,
        provenance_and_scope_boundary=boundary,
        uncertainty=["Pending verification", *block, *notes],
    )
    early = project_to_contract(schema, early_base, {}, {})
    set_status(early, schema, True)
    if output:
        write(output / "result.json", early)
    write_partial_diagnostics(
        w,
        dict(
            case_id=case.get("case_id") or "unknown",
            stage="inventory",
            internal_status="partial",
            blocking_issues=block,
            advisory_issues=notes,
            next_actions=["填充 run_plan_skeleton.json 为 run_plan.json 并执行 param_and_env_auditor.py"],
            missing_declared_items=missing,
            timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        ),
    )
    TraceLogger(w).log("repro_inventory", input_sha256=inv["case_sha256"], sha256=hashfile(w / INV))
    bounded_print(summary_payload(inv, a, skeleton_path), getattr(a, "max_chars", 3500))
    return 0




def _same_plan_val(a, b):
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)
    return a == b


def _parse_rhs_value(rhs, extract_fn, default_val):
    nums = [x for x in extract_fn(rhs) if math.isfinite(x)]
    if isinstance(default_val, (int, float)) and not isinstance(default_val, bool):
        if nums:
            v = nums[0]
            if isinstance(default_val, int) and float(v).is_integer():
                return int(v)
            return float(v)
        return None
    if nums:
        return nums[0]
    m = re.match(r"^['\"]?([A-Za-z0-9_.-]+)['\"]?", rhs.strip())
    return m.group(1) if m else None


def _detect_unit_in_text(text):
    t = str(text or "")
    for pat, unit in [
        (r"\bmeV\b", "meV"),
        (r"\bkeV\b", "keV"),
        (r"\beV\b", "eV"),
        (r"\bkcal/mol\b", "kcal/mol"),
        (r"\bHa\b", "Ha"),
        (r"\bms\b", "ms"),
        (r"\bus\b", "us"),
        (r"\bns\b", "ns"),
        (r"\bpercent\b|%", "percent"),
        (r"\bpermille\b", "permille"),
        (r"\bbps\b", "bps"),
        (r"\bkm\b", "km"),
        (r"\bcm\b", "cm"),
        (r"\bmm\b", "mm"),
        (r"\bnm\b", "nm"),
    ]:
        flags = re.I if unit not in ("meV", "keV", "eV", "Ha", "ms", "us", "ns", "km", "cm", "mm", "nm") else 0
        if re.search(pat, t, flags):
            return unit
    return ""


def auto_prepare_run_plan(w, input_dir=None, case_path=None, task_path=None):
    """Deterministically infer a gate-compliant $W/run_plan.json from non-reference chunks, AST defaults, and case.json."""
    from common import readlines, strip_guide_keys, locate
    from param_and_env_auditor import _extract_numeric_tokens, contains_value

    w = Path(w)
    inv = load(w / INV)
    skeleton = load(w / "run_plan_skeleton.json")
    hints = load(w / "skeleton_hints.json") if (w / "skeleton_hints.json").is_file() else {}
    chunks = readlines(w / "chunks.jsonl")
    case = obj(load(inv["case_path"]))
    task_file = Path(task_path or inv.get("task_path") or "")
    task_text = decode_text(task_file.read_bytes())[0] if task_file.is_file() else ""

    plan = strip_guide_keys(skeleton)
    paper_chunks = [c for c in chunks if c.get("kind") == PAPER and not c.get("in_references")]
    data_chunks = [c for c in chunks if c.get("kind") == DATA]
    all_nonref = [c for c in chunks if not c.get("in_references") and c.get("kind") in (PAPER, "task", "case")]

    pkgs = dict(obj(hints.get("declared_env_candidates")))
    py_ver = None
    seed_val = None
    for c in all_nonref:
        txt = str(c.get("text") or "")
        if py_ver is None:
            m = re.search(r"\bpython\s*(?:==|>=|:|is)?\s*(3\.\d+(?:\.\d+)?\+?)", txt, re.I)
            if m:
                py_ver = m.group(1)
        if seed_val is None:
            m = re.search(r"\bseed\s*(?:=|:|is)\s*(\d+)\b", txt, re.I)
            if m:
                seed_val = int(m.group(1))
    env_dict = {}
    if py_ver is not None:
        env_dict["python"] = py_ver
    if seed_val is not None:
        env_dict["seed"] = seed_val
    if pkgs:
        env_dict["packages"] = pkgs
    if not env_dict:
        env_dict = {"python": "3.9+"}
    plan["declared_environment"] = env_dict

    case_seeds = [int(x) for x in arr(case.get("seeds")) if isinstance(x, int) and x >= 0]
    for m in rows(plan.get("methods")):
        if case_seeds:
            m["seeds"] = list(case_seeds)
        elif seed_val is not None and m.get("seeds") == [42]:
            m["seeds"] = [seed_val]
        if isinstance(case.get("convergence_spec"), dict) and not m.get("convergence_spec"):
            m["convergence_spec"] = copy.deepcopy(case["convergence_spec"])

    referenced = set()
    for m in rows(plan.get("methods")):
        for tok in list(arr(m.get("args"))) + list(obj(m.get("kwargs")).values()):
            for hit in re.findall(r"\{param:([\w.-]+)\}", str(tok)):
                referenced.add(hit)

    prefer_paper = bool(
        re.search(r"\b(?:use|align\s+to|follow)\s+(?:the\s+)?paper\s+(?:value|param|setting)|按论文(?:声明|参数)", task_text, re.I)
        and not re.search(r"shipped\s+default|each\s+.*default|各自默认", task_text, re.I)
    )

    resolved_params = []
    for p in rows(plan.get("parameters")):
        pname = str(p.get("name") or "")
        default_val = p.get("code_default_value")
        is_opt = p.pop("_optional", False) or pname not in referenced
        if is_opt and pname not in referenced and default_val is None:
            continue

        aliases = [pname]
        if pname.replace("_", " ") != pname:
            aliases.append(pname.replace("_", " "))
        if pname.lower() in ("h", "step_size", "step", "dt"):
            aliases += ["step_size", "step size", "step", "h", "dt", "步长"]
        elif pname.lower() in ("tol", "tolerance", "eps"):
            aliases += ["tolerance", "tol", "eps", "容差"]
        aliases = unique(aliases)

        best = None
        for rank, alias in enumerate(aliases):
            pat = re.compile(
                r"(?<![A-Za-z0-9_])" + re.escape(alias) + r"(?![A-Za-z0-9_])\s*(?:=|:|is|are|设为|为|等于)\s*([^\n,;；。)]+)",
                re.I,
            )
            for c in paper_chunks:
                txt = str(c.get("text") or "")
                for hit in pat.finditer(txt):
                    val = _parse_rhs_value(hit.group(1), _extract_numeric_tokens, default_val)
                    if val is None:
                        continue
                    if locate(chunks, c["anchor"], txt, [PAPER]) and contains_value(val, txt):
                        best = (rank, val, c["anchor"], txt)
                        break
                if best is not None:
                    break
            if best is not None:
                break

        if best is not None:
            _, pval, panchor, pquote = best
            p["paper_value"] = pval
            p["paper_anchor"] = panchor
            p["paper_quote"] = pquote
            p["source_classification"] = "explicit_in_paper"
        else:
            p["paper_value"] = None
            p["paper_anchor"] = ""
            p["paper_quote"] = ""
            p["source_classification"] = "inferred_from_code"

        if p["paper_value"] is None:
            if default_val is None:
                continue
            p["actual_run_value"] = default_val
            p["conflict_status"] = "unspecified"
            p["override_rationale"] = ""
        elif default_val is not None and _same_plan_val(default_val, p["paper_value"]):
            p["actual_run_value"] = default_val
            p["conflict_status"] = "aligned"
            p["override_rationale"] = ""
        elif default_val is not None:
            if prefer_paper:
                p["actual_run_value"] = p["paper_value"]
                p["conflict_status"] = "paper_vs_code_default_mismatch"
                p["override_rationale"] = f"Aligned actual_run_value={p['paper_value']} to paper declaration despite code default={default_val}."
            else:
                p["actual_run_value"] = default_val
                p["conflict_status"] = "paper_vs_code_conflict_tested"
                p["override_rationale"] = f"Retained shipped default ({default_val}) rather than paper value ({p['paper_value']}) to test discrepancy."
        else:
            p["actual_run_value"] = p["paper_value"]
            p["conflict_status"] = "aligned"
            p["override_rationale"] = ""

        resolved_params.append(p)

    plan["parameters"] = resolved_params

    if not rows(plan.get("tolerance_contract")):
        plan["tolerance_contract"] = [dict(metric_id="mae", abs_tol=0.01, tol_source="pre_registered_protocol")]

    for idx_t, t in enumerate(rows(plan.get("tolerance_contract"))):
        if not t.get("tolerance_id"):
            t["tolerance_id"] = f"T{idx_t + 1:02}"
        metric = str(t.get("metric_id") or "")
        metric_pat = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(metric) + r"(?![A-Za-z0-9_])\s*(?:=|:|is|was|of|约为|为|达到)?\s*"
            r"(\[\s*[-+\d.eE]+\s*,\s*[-+\d.eE]+\s*\]|[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?(?:\s*(?:\\times|\*|x|\u00d7)\s*10\s*\^\s*\{?[-+]?\d+\}?)?|[-+]?\d+\s*/\s*[-+]?\d+)",
            re.I,
        )
        found_base = None
        for c in paper_chunks:
            txt = str(c.get("text") or "")
            if not re.search(re.escape(metric), txt, re.I):
                continue
            m_hit = metric_pat.search(txt)
            if not m_hit:
                continue
            rhs = m_hit.group(1)
            if rhs.startswith("["):
                parts = _extract_numeric_tokens(rhs)
                if len(parts) >= 2:
                    bval = [parts[0], parts[1]]
                else:
                    continue
            else:
                nums = [x for x in _extract_numeric_tokens(rhs) if math.isfinite(x)]
                if not nums:
                    continue
                bval = nums[0]
            if locate(chunks, c["anchor"], txt, [PAPER]) and (
                all(contains_value(x, txt) for x in bval) if isinstance(bval, list) else contains_value(bval, txt)
            ):
                found_base = (bval, c["anchor"], txt, _detect_unit_in_text(txt))
                break

        if found_base is None:
            for c in data_chunks:
                txt = str(c.get("text") or "")
                if re.search(r"baseline|table", str(c.get("path") or ""), re.I) and re.search(re.escape(metric), txt, re.I):
                    nums = [x for x in _extract_numeric_tokens(txt) if math.isfinite(x)]
                    if nums and locate(chunks, c["anchor"], txt, [DATA]) and contains_value(nums[0], txt):
                        found_base = (nums[0], c["anchor"], txt, _detect_unit_in_text(txt))
                        break

        if found_base is not None:
            bval, banchor, bquote, bunit = found_base
            t["baseline_value"] = bval
            t["baseline_anchor"] = banchor
            t["baseline_quote"] = bquote
            if not t.get("unit"):
                t["unit"] = bunit or "absolute"
            if not t.get("comparison_rule"):
                if isinstance(bval, list):
                    t["comparison_rule"] = "ci_overlap"
                elif t.get("abs_tol") and t.get("rel_tol"):
                    t["comparison_rule"] = "abs_and_rel_tol"
                elif t.get("abs_tol"):
                    t["comparison_rule"] = "abs_tol"
                elif t.get("rel_tol"):
                    t["comparison_rule"] = "rel_tol"
                else:
                    t["comparison_rule"] = "direction_only"
                    t.setdefault("direction", "lower")
        else:
            t["baseline_value"] = "missing_in_paper"
            t["baseline_anchor"] = ""
            t["baseline_quote"] = ""
            if not t.get("unit"):
                t["unit"] = "absolute"
            t["comparison_rule"] = "uncomparable_missing_baseline"
        if not t.get("tol_source"):
            t["tol_source"] = "case_specification" if ("abs_tol" in t or "rel_tol" in t) else "explicit_in_paper"

    out_path = w / "run_plan.json"
    write(out_path, plan)
    return out_path


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--input", type=Path)
    p.add_argument("--case", type=Path)
    p.add_argument("--task", type=Path)
    p.add_argument("--output", type=Path)
    p.add_argument("--exclude", nargs="+")
    p.add_argument("--stdlib-only", action="store_true")
    p.add_argument("--bootstrap", action="store_true")
    p.add_argument("--emit-skeleton", action="store_true")
    p.add_argument("--skeleton-out", type=Path)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)

    def dispatch(a):
        if a.summary and a.input is None and not a.bootstrap:
            inv = load(a.work / INV)
            bounded_print(
                summary_payload(inv, a, a.work / "run_plan_skeleton.json"), a.max_chars
            )
            return 0
        if a.bootstrap:
            return bootstrap(a)
        if a.input is None:
            raise ValueError("--input required (or use --work --summary reread / --bootstrap)")
        if a.case is None:
            a.case = a.input / "case.json"
        return inventory(a)

    sys.exit(run_cli(dispatch, p.parse_args()))
