import copy
import sys
import time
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
    RESULT_HARD_MAX_BYTES,
    TraceLogger,
    bounded_print,
    compact_result_to_budget,
    contract_view,
    downgrade,
    get_contract,
    has_placeholder,
    hashfile,
    result_serialized_bytes,
    load,
    lock_errors,
    make_brief,
    obj,
    page_items,
    parser,
    safe,
    set_status,
    signature,
    spec_hash,
    unique,
    validate_against_contract,
    write,
    write_partial_diagnostics,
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


def compose_brief(inv, result, schema, checks, stage, verdict, comparisons,
                  attributions, backends, uncertainty):
    view = contract_view(schema)
    strict_omitted = view.get("additionalProperties") is False and "status" not in obj(
        view.get("properties")
    )
    return make_brief(
        inv.get("case_id") or result.get("case_id") or "unknown",
        result.get("status") or ("partial" if stage == "gate_failed" else "complete"),
        strict_omitted_status=strict_omitted,
        boundary=inv.get(BOUND),
        verdict=verdict,
        comparisons=comparisons,
        attributions=attributions,
        gates=checks,
        sandbox_backends=backends,
        missing_items=inv.get(MISSING) or (),
        uncertainty=uncertainty,
        stage=stage,
        partial_diag_hint=stage != "final",
    )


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
        draft_errs = []
        check_text_numbers(c["draft"], d["comparisons"], draft_errs)
        for de in draft_errs:
            errors.append(f"{de} (in draft.md: tag baseline/stdout/references or omit raw draft.md)")
        if "boundary overclaim" in d[BLOCK]:
            errors.append("boundary overclaim")
        if any(x.get("param_spec_sha256") != spec_hash(p) for x in (c, r, env, d)):
            errors.append("param_spec_sha256 drift")
        if env["param_alignment"] != p["parameters"] or env[BLOCK]:
            errors.append("alignment")
        from common import clauses as _clauses
        def _snip(val):
            if isinstance(val, str):
                for cl in _clauses(val):
                    if overclaim(cl, inv[BOUND]):
                        return cl.strip()[:80]
            return ""
        for label, item in [("draft", c["draft"]), ("brief", c["brief"]), ("contract_values", d["contract_values"]), *[(m.get("claim_id") or "claim", m.get("text")) for m in d["claims"]]]:
            if overclaim(item, inv[BOUND]):
                sn = _snip(item)
                errors.append(f"boundary overclaim in {label}" + (f": {sn!r}" if sn else ""))
                break
        if schema.get("additionalProperties") is not False and any(
            c["result"].get(k) != inv[k] for k in [BOUND, MISSING]
        ):
            errors.append("boundary drift")
        return errors

    gate(2, locks)
    base = material(inv, env, r, d, c[ADV])

    def projection():
        errors = validate_against_contract(c["result"], schema, [])
        projected = project(schema, base, d["contract_values"], c["projection"])
        expected, _ = compact_result_to_budget(projected, schema, max_bytes=RESULT_HARD_MAX_BYTES)
        if c["result"] != expected:
            errors.append("projection drift")
        if result_serialized_bytes(c["result"]) > RESULT_HARD_MAX_BYTES:
            errors.append("result.json exceeds 72000B budget")
        strict_no_case_id = schema.get("additionalProperties") is False and "case_id" not in obj(
            schema.get("properties")
        )
        if strict_no_case_id:
            if inv["case_id"] is None:
                errors.append("case_id")
        elif c["result"].get("case_id", inv["case_id"]) != inv["case_id"] or inv["case_id"] is None:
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
        ph = has_placeholder(c["draft"])
        if ph:
            return [f"draft placeholder rejected: {ph[2]}"]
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
        if result_serialized_bytes(pending) > RESULT_HARD_MAX_BYTES:
            pending, _ = compact_result_to_budget(pending, schema, max_bytes=RESULT_HARD_MAX_BYTES)
        if current not in [pending, c["result"]]:
            errors.append("result drift")
        expected_final = compose_brief(
            inv, c["result"], schema, {str(i): [] for i in range(1, 9)}, "final",
            d.get("reproducibility_verdict"), d.get("comparisons") or (),
            d.get("attributions") or (),
            unique([x.get("sandbox_backend") for x in r.get("runs") or []]),
            d.get("uncertainty") or (),
        )
        brief_text = (o / BRIEF).read_text()
        if (
            not d["uncertainty"]
            or not c["brief"].strip()
            or brief_text not in (c["brief"], expected_final)
        ):
            errors.append("uncertainty or brief")
        return unique(errors)

    gate(8, release)


