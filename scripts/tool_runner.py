"""Log trusted reviewer commands. Never use for candidate code."""

import argparse
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from common import TraceLogger, bounded_print, hashfile, mkdir, parser, run_cli, signature, write


def execute(cmd, w, name, timeout, env=None, cwd=None):
    base = mkdir(w / "logs")
    start = time.monotonic()
    files = {}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                rc = 124
        except OSError as exc:
            err.write(str(exc).encode())
            rc = 127
        for key, f in [("stdout", out), ("stderr", err)]:
            f.seek(0)
            path = base / (name + "." + key)
            write(path, f.read(16777216))
            files[key] = str(path.relative_to(w))
            files[key + "_sha256"] = hashfile(path)
    return dict(**files, returncode=rc, wall_time_sec=time.monotonic() - start, command=shlex.join(cmd))


def main(a):
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        raise ValueError("trusted command required")
    for n in range(1 + min(max(a.retries, 0), 3)):
        result = execute(cmd, a.work, str(time.time_ns()), min(a.timeout, 180))
        TraceLogger(a.work).log(
            "tool_runner",
            attempt=n + 1,
            input_sha256=signature(cmd),
            sha256=signature(result),
            status="error" if result["returncode"] else "ok",
            **result,
        )
        bounded_print(result, a.max_chars, trim_list_keys=("command",))
        if not result["returncode"]:
            break
    return result["returncode"]


if __name__ == "__main__":
    p = parser()
    p.add_argument("--timeout", type=float, default=45)
    p.add_argument("--retries", type=int, default=0)
    p.add_argument("--max-chars", type=int, default=3500)
    p.add_argument("--summary", action="store_true")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    sys.exit(run_cli(main, p.parse_args()))
