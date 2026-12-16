import os
import platform
import re
import sys
from importlib import metadata
from pathlib import Path

from common import (
    ENV,
    INV,
    LOCK,
    PLAN,
    POL,
    TAX,
    TraceLogger,
    arr,
    check_schema,
    hashfile,
    load,
    locate,
    normalize,
    number,
    obj,
    parser,
    readlines,
    rows,
    run_cli,
    spec_hash,
    string,
    unique,
    write,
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
    d["seeds"] = {m["method_id"]: m.get("seeds") or [0] for m in plan["methods"]}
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
            if x == y or k == "seed" and y == [x]
            else "hardware_mismatch"
            if k in ("hardware", "cpu_count", "architecture")
            else "version_mismatch"
        )
        out.append(dict(env_id=f"E{i + 1:02}", name=k, declared=x, actual=y, status=status))
    return out


def per(v, mid):
    return v.get(mid) if isinstance(v, dict) else v


def contains_value(val, text):
    if number(val):
        return any(
            float(x) == val
            for x in re.findall(
                r"(?<![\w.])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", normalize(text)
            )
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
    methods = {m["method_id"]: m for m in plan["methods"]}
    unplanned = {a["asset_id"] for a in assets.values() if a.get("declared_method")} - {
        m["asset_id"] for m in methods.values()
    }
    if unplanned:
        err.append("missing planned methods " + str(sorted(unplanned)))
    if len(methods) != len(plan["methods"]):
        err.append("duplicate method")
    for mid, m in methods.items():
        if m["asset_id"] not in assets:
            err.append("unknown method " + mid)
        if m["runner_mode"] == "python_callable" and not string(m.get("entrypoint")).isidentifier():
            err.append("missing callable " + mid)
        seeds = arr(m.get("seeds"))
        if len(set(seeds)) != len(seeds) or any(type(x) != int or not 0 <= x < 2**32 for x in seeds):
            err.append("invalid seeds")
    seen = set()
    bindings = set()
    for p in plan["parameters"]:
        pid = p["param_id"]
        name = p["name"]
        how = p["source_classification"]
        why = string(p.get("override_rationale"))
        paper = p.get("paper_value")
        if pid in seen:
            err.append("duplicate " + pid)
        seen.add(pid)
        if how == "explicit_in_paper":
            if (
                paper is None
                or not locate(chunks, p.get("paper_anchor"), p.get("paper_quote"), [PAPER])
                or not contains_value(paper, p["paper_quote"])
            ):
                err.append(pid + " unverified paper_quote")
        elif how == "inferred_from_code":
            if p.get("paper_quote") or not locate(
                chunks, p.get("code_anchor"), p.get("code_quote"), [METHOD]
            ):
                err.append(pid + " invalid code evidence")
        elif not why:
            err.append(pid + " missing override_rationale")
        for mid in p["target_methods"]:
            if mid not in methods:
                err.append(pid + " unknown target")
                continue
            if (name, mid) in bindings:
                err.append(pid + " conflicting bindings")
            bindings.add((name, mid))
            m = methods[mid]
            item = assets.get(m["asset_id"], {})
            actual = per(p["actual_run_value"], mid)
            default = per(p["code_default_value"], mid)
            flag = p["conflict_status"]
            if actual is None:
                err.append(pid + " missing actual")
            if paper is not None and actual != paper and not (why and flag in TAX["conflicts"][2:4]):
                err.append(pid + " silent_param_substitution")
            if (
                paper is not None
                and default is not None
                and default != paper
                and flag not in TAX["conflicts"][1:4]
            ):
                err.append(pid + " paper_vs_code_default_mismatch")
            known = [x["value"] for x in item.get("defaults") or [] if x["name"] == name]
            if how == "inferred_from_code" and known and not matches_default(actual, known) and not why:
                err.append(pid + " unverified inferred value")
            if known and not matches_default(default, known):
                err.append(pid + " wrong code default")
            if how == "inferred_from_code" and not p["code_anchor"].startswith(
                item.get("path", "") + ":"
            ):
                err.append(pid + " wrong code source")
            val = "{param:" + name + "}"
            args = arr(m.get("args"))
            kw = obj(m.get("kwargs"))
            flagname = string(p.get("cli_flag")) or "--" + name.replace("_", "-")
            if m["runner_mode"] == "python_callable":
                bound = kw.get(name, default if known else None)
            else:
                found = [
                    args[j + 1] if x == flagname and j + 1 < len(args) else x.split("=", 1)[1]
                    for j, x in enumerate(args)
                    if x.startswith(flagname + "=") or x == flagname and j + 1 < len(args)
                ]
                bound = found[-1] if found else default if known else None
            if name == "seed" and bound is None and (m.get("seeds") or [0]) == [actual]:
                bound = actual
            if bound != val and str(bound) != str(actual):
                err.append(pid + " silent_param_substitution in invocation " + mid)
    seen = set()
    for t in plan["tolerance_contract"]:
        b = t["baseline_value"]
        rule = t["comparison_rule"]
        metric = t["metric_id"]
        case = obj(load(inv["case_path"]))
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
                and all(contains_value(x, t["baseline_quote"]) for x in vals)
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


def audit(a):
    w = a.work
    plan = load(a.plan)
    inv = load(w / INV)
    err = check_schema(plan, "run_plan")
    d = capture_env_snapshot()
    if not err:
        alignment(plan, inv, readlines(w / "chunks.jsonl"), err)
    h = spec_hash(plan)
    data = dict(
        environment_snapshot=d,
        env_comparison=compare_env(d, plan) if not err else [],
        param_alignment=plan.get("parameters") or [],
        param_spec_sha256=h,
        inventory_sha256=hashfile(w / INV),
        blocking_issues=err,
    )
    write(w / ENV, data)
    if not err:
        write(w / PLAN, plan)
        write(
            w / LOCK,
            dict(
                param_spec_sha256=h,
                inventory_sha256=hashfile(w / INV),
                param_env_sha256=hashfile(w / ENV),
                plan_path=str(a.plan.resolve()),
            ),
        )
    TraceLogger(w).log(
        "param_and_env_auditor",
        input_sha256=hashfile(a.plan),
        sha256=hashfile(w / ENV),
        param_spec_sha256=h,
        status="blocked" if err else "ok",
    )
    print(err or h)
    return 2 if err else 0


if __name__ == "__main__":
    p = parser()
    p.add_argument("--plan", type=Path, required=True)
    sys.exit(run_cli(audit, p.parse_args()))
