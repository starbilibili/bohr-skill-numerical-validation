import ast
import csv
import io
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

from common import (
    ENV,
    INV,
    LOCK,
    PLAN,
    POL,
    RUN,
    TAX,
    TraceLogger,
    arr,
    bounded_print,
    decode_text,
    dump,
    hashfile,
    load,
    lock_errors,
    mkdir,
    mode,
    number,
    obj,
    page_items,
    parser,
    replay,
    rows,
    run_cli,
    safe,
    signature,
    unique,
    write,
    write_partial_diagnostics,
)
from param_and_env_auditor import per
from tool_runner import execute

# Installed before loading candidate code. Keep the interpreter's own import
# paths, but do not import modules from the writable output directory.
SUBPROCESS_GUARD = """
import os, sys
sys.dont_write_bytecode = True
sys.path[:] = [p for p in sys.path if p and os.path.isabs(p)]
work = os.getcwd()
snapshot = sys.argv.pop(1)
read_roots = tuple(os.path.realpath(p) for p in (
    work, snapshot, *sys.path, sys.prefix, sys.base_prefix,
    "/etc", "/sys", "/usr", "/lib", "/lib64", "/bin", "/opt",
    "/proc/cpuinfo", "/proc/meminfo", "/proc/stat", "/proc/self",
) if p != "/")
write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

def restrict_network():
    # When installed, libseccomp also covers native socket and process calls.
    try:
        import ctypes as c
        lib = c.CDLL("libseccomp.so.2")
    except (ImportError, OSError):
        return False
    lib.seccomp_init.restype = c.c_void_p
    ctx = c.c_void_p(lib.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not ctx:
        return False
    try:
        for name in (b"socket", b"connect", b"fork", b"vfork", b"execve", b"execveat", b"io_uring_setup"):
            nr = lib.seccomp_syscall_resolve_name(name)
            if nr == -1:
                if name in (b"socket", b"connect"):
                    return False
                continue
            if lib.seccomp_rule_add(ctx, 0x50001, nr, 0):  # SCMP_ACT_ERRNO(EPERM)
                return False
        return lib.seccomp_load(ctx) == 0
    finally:
        lib.seccomp_release(ctx)

if not restrict_network():
    print("Optional seccomp filter unavailable; using Python guards", file=sys.stderr)

def check_path(path, writing):
    if isinstance(path, int):
        return
    path = os.path.realpath(os.fsdecode(path))
    for root in ((work,) if writing else read_roots):
        if path == root or path.startswith(root + os.sep):
            return
    if not writing and path == os.devnull:
        return
    raise PermissionError("outside sandbox: " + path)

# The open audit event omits dir_fd. Never resolve a relative path against
# the working directory when the syscall would use a different directory.
original_open = os.open
def checked_open(path, flags, mode=0o777, *, dir_fd=None):
    if dir_fd is not None:
        raise PermissionError("directory descriptor denied")
    return original_open(path, flags, mode)

os.open = sys.modules[os.name].open = checked_open

def guard(event, args):
    if event == "open":
        check_path(args[0], args[2] & write_flags)
    elif event == "ctypes.dlopen" and args[0] and os.sep in os.fsdecode(args[0]):
        check_path(args[0], False)
    elif event in ("os.listdir", "os.scandir"):
        check_path(args[0] if args[0] is not None else work, False)
    elif event == "os.mkdir":
        if args[2] != -1:
            raise PermissionError("directory descriptor denied")
        check_path(args[0], True)
    elif event.startswith(("socket.", "urllib.", "subprocess.", "os.exec", "os.spawn",
                           "os.posix_spawn", "os.fork", "os.kill")) or event in {
        "os.system", "os.chdir", "os.chmod", "os.chown", "os.link", "os.symlink",
        "os.remove", "os.rmdir", "os.rename", "os.truncate", "os.utime", "os.setxattr",
        "os.removexattr", "resource.prlimit",
    }:
        raise PermissionError("sandbox denied " + event)

sys.addaudithook(guard)
"""

