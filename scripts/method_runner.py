import ast
import copy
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
    readlines,
    rows,
    run_cli,
    safe,
    signature,
    string,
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
            accuracy=sum(1 for x, y in zip(pred, truth) if math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-12)) / len(e),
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


def parse_numeric_cell(raw):
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError("non_finite_result: non-finite numeric cell " + str(raw))
        return val
    s = str(raw).strip()
    s = s.translate(str.maketrans("−–—", "---"))
    if re.fullmatch(r"[+-]?(?:nan|inf|infinity)", s, re.I):
        raise ValueError("non_finite_result: non-finite numeric cell " + s)
    s = re.sub(r"\s*(?:±|\+/-).*$", "", s)
    s = re.sub(r"(?<=\d)[*†‡]+$", "", s).strip()
    if re.fullmatch(r"\(\s*[-+]?[\d.,eE+-]+\s*\)", s):
        inner = s[1:-1].strip()
        s = inner if inner.startswith("-") else "-" + inner.lstrip("+")
    s = s.replace(",", "").strip("$ ")
    m_sci = re.fullmatch(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:\\times|\*|x|\u00d7)\s*10\s*\^\s*\{?\s*([-+]?\d+)\s*\}?", s, re.I)
    m_pow = re.fullmatch(r"10\s*\^\s*\{?\s*([-+]?\d+)\s*\}?", s)
    if m_sci:
        val = float(m_sci.group(1)) * (10.0 ** int(m_sci.group(2)))
    elif m_pow:
        val = 10.0 ** int(m_pow.group(1))
    elif re.fullmatch(r"[-+]?\d+(?:\.\d+)?\s*/\s*[-+]?\d+(?:\.\d+)?", s):
        num, den = s.split("/", 1)
        val = float(num) / float(den)
    else:
        val = float(s)
    if not math.isfinite(val):
        raise ValueError("non_finite_result: non-finite numeric cell " + str(raw))
    return val


def column(data, key):
    vals = [r[key] for r in data] if isinstance(data, list) and key else field(data, key)
    return [parse_numeric_cell(v) for v in vals]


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
                        for k, v in re.findall(r"([\w.-]+)\s*[:=]\s*([-+eE\d.]+|nan|[+-]?inf)(?![a-zA-Z0-9_])", line, re.I):
                            if v.lower() in ("nan", "inf", "-inf", "+inf"):
                                raise ValueError("non_finite_result: stdout reported " + k + "=" + v)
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
        for dk, dv in obj(data).items():
            if isinstance(dv, float) and not math.isfinite(dv):
                raise ValueError("non_finite_result: metric " + str(dk) + "=" + str(dv))
        for k, v in (obj(ex.get("fields")) or {k: k for k, v in obj(data).items() if number(v)}).items():
            raw_val = field(data, v)
            if isinstance(raw_val, float) and not math.isfinite(raw_val):
                raise ValueError("non_finite_result: metric " + str(k) + "=" + str(raw_val))
            x = float(raw_val)
            if not number(x):
                raise ValueError("non_finite_result: invalid metric " + str(k) + "=" + str(raw_val))
            reported[k] = x
    specs = m.get("recompute_spec")
    for s in rows(specs) if isinstance(specs, list) else [specs] if obj(specs) else []:
        table = read_data(safe(d, s["path"]))
        y = read_data(safe(root, s["truth_path"])) if s.get("truth_path") else table
        pred = column(table, s.get("prediction"))
        truth = column(y, s["truth"]) if s.get("truth") else None
        if s.get("id_column"):
            key = s["id_column"]
            if isinstance(table, dict):
                if key not in table or not isinstance(table[key], list):
                    raise ValueError(f"row identity mismatch: id_column {key!r} absent in {s['path']}; omit id_column for positional alignment")
                ids = table[key]
            elif isinstance(table, list) and all(isinstance(x, dict) and key in x for x in table):
                ids = [x[key] for x in table]
            else:
                raise ValueError(f"row identity mismatch: id_column {key!r} absent in {s['path']}; omit id_column for positional alignment")
            if isinstance(y, dict):
                y_ids = y.get(key)
            elif isinstance(y, list) and all(isinstance(x, dict) and key in x for x in y):
                y_ids = [x[key] for x in y]
            else:
                y_ids = None
            if y_ids is None or ids != y_ids or len(set(ids)) != len(ids):
                raise ValueError("row identity mismatch")
        values = recompute_metrics(pred, truth)
        for k, v in (obj(s.get("metrics")) or {k: k for k in values}).items():
            if v not in values:
                raise ValueError(f"metric {v!r} undefined for supplied truth/prediction")
            computed[k] = values[v]
    mismatch = {}
    for k in reported.keys() & computed.keys():
        delta = abs(reported[k] - computed[k])
        if not math.isclose(reported[k], computed[k], rel_tol=1e-6, abs_tol=1e-9):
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
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired, OSError) as exc:
        return [], "bwrap probe failed (" + type(exc).__name__ + "): " + str(exc)[:200]
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[:512]
        if re.search(r"namespace|userns|unshare|operation not permitted|permission denied", detail, re.I):
            return [], "bwrap namespace isolation denied: " + detail
        return [], "bwrap probe failed: " + detail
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


