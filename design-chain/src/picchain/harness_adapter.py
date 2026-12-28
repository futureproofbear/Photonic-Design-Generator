"""The bridge between picchain and the shared ``harness`` runtime.

The harness (vendored at the repository root as ``harness/``, never edited here)
owns the stage graph, the checkpoint, the bounded repair loop and the regression
suite. It knows nothing about photonics. This module is the only place where
picchain's own results are translated into the harness's structured feedback,
``harness.violation/1``, and it is what the gates in a design's ``stages.toml``
call.

    python -m picchain.harness_adapter preflight DESIGN --violations OUT
    python -m picchain.harness_adapter tools     DESIGN --stages drc,fem --violations OUT
    python -m picchain.harness_adapter stage     DESIGN [--stages mode,grating] --violations OUT
    python -m picchain.harness_adapter convert   METRICS.json --design DESIGN [--stages ...] --violations OUT
    python -m picchain.harness_adapter set-field DESIGN --assign a.b=1;c.d=2 [--reason TEXT]

Exit codes follow the harness convention: 0 the gate passes, 1 a criterion is not
met, 2 a usage or environment problem (a missing binary, a timeout that survived
its retries, an invocation error).

Two kinds of finding are produced, and the distinction is the point of the module.

**Mechanical.** Where the remedy is a parameter change that needs no judgement,
the violation carries a fix with ``mechanical: true`` and the ``set-field`` action,
which the harness repair loop may apply through the ``[[fixer]]`` of the same name.
Every such fix is a *numerical adequacy* remedy (a sweep too narrow to reach the
quantity it measures, a staircase or a mesh that has not converged) or a change
inside a range the designer declared in ``fix_ranges.toml`` beside the design.
Nothing that changes what the device *is* is ever mechanical.

**Non-mechanical.** A target that is unmet, a rule deck that reports violations, a
cross-check that disagrees: each carries a suggested action and stays with a
person. In particular no fix ever moves a design toward a target by adjusting a
model correction, which is the failure recorded at LESSONS T025 and T026.

Numerical adequacy is graded more strictly here than by ``verify``. A run whose
grating sweep never reached half power reports its FWHM as ``nan`` and still
passes ``verify`` where no target names the FWHM; the gate fails it, because a
number that could not have been computed is not a result (T022, T023, T044).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = "harness.violation/1"
EXIT_PASS, EXIT_FAIL, EXIT_ENV = 0, 1, 2

#: Bounds within which a resolution-type field may be raised without judgement.
#: A design narrows or widens these, and declares bounds for any other field it
#: is willing to have changed mechanically, in ``fix_ranges.toml``.
DEFAULT_RANGES: dict[str, tuple[float, float]] = {
    "grating.span_GHz": (1.0, 20000.0),
    "grating.points": (101, 64001),
    "taper.n_slices": (4, 512),
    "fem.resolution_max_um": (0.05, 1.0),
    "fdtd.resolution": (8, 80),
}

#: Output that marks a failure of the WSL launcher rather than of the solver.
#: These are retried; anything else is a logical failure and is not.
WSL_TRANSIENT = (r"Wsl/Service/", r"WSL_E_(VM|SERVICE|TIMEOUT)",
                 r"remote procedure call failed")


# --------------------------------------------------------------------------
# the harness itself
# --------------------------------------------------------------------------

def import_harness():
    """The vendored harness package, or None.

    The harness is not a declared dependency of picchain. It sits at the root of
    the repository, three levels above this file in an editable install, and is
    placed on the path from there when it is not already importable. A copy of
    picchain installed without the repository runs without it: the tool calls
    then fall back to ``subprocess`` and nothing is logged.
    """
    try:
        import harness  # noqa: F401
        return harness
    except ImportError:
        pass
    root = Path(__file__).resolve().parents[3]
    if (root / "harness" / "__init__.py").is_file():
        sys.path.insert(0, str(root))
        try:
            import harness  # noqa: F401
            return harness
        except ImportError:
            sys.path.remove(str(root))
    return None


def run_external(cmd: list[str], *, op_id: str, timeout: float, ops_log: Path | None,
                 cwd: Path | None = None, idempotent: bool = True, retries: int = 1,
                 transient_patterns: Iterable[str] = ()) -> dict:
    """Run an external tool through ``harness.run_tool`` where the harness exists.

    Returns ``{exit, stdout, stderr, seconds, classification, attempts}``, where
    ``exit`` is None after a timeout and ``classification`` is ``ok``,
    ``transient`` (a timeout, a licence or network failure, a launcher failure)
    or ``logical``. Only transient failures are retried, and every attempt is
    one line in ``ops_log``.
    """
    h = import_harness()
    if h is not None:
        r = h.run_tool([str(c) for c in cmd], op_id=op_id, idempotent=idempotent, timeout=timeout,
                       transient_patterns=tuple(transient_patterns), retries=retries,
                       cwd=str(cwd) if cwd else None,
                       ops_log=str(ops_log) if ops_log else None)
        return {"exit": r.exit, "stdout": r.stdout, "stderr": r.stderr, "seconds": r.seconds,
                "classification": r.classification, "attempts": r.attempts}
    t0 = time.monotonic()
    try:
        p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, encoding="utf-8", errors="replace")
        code, out, err = p.returncode, p.stdout or "", p.stderr or ""
        cls = "ok" if code == 0 else "logical"
    except subprocess.TimeoutExpired as exc:
        code, out, err, cls = None, "", f"timed out after {timeout} s: {exc}", "transient"
    except OSError as exc:
        code, out, err, cls = 127, "", f"cannot start: {exc}", "logical"
    return {"exit": code, "stdout": out, "stderr": err,
            "seconds": round(time.monotonic() - t0, 3), "classification": cls, "attempts": 1}


# --------------------------------------------------------------------------
# violations
# --------------------------------------------------------------------------

def violation(id: str, message: str, *, stage: str = "", criterion: str = "",
              severity: str = "error", location: dict | None = None,
              fix: list | None = None, reverify: list | None = None) -> dict:
    return {"schema": SCHEMA, "id": id, "stage": stage, "criterion": criterion,
            "severity": severity, "message": message, "location": dict(location or {}),
            "fix": list(fix or []), "reverify": list(reverify or [])}


def advice(action: str, text: str, *, confidence: float = 0.0) -> dict:
    """A non-mechanical fix: a suggested action that stays with a person."""
    return {"action": action, "params": {"suggestion": text}, "confidence": confidence,
            "touches": [], "mechanical": False}


class Ranges:
    """The declared bounds a mechanical change must stay inside."""

    def __init__(self, design_file: Path):
        self.bounds = dict(DEFAULT_RANGES)
        self.declared: set[str] = set()
        f = design_file.parent / "fix_ranges.toml"
        if f.is_file():
            try:
                import tomllib
            except ImportError:            # Python 3.10: no declared ranges
                return
            data = tomllib.loads(f.read_text(encoding="utf-8"))
            for k, v in (data.get("ranges") or {}).items():
                if (isinstance(v, list) and len(v) == 2
                        and all(isinstance(x, (int, float)) for x in v)):
                    self.bounds[k] = (float(min(v)), float(max(v)))
                    self.declared.add(k)

    def get(self, path: str) -> tuple[float, float] | None:
        return self.bounds.get(path)


def set_field_fix(design_rel: str, assign: dict[str, Any], reason: str, *,
                  confidence: float, reverify: Iterable[str] = ()) -> dict:
    text = ";".join(f"{k}={_fmt(v)}" for k, v in assign.items())
    return {"action": "set-field",
            "params": {"file": design_rel, "assign": text, "reason": reason},
            "confidence": confidence, "touches": [design_rel], "mechanical": True}


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(round(v, 6))
    return str(v)


def _isnan(x: Any) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def _get(tree: Any, dotted: str) -> Any:
    node = tree
    for p in dotted.split("."):
        if not isinstance(node, dict) or p not in node:
            return None
        node = node[p]
    return node


def _attr(obj: Any, dotted: str) -> Any:
    for p in dotted.split("."):
        obj = getattr(obj, p, None)
        if obj is None:
            return None
    return obj


# --------------------------------------------------------------------------
# preconditions and environment
# --------------------------------------------------------------------------

#: one magnitude away is the usual mistake: nanometres for micrometres, or the reverse
_UNIT_FACTORS = (1e-3, 1e3)


def preflight_violations(design, design_rel: str, ranges: Ranges) -> list[dict]:
    """``picchain.preflight`` findings as violations, with a remedy where one is known."""
    from . import preflight

    out = []
    for f in preflight.run_checks(design):
        loc = {"file": design_rel, "ref": ", ".join(f.fields)}
        fixes: list[dict] = []
        if f.check == "taper_fits_in_the_feed":
            fixes = _taper_fit_fix(design, design_rel, ranges)
        elif f.check == "declared_magnitudes_are_plausible" and f.fields:
            path = f.fields[0]
            bound = {p: (lo, hi) for p, lo, hi, _ in preflight._PLAUSIBLE}.get(path)
            v = _attr(design, path)
            if bound and isinstance(v, (int, float)):
                for k in _UNIT_FACTORS:
                    if bound[0] <= v * k <= bound[1]:
                        fixes = [advice("check-unit",
                                        f"{path} = {v:g} looks like a value entered in the wrong "
                                        f"unit; {v * k:g} would be plausible. Confirm against the "
                                        "source before changing it", confidence=0.6)]
                        break
        if not fixes:
            fixes = [advice("edit-design", f"change one of {', '.join(f.fields) or 'the fields named'} "
                                           "so that the relation holds; the check names the code "
                                           "path that establishes it")]
        out.append(violation(f"preflight.{f.check}", f.detail, stage="preflight",
                             criterion="design-file preconditions", location=loc, fix=fixes))
    return out


def _taper_fit_fix(design, design_rel: str, ranges: Ranges) -> list[dict]:
    """Shorten the taper to leave a straight guide, only inside a declared range.

    Without a declared range the change alters the adiabaticity of the taper,
    which is a judgement, so the fix is offered as advice only.
    """
    feed = float(design.cavity.feed_length_um)
    taper = float(design.layout.taper_length_um)
    proposed = round(feed - max(1.0, 0.1 * feed), 3)
    path = "layout.taper_length_um"
    if path in ranges.declared:
        lo, hi = ranges.get(path)
        proposed = min(proposed, hi)
        if lo <= proposed < taper:
            return [set_field_fix(design_rel, {path: proposed}, "preflight.taper_fits_in_the_feed",
                                  confidence=0.7)]
    return [advice("edit-design",
                   f"shorten {path} below the {feed:g} um feed (for example to {proposed:g}), or "
                   f"lengthen cavity.feed_length_um. Declare a range for {path} in fix_ranges.toml "
                   "to let the repair loop do the first", confidence=0.5)]


def tool_violations(design, stages: list[str], design_rel: str) -> list[dict]:
    """The external tools the requested stages need and cannot reach.

    These are environment failures, not design failures, and are reported with
    the ``env.`` prefix so that a reader does not redesign a device to cure a
    missing install.
    """
    out = []
    if "drc" in stages and design.drc.deck:
        from .stages.s06_drc import find_klayout
        explicit = design.drc.klayout_exe
        if explicit and not os.path.isfile(os.path.expandvars(explicit)):
            # find_klayout falls back to PATH when the named file is absent, so a
            # design naming one binary is silently checked by another, or by none
            out.append(violation(
                "env.tool-path-invalid",
                f"drc.klayout_exe names {explicit}, which does not exist; the chain would fall "
                "back to whatever KLayout is on PATH, or to the in-process smoke rules only",
                stage="drc", criterion="external tools", location={"file": design_rel,
                                                                    "ref": "drc.klayout_exe"},
                fix=[advice("install-tool", "correct drc.klayout_exe, or remove it to search the "
                                            "usual install locations")]))
        elif not find_klayout(explicit):
            out.append(violation(
                "env.tool-missing",
                "the KLayout APPLICATION is not installed (the Python module cannot execute a "
                "runset), so drc.deck cannot run and only the declared smoke rules would be checked",
                stage="drc", criterion="external tools", location={"ref": "klayout"},
                fix=[advice("install-tool", "install KLayout from https://www.klayout.de/build.html "
                                            "or set drc.klayout_exe")]))
    if "fem" in stages and design.fem.enabled:
        from .solvers import femmode
        if not femmode.available():
            out.append(violation(
                "env.tool-missing", f"stage fem needs femwell and gmsh: {femmode.unavailable_reason()}",
                stage="fem", criterion="external tools", location={"ref": "femwell"},
                fix=[advice("install-tool", 'pip install -e "design-chain[fem]"')]))
    if "circuit" in stages and design.circuit.enabled:
        from .stages import s16_circuit
        if not s16_circuit.available():
            out.append(violation(
                "env.tool-missing", "stage circuit needs sax", stage="circuit",
                criterion="external tools", location={"ref": "sax"},
                fix=[advice("install-tool", 'pip install -e "design-chain[circuit]"')]))
    if "fdtd" in stages and design.fdtd.enabled:
        from .fdtd import bridge
        backend = bridge.default_backend(processes=1)
        backend.distro, backend.env = design.fdtd.wsl_distro, design.fdtd.environment
        st = bridge.probe(backend)
        if not st.get("available"):
            out.append(violation(
                "env.tool-missing",
                f"the meep environment cannot be reached: {st.get('reason')}"
                + (f" {st['hint']}" if st.get("hint") else ""),
                stage="fdtd", criterion="external tools", location={"ref": "meep"},
                fix=[advice("install-tool", "install meep/MPB as described in PICCHAIN_REFERENCE.md "
                                            "and set fdtd.wsl_distro and fdtd.environment")]))
    return out


# --------------------------------------------------------------------------
# results to violations
# --------------------------------------------------------------------------

_SEVERITY = {"must": "error", "should": "warning"}


def metrics_violations(doc: dict, design, design_rel: str, report: list[str] | None,
                       ranges: Ranges) -> list[dict]:
    """A picchain metrics document as violations.

    ``report`` names the picchain stages this gate is responsible for; findings
    of other stages are left to their own gates. None means the whole run, which
    is what the acceptance gate uses.
    """
    m = doc.get("metrics") or {}
    owned = (lambda s: True) if report is None else (lambda s: s in report)
    out: list[dict] = []

    status = str(doc.get("status", "ok"))
    if status.startswith("failed:"):
        s = status.split(":", 1)[1]
        why = next((w for w in doc.get("warnings", []) if w.startswith(f"stage {s} raised")),
                   f"stage {s} raised")
        out.append(violation(f"{s}.stage-raised", why, stage=s, criterion="stage completes",
                             location={"file": design_rel},
                             fix=[advice("investigate", "read the traceback in the gate output; a "
                                                        "stage that raises names the field to change")]))

    out += _target_violations(doc, design, design_rel, report)
    out += _finding_violations(doc, design, owned)

    rules = [("grating", _grating), ("taper", _taper), ("fem", _fem), ("fdtd", _fdtd),
             ("drc", _drc), ("release", _release)]
    for sec, fn in rules:
        if owned(sec) and isinstance(m.get(sec), dict) and m[sec].get("enabled", True):
            out += fn(m[sec], design, design_rel, ranges)
    return out


def _target_violations(doc, design, design_rel, report) -> list[dict]:
    m = doc.get("metrics") or {}
    ver = m.get("verify")
    out = []
    if report is None and isinstance(ver, dict):
        rows = ver.get("rows", [])
        if ver.get("blocked_on_materials"):
            out.append(violation(
                "verify.materials-unconfirmed",
                "unconfirmed material data and allow_unconfirmed_materials is false: "
                + ", ".join(ver.get("unconfirmed_materials", [])),
                stage="verify", criterion="material provenance", location={"file": design_rel},
                fix=[advice("source-data", "replace the material data with foundry PCM data; a "
                                           "waiver is a decision, not a fix")]))
    else:
        # A partial run carries no verify payload. The targets whose metric
        # belongs to a stage this gate ran are graded here, so that an unmet
        # requirement is reported by the stage that computes it.
        from .stages.s07_verify import _evaluate
        rows = []
        for t in design.targets:
            sec = t.metric.split(".", 1)[0]
            if report is not None and sec not in report:
                continue
            if sec not in m:
                continue
            rows.append(_evaluate(t, _get(m, t.metric)))
    for r in rows:
        if r["status"] == "pass":
            continue
        sev = _SEVERITY.get(r["severity"], "info")
        kind = "missing" if r["status"] == "missing" else "unmet"
        msg = (f"{r['metric']} {r['criterion']} ({r['severity']}): actual {r['actual']}"
               + (f"; source: {r['source']}" if r.get("source") else ""))
        out.append(violation(
            f"target.{kind}", msg, stage=r["metric"].split(".", 1)[0], criterion=r["criterion"],
            severity=sev, location={"file": design_rel, "ref": r["metric"]},
            fix=[advice("redesign", "change the design, or the requirement with its owner. A "
                                    "correction factor fitted to make a target pass is never a fix "
                                    "(LESSONS T025, T026)")]))
    return out


def _finding_violations(doc, design, owned) -> list[dict]:
    m = doc.get("metrics") or {}
    acked = {a.key for a in design.warnings.acknowledged}
    enforce = bool(design.warnings.enforce)
    out = []
    for w in doc.get("warning_records", []):
        st = w.get("stage", "")
        if st == "verify" or not owned(st):
            continue
        key = w.get("key", "")
        if key in acked:
            sev, vid = "info", key
        elif enforce:
            sev, vid = "error", "verify.findings-unacknowledged"
        else:
            sev, vid = "warning", key
        out.append(violation(
            vid, w.get("message", ""), stage=st, criterion="findings acknowledged", severity=sev,
            location={"ref": key},
            fix=[] if sev == "info" else
            [advice("acknowledge-or-fix", f"fix the cause, or acknowledge `{key}` with its reason "
                                          "under warnings.acknowledged (LESSONS T051)")]))
    # the verify payload's own count, where the run reached it
    ver = m.get("verify") or {}
    if enforce and ver.get("findings_unacknowledged") and not any(
            v["id"] == "verify.findings-unacknowledged" for v in out):
        for key in ver["findings_unacknowledged"]:
            out.append(violation("verify.findings-unacknowledged", f"finding {key} is not acknowledged",
                                 stage="verify", criterion="findings acknowledged",
                                 location={"ref": key}))
    return out


def _bounded_step(path: str, current: float, factor: float, ranges: Ranges,
                  integer: bool = False) -> float | None:
    """``current * factor`` clipped to the declared range, or None if it cannot move."""
    lo, hi = ranges.get(path) or (-math.inf, math.inf)
    new = current * factor
    new = min(max(new, lo), hi)
    if integer:
        new = int(round(new))
    if (factor > 1 and new <= current) or (factor < 1 and new >= current):
        return None
    return new


def _exhausted(path: str, ranges: Ranges) -> dict:
    lo, hi = ranges.get(path) or (None, None)
    return advice("widen-range", f"{path} has reached the end of its range [{lo}, {hi}]; widen it "
                                 "in fix_ranges.toml only if the cost is understood")


def _grating(sec, design, design_rel, ranges) -> list[dict]:
    """A reflection sweep that never reached half power (LESSONS T023)."""
    g = design.grating
    if not _isnan(sec.get("fwhm_GHz")) or _isnan(sec.get("peak_reflectivity")):
        return []
    span, points = float(g.span_GHz), int(g.points)
    new_span = _bounded_step("grating.span_GHz", span, 2.0, ranges)
    fixes = []
    if new_span is not None:
        # the step between points is held, so the width is resolved as finely as before
        lo, hi = ranges.get("grating.points") or (2, math.inf)
        new_points = int(min(max(round((points - 1) * new_span / span) + 1, lo), hi))
        assign: dict[str, Any] = {"grating.span_GHz": new_span}
        if new_points > points:
            assign["grating.points"] = new_points
        fixes.append(set_field_fix(design_rel, assign, "grating.span-too-narrow", confidence=0.9))
    else:
        fixes.append(_exhausted("grating.span_GHz", ranges))
    tl = sec.get("transform_limit_fwhm_GHz")
    return [violation(
        "grating.span-too-narrow",
        f"the reflection sweep of {span:g} GHz never fell to half power, so the FWHM is nan"
        + (f"; the transform limit alone is {tl:.0f} GHz" if isinstance(tl, (int, float)) else "")
        + ". The width is a statement about the sweep, not the mirror",
        stage="grating", criterion="the sweep reaches the quantity it measures",
        location={"file": design_rel, "ref": "grating.span_GHz"}, fix=fixes, reverify=["grating"])]


def _taper(sec, design, design_rel, ranges) -> list[dict]:
    """The staircase convergence picchain already tests, with its remedy attached."""
    out = []
    delta = sec.get("convergence_delta_dB")
    loss = sec.get("conversion_loss_dB")
    deficit = sec.get("staircase_deficit")
    unconverged = (isinstance(delta, (int, float)) and isinstance(loss, (int, float))
                   and delta > 0.2 * max(loss, 1e-6))
    coarse = isinstance(deficit, (int, float)) and deficit > 0.01
    if not (unconverged or coarse):
        return out
    n = int(design.taper.n_slices)
    new = _bounded_step("taper.n_slices", n, 2.0, ranges, integer=True)
    fix = (set_field_fix(design_rel, {"taper.n_slices": new}, "taper.staircase-unconverged",
                         confidence=0.85) if new is not None else _exhausted("taper.n_slices", ranges))
    why = []
    if unconverged:
        why.append(f"the loss moved by {delta:.3f} dB when the slice count was halved")
    if coarse:
        why.append(f"{deficit:.1%} of the power fails to project onto the guided set")
    out.append(violation(
        "taper.staircase-unconverged", f"the taper staircase of {n} slices has not converged: "
        + "; ".join(why), stage="taper", criterion="discretisation converged",
        location={"file": design_rel, "ref": "taper.n_slices"}, fix=[fix], reverify=["taper"]))
    return out


def _fem(sec, design, design_rel, ranges) -> list[dict]:
    conv = sec.get("convergence") or {}
    if not conv or conv.get("resolved", True):
        return []
    cur = float(design.fem.resolution_max_um)
    new = _bounded_step("fem.resolution_max_um", cur, 0.7, ranges)
    fix = (set_field_fix(design_rel, {"fem.resolution_max_um": new}, "fem.mesh-unconverged",
                         confidence=0.75) if new is not None
           else _exhausted("fem.resolution_max_um", ranges))
    return [violation(
        "fem.mesh-unconverged",
        f"halving the mesh density moves n_eff by {conv.get('n_eff_shift')}, which is not small "
        "against the disagreement it is meant to resolve; the cross-check establishes nothing yet",
        stage="fem", criterion="mesh converged",
        location={"file": design_rel, "ref": "fem.resolution_max_um"}, fix=[fix], reverify=["fem"])]


def _fdtd(sec, design, design_rel, ranges) -> list[dict]:
    """The coupling-constant cross-check (LESSONS T018, T025, L010)."""
    out = []
    structure = sec.get("structure")
    if structure == "bandstructure":
        conv = sec.get("convergence") or {}
        ratio = sec.get("kappa_ratio_mpb_over_chain")
        if not conv.get("guarded"):
            out.append(violation(
                "fdtd.bandstructure-unguarded",
                "the band-structure kappa was solved on one mesh only, so no statement about the "
                "coupled-mode value can be drawn from it", stage="fdtd",
                criterion="cross-check carries a convergence guard",
                location={"file": design_rel, "ref": "fdtd.convergence_resolution"},
                fix=[advice("enable-guard", "set fdtd.convergence_resolution (None takes half the "
                                            "primary resolution); zero was a decision to disable it")]))
        elif not conv.get("resolved"):
            cur = int(design.fdtd.resolution)
            new = _bounded_step("fdtd.resolution", cur, 1.5, ranges, integer=True)
            fix = (set_field_fix(design_rel, {"fdtd.resolution": new}, "fdtd.bandstructure-unresolved",
                                 confidence=0.75) if new is not None
                   else _exhausted("fdtd.resolution", ranges))
            out.append(violation(
                "fdtd.bandstructure-unresolved",
                f"the mesh moves kappa by {conv.get('mesh_shift_per_cm')} /cm against a disagreement "
                f"of {conv.get('difference_per_cm')} /cm with the coupled-mode value; the comparison "
                "is unresolved and establishes neither agreement nor disagreement",
                stage="fdtd", criterion="cross-check resolved",
                location={"file": design_rel, "ref": "fdtd.resolution"}, fix=[fix],
                reverify=["fdtd"]))
        elif isinstance(ratio, (int, float)) and not (0.9 <= ratio <= 1.1):
            out.append(_kappa_disagreement(ratio, "band-structure", design_rel))
    elif structure in ("taper", "grating"):
        ratio = sec.get("kappa_ratio_fdtd_over_chain")
        if isinstance(ratio, (int, float)) and not math.isnan(ratio) and not (0.9 <= ratio <= 1.1):
            out.append(_kappa_disagreement(ratio, "time-domain", design_rel))
        bal = sec.get("sum_at_peak")
        if isinstance(bal, (int, float)) and abs(bal - 1.0) > 0.05:
            out.append(violation(
                "fdtd.power-balance", f"reflection and transmission sum to {bal:.3f} at the peak; a "
                "balance this far from one indicates an unconverged solve before a lossy grating",
                stage="fdtd", criterion="power balance", severity="warning",
                location={"file": design_rel, "ref": "fdtd.resolution"},
                fix=[advice("converge", "raise fdtd.resolution and compare before reading the loss")]))
    return out


def _kappa_disagreement(ratio: float, method: str, design_rel: str) -> dict:
    return violation(
        "xcheck.kappa-disagreement",
        f"the {method} kappa is {ratio:.2f} times the coupled-mode value on the same structure",
        stage="fdtd", criterion="coupling constant agrees between methods", severity="warning",
        location={"file": design_rel, "ref": "grating.kappa_per_cm"},
        fix=[advice("like-for-like", "first confirm both paths are driven from one function with "
                                     "one argument list (period and smoothing passed explicitly, "
                                     "LESSONS T025). Never adopt a fitted correction to close the "
                                     "gap (T026); a converged disagreement is a finding to record")])


def _drc(sec, design, design_rel, ranges) -> list[dict]:
    """In-process rules, then the foundry deck (LESSONS T021, T022, T044)."""
    out = []
    for r in sec.get("results", []):
        if r.get("status") == "fail" and r.get("severity", "error") == "error":
            out.append(violation(
                "drc.rule-violation", f"rule {r.get('name')}: {r.get('violations')} violation(s) "
                f"({r.get('kind')} on {r.get('layer')}, {r.get('value_um')} um)", stage="drc",
                criterion="declared rules", location={"file": sec.get("markers_gds", ""),
                                                      "ref": str(r.get("name"))},
                fix=[advice("edit-layout", "inspect the markers GDS and change the geometry")]))
        elif r.get("status") in ("skipped", "error"):
            out.append(violation(
                "drc.rule-unexercised", f"rule {r.get('name')} was {r.get('status')}: "
                f"{r.get('reason')}. A rule that did not run is not a pass", stage="drc",
                criterion="declared rules", severity="warning", location={"ref": str(r.get("name"))}))
    deck = sec.get("deck")
    if design.drc.deck and not isinstance(deck, dict):
        deck = {"error": "the deck section is absent from the run"}
    if isinstance(deck, dict):
        if deck.get("error"):
            out.append(violation(
                "drc.deck-not-run", f"the foundry rule deck did not run: {deck['error']}. The "
                "declared rules are a smoke test and are not a foundry check", stage="drc",
                criterion="foundry deck", location={"file": design_rel, "ref": "drc.deck"},
                fix=[advice("run-deck", "install the KLayout application or correct drc.deck; "
                                        "`picchain doctor` names what is missing")]))
        for cat, n in sorted((deck.get("violations_by_category") or {}).items()):
            out.append(violation(
                "drc.deck-violation", f"foundry deck category {cat}: {n} violation(s)", stage="drc",
                criterion="foundry deck", location={"file": deck.get("report", ""), "ref": cat},
                fix=[advice("edit-layout", "open the report database in KLayout")]))
        empty = deck.get("layers_named_and_empty") or {}
        if empty:
            names = ", ".join(f"{k} ({v[0]}/{v[1]})" for k, v in sorted(empty.items()))
            out.append(violation(
                "drc.deck-layer-empty",
                f"the deck names {deck.get('layers_named')} layers and {len(empty)} carry no geometry: "
                f"{names}. Every rule on them was evaluated against nothing and cannot have failed",
                stage="drc", criterion="foundry deck coverage", severity="warning",
                location={"file": design_rel, "ref": "layout.layer_map"},
                fix=[advice("check-layer-map", "confirm the deck is this process and that "
                                               "layout.layer_map uses its numbers (LESSONS T044)")]))
    return out


def _release(sec, design, design_rel, ranges) -> list[dict]:
    out = []
    for r in sec.get("readiness", []):
        if not r.get("met") and not r.get("waived"):
            out.append(violation(
                "release.blocked", f"{r.get('condition')}: {r.get('detail')}", stage="release",
                criterion="release readiness", location={"file": design_rel, "ref": str(r.get("field"))},
                fix=[advice("meet-or-waive", "meet the condition, or name it in release.waive with "
                                             "its reason; a waiver is recorded, not concealed")]))
    return out


# --------------------------------------------------------------------------
# running picchain
# --------------------------------------------------------------------------

def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _load_design(path: Path):
    from .config import Design
    return Design.load(path)


def _closure(stages: list[str]) -> list[str]:
    from .cli import _resolve_stages
    return _resolve_stages(stages)


def run_picchain(design_file: Path, stages: list[str] | None, sets: list[str], *, timeout: float,
                 tag: str) -> tuple[dict, dict | None]:
    """Run ``picchain.cli run`` through the tool wrapper and return (tool result, metrics document)."""
    design_file = design_file.resolve()
    runs = design_file.parent / "runs"
    before = {p.name for p in runs.iterdir()} if runs.is_dir() else set()
    cmd = [sys.executable, "-m", "picchain.cli", "run", str(design_file), "--no-figures",
           "--no-report", "--tag", tag]
    if stages:
        cmd += ["--stages", ",".join(stages)]
    for s in sets:
        cmd += ["--set", s]
    res = run_external(cmd, op_id=f"picchain:{tag}", timeout=timeout,
                       ops_log=design_file.parent / ".harness" / "ops.jsonl",
                       cwd=design_file.parent, idempotent=True, retries=1,
                       transient_patterns=WSL_TRANSIENT)
    doc = None
    if runs.is_dir():
        new = sorted(p for p in runs.iterdir() if p.is_dir() and p.name not in before
                     and p.name.endswith(tag) and (p / "metrics.json").is_file())
        if new:
            doc = json.loads((new[-1] / "metrics.json").read_text(encoding="utf-8"))
            doc["_run_dir"] = str(new[-1])
    return res, doc


def cmd_stage(a) -> tuple[int, list[dict]]:
    design_file = Path(a.design)
    rel = _rel(design_file)
    try:
        design = _load_design(design_file)
    except Exception as exc:
        return EXIT_FAIL, [violation("design.invalid", f"the design cannot be loaded: {exc}",
                                     stage="preflight", criterion="design file loads",
                                     location={"file": rel})]
    ranges = Ranges(design_file)
    requested = [s.strip() for s in (a.stages or "").split(",") if s.strip()] or None
    viols = preflight_violations(design, rel, ranges)
    if viols:
        return EXIT_FAIL, viols
    try:
        closure = _closure(requested or list(design.stages))
    except Exception as exc:
        return EXIT_ENV, [violation("harness.bad-invocation", str(exc), stage="preflight")]
    env = tool_violations(design, closure, rel)
    if env:
        return EXIT_ENV, env
    tag = "harness-" + ("-".join(requested) if requested else "all")
    res, doc = run_picchain(design_file, requested, a.set or [], timeout=a.timeout, tag=tag)
    if res["classification"] == "transient":
        why = "timed out" if res["exit"] is None else "failed transiently"
        return EXIT_ENV, [violation("env.tool-transient",
                                    f"picchain {why} after {res['attempts']} attempt(s): "
                                    + _tail(res), stage=(requested or ["verify"])[-1],
                                    criterion="tool completes")]
    if doc is None:
        code = res["exit"]
        vid = "design.invalid" if code == 3 else "picchain.crashed"
        return EXIT_FAIL, [violation(vid, f"picchain exited {code} without a metrics file: "
                                     + _tail(res), stage=(requested or ["verify"])[-1],
                                     criterion="tool completes", location={"file": rel})]
    viols = metrics_violations(doc, design, rel, requested, ranges)
    failed = res["exit"] not in (0, None) or any(v["severity"] == "error" for v in viols)
    return (EXIT_FAIL if failed else EXIT_PASS), viols


def _tail(res: dict, n: int = 8) -> str:
    return " | ".join((res.get("stdout", "") + res.get("stderr", "")).strip().splitlines()[-n:])


def cmd_preflight(a) -> tuple[int, list[dict]]:
    design_file = Path(a.design)
    rel = _rel(design_file)
    try:
        design = _load_design(design_file)
    except Exception as exc:
        return EXIT_FAIL, [violation("design.invalid", f"the design cannot be loaded: {exc}",
                                     stage="preflight", criterion="design file loads",
                                     location={"file": rel})]
    v = preflight_violations(design, rel, Ranges(design_file))
    return (EXIT_FAIL if v else EXIT_PASS), v


def cmd_tools(a) -> tuple[int, list[dict]]:
    design_file = Path(a.design)
    design = _load_design(design_file)
    requested = [s.strip() for s in (a.stages or "").split(",") if s.strip()] or list(design.stages)
    v = tool_violations(design, _closure(requested), _rel(design_file))
    return (EXIT_ENV if v else EXIT_PASS), v


def cmd_convert(a) -> tuple[int, list[dict]]:
    design_file = Path(a.design)
    design = _load_design(design_file)
    doc = json.loads(Path(a.metrics).read_text(encoding="utf-8"))
    requested = [s.strip() for s in (a.stages or "").split(",") if s.strip()] or None
    v = metrics_violations(doc, design, _rel(design_file), requested, Ranges(design_file))
    return (EXIT_FAIL if any(x["severity"] == "error" for x in v) else EXIT_PASS), v


# --------------------------------------------------------------------------
# the mechanical fixer: one scalar in a block-style YAML file, comments kept
# --------------------------------------------------------------------------

_KEY = re.compile(r"^(?P<ind>[ ]*)(?P<q>['\"]?)(?P<key>[A-Za-z0-9_.\-]+)(?P=q)[ ]*:(?P<rest>.*)$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _meaningful(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def _split_comment(rest: str) -> tuple[str, str]:
    """Value text and trailing comment of a ``key: value  # comment`` remainder."""
    quote = None
    for i, ch in enumerate(rest):
        if ch in "'\"" and quote is None:
            quote = ch
        elif ch == quote:
            quote = None
        elif ch == "#" and quote is None and (i == 0 or rest[i - 1] in " \t"):
            return rest[:i].rstrip(), rest[i:]
    return rest.rstrip(), ""


