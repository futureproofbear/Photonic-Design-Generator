"""Regression suite: ``regress/cases/<case-id>/case.toml`` (section 6).

A case runs from its own directory. ``expect_violations`` ids are looked up in the violation JSON the case wrote to
``{violations}`` when its ``run`` uses that placeholder, otherwise in the command's output text.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

from . import HarnessError
from .checkpoint import hdir
from .graph import _check
from .runner import qpath, substitute
from .tools import run_tool
from .violation import normalize

CASE = {"id": str, "origin": str, "description": str, "run": str, "expect_exit": int, "expect_violations": list,
        "status": str, "reason": str, "timeout": (int, float)}


def load_case(d: Path) -> dict:
    p = d / "case.toml"
    try:
        c = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise HarnessError(f"{p}: {e}") from None
    _check(c, CASE, str(p))
    for k in ("id", "origin", "run"):
        if not c.get(k):
            raise HarnessError(f"{p}: {k} is required")
    if c["id"] != d.name:
        raise HarnessError(f"{p}: id {c['id']!r} does not match the folder name {d.name!r}")
    c.setdefault("status", "active")
    if c["status"] not in ("active", "expected-fail"):
        raise HarnessError(f"{p}: status must be active or expected-fail")
    if c["status"] == "expected-fail" and not c.get("reason"):
        raise HarnessError(f"{p}: an expected-fail case must say why in reason")
    return c


def run_case(design: Path, d: Path, c: dict, vars=None) -> dict:
    vfile = hdir(design) / "regress" / f"{c['id']}.violations.json"
    vfile.parent.mkdir(parents=True, exist_ok=True)
    vfile.unlink(missing_ok=True)
    uses_file = "{violations}" in c["run"]
    mapping = {**(vars or {}), "violations": qpath(vfile), "design": qpath(design), "case": qpath(d)}
    cmd = substitute(c["run"], mapping)
    r = run_tool(cmd, op_id=f"regress:{c['id']}", idempotent=True, timeout=c.get("timeout", 600), retries=0,
                 cwd=str(d), ops_log=hdir(design) / "ops.jsonl")
    why = []
    want_exit = c.get("expect_exit", 0)
    if r.exit != want_exit:
        why.append(f"exit {r.exit}, expected {want_exit}")
    if c.get("expect_violations"):
        if uses_file:
            try:
                found = {v["id"] for v in normalize(json.loads(vfile.read_text(encoding="utf-8")))}
            except (OSError, ValueError):
                found = set()
            missing = [i for i in c["expect_violations"] if i not in found]
        else:
            text = r.stdout + r.stderr
            missing = [i for i in c["expect_violations"] if i not in text]
        if missing:
            why.append(f"missing violation(s) {', '.join(missing)}")
    ok = not why
    if c["status"] == "active":
        result = "pass" if ok else "fail"
    else:
        result = "unexpected-pass" if ok else "expected-fail"
    return {"id": c["id"], "origin": c["origin"], "result": result, "seconds": r.seconds, "exit": r.exit,
            "why": "; ".join(why) or "as expected", "tail": "" if ok else r.tail()}


def run_regress(design, case=None, vars=None) -> dict:
    design = Path(design)
    root = design / "regress" / "cases"
    if not root.is_dir():
        raise HarnessError(f"no regression cases folder: {root}")
    dirs = sorted(d for d in root.iterdir() if (d / "case.toml").is_file())
    if case:
        dirs = [d for d in dirs if d.name == case]
        if not dirs:
            raise HarnessError(f"no case {case!r} in {root}")
    cases = [(d, load_case(d)) for d in dirs]
    results = [run_case(design, d, c, vars) for d, c in cases]
    totals = {k: sum(r["result"] == k for r in results) for k in ("pass", "fail", "expected-fail",
                                                                   "unexpected-pass")}
    totals["seconds"] = round(sum(r["seconds"] for r in results), 3)
    return {"cases": results, "totals": totals, "ok": totals["fail"] == 0 and totals["unexpected-pass"] == 0}
