import copy
import sys
from pathlib import Path

from common import (
    ADV,
    ANCHOR,
    BLOCK,
    BOUND,
    DIFF,
    ENV,
    INV,
    MISSING,
    PLAN,
    RUN,
    TraceLogger,
    downgrade,
    get_contract,
    hashfile,
    load,
    lock_errors,
    obj,
    parser,
    safe,
    set_status,
    signature,
    spec_hash,
    unique,
    validate_against_contract,
    write,
)
from contract_compiler import (
    BRIEF,
    REPORT,
    TRACE,
    csvs,
    fingerprints,
    format_report,
    material,
    project,
)
from diff_and_attribution import check_text_numbers, claim_line, evaluate, overclaim
from method_runner import parse_outputs
from repro_inventory import scan


def check(a, c, schema, checks):
    w = a.work
    o = a.output
    inv, env, r, d, p = [load(w / k) for k in (INV, ENV, RUN, DIFF, PLAN)]
    log = TraceLogger(w)

    def gate(n, f):
        try:
            checks[str(n)] = f() or []
        except Exception as e:
            checks[str(n)] = [type(e).__name__ + " " + str(e)]

    root = Path(inv["input"])

    def inputs():
        errors = [k + " drift" for k, v in fingerprints(w, inv).items() if c.get(k) != v]
        if hashfile(a.case) != inv["case_sha256"] or load(a.case).get("case_id") != inv["case_id"]:
            errors.append("case changed")
        if inv["task_sha256"] and hashfile(inv["task_path"]) != inv["task_sha256"]:
            errors.append("task changed")
        inaccessible = []
        seen = {
            k: (hashfile(x), bits)
            for k, x, bits in scan(root, inv["exclude"], inaccessible, [])
            if str(x.resolve()) not in [inv["case_path"], inv["task_path"]]
        }
        if seen != {x["path"]: (x["sha256"], x["mode"]) for x in inv["assets"]}:
            errors.append("asset changed")
        if set(inaccessible) - set(inv[BLOCK]):
            errors.append("new inaccessible path")
        return errors

    gate(1, inputs)

    def locks():
        errors = lock_errors(w)
        check_text_numbers(c["draft"], d["comparisons"], errors)
        if "boundary overclaim" in d[BLOCK]:
            errors.append("boundary overclaim")
        if any(x.get("param_spec_sha256") != spec_hash(p) for x in (c, r, env, d)):
            errors.append("param_spec_sha256 drift")
        if env["param_alignment"] != p["parameters"] or env[BLOCK]:
            errors.append("alignment")
        if any(
            overclaim(x, inv[BOUND])
            for x in [c["draft"], c["brief"], d["contract_values"], *[m.get("text") for m in d["claims"]]]
        ):
            errors.append("boundary overclaim")
        if schema.get("additionalProperties") is not False and any(
            c["result"].get(k) != inv[k] for k in [BOUND, MISSING]
        ):
            errors.append("boundary drift")
        return errors

    gate(2, locks)
    base = material(inv, env, r, d, c[ADV])

    def projection():
        errors = validate_against_contract(c["result"], schema, [])
        if c["result"] != project(schema, base, d["contract_values"], c["projection"]):
            errors.append("projection drift")
        if c["result"].get("case_id", inv["case_id"]) != inv["case_id"] or inv["case_id"] is None:
            errors.append("case_id")
        return errors

    gate(3, projection)

    def diff():
        rerun = evaluate(w, load(w / "verified_payload.json"))
        if signature(load(load(w / "payload_source.json")["path"])) != d["payload_sha256"]:
            return ["payload changed after verification"]
        return rerun[BLOCK] + (["diff drift"] if d != rerun else [])

    gate(4, diff)
    gate(
        5, lambda: [k + " drift" for k, v in csvs(env, d).items() if (o / k).read_bytes() != v.encode()]
    )

    def report():
        text = (o / REPORT).read_text(encoding="utf8")
        if text != c["report"] or text != format_report(base, c["draft"], c["append"]):
            return ["report drift"]
        if any(len(ANCHOR.findall(line)) > 12 for line in text.splitlines()):
            return ["anchor overflow"]
        return [
            x["claim_id"] + " incomplete"
            for x in d["claims"]
            if not any(claim_line(x) in line for line in text.splitlines())
        ]

    gate(6, report)

    def trace():
        logged = log.read()
        exported = load(o / TRACE)
        if logged[: len(exported)] != exported or any(
            x["tool"] not in ["repro_inspect", "tool_runner", "consistency_auditor"]
            for x in logged[len(exported) :]
        ):
            return ["trace prefix or suffix"]
        for name, path in zip(
            [
                "repro_inventory",
                "param_and_env_auditor",
                "method_runner",
                "diff_and_attribution",
                "contract_compiler",
            ],
            [INV, ENV, RUN, DIFF, "candidate.json"],
        ):
            if not any(x["tool"] == name and x.get("sha256") == hashfile(w / path) for x in exported):
                return [name + " missing trace or drift"]
        expected = [(m, seed) for m in p["methods"] for seed in m.get("seeds") or [0]]
        if len(expected) != len(r["runs"]):
            return ["missing run"]
        for (m, seed), run in zip(expected, r["runs"]):
            if (
                run["method_id"] != m["method_id"]
                or run["seed"] != seed
                or not run["replay_cmd"]
                or not run["input_sha256"]
                or run["run_status"] != "ok"
            ):
                return ["incomplete run"]
            if not any(
                x["tool"] == "method_sandbox_run"
                and x["sha256"] == signature(run)
                and all(x.get(k) == v for k, v in run.items())
                for x in exported
            ):
                return ["missing sandbox trace"]
            for f in ("stdout", "stderr"):
                if hashfile(safe(w, run[f])) != run[f + "_sha256"]:
                    return [f + " drift"]
            for art in run["artifacts"]:
                if hashfile(safe(w, art["path"])) != art["sha256"]:
                    return ["artifact drift"]
            values = parse_outputs(
                w / "sandbox" / run["run_id"], root, m, (w / run["stdout"]).read_text(errors="replace")
            )
            if any(run[k] != v for k, v in values.items()):
                return ["recompute drift"]

    gate(7, trace)

    def release():
        errors = list(c[BLOCK]) + inv[BLOCK] + r[BLOCK] + env[BLOCK] + d[BLOCK]
        current = load(o / "result.json")
        pending = copy.deepcopy(c["result"])
        set_status(pending, schema, True)
        if current not in [pending, c["result"]]:
            errors.append("result drift")
        if not d["uncertainty"] or not c["brief"].strip() or (o / BRIEF).read_text() != c["brief"]:
            errors.append("uncertainty or brief")
        return unique(errors)

    gate(8, release)