WRAPPER = """
import sys, random, json, runpy, os, resource
for key, target in ((resource.RLIMIT_FSIZE, 64*1024*1024), (resource.RLIMIT_NOFILE, 512)):
    hard = resource.getrlimit(key)[1]
    limit = target if hard == resource.RLIM_INFINITY else min(hard, target)
    resource.setrlimit(key, (limit, limit))
script,seed,entry,kwargs=sys.argv[1:5]
sys.argv=[script]+sys.argv[5:]
random.seed(int(seed))
if os.getenv('USE_NUMPY'):
    try:import numpy as np
    except ImportError:pass
    else:np.random.seed(int(seed))
sys.path.insert(0,os.path.dirname(script))
if entry:
    result=runpy.run_path(script)[entry](**json.loads(kwargs))
    with open('callable_output.json','w') as f:json.dump(result,f,allow_nan=False,default=lambda x:x.tolist())
else:runpy.run_path(script,run_name='__main__')
"""


def sandbox_safety_check(p):
    if p.suffix not in POL["extensions"]:
        raise ValueError("extension")
    tree = ast.parse(p.read_bytes())
    aliases = {}
    docs = set()
    call_args = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(n, clean=False) is not None:
                docs.add(n.body[0].value)
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for x in n.names:
                mod = (n.module or "") + "." + x.name if isinstance(n, ast.ImportFrom) else x.name
                if any(mod == k or mod.startswith(k + ".") for k in POL["deny_modules"]):
                    raise ValueError("denied import " + mod)
                if x.asname or isinstance(n, ast.ImportFrom):
                    aliases[x.asname or x.name] = mod
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            receiver, dot, member = ast.unparse(n.func).partition(".")
            f = (aliases.get(receiver, receiver) + dot + member).removeprefix("builtins.")
            if (not dot and receiver in POL["deny_calls"]) or any(
                f.startswith(k[:-1]) if k.endswith("*") else f == k for k in POL["deny_calls"]
            ):
                raise ValueError("denied call " + f)
            if f != "print":
                call_args.update(n.args)
                call_args.update(kw.value for kw in n.keywords)
        if (
            isinstance(n, ast.Constant)
            and n not in docs
            and isinstance(n.value, str)
            and (
                re.search(r"(^|/)\.\.(/|$)", n.value)
                or (n in call_args and re.search(r"https?://", n.value, re.I))
                or (n.value.startswith("/") and n.value.strip("/\\"))
            )
        ):
            raise ValueError("external path or URL")
    return True


def recompute_metrics(pred, truth=None):
    if not pred or not all(map(number, pred)):
        raise ValueError("bad predictions")
    out = dict(mean=statistics.fmean(pred), std=statistics.pstdev(pred))
    if truth is not None:
        if len(pred) != len(truth) or not all(map(number, truth)):
            raise ValueError("unaligned rows")
        e = [abs(x - y) for x, y in zip(pred, truth)]
        ss = math.fsum(x * x for x in e)
        mse = ss / len(e)
        norm = math.fsum(y * y for y in truth)
        var = statistics.pvariance(truth) * len(truth)
        out.update(
            mae=statistics.fmean(e),
            rmse=math.sqrt(mse),
            mse=mse,
            max_abs_err=max(e),
            accuracy=e.count(0) / len(e),
        )
        if norm:
            out["rel_l2_err"] = math.sqrt(ss / norm)
        if var:
            out["r2"] = 1 - ss / var
    return out


def field(data, key):
    if key:
        for k in key.split("."):
            data = data[int(k)] if isinstance(data, list) else data[k]
    return data


def read_data(p):
    s = decode_text(p.read_bytes())[0]
    if p.suffix in (".csv", ".tsv"):
        return list(csv.DictReader(io.StringIO(s), delimiter="\t" if p.suffix == ".tsv" else ","))
    return json.loads(s)


def column(data, key):
    vals = [r[key] for r in data] if isinstance(data, list) and key else field(data, key)
    return [float(v) for v in vals]