def set_yaml_scalar(text: str, dotted: str, value: str, note: str = "") -> tuple[str, str | None]:
    """Set ``dotted`` to the scalar text ``value``; return (new text, old value text or None).

    Comments, ordering and every other line are preserved, because in this
    repository the comment beside a number records why it is that number. A key
    that is absent is inserted at the end of its parent block, creating parent
    blocks as needed. Flow-style mappings are refused rather than rewritten.
    """
    lines = text.splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    parts = dotted.split(".")
    start, end, parent_ind = 0, len(lines), -1
    for depth, key in enumerate(parts):
        last = depth == len(parts) - 1
        child_ind, found = None, None
        for i in range(start, end):
            ln = lines[i]
            if not _meaningful(ln):
                continue
            ind = _indent(ln)
            if child_ind is None:
                child_ind = ind
            if ind != child_ind:
                continue
            m = _KEY.match(ln.rstrip("\r\n"))
            if m and m.group("key") == key:
                found = i
                break
        if found is None:
            ind = child_ind if child_ind is not None else (0 if parent_ind < 0 else parent_ind + 2)
            new = []
            for k, sub in enumerate(parts[depth:]):
                pad = " " * (ind + 2 * k)
                if depth + k == len(parts) - 1:
                    new.append(f"{pad}{sub}: {value}" + (f"  # {note}" if note else "") + nl)
                else:
                    new.append(f"{pad}{sub}:" + nl)
            at = end
            while at > start and not _meaningful(lines[at - 1]):
                at -= 1
            if at and not lines[at - 1].endswith(("\n", "\r")):
                lines[at - 1] += nl
            lines[at:at] = new
            return "".join(lines), None
        m = _KEY.match(lines[found].rstrip("\r\n"))
        val, comment = _split_comment(m.group("rest"))
        if last:
            if not val.strip():
                raise ValueError(f"{dotted} is a mapping, not a scalar")
            old = val.strip()
            comment = comment or ""
            if note:
                comment = (comment + "; " if comment else "# ") + f"{note}, was {old}"
            sep = "  " if comment else ""
            ending = lines[found][len(lines[found].rstrip("\r\n")):] or nl
            lines[found] = f"{m.group('ind')}{m.group('q')}{key}{m.group('q')}: {value}{sep}{comment}{ending}"
            return "".join(lines), old
        if val.strip():
            raise ValueError(f"{'.'.join(parts[:depth + 1])} is written inline ({val.strip()}); "
                             "edit it by hand")
        parent_ind = _indent(lines[found])
        start = found + 1
        end = start
        while end < len(lines) and (not _meaningful(lines[end]) or _indent(lines[end]) > parent_ind):
            end += 1
    raise ValueError(f"cannot place {dotted}")  # pragma: no cover