def main(a):
    w = a.work
    o = a.output
    checks = {str(i): ["not evaluated"] for i in range(1, 9)}
    schema = {}
    result = {}
    try:
        c = load(w / "candidate.json")
        result = obj(c["result"])
        schema = get_contract(load(a.case), [])
        check(a, c, schema, checks)
    except Exception as e:
        checks["8"] = [type(e).__name__ + " " + str(e)]
    errors = [f"Gate {n}: {msg}" for n, v in checks.items() for msg in v]
    if errors:
        if not result:
            try:
                result = obj(load(o / "result.json"))
            except Exception:
                result = {"status": "partial"}
        downgrade(result, errors, schema)
        for k in ("uncertainty", "change_records"):
            if isinstance(result.get(k), list):
                result[k].append("blocking_issues " + str(errors))
            elif isinstance(result.get(k), str):
                result[k] += " " + str(errors)
    else:
        set_status(result, schema)
    write(o / "result.json", result)
    write(
        w / "gate_report.json",
        dict(gates=checks, blocking_issues=errors, status="partial" if errors else "complete"),
    )
    log = TraceLogger(w)
    try:
        log.log(
            "consistency_auditor",
            status="partial" if errors else "complete",
            sha256=hashfile(o / "result.json"),
        )
        if not checks["7"]:
            write(o / TRACE, log.read())
    except ValueError:
        pass
    print(errors or "8/8 complete")
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main(parser(True).parse_args()))