def parse_outputs(d, root, m, stdout):
    reported = {}
    computed = {}
    for ex in rows(m.get("output_extractors")) or [dict(path="stdout")]:
        path = ex.get("path") or "stdout"
        if path == "stdout":
            try:
                data = json.loads(stdout)
            except ValueError:
                data = {}
                for line in stdout.splitlines():
                    try:
                        data.update(obj(json.loads(line)))
                    except ValueError:
                        for k, v in re.findall(r"([\w.-]+)\s*[:=]\s*([-+eE\d.]+)", line):
                            try:
                                val = float(v)
                            except (ValueError, OverflowError):
                                continue
                            if math.isfinite(val):
                                data[k] = val
        else:
            data = read_data(safe(d, path))
            if isinstance(data, list):
                data = data[ex.get("row") or 0]
        for k, v in (obj(ex.get("fields")) or {k: k for k, v in obj(data).items() if number(v)}).items():
            x = float(field(data, v))
            if not number(x):
                raise ValueError("invalid metric")
            reported[k] = x
    specs = m.get("recompute_spec")
    for s in rows(specs) if isinstance(specs, list) else [specs] if obj(specs) else []:
        table = read_data(safe(d, s["path"]))
        y = read_data(safe(root, s["truth_path"])) if s.get("truth_path") else table
        pred = column(table, s.get("prediction"))
        truth = column(y, s["truth"]) if s.get("truth") else None
        if s.get("id_column"):
            key = s["id_column"]
            ids = [x[key] for x in table]
            if ids != [x[key] for x in y] or len(set(ids)) != len(ids):
                raise ValueError("row identity mismatch")
        values = recompute_metrics(pred, truth)
        for k, v in (obj(s.get("metrics")) or {k: k for k in values}).items():
            computed[k] = values[v]
    mismatch = {}
    for k in reported.keys() & computed.keys():
        delta = abs(reported[k] - computed[k])
        if delta > 1e-9 or delta > 1e-6 * abs(computed[k]):
            mismatch[k] = delta
    return dict(
        self_reported_metrics=reported,
        recomputed_metrics=computed,
        metrics={**reported, **computed},
        self_reported_vs_recomputed_mismatch=bool(mismatch),
        mismatch_details=mismatch,
    )


def invocation(m, plan, seed, input_dir="/input", work_dir="/work"):
    params = {
        p["name"]: per(p["actual_run_value"], m["method_id"])
        for p in plan["parameters"]
        if m["method_id"] in p["target_methods"]
    }

    def render(x, substitute=True):
        if isinstance(x, list):
            return [render(v, substitute) for v in x]
        if isinstance(x, dict):
            return {k: render(v, substitute) for k, v in x.items()}
        if not isinstance(x, str):
            return x
        if x == "{seed}":
            return seed
        if substitute:
            for k, v in params.items():
                tag = "{param:" + k + "}"
                if tag == x:
                    return render(v, False)
                x = x.replace(tag, str(v))
        if (
            any(".." in Path(part).parts or part.startswith("/") for part in x.split("="))
            or "\\" in x
            or "://" in x
        ):
            raise ValueError("unsafe argument")
        return x.replace("{input}", input_dir).replace("{sandbox}", work_dir).replace("{seed}", str(seed))

    return list(map(str, render(arr(m.get("args"))))), render(obj(m.get("kwargs")))


