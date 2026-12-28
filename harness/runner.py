"""Run gates and stages, record them in the checkpoint (sections 2 and 3).

Placeholders in a gate ``run``: ``{violations}`` (path the gate writes violation JSON to), ``{design}``, ``{stage}``,
``{gate}`` and framework variables from ``--var NAME=VALUE`` or ``HARNESS_VAR_NAME`` (e.g. bdgen's ``{bdgen}``).
Any other ``{...}`` is left as written.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from .checkpoint import atomic_write_json, compute_status, fingerprint, hdir, now, stage_inputs, stage_reached
from .checkpoint import hash_globs
from .tools import run_tool
from .violation import load_violations, make_violation, normalize


def env_vars(cli_vars=()) -> dict:
    out = {k[len("HARNESS_VAR_"):].lower(): v for k, v in os.environ.items() if k.startswith("HARNESS_VAR_")}
    for item in cli_vars or ():
        k, sep, v = item.partition("=")
        if not sep:
            from . import HarnessError
            raise HarnessError(f"--var {item!r}: expected NAME=VALUE")
        out[k] = v
    return out


def substitute(cmd: str, mapping: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(mapping.get(m.group(1), m.group(0))), cmd)


def shell_quote(v) -> str:
    s = str(v)
    return subprocess.list2cmdline([s]) if sys.platform == "win32" else shlex.quote(s)


def qpath(p) -> str:
    """A harness-supplied path for a shell command: quoted only when it holds whitespace."""
    return shell_quote(p) if re.search(r"\s", str(p)) else str(p)


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")[:60] or "gate"


def run_gate(design, gate, *, vars=None, quick=False):
    """Run one gate. Returns (gate record, violations)."""
    design = Path(design)
    vfile = hdir(design) / "violations" / f"{slug(gate.stage)}.{slug(gate.name)}.json"
    rel = vfile.relative_to(design).as_posix()
    rec = {"name": gate.name, "status": "skip", "exit": None, "seconds": 0.0, "violations": 0,
           "violations_file": rel}
    if quick and gate.heavy:
        return rec, []
    vfile.parent.mkdir(parents=True, exist_ok=True)
    vfile.unlink(missing_ok=True)
    viols = []
    if gate.signoff:
        p = design / gate.signoff
        ok = p.is_file() and (not gate.contains or gate.contains in p.read_text(encoding="utf-8", errors="replace"))
        rec.update(status="pass" if ok else "fail", exit=0 if ok else 1)
        if not ok:
            why = f"missing {gate.signoff}" if not p.is_file() else f"{gate.signoff} does not contain {gate.contains!r}"
            viols.append(make_violation(f"{gate.stage}.signoff", why, stage=gate.stage, criterion=gate.name,
                                        location={"file": gate.signoff}))
    else:
        mapping = {**(vars or {}), "violations": qpath(vfile), "design": qpath(design), "stage": gate.stage,
                   "gate": gate.name}
        r = run_tool(substitute(gate.run, mapping), op_id=f"gate:{gate.stage}:{gate.name}",
                     idempotent=gate.idempotent, timeout=gate.timeout, transient_patterns=gate.transient_patterns,
                     retries=gate.retries, cwd=str(design), ops_log=hdir(design) / "ops.jsonl")
        rec.update(status="pass" if r.ok else "fail", exit=r.exit, seconds=r.seconds,
                   classification=r.classification, tail=r.tail())
        if vfile.exists():
            try:
                payload = json.loads(vfile.read_text(encoding="utf-8"))
                viols = normalize(payload, stage=gate.stage, criterion=gate.name, adapter=gate.adapter,
                                  design=design)
            except ValueError as e:
                viols = [make_violation("harness.bad-violations-file", f"{rel}: {e}", stage=gate.stage,
                                        criterion=gate.name, location={"file": rel})]
        if not r.ok and not any(v["severity"] == "error" for v in viols):
            viols.append(make_violation(f"{gate.stage}.gate-failed", f"exit {r.exit} ({r.classification}): "
                                        f"{r.tail(3)}", stage=gate.stage, criterion=gate.name))
    atomic_write_json(vfile, viols)
    rec["violations"] = len(viols)
    return rec, viols


def _tool_versions(design, stage) -> dict:
    out = {}
    for name, cmd in stage.tools.items():
        try:
            r = subprocess.run(cmd, shell=True, cwd=design, capture_output=True, text=True, timeout=30,
                               encoding="utf-8", errors="replace")
            out[name] = ((r.stdout or r.stderr).strip().splitlines() or ["?"])[0]
        except (OSError, subprocess.TimeoutExpired):
            out[name] = "unavailable"
    return out


def run_stage(design, graph, key, ck, *, vars=None, quick=False, gates=None):
    """Run every gate of ``key`` (or only those named in ``gates``), store the record in ``ck``.

    Returns (record, violations). A stage with no gates never passes; a stage with a skipped heavy gate is not-run.
    """
    design, s = Path(design), graph.stages[key]
    inputs = stage_inputs(design, s)
    rows, viols = [], []
    old = {g["name"]: g for g in (ck["stages"].get(key) or {}).get("gates", [])}
    for g in s.gates:
        if gates is not None and g.name not in gates and g.name in old:
            rows.append(old[g.name])
            viols += load_violations(design / old[g.name]["violations_file"])
            continue
        r, v = run_gate(design, g, vars=vars, quick=quick)
        rows.append(r)
        viols += v
    if not s.gates:
        status = "fail"
        viols.append(make_violation("harness.no-gates", f"stage {key!r} has no gates and can never pass", stage=key))
    elif any(r["status"] == "fail" for r in rows):
        status = "fail"
    elif any(r["status"] == "skip" for r in rows):
        status = "not-run"
    else:
        status = "pass"
    rec = {"status": status, "at": now(), "inputs": inputs, "outputs": hash_globs(design, s.outputs),
           "config": s.config_hash(),
           "upstream": {d: fingerprint(ck["stages"].get(d) or {}) for d in s.depends_on},
           "gates": rows, "tools": _tool_versions(design, s)}
    if status == "fail":
        rec["route_to"] = s.on_fail or key
    ck["stages"][key] = rec
    return rec, viols


def run_stages(design, graph, ck, *, target=None, mode="one", resume=False, vars=None, quick=False,
               save=None) -> dict:
    """Run stages. mode: ``one`` (target), ``next`` (first runnable not passed) or ``all`` (topological order).

    A stage runs only when every ``depends_on`` is passed; with ``resume`` a passed, fresh stage is skipped.
    Returns {"results": {stage: status or blocked/skipped}, "statuses": {...}, "stage_reached": ...}.
    """
    results = {}
    keys = [target] if mode == "one" else list(graph.order)
    for key in keys:
        st = compute_status(graph, ck, design)
        blocked = [d for d in graph.stages[key].depends_on if st[d] != "pass"]
        if mode == "next" and (st[key] == "pass" or blocked):
            continue
        if resume and st[key] == "pass":
            results[key] = "skipped (pass, unchanged)"
            continue
        if blocked:
            results[key] = f"blocked by {', '.join(blocked)}"
            continue
        rec, _ = run_stage(design, graph, key, ck, vars=vars, quick=quick)
        results[key] = rec["status"]
        if save:
            save()
        if mode == "next":
            break
    st = compute_status(graph, ck, design)
    ck["stage_reached"] = stage_reached(graph, st)
    if save:
        save()
    return {"results": results, "statuses": st, "stage_reached": ck["stage_reached"]}
