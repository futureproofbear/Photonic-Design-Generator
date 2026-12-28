"""Violation: the structured-feedback schema (spec section 1) and the adapter registry.

An adapter turns a framework's native findings into harness violations. It is a callable
``adapter(payload, ctx) -> iterable of dict`` where ``payload`` is the parsed JSON a gate wrote and ``ctx`` is
``{"stage": ..., "criterion": ...}``. The dicts it yields may be partial: ``normalize`` fills defaults and validates.
Register one with ``register_adapter(name, fn)`` and name it in a gate (``adapter = "name"``), or name a function
directly with ``adapter = "package.module:function"`` (imported with the design directory on ``sys.path``).
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

SCHEMA = "harness.violation/1"
SEVERITIES = ("error", "warning", "info")
_SEV_ALIASES = {"err": "error", "critical": "error", "fatal": "error", "fail": "error", "warn": "warning",
                "note": "info", "information": "info", "hint": "info"}
_ADAPTERS: dict = {}


def make_violation(id, message, *, stage="", criterion="", severity="error", location=None, fix=None,
                   reverify=None) -> dict:
    """Build one violation dict in the harness.violation/1 schema."""
    return {"schema": SCHEMA, "id": str(id), "stage": stage, "criterion": criterion, "severity": severity,
            "message": str(message), "location": dict(location or {}), "fix": list(fix or []),
            "reverify": list(reverify or [])}


def validate_violation(v) -> list:
    """Return a list of problems (empty = valid)."""
    if not isinstance(v, dict):
        return ["not an object"]
    errs = []
    if v.get("schema") != SCHEMA:
        errs.append(f"schema must be {SCHEMA}")
    for k in ("id", "stage", "criterion", "message"):
        if not isinstance(v.get(k), str):
            errs.append(f"{k} must be a string")
    if not v.get("id"):
        errs.append("id is empty")
    if v.get("severity") not in SEVERITIES:
        errs.append(f"severity must be one of {SEVERITIES}")
    if not isinstance(v.get("location"), dict):
        errs.append("location must be an object")
    if not isinstance(v.get("reverify"), list):
        errs.append("reverify must be a list")
    fixes = v.get("fix")
    if not isinstance(fixes, list):
        return errs + ["fix must be a list"]
    for i, f in enumerate(fixes):
        if not isinstance(f, dict) or not isinstance(f.get("action"), str):
            errs.append(f"fix[{i}].action must be a string")
            continue
        if not isinstance(f.get("params"), dict):
            errs.append(f"fix[{i}].params must be an object")
        c = f.get("confidence")
        if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
            errs.append(f"fix[{i}].confidence must be a number in 0..1")
        if not isinstance(f.get("touches"), list) or not isinstance(f.get("mechanical"), bool):
            errs.append(f"fix[{i}]: touches must be a list and mechanical a bool")
    return errs


def register_adapter(name, fn):
    """Register ``fn(payload, ctx) -> iterable of dict`` under ``name``."""
    _ADAPTERS[name] = fn


def _items(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("violations"), list):
        return payload["violations"]
    return [payload] if isinstance(payload, dict) else []


def _bdgen_item(d):
    """bdgen ``Violation.to_dict()``: rule, severity, message, refs, nets, pins, fix (one hint dict), data."""
    loc = {}
    if d.get("refs"):
        loc["ref"] = d["refs"][0] if len(d["refs"]) == 1 else ",".join(map(str, d["refs"]))
    if d.get("nets"):
        loc["net"] = ",".join(map(str, d["nets"]))
    if d.get("pins"):
        loc["pin"] = ",".join(map(str, d["pins"]))
    fix = d.get("fix") or []
    if isinstance(fix, dict):
        params = {k: v for k, v in fix.items() if k != "action"}
        fix = [{"action": str(fix.get("action", "hint")), "params": params, "confidence": 0.0,
                "touches": [], "mechanical": False}]
    return {"id": d.get("rule", "unknown"), "severity": d.get("severity", "error"),
            "message": d.get("message", ""), "location": loc, "fix": fix}


def _auto(payload, ctx):
    for d in _items(payload):
        if isinstance(d, dict) and "rule" in d and "id" not in d:
            yield _bdgen_item(d)
        else:
            yield d


register_adapter("auto", _auto)
register_adapter("harness", lambda payload, ctx: _items(payload))
register_adapter("bdgen", lambda payload, ctx: (_bdgen_item(d) for d in _items(payload) if isinstance(d, dict)))


def get_adapter(name, design=None):
    if name in _ADAPTERS:
        return _ADAPTERS[name]
    if ":" in name:
        mod, _, fn = name.partition(":")
        if design is not None and str(design) not in sys.path:
            sys.path.insert(0, str(design))
        try:
            return getattr(importlib.import_module(mod), fn)
        except (ImportError, AttributeError) as e:
            from . import HarnessError
            raise HarnessError(f"adapter {name!r}: {e}") from e
    from . import HarnessError
    raise HarnessError(f"unknown adapter {name!r}; registered: {', '.join(sorted(_ADAPTERS))}")


def _fill_fix(f):
    if not isinstance(f, dict):
        return f
    out = {"action": f.get("action"), "params": f.get("params", {}), "confidence": f.get("confidence", 0.0),
           "touches": [str(t).replace("\\", "/") for t in f.get("touches", [])],
           "mechanical": f.get("mechanical", False)}
    return {**f, **out}


def fill(d, stage="", criterion="") -> dict:
    """Fill defaults on a partial violation dict and coerce the severity."""
    v = make_violation(d.get("id", "unknown"), d.get("message", ""), stage=d.get("stage") or stage,
                       criterion=d.get("criterion") or criterion, severity="error",
                       location=d.get("location") if isinstance(d.get("location"), dict) else {},
                       reverify=d.get("reverify") or [])
    sev = str(d.get("severity", "error")).lower()
    v["severity"] = _SEV_ALIASES.get(sev, sev if sev in SEVERITIES else "error")
    fixes = d.get("fix") or []
    v["fix"] = [_fill_fix(f) for f in (fixes if isinstance(fixes, list) else [fixes])]
    return {**{k: x for k, x in d.items() if k not in v}, **v}


def normalize(payload, *, stage="", criterion="", adapter="auto", design=None) -> list:
    """Convert a gate's JSON payload into a list of valid harness violations.

    Items that cannot be made valid become one ``harness.bad-violation`` error each, so nothing is lost silently.
    """
    fn = get_adapter(adapter, design)
    ctx = {"stage": stage, "criterion": criterion}
    out = []
    for raw in fn(payload, ctx) or ():
        v = fill(raw, stage, criterion) if isinstance(raw, dict) else None
        errs = validate_violation(v) if v else ["not an object"]
        if errs:
            v = make_violation("harness.bad-violation", f"adapter {adapter!r} gave an invalid violation: "
                               f"{'; '.join(errs)}: {str(raw)[:200]}", stage=stage, criterion=criterion)
        out.append(v)
    return out


def load_violations(path: Path) -> list:
    """Read a violations file written by the harness (a JSON list)."""
    import json
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else _items(data)