def probe_bwrap():
    binary = shutil.which("bwrap")
    if not binary:
        return [], "bwrap not found or not executable"
    cmd = [
        str(Path(binary).absolute()), "--unshare-all", "--die-with-parent", "--new-session",
        "--cap-drop", "ALL", "--dev", "/dev", "--tmpfs", "/tmp",
    ]
    for name in unique(["/usr", "/lib", "/lib64", "/bin", "/etc/alternatives",
                        "/etc/ld.so.cache", sys.prefix, sys.base_prefix]):
        if Path(name).exists() and name != "/":
            cmd += ["--ro-bind", name, name]
    # Probe the same namespace setup without any candidate files or writable binds.
    try:
        result = subprocess.run(
            [*cmd, "--", sys.executable, "-B", "-S", "-c", "pass"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=5, env=POL["env"],
        )
    except (FileNotFoundError, PermissionError) as exc:
        return [], "bwrap not executable: " + str(exc)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[:512]
        if re.search(r"namespace|userns|unshare|operation not permitted|permission denied", detail, re.I):
            return [], "bwrap namespace isolation denied: " + detail
        raise ValueError("bwrap probe failed: " + detail)
    return cmd, None


def fresh_directory(base, name):
    path = safe(base, name, False)
    if path.exists():
        path.rename(base / (name + "-old-" + str(time.time_ns())))
    path.mkdir(mode=0o700)
    return path


def readonly_snapshot(base, rid, files, hashes):
    snapshot = fresh_directory(base, rid + "_ro_input")
    for name, source in files.items():
        target = safe(snapshot, name, False)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o444)
        if hashfile(target) != hashes[name]:
            raise ValueError("snapshot drift")
    for path in snapshot.rglob("*"):
        if path.is_dir():
            path.chmod(0o555)
    snapshot.chmod(0o555)
    return str(snapshot.resolve())


def single(w, plan, inv, m, seed, timeout):
    mid = m["method_id"]
    rid = mid + "_" + str(seed)
    r = dict(
        method_id=mid,
        seed=seed,
        run_id=rid,
        run_status="sandbox_policy_blocked",
        metrics={},
        artifacts=[],
        advisory_issues=[],
        input_sha256={},
        replay_cmd=replay(),
    )
    root = Path(inv["input"])
    try:
        if not re.fullmatch("[a-zA-Z0-9_-]+", rid):
            raise ValueError("bad run id")
        item = next(
            x
            for x in inv["assets"]
            if x["asset_id"] == m["asset_id"] and x["kind"] == "candidate_method"
        )
        rel = item["path"]
        files = {}
        paths = [rel, *arr(m.get("inputs"))]
        for name in unique(paths):
            p = safe(root, name)
            asset = next(x for x in inv["assets"] if x["path"] == name)
            if hashfile(p) != asset["sha256"]:
                raise ValueError("input drift")
            if name == rel or p.suffix == ".py":
                sandbox_safety_check(p)
            elif asset["kind"] not in ("dataset_or_baseline_table", "paper_or_supplement"):
                raise ValueError("invalid input")
            files[name] = p
            r["input_sha256"][name] = asset["sha256"]
        cmd, reason = probe_bwrap()
        base = mkdir(safe(w, "sandbox", False))
        d = fresh_directory(base, rid)
        cwd = str(d.resolve())
        if reason:
            r["sandbox_backend"] = "subprocess_isolated"
            r["advisory_issues"].append(reason + "; using subprocess_isolated without namespaces")
            input_dir = readonly_snapshot(base, rid, files, r["input_sha256"])
            work_dir = cwd
            wrapper = [SUBPROCESS_GUARD + WRAPPER, input_dir]
        else:
            r["sandbox_backend"] = "bwrap"
            input_dir, work_dir = "/input", "/work"
            for name, source in files.items():
                cmd += ["--ro-bind", str(source), input_dir + "/" + name]
            cmd += ["--bind", cwd, work_dir, "--chdir", work_dir, "--"]
            wrapper = [WRAPPER]
        args, kw = invocation(m, plan, seed, input_dir, work_dir)
        entry = m["entrypoint"] if m["runner_mode"] == "python_callable" else ""
        cmd += [
            sys.executable,
            "-s",
            "-B",
            "-c",
            *wrapper,
            input_dir + "/" + rel,
            str(seed),
            entry,
            json.dumps(kw),
            *args,
        ]
        env = dict(POL["env"], PYTHONHASHSEED=str(seed), ALL_PROXY="http://127.0.0.1:0")
        env.update(HOME=work_dir, TMPDIR=work_dir)
        if not plan.get("stdlib_only") and os.environ.get("S8_STDLIB_ONLY") != "1":
            env["USE_NUMPY"] = "1"
        r["timeout"] = min(timeout, POL["max_timeout"], m.get("timeout") or timeout)
        r["environment"] = env
        r.update(execute(cmd, w, rid + "-" + str(time.time_ns()), r["timeout"], env, cwd))
        for p in sorted(d.rglob("*")):
            if p.is_symlink() or not (p.is_dir() or p.is_file()) or (p.is_file() and p.stat().st_nlink != 1):
                raise ValueError("unsafe artifact")
            mode(p, 0o755 if p.is_dir() else 0o644)
            if p.is_file():
                r["artifacts"].append(dict(path=str(p.relative_to(w)), sha256=hashfile(p)))
        r["run_status"] = "timeout" if r["returncode"] == 124 else "execution_failed"
        if r["returncode"] == 0:
            r.update(parse_outputs(d, root, m, (w / r["stdout"]).read_text(errors="replace")))
            if not r["metrics"]:
                raise ValueError("no metrics extracted")
            required = {
                t["metric_id"]
                for t in plan["tolerance_contract"]
                if mid in (t.get("target_methods") or [mid])
            }
            if required - r["metrics"].keys():
                raise ValueError("missing planned metric")
            r["run_status"] = "ok"
        elif not reason and "bwrap:" in (w / r["stderr"]).read_text(errors="replace"):
            r["run_status"] = "sandbox_policy_blocked"
    except Exception as e:
        r["error"] = str(e) or type(e).__name__
    return r


