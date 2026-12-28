"""Bounded repair loop with registered mechanical fixers (section 4).

Each round: run the stage's gates, pick fixes (``mechanical``, confidence >= C, a ``[[fixer]]`` for the action, not
tried before), apply them through ``run_tool`` (logged), then re-run. Stops on green, no progress (error count not
lower than the best for 2 rounds), budget, max rounds, no applicable fix, or a fixer that changed a file outside its
``touches``. Without green it writes ``.harness/blocker.md`` and ``.harness/blocker.json``.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .checkpoint import atomic_write_json, atomic_write_text, compute_status, hdir, now
from .runner import qpath, run_stage, shell_quote, substitute
from .tools import run_tool

SKIP_DIRS = {".harness", ".git", "__pycache__", ".pytest_cache", ".venv", "node_modules"}
ADVICE = {
    "no applicable fix": "No remaining violation has a mechanical fix with enough confidence and a registered "
                         "[[fixer]]. Resolve the remaining violations by hand, then run the stage again.",
    "no progress": "The fixes applied did not lower the error count. Check the tried fixes: the fix hint or the "
                   "fixer is probably wrong. Resolve by hand.",
    "budget": "Time budget spent. Re-run with a larger --budget-s, or resolve the remaining violations by hand.",
    "max-iter": "Round limit reached while still improving. Re-run with a larger --max-iter, or resolve by hand.",
    "touched outside": "A fixer changed files outside its fix's touches list. Review those files with version "
                       "control and revert what should not have changed; fix the fixer before running repair again.",
}


def _snapshot(design: Path) -> dict:
    out = {}
    for p in design.rglob("*"):
        rel = p.relative_to(design)
        if any(part in SKIP_DIRS for part in rel.parts) or not p.is_file():
            continue
        st = p.stat()
        out[rel.as_posix()] = (st.st_size, st.st_mtime_ns)
    return out


def _inside(design: Path, rel: str) -> bool:
    try:
        (design / rel).resolve().relative_to(design.resolve())
        return not Path(rel).is_absolute()
    except ValueError:
        return False


def pick_fixes(viols, fixers, min_confidence, tried_keys, design, vars=None) -> list:
    """[(violation, fix)] with at most one fix per violation and no fix applied before.

    A fixer placeholder is covered by the fix params or by a --var value (vars)."""
    plan, keys = [], set(tried_keys)
    for v in viols:
        for f in v.get("fix", []):
            key = (f.get("action"), json.dumps(f.get("params", {}), sort_keys=True))
            fx = fixers.get(f.get("action"))
            needed = set(re.findall(r"\{(\w+)\}", fx.run)) - {"design"} - set(vars or {}) if fx else set()
            if (f.get("mechanical") is True and f.get("confidence", 0) >= min_confidence and fx and key not in keys
                    and f.get("touches") and all(_inside(design, t) for t in f["touches"])
                    and needed <= set(f.get("params", {}))):
                plan.append((v, f))
                keys.add(key)
                break
    return plan


def repair(design, graph, ck, stage, *, max_iter=5, budget_s=1800, min_confidence=0.7, dry_run=False, vars=None,
           save=None) -> dict:
    design = Path(design)
    t0, rounds, history, tried, best, stall = time.monotonic(), 0, [], [], None, 0
    reverify_log, plan, reason = [], [], ""
    while True:
        rec, viols = run_stage(design, graph, stage, ck, vars=vars)
        if save:
            save()
        errors = [v for v in viols if v["severity"] == "error"]
        history.append(len(errors))
        if rec["status"] == "pass":
            reason = "green"
            break
        if best is None or len(errors) < best:
            best, stall = len(errors), 0
        else:
            stall += 1
        if stall >= 2:
            reason = "no progress"
            break
        if time.monotonic() - t0 >= budget_s:
            reason = "budget"
            break
        if rounds >= max_iter:
            reason = "max-iter"
            break
        plan = pick_fixes(viols, graph.fixers, min_confidence, [(t["action"], t["params_key"]) for t in tried],
                          design, vars=vars)
        if not plan:
            reason = "no applicable fix"
            break
        if dry_run:
            reason = "dry-run"
            break
        rounds += 1
        extra = set()
        for v, f in plan:
            left = budget_s - (time.monotonic() - t0)
            if left <= 0:
                break
            fx = graph.fixers[f["action"]]
            params = {k: shell_quote(x) for k, x in f["params"].items()}
            cmd = substitute(fx.run, {**(vars or {}), **params, "design": qpath(design)})
            before = _snapshot(design)
            r = run_tool(cmd, op_id=f"fix:{stage}:{rounds}:{f['action']}", idempotent=fx.idempotent,
                         timeout=min(fx.timeout, max(left, 1)), transient_patterns=fx.transient_patterns,
                         retries=fx.retries, cwd=str(design), ops_log=hdir(design) / "ops.jsonl")
            after = _snapshot(design)
            changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
            outside = [p for p in changed if p not in f["touches"]]
            tried.append({"round": rounds, "violation": v["id"], "action": f["action"], "params": f["params"],
                          "params_key": json.dumps(f["params"], sort_keys=True), "exit": r.exit,
                          "classification": r.classification, "changed": changed, "outside_touches": outside})
            extra |= set(v.get("reverify", [])) - {stage}
            if outside:
                reason = "touched outside"
                break
        if reason:
            break
        st = compute_status(graph, ck, design)
        for k in graph.order:
            if k in extra and all(st[d] == "pass" for d in graph.stages[k].depends_on):
                r2, _ = run_stage(design, graph, k, ck, vars=vars)
                reverify_log.append({"round": rounds, "stage": k, "status": r2["status"]})
    remaining = [] if reason == "green" else viols
    for t in tried:
        t.pop("params_key", None)
    out = {"stage": stage, "status": "green" if reason == "green" else ("dry-run" if dry_run else "blocked"),
           "reason": reason, "rounds": rounds, "error_history": history, "tried": tried, "reverify": reverify_log,
           "plan": [{"violation": v["id"], **f} for v, f in plan] if dry_run else [], "remaining": remaining}
    md, js = hdir(design) / "blocker.md", hdir(design) / "blocker.json"
    if reason == "green":
        md.unlink(missing_ok=True)
        js.unlink(missing_ok=True)
    elif not dry_run:
        _write_blocker(md, js, out, min_confidence)
    if save:
        save()
    return out


def _write_blocker(md, js, out, min_confidence):
    advice = ADVICE.get(out["reason"], "Resolve by hand.")
    atomic_write_json(js, {"schema": "harness.blocker/1", "at": now(), **out, "suggested_action": advice})
    lines = [f"# Blocker: stage {out['stage']}", "", f"- Stopped: {out['reason']} after {out['rounds']} round(s)",
             f"- Error count per run: {' -> '.join(map(str, out['error_history']))}",
             f"- Suggested human action: {advice}", "", "## Remaining violations", ""]
    for v in out["remaining"][:30]:
        loc = ", ".join(f"{k}={x}" for k, x in v.get("location", {}).items())
        lines.append(f"- {v['severity']} `{v['id']}`: {v['message']}" + (f" ({loc})" if loc else ""))
    lines += ["", f"## What was tried (min confidence {min_confidence})", ""]
    lines += [f"- round {t['round']}: {t['action']} {t['params']} for `{t['violation']}`: exit {t['exit']}, "
              f"changed {t['changed'] or 'nothing'}" + (f", OUTSIDE touches: {t['outside_touches']}"
                                                         if t["outside_touches"] else "")
              for t in out["tried"]] or ["- nothing applied"]
    atomic_write_text(md, "\n".join(lines) + "\n")