def cmd_set_field(a) -> int:
    """The ``set-field`` fixer: apply ``a.b=v;c.d=w`` to one design file, or change nothing."""
    import yaml

    path = Path(a.design)
    original = path.read_text(encoding="utf-8")
    text = original
    pairs = [p for p in re.split(r"[;\n]", a.assign or "") if p.strip()]
    if not pairs:
        print("set-field: nothing to assign", file=sys.stderr)
        return EXIT_ENV
    wanted = {}
    stamp = time.strftime("%Y-%m-%d")
    for p in pairs:
        k, sep, v = p.partition("=")
        if not sep:
            print(f"set-field: expected path=value, got {p!r}", file=sys.stderr)
            return EXIT_ENV
        k, v = k.strip(), v.strip()
        parsed = yaml.safe_load(v)
        if isinstance(parsed, (dict, list)):
            print(f"set-field: {k} must be a scalar", file=sys.stderr)
            return EXIT_ENV
        note = f"harness repair {stamp}" + (f" ({a.reason})" if a.reason else "")
        try:
            text, old = set_yaml_scalar(text, k, v, note)
        except ValueError as exc:
            print(f"set-field: {exc}", file=sys.stderr)
            return EXIT_FAIL
        wanted[k] = parsed
        print(f"{k}: {old if old is not None else '(absent)'} -> {v}")
    # the edited file must still be a design and must carry the values asked for
    fd, tmp = tempfile.mkstemp(suffix=".yaml", dir=path.parent)
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        tmp_path.write_text(text, encoding="utf-8", newline="")
        d = _load_design(tmp_path)
        from .config import get_dotted
        for k, v in wanted.items():
            got = get_dotted(d, k)
            if not (got == v or (isinstance(v, (int, float)) and isinstance(got, (int, float))
                                 and math.isclose(float(got), float(v)))):
                raise ValueError(f"{k} reads back as {got!r}, not {v!r}")
        os.replace(tmp_path, path)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        print(f"set-field: the edit was not applied: {exc}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_PASS


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def _write(path: str | None, viols: list[dict]) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(viols, indent=2, default=str), encoding="utf-8")


