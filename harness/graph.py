"""Stage graph: load and validate ``stages.toml`` (spec section 2).

Accepts the bdgen ``tools/stage_gate.py`` format unchanged: a file with only ``[design]`` and ``[[gate]]`` tables
implies one stage per distinct gate ``stage`` in order of first appearance, with no ``depends_on``.
"""
from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import HarnessError

_STR, _NUM, _BOOL, _LIST, _DICT = str, (int, float), bool, list, dict
TOP = {"design": _DICT, "stage": _LIST, "gate": _LIST, "fixer": _LIST}
DESIGN = {"name": _STR, "description": _STR}
STAGE = {"key": _STR, "title": _STR, "description": _STR, "depends_on": _LIST, "inputs": _LIST, "outputs": _LIST,
         "on_fail": _STR, "tools": _DICT}
GATE = {"stage": _STR, "name": _STR, "run": _STR, "signoff": _STR, "contains": _STR, "timeout": _NUM,
        "heavy": _BOOL, "idempotent": _BOOL, "retries": int, "transient_patterns": _LIST, "adapter": _STR}
FIXER = {"action": _STR, "run": _STR, "timeout": _NUM, "idempotent": _BOOL, "retries": int,
         "transient_patterns": _LIST}


@dataclass
class Gate:
    stage: str
    name: str
    run: str | None = None
    signoff: str | None = None
    contains: str | None = None
    timeout: float = 600
    heavy: bool = False
    idempotent: bool = True
    retries: int = 2
    transient_patterns: list = field(default_factory=list)
    adapter: str = "auto"


@dataclass
class Stage:
    key: str
    title: str = ""
    description: str = ""
    depends_on: list = field(default_factory=list)
    inputs: list = field(default_factory=list)
    outputs: list = field(default_factory=list)
    on_fail: str | None = None
    tools: dict = field(default_factory=dict)
    gates: list = field(default_factory=list)
    implied: bool = False

    def config_hash(self) -> str:
        """Hash of the stage definition and its gates: editing a gate makes a passed stage stale."""
        d = asdict(self)
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()


@dataclass
class Fixer:
    action: str
    run: str
    timeout: float = 600
    idempotent: bool = False
    retries: int = 2
    transient_patterns: list = field(default_factory=list)


@dataclass
class Graph:
    name: str
    path: Path
    stages: dict            # key -> Stage, in file order
    fixers: dict            # action -> Fixer
    order: list             # topological order (file order breaks ties)
    implied: bool = False   # True when the file has only [[gate]] tables (bdgen format)

    def upstream(self, key) -> list:
        """Every stage ``key`` depends on, directly or not, in topological order."""
        seen, todo = set(), list(self.stages[key].depends_on)
        while todo:
            k = todo.pop()
            if k not in seen:
                seen.add(k)
                todo.extend(self.stages[k].depends_on)
        return [k for k in self.order if k in seen]


def _check(table, spec, where):
    if not isinstance(table, dict):
        raise HarnessError(f"{where}: must be a table")
    unknown = sorted(set(table) - set(spec))
    if unknown:
        raise HarnessError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(spec))}")
    for k, typ in spec.items():
        if k in table and (not isinstance(table[k], typ) or (typ is not bool and isinstance(table[k], bool))):
            raise HarnessError(f"{where}: {k} has the wrong type ({type(table[k]).__name__})")
    for k in ("depends_on", "inputs", "outputs", "transient_patterns"):
        if k in table and not all(isinstance(x, str) for x in table[k]):
            raise HarnessError(f"{where}: {k} must be a list of strings")


def load_graph(design, file="stages.toml") -> Graph:
    """Load ``design/file``; raise HarnessError (exit 2) on any structural problem."""
    design = Path(design)
    path = Path(file) if Path(file).is_absolute() else design / file
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(f"no stages file: {path}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise HarnessError(f"{path}: {e}") from None
    _check(cfg, TOP, path.name)
    dcfg = cfg.get("design", {})
    _check(dcfg, DESIGN, "[design]")
    stages: dict = {}
    for i, t in enumerate(cfg.get("stage", [])):
        _check(t, STAGE, f"[[stage]] #{i + 1}")
        if not t.get("key"):
            raise HarnessError(f"[[stage]] #{i + 1}: key is required")
        if t["key"] in stages:
            raise HarnessError(f"[[stage]] {t['key']!r}: duplicate key")
        stages[t["key"]] = Stage(**t)
    implied = not stages
    for i, t in enumerate(cfg.get("gate", [])):
        where = f"[[gate]] #{i + 1} ({t.get('name', '?') if isinstance(t, dict) else '?'})"
        _check(t, GATE, where)
        if not t.get("stage") or not t.get("name"):
            raise HarnessError(f"{where}: stage and name are required")
        if bool(t.get("run")) == bool(t.get("signoff")):
            raise HarnessError(f"{where}: needs exactly one of run or signoff")
        if "contains" in t and not t.get("signoff"):
            raise HarnessError(f"{where}: contains needs signoff")
        if t["stage"] not in stages:
            if not implied:
                raise HarnessError(f"{where}: unknown stage {t['stage']!r}; stages: {', '.join(stages)}")
            stages[t["stage"]] = Stage(key=t["stage"], implied=True)
        g = Gate(**t)
        if any(x.name == g.name for x in stages[g.stage].gates):
            raise HarnessError(f"{where}: duplicate gate name in stage {g.stage!r}")
        stages[g.stage].gates.append(g)
    for s in stages.values():
        for d in s.depends_on:
            if d not in stages or d == s.key:
                raise HarnessError(f"stage {s.key!r}: depends_on {d!r} is not another stage")
        if s.on_fail is not None and s.on_fail not in stages:
            raise HarnessError(f"stage {s.key!r}: on_fail {s.on_fail!r} is not a stage")
    fixers: dict = {}
    for i, t in enumerate(cfg.get("fixer", [])):
        _check(t, FIXER, f"[[fixer]] #{i + 1}")
        if not t.get("action") or not t.get("run"):
            raise HarnessError(f"[[fixer]] #{i + 1}: action and run are required")
        if t["action"] in fixers:
            raise HarnessError(f"[[fixer]] {t['action']!r}: duplicate action")
        fixers[t["action"]] = Fixer(**t)
    return Graph(dcfg.get("name", design.resolve().name), path, stages, fixers, _topo(stages), implied)


def _topo(stages) -> list:
    index = {k: i for i, k in enumerate(stages)}
    indeg = {k: len(set(s.depends_on)) for k, s in stages.items()}
    order, ready = [], [k for k, n in indeg.items() if n == 0]
    while ready:
        ready.sort(key=index.get)
        k = ready.pop(0)
        order.append(k)
        for k2, s in stages.items():
            if k in s.depends_on:
                indeg[k2] -= 1
                if indeg[k2] == 0:
                    ready.append(k2)
    if len(order) != len(stages):
        cyc = [k for k in stages if k not in order]
        raise HarnessError(f"stage graph has a cycle through: {', '.join(cyc)}")
    return order