def main(a):
    w = a.work
    o = a.output
    checks = {str(i): ["not evaluated"] for i in range(1, 9)}
    schema = {}
    result = {}
    inv = {}
    try:
        schema = get_contract(load(a.case), [])
        inv = load(w / INV)
        c = load(w / "candidate.json")
        result = obj(c["result"])
        check(a, c, schema, checks)
    except Exception as e:
        checks["8"] = [type(e).__name__ + " " + str(e)]
    errors = [f"Gate {n}: {msg}" for n, v in checks.items() for msg in v]
    c_loaded = None
    try:
        c_loaded = load(w / "candidate.json")
    except Exception:
        c_loaded = None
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
        if result_serialized_bytes(result) > RESULT_HARD_MAX_BYTES:
            result, _ = compact_result_to_budget(result, schema, max_bytes=RESULT_HARD_MAX_BYTES)
    else:
        set_status(result, schema)
        if result_serialized_bytes(result) > RESULT_HARD_MAX_BYTES:
            result, _ = compact_result_to_budget(result, schema, max_bytes=RESULT_HARD_MAX_BYTES)
        if isinstance(c_loaded, dict) and c_loaded.get("full_result") is not None:
            full_final = copy.deepcopy(c_loaded["full_result"])
            set_status(full_final, schema)
            write(o / "_index" / "result_full.json", full_final)
    write(o / "result.json", result)
    write(
        w / "gate_report.json",
        dict(gates=checks, blocking_issues=errors, status="partial" if errors else "complete"),
    )
    try:
        d = load(w / DIFF)
        r = load(w / RUN)
        brief = compose_brief(
            inv, result, schema, checks,
            "gate_failed" if errors else "final",
            d.get("reproducibility_verdict"), d.get("comparisons") or (),
            d.get("attributions") or (),
            unique([x.get("sandbox_backend") for x in r.get("runs") or []]),
            d.get("uncertainty") or (),
        )
        write(o / BRIEF, brief)
    except Exception:
        pass
    uncomputed = [
        k for k in (contract_view(schema).get("required") or [])
        if result.get(k) is None
    ]
    complete = not errors and not uncomputed
    write_partial_diagnostics(
        w,
        dict(
            case_id=inv.get("case_id") or result.get("case_id") or "unknown",
            status="complete" if complete else "partial",
            internal_status="complete" if complete else "partial",
            stage="complete" if complete else "gate_failed",
            blocking_issues=errors,
            advisory_issues=[],
            uncomputed_required_fields=uncomputed,
            next_actions=(
                ["按 final_reply_brief.md 交付"]
                if complete
                else ["按首个失败门禁修复后重跑 contract_compiler.py 与 consistency_auditor.py"]
            ),
            gates=checks,
            result_keys=sorted(result),
            timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        ),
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
    details, next_offset, has_more, _ = page_items(
        errors, getattr(a, "offset", 0), getattr(a, "limit", 20), getattr(a, "max_chars", 3500)
    )
    bounded_print(
        dict(
            status="partial" if errors else "complete",
            gates_passed=sum(1 for v in checks.values() if not v),
            total_gates=8,
            blocking_issues=details,
            blocking_count=len(errors),
            offset=getattr(a, "offset", 0),
            next_offset=next_offset,
            has_more=has_more,
            next_actions=(
                ["检查 gate_report.json 与 partial_diagnostics.json 的首个失败门禁"]
                if errors else ["按 final_reply_brief.md 交付"]
            ),
            result_keys=sorted(result),
            result_json_bytes=result_serialized_bytes(result),
            compacted=bool(isinstance(c_loaded, dict) and c_loaded.get("compacted")),
            brief_path=str(o / BRIEF),
        ),
        getattr(a, "max_chars", 3500),
    )
    return 2 if errors else 0


if __name__ == "__main__":
    p = parser(True)
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    sys.exit(main(p.parse_args()))
