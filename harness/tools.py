"""Tool wrapper: log every attempt to ``.harness/ops.jsonl``, retry only transient failures (section 5)."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TRANSIENT = (
    r"licen[cs]e (server|checkout|error|unavailable|not available)", r"no licen[cs]es? available",
    r"connection (refused|reset|timed out|aborted)", r"network is unreachable", r"temporar(il)?y unavailable",
    r"temporary failure", r"could not resolve host", r"name resolution", r"service unavailable",
)


@dataclass
class ToolResult:
    op_id: str
    cmd: str
    exit: int | None        # None when the command timed out
    stdout: str
    stderr: str
    seconds: float
    classification: str     # ok | transient | logical
    attempts: int

    @property
    def ok(self) -> bool:
        return self.classification == "ok"

    def tail(self, n=6) -> str:
        return "\n".join((self.stdout + self.stderr).strip().splitlines()[-n:])


def classify(exit_code, output, timed_out, patterns=()) -> str:
    if timed_out:
        return "transient"
    if exit_code == 0:
        return "ok"
    for pat in tuple(patterns) + DEFAULT_TRANSIENT:
        if re.search(pat, output, re.IGNORECASE):
            return "transient"
    return "logical"


def _kill_tree(p):
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        p.kill()
    except OSError:
        pass


def _once(cmd, cwd, timeout, env):
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32" else \
        {"start_new_session": True}
    p = subprocess.Popen(cmd, shell=isinstance(cmd, str), cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                         errors="replace", **kw)
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return None, out or "", (err or "") + f"\n[harness] timed out after {timeout} s", True


def run_tool(cmd, *, op_id, idempotent, timeout, transient_patterns=(), check_before_retry=None, retries=2,
             cwd=None, ops_log=None, env=None, backoff_s=1.0) -> ToolResult:
    """Run ``cmd`` (str: through the shell; list: directly) and return a ToolResult.

    Retries up to ``retries`` times, only after a transient failure (timeout, a ``transient_patterns`` match or a
    built-in licence/network pattern). A non-idempotent op retries only if ``check_before_retry()`` returns True,
    meaning the side effect did NOT happen and a retry is safe. One JSON line per attempt goes to ``ops_log``
    (default ``<cwd>/.harness/ops.jsonl``).
    """
    log = Path(ops_log) if ops_log else Path(cwd or ".") / ".harness" / "ops.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    shown = cmd if isinstance(cmd, str) else subprocess.list2cmdline([str(c) for c in cmd])
    attempt, total = 0, 0.0
    while True:
        attempt += 1
        start, t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), time.monotonic()
        try:
            code, out, err, timed_out = _once(cmd, cwd, timeout, env)
        except OSError as e:
            code, out, err, timed_out = 127, "", f"[harness] cannot start: {e}", False
        secs = round(time.monotonic() - t0, 3)
        total += secs
        cls = classify(code, out + err, timed_out, transient_patterns)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"op_id": op_id, "cmd": shown, "attempt": attempt, "start": start, "seconds": secs,
                                "exit": code, "classification": cls}) + "\n")
        if cls != "transient" or attempt > retries:
            break
        if not idempotent and (check_before_retry is None or not check_before_retry()):
            break
        time.sleep(backoff_s * attempt)
    return ToolResult(op_id, shown, code, out, err, round(total, 3), cls, attempt)