def aggregate(runs):
    out = {}
    for mid in sorted({r["method_id"] for r in runs}):
        rr = [r for r in runs if r["method_id"] == mid]
        stats = {}
        all_keys = sorted({k for r in rr for k in r.get("metrics") or {}})
        for k in all_keys:
            vals = [r["metrics"][k] for r in rr if k in (r.get("metrics") or {})]
            if not vals:
                continue
            producers = [r for r in rr if k in (r.get("metrics") or {})]
            stat = dict(
                mean=statistics.fmean(vals),
                std=statistics.pstdev(vals),
                min=min(vals),
                max=max(vals),
                n=len(vals),
                source="recomputed"
                if all(k in (r.get("recomputed_metrics") or {}) for r in producers)
                else "self_reported",
            )
            if len(vals) < len(rr):
                stat["partial_seeds_ok"] = len(vals)
                stat["total_seeds"] = len(rr)
                stat["failed_seeds"] = [
                    r["seed"] for r in rr if k not in (r.get("metrics") or {})
                ]
            stats[k] = stat
        out[mid] = stats
    return out


def build_verification_skeleton(plan, summary, inv, env):
    mids = [m["method_id"] for m in rows(plan.get("methods"))]
    comparisons = [
        dict(method_id=mid, metric_id=t["metric_id"], measured_value=None)
        for t in rows(plan.get("tolerance_contract"))
        for mid in sorted(arr(t.get("target_methods")) or mids)
    ]
    covers = [
        c["method_id"] + ":" + c["metric_id"]
        for c in comparisons
    ]
    categories = TAX["claims"]
    claims = [
        dict(
            claim_id=f"C{i + 1:02}",
            category=cat,
            text="",
            kind="",
            strength="",
            citations=[dict(anchor="", quote="")],
        )
        for i, cat in enumerate(categories)
    ]
    return dict(
        comparisons=comparisons,
        reproducibility_verdict=dict(
            overall_verdict="", method_verdicts={mid: "" for mid in mids}, summary=""
        ),
        attributions=[
            dict(
                attr_id="ATTR01",
                primary_category="",
                secondary_categories=[],
                evidence_refs=[],
                explanation="",
                covers=covers,
            )
        ],
        claims=claims,
        provenance_boundary_ack=False,
        uncertainty=[],
        contract_values={},
        _guide=dict(
            aggregates=summary.get("aggregates"),
            env_ids=[x["env_id"] for x in arr(env.get("env_comparison"))],
            param_ids=[x["param_id"] for x in arr(env.get("param_alignment"))],
            asset_ids=[x["asset_id"] for x in arr(inv.get("assets"))],
            missing_ids=[x["item_id"] for x in arr(inv.get("missing_declared_items"))],
            runs_anchors=[
                "runs:" + mid + ":" + k
                for mid, g in obj(summary.get("aggregates")).items()
                for k in g
            ],
            notice="measured_value 取 aggregates 均值乘单位因子；严禁 TODO/TBD/占位符；失败运行不得填零。",
        ),
    )


