"""Checkpoint: ``.harness/checkpoint.json`` with input hashes, so a run resumes without chat history (section 3)."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import HarnessError, __version__

SCHEMA = "harness.checkpoint/1"


def hdir(design) -> Path:
    return Path(design) / ".harness"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path, text: str):
    """Write via a temp file in the same directory, then rename over the target."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for i in range(5):  # Windows: a reader may hold the target open for a moment
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.05 * (i + 1))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_write_json(path, obj):
    atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=False) + "\n")


def new_checkpoint(name="") -> dict:
    return {"schema": SCHEMA, "design": name, "harness": __version__, "updated": now(), "stage_reached": None,
            "stages": {}, "decisions": [], "open_questions": []}


def load_checkpoint(design, name="") -> dict:
    p = hdir(design) / "checkpoint.json"
    if not p.exists():
        return new_checkpoint(name)
    try:
        ck = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise HarnessError(f"{p}: not valid JSON ({e})") from None
    if not isinstance(ck, dict) or ck.get("schema") != SCHEMA:
        raise HarnessError(f"{p}: schema is not {SCHEMA}")
    for k, v in new_checkpoint(name).items():
        ck.setdefault(k, v)
    return ck


def save_checkpoint(design, ck):
    ck["updated"] = now()
    ck["harness"] = __version__
    atomic_write_json(hdir(design) / "checkpoint.json", ck)


def sha256_file(p) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_globs(design, patterns) -> dict:
    """{relative posix path: sha256} for every file matched; a pattern matching nothing records ``missing``."""
    design = Path(design)
    out = {}
    for pat in patterns:
        hits = sorted(p for p in design.glob(pat.replace("\\", "/")) if p.is_file())
        if not hits:
            out[pat] = "missing"
        for p in hits:
            out[p.relative_to(design).as_posix()] = sha256_file(p)
    return out


def stage_inputs(design, stage) -> dict:
    """Declared inputs plus every signoff file of the stage's gates."""
    return hash_globs(design, list(stage.inputs) + [g.signoff for g in stage.gates if g.signoff])


def fingerprint(rec) -> str:
    """What downstream stages record of an upstream run: its inputs, outputs and config."""
    d = {k: rec.get(k) for k in ("inputs", "outputs", "config")}
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


def compute_status(graph, ck, design) -> dict:
    """{stage: pass|fail|not-run|stale} with input hashes recomputed now.

    A passed stage is stale when its inputs, its gate definitions or an upstream stage's recorded run changed, or
    when an upstream stage is no longer passed.
    """
    st = {}
    for key in graph.order:
        s, rec = graph.stages[key], ck["stages"].get(key)
        if not rec:
            st[key] = "not-run"
            continue
        status = rec.get("status", "not-run")
        if status == "pass":
            if rec.get("inputs") != stage_inputs(design, s) or rec.get("config") != s.config_hash():
                status = "stale"
            for d in s.depends_on:
                drec = ck["stages"].get(d) or {}
                if st.get(d) != "pass" or rec.get("upstream", {}).get(d) != fingerprint(drec):
                    status = "stale"
        st[key] = status
    return st


def stage_reached(graph, statuses):
    """The last stage, in topological order, with it and every stage before it passed."""
    reached = None
    for k in graph.order:
        if statuses.get(k) != "pass":
            break
        reached = k
    return reached


def add_decision(ck, stage, decision, rejected=(), why=""):
    ck["decisions"].append({"at": now(), "stage": stage, "decision": decision, "rejected": list(rejected),
                            "why": why})


def add_question(ck, stage, question, owner=""):
    ck["open_questions"].append({"at": now(), "stage": stage, "question": question, "owner": owner})
