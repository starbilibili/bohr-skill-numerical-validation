"""Single-entry stateless Card A runner for numerical paper validation.

Subcommands: bootstrap inventory inspect plan execute reconcile compile audit status run-auto.
Domain scripts keep their original CLIs; this adapter orchestrates them with $W/state.json,
ErrorAccumulator aggregation, bounded (<=3200 char) output and --resume-from/--rollback-to.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from common import (
    BLOCK,
    BOUND,
    INV,
    MISSING,
    ROOT,
    ErrorAccumulator,
    arr,
    bounded_json,
    compact_json,
    contract,
    load,
    result_serialized_bytes,
    obj,
    rows,
    truncate_text_bounded,
    write,
)
from harness_core.bounded_io import decode_cursor, paginate_items, separate
from harness_core.skill_runner import (
    PipelineContext,
    StateManager,
    STEPS,
    normalize_step_name,
)

SCRIPTS = ROOT / "scripts"
ENTRY = 'python3 -B "$S"/scripts/runner.py'
CAP = 3200
ROLLBACK_FILES = {
    "plan": ["frozen_run_plan.json", "param_lock.json", "param_env_audit.json"],
    "execute": ["runs_summary.json", "verification_payload_skeleton.json"],
    "reconcile": ["diff_audit.json", "verified_payload.json", "payload_source.json"],
    "compile": ["candidate.json"],
    "audit": ["gate_report.json"],
}


def next_hint(subcmd, extra=""):
    return f'{ENTRY} {subcmd} --work "$W"' + (f" {extra}" if extra else "")


def bounded_print(data):
    if isinstance(data, str):
        sys.stdout.write(truncate_text_bounded(data, CAP) + "\n")
    else:
        sys.stdout.write(bounded_json(data, CAP) + "\n")


def call(script, w, *args, stdlib=False):
    (w / "blocking_issues.json").unlink(missing_ok=True)
    env = dict(os.environ)
    if stdlib:
        env["S8_STDLIB_ONLY"] = "1"
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / (script + ".py")), "--work", str(w), *map(str, args)],
        capture_output=True, text=True, env=env,
    )


def stage_errors(w, script, proc, acc):
    if proc.returncode == 0:
        return
    path = w / "blocking_issues.json"
    bi = load(path) if path.is_file() else {}
    if bi.get("stage") == script and bi.get("error_details"):
        for detail in bi["error_details"]:
            acc.add(detail.get("code", "BLOCKED"), detail.get("message", ""),
                    path=detail.get("path", "$"), fix_hint=detail.get("fix_hint", ""))
    elif bi.get("stage") == script and bi.get("blocking_issues"):
        for msg in bi["blocking_issues"]:
            acc.add("BLOCKED", str(msg)[:300], path="$",
                    fix_hint="See $W/blocking_issues.json and fix every flagged field.")
    else:
        diag_path = w / "partial_diagnostics.json"
        diag = load(diag_path) if diag_path.is_file() else {}
        issues = arr(diag.get("blocking_issues"))
        if issues:
            hints = arr(diag.get("fix_hints")) or ["按 partial_diagnostics.json 修复后重跑本步骤"]
            for msg in issues:
                acc.add("BLOCKED", str(msg)[:300], path="$", fix_hint=str(hints[0]))
        else:
            acc.add("BLOCKED", ((proc.stderr or "") + (proc.stdout or ""))[-300:], path="$",
                    fix_hint=f"Re-run {script} after fixing the flagged inputs.")


def fail_step(ctx, step, acc):
    write(ctx.work_dir / f"{step}_errors.json", acc.to_dict())
    ctx.state_mgr.record_step_fail(step, acc, next_cmd=next_hint(step))
    print(acc.to_bounded_text(CAP))
    return 2


def rollback(ctx, step):
    idx = STEPS.index(step)
    for name in STEPS[idx:]:
        for rel in ROLLBACK_FILES.get(name, []):
            (ctx.work_dir / rel).unlink(missing_ok=True)
    return ctx.state_mgr.rollback_to(step)


def domain_bootstrap(ctx, acc):
    args = ["--bootstrap", "--input", ctx.input_dir, "--case", ctx.case_path,
            "--output", ctx.output_dir, "--max-chars", CAP]
    if ctx.task_path:
        args += ["--task", ctx.task_path]
    proc = call("repro_inventory", ctx.work_dir, *args)
    stage_errors(ctx.work_dir, "repro_inventory", proc, acc)
    if acc.has_errors:
        return None
    return dict(bootstrapped=True, skeleton="run_plan_skeleton.json")


def domain_inventory(ctx, acc, stdlib=False):
    args = ["--input", ctx.input_dir, "--case", ctx.case_path,
            "--output", ctx.output_dir, "--max-chars", CAP]
    if ctx.task_path:
        args += ["--task", ctx.task_path]
    proc = call("repro_inventory", ctx.work_dir, *args, stdlib=stdlib)
    stage_errors(ctx.work_dir, "repro_inventory", proc, acc)
    if acc.has_errors:
        return None
    inv = load(ctx.work_dir / INV)
    return dict(
        assets=len(inv["assets"]),
        missing=[x["name_or_ref"] for x in inv[MISSING]],
        blocking_issues=inv[BLOCK],
        skeleton="run_plan_skeleton.json",
        skeleton_hints="skeleton_hints.json",
        draft_scaffold="draft_scaffold.md",
    )


def domain_plan_validate(ctx, plan_path, acc):
    proc = call("param_and_env_auditor", ctx.work_dir, "--plan", plan_path, "--max-chars", CAP)
    stage_errors(ctx.work_dir, "param_and_env_auditor", proc, acc)
    if acc.has_errors:
        return None
    audit = load(ctx.work_dir / "param_env_audit.json")
    return dict(plan_locked=True, params=len(audit["param_alignment"]),
                param_spec_sha256=audit["param_spec_sha256"])


def domain_execute(ctx, acc, stdlib=False, timeout=45):
    proc = call("method_runner", ctx.work_dir, "--timeout", timeout, "--max-chars", CAP, stdlib=stdlib)
    stage_errors(ctx.work_dir, "method_runner", proc, acc)
    if acc.has_errors:
        return None
    summary = load(ctx.work_dir / "runs_summary.json")
    return dict(
        runs=len(summary["runs"]),
        aggregates=summary["aggregates"],
        verification_skeleton="verification_payload_skeleton.json",
    )


def domain_reconcile(ctx, payload_path, acc):
    proc = call("diff_and_attribution", ctx.work_dir, "--payload", payload_path, "--max-chars", CAP)
    stage_errors(ctx.work_dir, "diff_and_attribution", proc, acc)
    if acc.has_errors:
        return None
    audit = load(ctx.work_dir / "diff_audit.json")
    return dict(reconciled=True, verdict=audit["reproducibility_verdict"]["overall_verdict"],
                comparisons=len(audit["comparisons"]))


def domain_compile(ctx, acc, draft=None, projection=None):
    w = ctx.work_dir
    draft = draft or (w / "draft.md" if (w / "draft.md").is_file() else None)
    args = ["--case", ctx.case_path, "--output", ctx.output_dir,
            "--append-missing-claims", "--max-chars", CAP]
    if draft:
        args += ["--draft-report", draft]
    if projection:
        args += ["--projection", projection]
    proc = call("contract_compiler", w, *args)
    stage_errors(w, "contract_compiler", proc, acc)
    if acc.has_errors:
        return None
    candidate = load(w / "candidate.json")
    return dict(compiled="candidate.json", artifacts=6,
                blocking_count=len(candidate[BLOCK]))


def domain_audit(ctx, acc):
    proc = call("consistency_auditor", ctx.work_dir, "--case", ctx.case_path,
                "--output", ctx.output_dir, "--max-chars", CAP)
    stage_errors(ctx.work_dir, "consistency_auditor", proc, acc)
    if acc.has_errors:
        return None
    report = load(ctx.work_dir / "gate_report.json")
    return dict(status=report["status"],
                gates_passed=sum(1 for v in report["gates"].values() if not v), total_gates=8)


def summary_items(ctx):
    w = ctx.work_dir
    inv = load(w / INV)
    skeleton = load(w / "run_plan_skeleton.json") if (w / "run_plan_skeleton.json").is_file() else {}
    hints = load(w / "skeleton_hints.json") if (w / "skeleton_hints.json").is_file() else {}
    items = [
        compact_json(dict(
            case_id=inv.get("case_id"),
            assets=len(inv["assets"]),
            missing=[x["name_or_ref"] for x in inv[MISSING]],
            boundary=inv.get(BOUND, {}).get("provenance_class"),
            blocking=inv[BLOCK],
            advisory_count=len(inv["advisory_issues"]),
        )),
        *[compact_json({k: a.get(k) for k in ("asset_id", "kind", "status")}) for a in inv["assets"]],
        *[compact_json(m) for m in rows(skeleton.get("methods"))],
        *[compact_json({k: p.get(k) for k in ("param_id", "name", "code_default_value", "code_anchor", "cli_flag") if p.get(k) is not None})
          for p in rows(skeleton.get("parameters"))],
        *[compact_json(t) for t in rows(skeleton.get("tolerance_contract"))],
        compact_json(dict(declared_env_candidates=hints.get("declared_env_candidates", {}))),
    ]
    return items


def hint_items(ctx):
    hints = load(ctx.work_dir / "skeleton_hints.json")
    items = []
    for key in ("valid_enums", "rules_summary", "declared_env_candidates", "tolerance_hints", "method_line_refs"):
        if key in hints:
            items.append(compact_json({key: hints[key]}))
    for key in ("code_defaults", "method_call_hints", "paper_candidates"):
        items += [compact_json({key: x}) for x in arr(hints.get(key))]
    return items


def do_inspect(ctx, args):
    cap = min(CAP, max(256, args.max_chars))
    offset = decode_cursor(args.cursor)
    offset = args.offset if offset is None else offset
    w = ctx.work_dir
    if args.state:
        state = ctx.state_mgr.load() if ctx.state_mgr.exists() else {"status": "uninitialized"}
        bounded_print(state)
        return 0
    if args.contract:
        notes = []
        schema = contract(obj(ctx.load_case()).get("output_contract"), notes)
        bounded_print({"output_contract": schema, "notes": notes})
        return 0
    if args.task or args.case:
        both = args.task and args.case
        parts = []
        for flag, path in (("--task", ctx.task_path), ("--case", ctx.case_path)):
            if not getattr(args, flag.lstrip("-")):
                continue
            sub_cap = cap // 2 if both else cap
            if not path or not path.is_file():
                if flag == "--task":
                    parts.append(compact_json({"task_present": False, "note": "task.md not found in $I; inspect --case instead."}))
                    continue
                bounded_print({"error": "case.json not found"})
                return 2
            page = paginate_items(
                path.read_text(encoding="utf8", errors="replace").splitlines(),
                offset=offset, limit=args.limit, max_chars=sub_cap,
                cmd_prefix=f'{ENTRY} inspect --work "$W" {flag}',
            )
            parts.append(page["rendered"])
        print("\n".join(parts))
        return 0
    cols = [c.strip() for c in (getattr(args, "cols", "") or "").split(",") if c.strip()]
    focus = (getattr(args, "focus", "") or "").strip().lower()

    def _project_obj(data):
        if not cols or not isinstance(data, dict):
            return data
        picked = {k: data[k] for k in cols if k in data}
        return picked if picked else data

    if args.summary or args.assets or args.skeleton_hints or args.plan_skeleton or args.payload_skeleton:
        if args.summary:
            raw_items, flag = summary_items(ctx), "--summary"
        elif args.assets:
            inv = load(w / INV)
            raw_items = [compact_json(_project_obj(a)) for a in inv["assets"]]
            flag = "--assets"
        elif args.plan_skeleton:
            sk_path = w / "run_plan_skeleton.json"
            if not sk_path.is_file():
                bounded_print({"ready": False, "status": "not_ready",
                               "message": "run_plan_skeleton.json not generated yet; run inventory first.",
                               "next_cmd": next_hint("inventory")})
                return 0
            from common import strip_guide_keys
            sk = _project_obj(strip_guide_keys(load(sk_path)))
            raw_items = [compact_json(sk)]
            flag = "--plan-skeleton"
        elif args.payload_skeleton:
            pk_path = w / "verification_payload_skeleton.json"
            if not pk_path.is_file():
                bounded_print({"ready": False, "status": "not_ready",
                               "message": "verification_payload_skeleton.json not generated yet; run plan and execute first.",
                               "next_cmd": next_hint("plan", '--plan "$W/run_plan.json"')})
                return 0
            from common import strip_guide_keys
            pk = _project_obj(strip_guide_keys(load(pk_path)))
            raw_items = [compact_json(pk)]
            flag = "--payload-skeleton"
        else:
            raw_items, flag = hint_items(ctx), "--skeleton-hints"
        items = []
        for it in raw_items:
            if cols and args.skeleton_hints:
                try:
                    d = json.loads(it)
                    if isinstance(d, dict):
                        d2 = _project_obj(d)
                        if any(k in d for k in cols):
                            it = compact_json(d2)
                        else:
                            continue
                except Exception:
                    pass
            elif cols and args.summary:
                try:
                    d = json.loads(it)
                    if isinstance(d, dict):
                        it = compact_json(_project_obj(d))
                except Exception:
                    pass
            if focus and focus not in str(it).lower():
                continue
            items.append(it)
        if focus and not items:
            items = []
        page = paginate_items(
            items, offset=offset, limit=max(args.limit, 50) if (args.summary or args.skeleton_hints) else args.limit,
            max_chars=cap, cmd_prefix=f'{ENTRY} inspect --work "$W" {flag}',
        )
        print(page["rendered"])
        return 0
    flags = []
    for key in ("params", "missing", "tables", "include-references"):
        if getattr(args, key.replace("-", "_")):
            flags.append("--" + key)
    if args.paper:
        flags.append("--paper")
        if isinstance(args.paper, str) and args.paper != "__ALL__":
            flags.append(args.paper)
    if args.code:
        flags += ["--code", args.code]
    if args.paper_search:
        flags += ["--paper-search", args.paper_search]
    if args.paper_regex:
        flags += ["--paper-regex", args.paper_regex]
    flags += ["--offset", str(offset), "--limit", str(args.limit), "--max-chars", str(cap)]
    proc = call("inspect_repro", w, *flags)
    if proc.returncode:
        sys.stderr.write((proc.stderr or proc.stdout)[-400:])
        return proc.returncode
    out_txt = proc.stdout
    if cols or focus:
        try:
            data = json.loads(out_txt)
            if isinstance(data, dict):
                for list_k, list_v in list(data.items()):
                    if isinstance(list_v, list):
                        filtered = []
                        for item in list_v:
                            if focus and focus not in json.dumps(item, ensure_ascii=False).lower():
                                continue
                            if cols and isinstance(item, dict):
                                item = _project_obj(item)
                            filtered.append(item)
                        data[list_k] = filtered
                out_txt = compact_json(data) + "\n"
        except Exception:
            if focus:
                lines = [ln for ln in out_txt.splitlines() if focus in ln.lower()]
                out_txt = ("\n".join(lines) + "\n") if lines else ""
    sys.stdout.write(truncate_text_bounded(out_txt, cap))
    return 0


def build_cli():
    p = argparse.ArgumentParser(description="Numerical paper validation single-entry runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, need_io=False, case_flag=True):
        sp.add_argument("--work", type=Path, required=True)
        sp.add_argument("--input", type=Path, required=need_io)
        sp.add_argument("--output", type=Path, required=need_io)
        if case_flag:
            sp.add_argument("--case", type=Path)
        sp.add_argument("--stdlib-only", action="store_true")

    common(sub.add_parser("bootstrap"), need_io=True)
    common(sub.add_parser("inventory"))
    ins = sub.add_parser("inspect")
    common(ins, case_flag=False)
    for key in ("summary", "task", "case", "assets", "params", "missing", "tables",
                "code-view", "contract", "state", "skeleton-hints", "plan-skeleton",
                "payload-skeleton", "include-references"):
        if key == "code-view":
            continue
        ins.add_argument("--" + key, action="store_true")
    ins.add_argument("--paper", nargs="?", const="__ALL__", default=None)
    ins.add_argument("--paper-search")
    ins.add_argument("--paper-regex")
    ins.add_argument("--code")
    ins.add_argument("--cursor")
    ins.add_argument("--cols", "--col", dest="cols", default="")
    ins.add_argument("--focus", default="")
    ins.add_argument("--offset", type=int, default=0)
    ins.add_argument("--limit", type=int, default=20)
    ins.add_argument("--max-chars", type=int, default=CAP)
    pl = sub.add_parser("plan")
    common(pl)
    pl.add_argument("--emit-skeleton", action="store_true")
    pl.add_argument("--plan", type=Path)
    pl.add_argument("--reuse-plan", type=Path)
    ex = sub.add_parser("execute")
    common(ex)
    ex.add_argument("--timeout", type=float, default=45)
    ex.add_argument("--resume-from")
    ex.add_argument("--rollback-to")
    rc = sub.add_parser("reconcile")
    common(rc)
    rc.add_argument("--payload", type=Path)
    rc.add_argument("--scaffold-draft", action="store_true")
    cm = sub.add_parser("compile")
    common(cm)
    cm.add_argument("--draft-report", type=Path)
    cm.add_argument("--projection")
    common(sub.add_parser("audit"))
    common(sub.add_parser("status"))
    rb = sub.add_parser("rollback")
    common(rb, case_flag=False)
    rb.add_argument("--rollback-to", "--to", dest="rollback_to", required=True)
    ra = sub.add_parser("run-auto")
    common(ra)
    ra.add_argument("--resume-from")
    ra.add_argument("--rollback-to")
    ra.add_argument("--plan", type=Path)
    ra.add_argument("--payload", type=Path)
    ra.add_argument("--timeout", type=float, default=45)
    return p


def resolve_ctx(args):
    w = args.work.resolve()
    mgr = StateManager(w)
    saved = mgr.load() if mgr.exists() else {}
    paths = saved.get("paths") or {}
    in_raw = getattr(args, "input", None) or paths.get("input")
    out_raw = getattr(args, "output", None) or paths.get("output")
    if not in_raw or not out_raw:
        raise ValueError("--input/--output required before state.json exists")
    i, o = Path(in_raw).resolve(), Path(out_raw).resolve()
    separate(i, w, o)
    case_arg = getattr(args, "case", None)
    case_path = Path(case_arg).resolve() if isinstance(case_arg, (str, Path)) else i / "case.json"
    task_path = i / "task.md" if (i / "task.md").is_file() else None
    w.mkdir(parents=True, exist_ok=True)
    mgr.init_or_load(skill_dir=ROOT, input_dir=i, output_dir=o,
                     case_id=obj(load(case_path) if case_path.is_file() else {}).get("case_id"))
    return PipelineContext(
        skill_dir=ROOT, input_dir=i, work_dir=w, output_dir=o,
        case_path=case_path, task_path=task_path, state_mgr=mgr,
        entry_cmd=str(SCRIPTS / "runner.py"),
    )


def _runtime_summary(ctx):
    w, o = ctx.work_dir, ctx.output_dir
    state = ctx.state_mgr.load()
    diag = load(w / "partial_diagnostics.json") if (w / "partial_diagnostics.json").is_file() else {}
    gate = load(w / "gate_report.json") if (w / "gate_report.json").is_file() else {}
    res_path = o / "result.json"
    res_obj = load(res_path) if res_path.is_file() else {}
    brief_path = o / "final_reply_brief.md"
    brief_text = brief_path.read_text(encoding="utf-8", errors="replace") if brief_path.is_file() else ""
    from harness_core.bounded_io import estimate_tokens
    gates_map = obj(gate.get("gates"))
    jsonl_files = sorted(str(p.relative_to(o)) for p in o.rglob("*.jsonl")) if o.is_dir() else []
    return {
        "case_id": state.get("case_id"),
        "status": state.get("status"),
        "result_status": res_obj.get("status") or gate.get("status") or diag.get("status"),
        "current_step": state.get("current_step"),
        "completed_steps": state.get("completed_steps"),
        "failed_step": state.get("failed_step"),
        "blocking_issues": state.get("blocking_issues", [])[:10],
        "resume_from_hint": state.get("resume_from_hint"),
        "next_cmd": state.get("next_cmd"),
        "gate_status": gate.get("status"),
        "gates_passed": sum(1 for v in gates_map.values() if not v) if gates_map else 0,
        "total_gates": len(gates_map) or 8,
        "result_json_bytes": res_path.stat().st_size if res_path.is_file() else 0,
        "result_compacted": (o / "_index" / "result_full.json").is_file(),
        "jsonl_files": jsonl_files,
        "diagnostics_status": diag.get("status") or diag.get("internal_status"),
        "uncomputed_required_fields": diag.get("uncomputed_required_fields", []),
        "brief_tokens": estimate_tokens(brief_text) if brief_text else 0,
        "brief_preview": brief_text[:1100],
    }


def dispatch(ctx, args):
    cmd = args.cmd
    w, mgr = ctx.work_dir, ctx.state_mgr
    acc = ErrorAccumulator(cmd)
    stdlib = getattr(args, "stdlib_only", False)
    if cmd == "bootstrap":
        ctx.output_dir.mkdir(parents=True, exist_ok=True)
        res = domain_bootstrap(ctx, acc)
        if acc.has_errors:
            return fail_step(ctx, "bootstrap", acc)
        mgr.record_step_ok("bootstrap", artifacts={"result": "result.json"},
                           next_cmd=next_hint("inventory"), case_id=ctx.load_case().get("case_id"))
        bounded_print({"step": "bootstrap", **res, "next_cmd": next_hint("inventory")})
        return 0
    if cmd == "inventory":
        res = domain_inventory(ctx, acc, stdlib=stdlib)
        if acc.has_errors:
            return fail_step(ctx, "inventory", acc)
        mgr.record_step_ok("inventory", artifacts={"inventory": INV},
                           next_cmd=next_hint("inspect", "--summary"))
        bounded_print({"step": "inventory", **res,
                       "next_cmd": next_hint("plan", "--emit-skeleton")})
        return 0
    if cmd == "inspect":
        return do_inspect(ctx, args)
    if cmd == "plan":
        if args.emit_skeleton:
            if not (w / "run_plan_skeleton.json").is_file() or not (w / "skeleton_hints.json").is_file():
                res = domain_inventory(ctx, acc, stdlib=stdlib)
                if acc.has_errors:
                    return fail_step(ctx, "plan", acc)
            bounded_print({
                "step": "plan_skeleton",
                "skeleton": "run_plan_skeleton.json",
                "skeleton_hints": "skeleton_hints.json",
                "notice": "核对骨架与 hints 后填写 run_plan.json（paper_value/引句/裁决字段），再 plan --plan。",
                "next_cmd": next_hint("plan", '--plan "$W/run_plan.json"'),
            })
            return 0
        plan_path = args.plan or args.reuse_plan or w / "run_plan.json"
        if not Path(plan_path).is_file():
            acc.add("PLAN_MISSING", f"plan file missing: {plan_path}", path="$",
                    fix_hint="Copy run_plan_skeleton.json to run_plan.json, fill verified fields, re-run.")
            return fail_step(ctx, "plan", acc)
        res = domain_plan_validate(ctx, Path(plan_path), acc)
        if acc.has_errors:
            return fail_step(ctx, "plan", acc)
        mgr.record_step_ok("plan", artifacts={"plan": "frozen_run_plan.json"},
                           next_cmd=next_hint("execute"))
        bounded_print({"step": "plan", **res, "next_cmd": next_hint("execute")})
        return 0
    if cmd == "rollback":
        target = normalize_step_name(args.rollback_to)
        rollback(ctx, target)
        bounded_print({"step": "rollback", "rolled_back_to": target, "next_cmd": next_hint(target)})
        return 0
    if cmd == "execute":
        if args.rollback_to:
            target = normalize_step_name(args.rollback_to)
            rollback(ctx, target)
            if STEPS.index(target) < STEPS.index("execute") and not args.resume_from:
                bounded_print({"step": "rollback", "rolled_back_to": target, "next_cmd": next_hint(target)})
                return 0
        res = domain_execute(ctx, acc, stdlib=stdlib, timeout=args.timeout)
        if acc.has_errors:
            return fail_step(ctx, "execute", acc)
        mgr.record_step_ok("execute", artifacts={"runs": "runs_summary.json"},
                           next_cmd=next_hint("reconcile", '--payload "$W/verification_payload.json"'))
        bounded_print({"step": "execute", **res,
                       "next_cmd": next_hint("reconcile", '--payload "$W/verification_payload.json"')})
        return 0
    if cmd == "reconcile":
        if args.scaffold_draft:
            from repro_inventory import write_draft_scaffold

            inv = load(w / INV)
            skeleton = load(w / "run_plan_skeleton.json")
            write_draft_scaffold(w, inv, skeleton)
            bounded_print({"step": "reconcile_scaffold", "draft_scaffold": "draft_scaffold.md",
                           "next_cmd": next_hint("reconcile", '--payload "$W/verification_payload.json"')})
            return 0
        payload_path = args.payload or w / "verification_payload.json"
        if not Path(payload_path).is_file():
            acc.add("PAYLOAD_MISSING", f"payload file missing: {payload_path}", path="$",
                    fix_hint="Fill verification_payload_skeleton.json (ack=true after review), save as verification_payload.json.")
            return fail_step(ctx, "reconcile", acc)
        res = domain_reconcile(ctx, Path(payload_path), acc)
        if acc.has_errors:
            return fail_step(ctx, "reconcile", acc)
        mgr.record_step_ok("reconcile", artifacts={"diff": "diff_audit.json"},
                           next_cmd=next_hint("compile"))
        bounded_print({"step": "reconcile", **res, "next_cmd": next_hint("compile")})
        return 0
    if cmd == "compile":
        res = domain_compile(ctx, acc, draft=args.draft_report, projection=args.projection)
        if acc.has_errors:
            return fail_step(ctx, "compile", acc)
        mgr.record_step_ok("compile", artifacts={"candidate": "candidate.json"},
                           next_cmd=next_hint("audit"))
        bounded_print({"step": "compile", **res, "next_cmd": next_hint("audit")})
        return 0
    if cmd == "audit":
        res = domain_audit(ctx, acc)
        if acc.has_errors:
            return fail_step(ctx, "audit", acc)
        mgr.record_step_ok("audit", artifacts={"gate_report": "gate_report.json"},
                           next_cmd="", status="complete")
        bounded_print({"step": "audit", **res})
        return 0
    if cmd == "status":
        bounded_print(_runtime_summary(ctx))
        return 0
    if cmd == "run-auto":
        rb_target = normalize_step_name(args.rollback_to) if args.rollback_to else None
        if rb_target:
            rollback(ctx, rb_target)
        state = mgr.load()
        start = normalize_step_name(args.resume_from) if args.resume_from else rb_target
        if start is None:
            done = set(state.get("completed_steps") or [])
            start = next((s for s in STEPS if s not in done), "audit")
        start_idx = STEPS.index(start)
        stdlib_flag = ["--stdlib-only"] if stdlib else []

        def _run_sub(sub_argv):
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "runner.py"), *map(str, sub_argv)],
                capture_output=True, text=True,
            )
            if proc.returncode:
                sys.stdout.write(truncate_text_bounded(proc.stdout or proc.stderr, CAP))
                return proc.returncode
            return 0

        if start_idx <= STEPS.index("bootstrap"):
            rc = _run_sub(["bootstrap", "--work", w, "--input", ctx.input_dir, "--output", ctx.output_dir])
            if rc:
                return rc
        if start_idx <= STEPS.index("inventory"):
            rc = _run_sub(["inventory", "--work", w, *stdlib_flag])
            if rc:
                return rc
        if start_idx <= STEPS.index("plan"):
            plan_path = Path(args.plan) if args.plan else (w / "run_plan.json")
            if not plan_path.is_file():
                from repro_inventory import auto_prepare_run_plan
                plan_path = auto_prepare_run_plan(w, input_dir=ctx.input_dir, case_path=ctx.case_path, task_path=ctx.task_path)
            rc = _run_sub(["plan", "--work", w, "--plan", plan_path])
            if rc:
                return rc
        if start_idx <= STEPS.index("execute"):
            rc = _run_sub(["execute", "--work", w, "--timeout", args.timeout, *stdlib_flag])
            if rc:
                return rc
        if start_idx <= STEPS.index("reconcile"):
            payload_path = Path(args.payload) if args.payload else (w / "verification_payload.json")
            if not payload_path.is_file():
                from method_runner import auto_prepare_verification_payload
                payload_path = auto_prepare_verification_payload(w)
            rc = _run_sub(["reconcile", "--work", w, "--payload", payload_path])
            if rc:
                return rc
        if start_idx <= STEPS.index("compile"):
            rc = _run_sub(["compile", "--work", w])
            if rc:
                return rc
        if start_idx <= STEPS.index("audit"):
            rc = _run_sub(["audit", "--work", w])
            if rc:
                return rc
        summary_out = _runtime_summary(ctx)
        bounded_print({"step": "run-auto", **summary_out})
        return 0
    acc.add("UNKNOWN_CMD", cmd, path="$", fix_hint="Use a supported subcommand.")
    return fail_step(ctx, cmd, acc)


def main():
    args = build_cli().parse_args()
    try:
        ctx = resolve_ctx(args)
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)[:CAP])
        return 2
    try:
        return dispatch(ctx, args)
    except SystemExit:
        raise
    except Exception as exc:
        acc = ErrorAccumulator(args.cmd)
        acc.add("RUNTIME_ERROR", f"{type(exc).__name__}: {str(exc)[:300]}", path="$",
                fix_hint="Inspect $W/state.json and partial_diagnostics.json.")
        return fail_step(ctx, args.cmd, acc)


if __name__ == "__main__":
    sys.exit(main())