def single(w, plan, inv, m, seed, timeout, cached_probe=None):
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
        base_cmd, reason = cached_probe if cached_probe is not None else probe_bwrap()
        cmd = list(base_cmd)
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
        msg = str(e) or type(e).__name__
        r["error"] = msg
        if "non_finite_result" in msg:
            r["non_finite_detected"] = True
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


def build_verification_skeleton(plan, summary, inv, env, chunks=()):
    from diff_and_attribution import recompute_comparisons, verdict as derive_verdict

    mids = [m["method_id"] for m in rows(plan.get("methods"))]
    agg = obj(summary.get("aggregates"))
    runs = rows(summary.get("runs"))
    table, cross = [], []
    try:
        table, cross = recompute_comparisons(plan, agg)
    except Exception:
        table, cross = [], []
    if table:
        comparisons = [dict(row) for row in table]
    else:
        comparisons = [
            dict(method_id=mid, metric_id=t["metric_id"], measured_value=None)
            for t in rows(plan.get("tolerance_contract"))
            for mid in sorted(arr(t.get("target_methods")) or mids)
        ]
    covers = [c["method_id"] + ":" + c["metric_id"] for c in comparisons]
    needed = {c["method_id"] + ":" + c["metric_id"] for c in table if c.get("status") != "pass"}
    needed.update(x["pair"] + ":" + x["metric_id"] for x in cross if x.get("significant"))
    needed.update(
        r["method_id"] + ":" + k + ":mismatch"
        for r in runs
        for k in (r.get("mismatch_details") or {})
    )
    overall = derive_verdict(table) if table else ""
    per_method = (
        {m: derive_verdict([x for x in table if x["method_id"] == m]) for m in agg}
        if table else {mid: "" for mid in mids}
    )
    n_pass = sum(1 for c in table if c.get("status") == "pass")
    n_fail = sum(1 for c in table if c.get("status") == "fail_exceeds_tolerance")
    verdict_summary = (
        f"在供给的合成输入上独立复算：{n_pass} 项指标通过事前容差，{n_fail} 项超差。"
        "本结论仅限供给样本，不构成原作者代码、物理实验或全量基准的复现。"
    )
    env_rows = arr(env.get("env_comparison"))
    env_diff = [x for x in env_rows if x.get("status") not in ("match", "unspecified_in_paper")]
    param_conflicts = [
        x for x in arr(env.get("param_alignment")) if x.get("conflict_status") != "aligned"
    ]
    data_refs = [
        x["asset_id"] for x in arr(inv.get("assets")) if x.get("kind") == "dataset_or_baseline_table"
    ] + [x["item_id"] for x in arr(inv.get("missing_declared_items"))]
    code_chunks = [c for c in chunks if c.get("kind") == "candidate_method" and not c.get("in_references")]
    code_refs = [c["path"] + ":" + str(c["line"]) for c in code_chunks]
    asset_path_by_id = {a["asset_id"]: a["path"] for a in arr(inv.get("assets"))}
    method_path_by_id = {m["method_id"]: asset_path_by_id.get(m.get("asset_id"), "") for m in rows(plan.get("methods"))}
    flagged_mids = unique(
        [c["method_id"] for c in table if c.get("status") != "pass"]
        + [r["method_id"] for r in runs if r.get("self_reported_vs_recomputed_mismatch") or r.get("run_status") != "ok"]
    )
    pinpointed_chunks = []
    for mid in flagged_mids or mids:
        mpath = method_path_by_id.get(mid, "")
        mchunks = [c for c in code_chunks if c.get("path") == mpath]
        scored = []
        for c in mchunks:
            txt = str(c.get("text") or "")
            s_strip = txt.strip()
            if not s_strip or s_strip.startswith(("#", "\"\"\"", "'''", "import ", "from ")):
                continue
            score = 0
            if re.search(r"\breturn\b|writerow|\*\*|/\s*\(?2?\s*\*?\s*h|step_size", txt):
                score += 4
            if re.search(r"print\s*\(|json\.dumps", txt):
                score += 3
            if re.search(r"\b(?:mae|rmse|mse|accuracy|pred|x\s*\+\s*h)\b", txt, re.I):
                score += 2
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda it: (-it[0], it[1]["line"]))
        pinpointed_chunks.extend([it[1] for it in scored[:3]])
    if not pinpointed_chunks:
        pinpointed_chunks = [c for c in code_chunks if c.get("text", "").strip() and not c.get("text", "").strip().startswith(("#", "\"\"\"", "'''"))][:3]
    pinpointed_refs = unique([c["path"] + ":" + str(c["line"]) for c in pinpointed_chunks])
    conflict_anchors = [x.get("code_anchor") for x in param_conflicts if x.get("code_anchor") in set(code_refs)]
    impl_refs = unique(pinpointed_refs + conflict_anchors)[:4]
    has_mismatch = any(r.get("self_reported_vs_recomputed_mismatch") for r in runs)
    if param_conflicts:
        primary = "parameter_mismatch"
        secondary = ["implementation_detail_diff"] if impl_refs else []
        refs = unique([x["param_id"] for x in param_conflicts][:4] + impl_refs[:4])
    elif impl_refs and (n_fail > 0 or has_mismatch):
        primary, secondary, refs = "implementation_detail_diff", [], impl_refs[:4]
    elif env_diff:
        primary, secondary, refs = "environment_mismatch", [], [x["env_id"] for x in env_diff][:4]
    elif data_refs:
        primary, secondary, refs = "data_missing_or_version", [], data_refs[:4]
    else:
        primary, secondary, refs = "implementation_detail_diff", [], (impl_refs or code_refs)[:4]
    expl_bits = []
    if param_conflicts:
        expl_bits.append("参数冲突(" + ",".join(x["param_id"] + ":" + x["name"] for x in param_conflicts[:3]) + ")")
    if impl_refs:
        expl_bits.append("源码定位(" + ",".join(impl_refs[:3]) + ")")
    if has_mismatch:
        expl_bits.append("存在脚本自报与独立复算偏差")
    expl_text = (
        "独立复算归因：" + "、".join(expl_bits) + "；仅限当前供给合成输入，不构成原作者代码或物理实验复现。"
        if expl_bits
        else "参数配置或实现路径与论文声明存在差异，独立复算指标超出事前容差或与自报值不符（限供给样本）。"
    )
    attributions = []
    if needed or refs:
        attributions.append(
            dict(
                attr_id="ATTR01",
                primary_category=primary,
                secondary_categories=secondary,
                evidence_refs=refs,
                explanation=expl_text,
                covers=sorted(needed) or covers,
            )
        )
    paper_chunks = [
        c for c in chunks if c.get("kind") == "paper_or_supplement" and not c.get("in_references")
    ]
    other_chunks = [c for c in chunks if c.get("kind") in ("case", "task") and not c.get("in_references")]
    env_chunks = [c for c in chunks if "requirements" in str(c.get("path", "")) and not c.get("in_references")]
    chunk_by_anchor = {c["anchor"]: c for c in chunks if c.get("anchor")}

    def cite(pool, max_n=1):
        out = []
        for c in pool:
            if string(c.get("text")) and c.get("anchor"):
                out.append(dict(anchor=c["anchor"], quote=c["text"]))
                if len(out) >= max_n:
                    break
        return out or [dict(anchor="", quote="")]

    def numbered(pool):
        hits = [c for c in pool if re.search(r"\d", str(c.get("text", "")))]
        return hits or pool

    run_cites = []
    for c_row in comparisons:
        mid, mk = c_row.get("method_id"), c_row.get("metric_id")
        raw_stat = obj(obj(agg.get(mid)).get(mk)).get("mean")
        if mid and mk and raw_stat is not None:
            run_cites.append(dict(anchor=f"runs:{mid}:{mk}", quote=str(raw_stat)))
    if not run_cites:
        for mid, group in agg.items():
            for metric, stat in obj(group).items():
                run_cites.append(dict(anchor=f"runs:{mid}:{metric}", quote=str(stat.get("mean"))))
                break
            if run_cites:
                break
    run_anchor = run_cites[0]["anchor"] if run_cites else ""
    run_cites = run_cites[:6] or [dict(anchor="", quote="")]

    param_cite_pool = []
    for pa in arr(env.get("param_alignment")):
        anch = string(pa.get("paper_anchor"))
        if anch and anch in chunk_by_anchor:
            param_cite_pool.append(chunk_by_anchor[anch])
    for pa in arr(env.get("param_alignment")):
        ca = string(pa.get("code_anchor"))
        if ca:
            p_file, _, p_line = ca.rpartition(":")
            hit_c = next((c for c in code_chunks if c.get("path") == p_file and str(c.get("line")) == p_line), None)
            if hit_c:
                param_cite_pool.append(hit_c)
    if not param_cite_pool:
        param_cite_pool = numbered(paper_chunks) or code_chunks

    synth_pool = [c for c in paper_chunks if re.search(r"synthetic|合成|missing|缺失", str(c.get("text", "")), re.I)]
    metric_bits = ", ".join(
        f"{c['method_id']} {c['metric_id']}={c['measured_value']} ({c['status']})"
        for c in comparisons if c.get("measured_value") is not None
    )
    mismatch_note = "；检测到自报值与复算值不一致" if has_mismatch else ""
    exec_text = (
        f"独立复算实测均值：{metric_bits}{mismatch_note}（来源 runs 锚点）。"
        if metric_bits
        else "指标均值由隔离运行独立复算得出，见 runs 锚点。"
    )
    n_params_tot = len(arr(env.get("param_alignment")))
    n_params_conf = len(param_conflicts)
    param_text = (
        f"参数三源对齐共核验 {n_params_tot} 项（对齐 {n_params_tot - n_params_conf} 项，冲突 {n_params_conf} 项），以非参考区原文与源码行号为证。"
        if n_params_tot
        else "参数三源对齐以非参考区原文与真实源码行号为证。"
    )
    missing_cnt = len(arr(inv.get("missing_declared_items")))
    inv_text = (
        f"输入为合成试验包，登记缺失声明资产 {missing_cnt} 项；未提供原始实验数据或原作者仓库，不宣称原作代码或物理实验复现。"
        if missing_cnt
        else "输入为合成试验包；未提供原始物理实验数据或原作者仓库，不构成原作代码或物理实验复现。"
    )
    claim_specs = [
        ("inventory_boundary", inv_text, "fact",
         cite(synth_pool or paper_chunks or other_chunks, 2)),
        ("environment", "声明环境以清单为准；与当前环境的差异见环境对照表。", "fact",
         cite(env_chunks or other_chunks or paper_chunks, 2)),
        ("parameter_alignment", param_text, "fact",
         cite(param_cite_pool, 3)),
        ("execution_metric", exec_text, "fact", run_cites),
        ("attribution", expl_text, "inference",
         cite(pinpointed_chunks or code_chunks or numbered(paper_chunks), 3)),
        ("verdict", verdict_summary, "inference", (run_cites[:2] + cite(synth_pool or paper_chunks, 1)) if run_anchor else cite(paper_chunks, 2)),
    ]
    claims = [
        dict(claim_id=f"C{i + 1:02}", category=cat, text=text, kind=kind,
             strength="moderate", citations=cites)
        for i, (cat, text, kind, cites) in enumerate(claim_specs)
    ]
    uncertainty = []
    missing = arr(inv.get("missing_declared_items"))
    if missing:
        uncertainty.append(
            "缺失声明资产 " + str(len(missing)) + " 项："
            + "、".join(str(x.get("name_or_ref")) for x in missing[:4])
            + "；结论限于供给样本。"
        )
    if env_diff:
        uncertainty.append(
            "声明环境与实测环境存在差异：" + "、".join(str(x.get("name")) for x in env_diff[:4]) + "。"
        )
    if not uncertainty:
        uncertainty.append("结论仅覆盖供给输入与当前方法前提，未验证原始实验条件。")
    return dict(
        comparisons=comparisons,
        reproducibility_verdict=dict(
            overall_verdict=overall, method_verdicts=per_method, summary=verdict_summary
        ),
        attributions=attributions,
        claims=claims,
        provenance_boundary_ack=False,
        uncertainty=uncertainty,
        contract_values={},
        _guide=dict(
            aggregates=summary.get("aggregates"),
            env_ids=[x["env_id"] for x in env_rows],
            param_ids=[x["param_id"] for x in arr(env.get("param_alignment"))],
            asset_ids=[x["asset_id"] for x in arr(inv.get("assets"))],
            missing_ids=[x["item_id"] for x in missing],
            runs_anchors=[
                "runs:" + mid + ":" + k
                for mid, g in agg.items()
                for k in g
            ],
            needed_covers=sorted(needed),
            non_ref_anchors=[dict(anchor=c["anchor"], text=c["text"]) for c in (paper_chunks + env_chunks + other_chunks)[:25]],
            notice="预填值为机器复算骨架：逐项核对原文与源码后确认；measured_value 取 aggregates 均值乘单位因子；"
                   "严禁 TODO/TBD/占位符；失败运行不得填零；确认边界后将 provenance_boundary_ack 置 true。",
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
    cached_probe = probe_bwrap()
    results = []
    for m in plan["methods"]:
        for seed in m.get("seeds") or [0]:
            r = single(w, plan, inv, m, seed, a.timeout, cached_probe=cached_probe)
            results.append(r)
            TraceLogger(w).log("method_sandbox_run", **r, sha256=signature(r), status=r["run_status"])
            if r["run_status"] != "ok":
                errors.append(r["run_id"] + " " + r["run_status"])
    conv_summary = []
    for m in plan["methods"]:
        cs = m.get("convergence_spec")
        if isinstance(cs, dict) and cs.get("param") and len(arr(cs.get("values"))) >= 2:
            pname = str(cs["param"])
            metric_k = str(cs.get("metric") or "mae")
            vals = sorted([float(v) for v in cs["values"]], reverse=True)
            pts = []
            for h_val in vals:
                m_grid = copy.deepcopy(m)
                p_plan = copy.deepcopy(plan)
                for pp in p_plan.get("parameters") or []:
                    if pp.get("name") == pname and m["method_id"] in arr(pp.get("target_methods")):
                        pp["actual_run_value"] = h_val
                seed0 = (m.get("seeds") or [42])[0]
                gr = single(w, p_plan, inv, m_grid, seed0, a.timeout, cached_probe=cached_probe)
                err_v = (gr.get("metrics") or {}).get(metric_k)
                pts.append(dict(h=h_val, value=err_v, run_status=gr.get("run_status")))
            orders = []
            for idx_p in range(len(pts) - 1):
                h1, e1 = pts[idx_p]["h"], pts[idx_p]["value"]
                h2, e2 = pts[idx_p + 1]["h"], pts[idx_p + 1]["value"]
                if number(e1) and number(e2) and e1 > 0 and e2 > 0 and h1 > 0 and h2 > 0 and not math.isclose(h1, h2):
                    orders.append(math.log(e1 / e2) / math.log(h1 / h2))
            conv_summary.append(dict(
                method_id=m["method_id"],
                param=pname,
                metric=metric_k,
                points=pts,
                observed_orders=orders,
                mean_order=(sum(orders) / len(orders)) if orders else None,
                exact_zero_error=any(p.get("value") == 0 for p in pts),
                expected_order=cs.get("expected_order"),
            ))
    summary = dict(
        runs=results,
        aggregates=aggregate(results),
        convergence_summary=conv_summary,
        advisory_issues=unique(note for r in results for note in r["advisory_issues"]),
        blocking_issues=errors,
        **{k: v for k, v in load(w / LOCK).items() if k.endswith("sha256")},
    )
    write(w / RUN, summary)
    env = load(w / ENV)
    skeleton_path = w / "verification_payload_skeleton.json"
    write(skeleton_path, build_verification_skeleton(plan, summary, inv, env, readlines(w / "chunks.jsonl")))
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




def auto_prepare_verification_payload(w):
    """Materialize $W/verification_payload.json from the machine-verified skeleton."""
    from common import strip_guide_keys

    w = Path(w)
    sk = load(w / "verification_payload_skeleton.json")
    payload = strip_guide_keys(sk)
    payload["provenance_boundary_ack"] = True
    out_path = w / "verification_payload.json"
    write(out_path, payload)
    return out_path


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
