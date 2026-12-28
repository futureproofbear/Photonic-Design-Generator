"""IP boundary check (section 7), ported from Photonic-Design-Generator ``tools/check_ip_boundary.py``.

Terms file: one term per line, ``#`` starts a comment. A plain line is a literal, matched case-insensitively with
word boundaries where the term starts or ends with a letter or digit. A line starting ``re:`` is a regular
expression (case-insensitive, no comment stripping). The terms file must live outside the scanned tree; it is
given with ``--terms`` or by ``terms_file`` (string or list, relative to the design directory) in
``.harness/boundary.toml``, which may also list ``exclude`` globs (relative posix paths, fnmatch).
"""
from __future__ import annotations

import fnmatch
import re
import tomllib
from pathlib import Path

from . import HarnessError
from .graph import _check

SKIP_DIRS = {".git", ".venv", "__pycache__", "runs", "node_modules", ".pytest_cache", ".mypy_cache", ".ruff_cache",
             ".harness", "build", "dist"}
SKIP_SUFFIXES = {".pdf", ".gds", ".oas", ".npz", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".gz", ".whl", ".pyc",
                 ".exe", ".dll", ".so", ".dylib", ".step", ".stp", ".xlsx", ".docx"}
CONFIG = {"terms_file": (str, list), "exclude": list}


def load_terms(path: Path) -> list:
    """[(label, compiled pattern)]; the label is what a hit reports."""
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            expr = line[3:].strip()
            try:
                out.append((f"re:{expr}", re.compile(expr, re.IGNORECASE)))
            except re.error as e:
                raise HarnessError(f"{path.name}: bad regex term #{len(out) + 1}: {e}") from None
            continue
        t = line.split("#", 1)[0].strip()
        if t:
            lb = r"\b" if t[:1].isalnum() else ""
            rb = r"\b" if t[-1:].isalnum() else ""
            out.append((t, re.compile(lb + re.escape(t) + rb, re.IGNORECASE)))
    return out


def _config(design: Path, terms_files):
    cfg_path = design / ".harness" / "boundary.toml"
    cfg = {}
    if cfg_path.is_file():
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise HarnessError(f"{cfg_path}: {e}") from None
        _check(cfg, CONFIG, str(cfg_path))
    files = list(terms_files or [])
    if not files:
        tf = cfg.get("terms_file", [])
        files = [tf] if isinstance(tf, str) else list(tf)
    if not files:
        raise HarnessError("no terms file: give --terms FILE or terms_file in .harness/boundary.toml")
    paths = [(design / f).resolve() if not Path(f).is_absolute() else Path(f).resolve() for f in files]
    return paths, list(cfg.get("exclude", []))


def iter_files(design: Path, exclude):
    for p in sorted(design.rglob("*")):
        rel = p.relative_to(design)
        if not p.is_file() or any(part in SKIP_DIRS for part in rel.parts) or p.suffix.lower() in SKIP_SUFFIXES:
            continue
        if any(fnmatch.fnmatch(rel.as_posix(), g) for g in exclude):
            continue
        yield p, rel.as_posix()


def scan_boundary(design, terms_files=None) -> dict:
    """Scan the design tree. Returns {"hits": [{"file", "line", "term", "text"}], "files", "terms"}."""
    design = Path(design).resolve()
    paths, exclude = _config(design, terms_files)
    terms = []
    for p in paths:
        if not p.is_file():
            raise HarnessError(f"terms file not found: {p}")
        try:
            p.relative_to(design)
            raise HarnessError(f"terms file {p.name} is inside the scanned tree; keep it outside")
        except ValueError:
            pass
        terms += load_terms(p)
    hits, n = [], 0
    for p, rel in iter_files(design, exclude):
        try:
            data = p.read_bytes()
            if b"\0" in data[:8192]:
                continue
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        n += 1
        for i, line in enumerate(text.splitlines(), 1):
            for label, pat in terms:
                if pat.search(line):
                    hits.append({"file": rel, "line": i, "term": label, "text": line.strip()[:120]})
    return {"hits": hits, "files": n, "terms": len(terms)}