def _summary(code: int, viols: list[dict]) -> None:
    for v in viols:
        if v["severity"] != "info":
            print(f"{v['severity']:7s} {v['id']}: {v['message'][:220]}")
    n = sum(v["severity"] == "error" for v in viols)
    print({EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_ENV: "ENVIRONMENT"}[code]
          + f"  {n} error(s), {len(viols) - n} other finding(s)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m picchain.harness_adapter",
                                 description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, metrics=False):
        if metrics:
            p.add_argument("metrics", help="a run's metrics.json")
            p.add_argument("--design", required=True)
        else:
            p.add_argument("design", help="path to design.yaml")
        p.add_argument("--violations", help="write harness.violation/1 JSON here")
        p.add_argument("--stages", default="", help="comma-separated picchain stages")

    common(sub.add_parser("preflight", help="design-file preconditions"))
    common(sub.add_parser("tools", help="external tools the stages need"))
    st = sub.add_parser("stage", help="run picchain stages and grade the result")
    common(st)
    st.add_argument("--set", action="append", default=[], help="passed to picchain run --set")
    st.add_argument("--timeout", type=float, default=3600.0, help="seconds for the picchain run")
    common(sub.add_parser("convert", help="grade an existing metrics.json"), metrics=True)
    sf = sub.add_parser("set-field", help="the set-field fixer")
    sf.add_argument("design")
    sf.add_argument("--assign", required=True, help="a.b=value;c.d=value")
    sf.add_argument("--reason", default="")
    a = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    if a.cmd == "set-field":
        return cmd_set_field(a)
    fn = {"preflight": cmd_preflight, "tools": cmd_tools, "stage": cmd_stage,
          "convert": cmd_convert}[a.cmd]
    try:
        code, viols = fn(a)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ENV
    _write(a.violations, viols)
    _summary(code, viols)
    return code


if __name__ == "__main__":
    sys.exit(main())