def main(a):
    w = a.work
    errors = lock_errors(w)
    if errors:
        write_partial_diagnostics(
            w,
            dict(
                case_id="unknown",
                stage="method_run",
                internal_status="partial",
                blocking_issues=errors,
                advisory_issues=[],
                next_actions=["重跑 param_and_env_auditor.py 恢复参数锁后重试"],
                timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
        bounded_print(dict(status="blocked", blocking_issues=errors), getattr(a, "max_chars", 3500))
        return 2
    inv = load(w / INV)
    plan = load(w / PLAN)
    results = []
    for m in plan["methods"]:
        for seed in m.get("seeds") or [0]:
            r = single(w, plan, inv, m, seed, a.timeout)
            results.append(r)
            TraceLogger(w).log("method_sandbox_run", **r, sha256=signature(r), status=r["run_status"])
            if r["run_status"] != "ok":
                errors.append(r["run_id"] + " " + r["run_status"])
    summary = dict(
        runs=results,
        aggregates=aggregate(results),
        advisory_issues=unique(note for r in results for note in r["advisory_issues"]),
        blocking_issues=errors,
        **{k: v for k, v in load(w / LOCK).items() if k.endswith("sha256")},
    )
    write(w / RUN, summary)
    env = load(w / ENV)
    skeleton_path = w / "verification_payload_skeleton.json"
    write(skeleton_path, build_verification_skeleton(plan, summary, inv, env))
    if errors:
        write_partial_diagnostics(
            w,
            dict(
                case_id=inv.get("case_id") or "unknown",
                stage="method_run",
                internal_status="partial",
                blocking_issues=errors,
                advisory_issues=summary["advisory_issues"],
                next_actions=["检查失败运行的 stderr/returncode/seed，修复后重跑 method_runner.py"],
                failed_runs=[
                    dict(run_id=r["run_id"], run_status=r["run_status"],
                         returncode=r.get("returncode"), stderr=r.get("stderr"), error=r.get("error"))
                    for r in results if r["run_status"] != "ok"
                ],
                timestamp_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
    TraceLogger(w).log("method_runner", input_sha256=hashfile(w / PLAN), sha256=hashfile(w / RUN))
    runs_slice, next_offset, has_more, truncated = page_items(
        [
            {k: r.get(k) for k in ("run_id", "method_id", "seed", "run_status", "returncode", "metrics", "sandbox_backend")}
            for r in results
        ],
        getattr(a, "offset", 0),
        getattr(a, "limit", 20),
        getattr(a, "max_chars", 3500),
    )
    bounded_print(
        dict(
            status="blocked" if errors else "ok",
            aggregates=summary["aggregates"],
            runs_slice=runs_slice,
            offset=getattr(a, "offset", 0),
            next_offset=next_offset,
            has_more=has_more,
            blocking_issues=errors,
            advisory_issues=summary["advisory_issues"],
            skeleton_path=str(skeleton_path),
        ),
        getattr(a, "max_chars", 3500),
        trim_list_keys=("runs_slice", "advisory_issues"),
    )
    return 2 if errors else 0


if __name__ == "__main__":
    p = parser()
    p.add_argument("--timeout", type=float, default=POL["default_timeout"])
    p.add_argument("--summary", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--emit-skeleton", action="store_true")
    sys.exit(run_cli(main, p.parse_args()))
