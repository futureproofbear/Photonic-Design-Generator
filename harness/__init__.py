"""harness: common runtime for the design frameworks (spec v0.1).

Vendored byte-identical into each framework as ``harness/``. Never edit a vendored copy: extend through the design's
``stages.toml``, ``.harness/boundary.toml``, ``regress/cases/`` and violation adapters (see README.md).
"""
from pathlib import Path

__version__ = (Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip())


class HarnessError(Exception):
    """Usage or environment error (CLI exit 2)."""


from .violation import (SCHEMA as VIOLATION_SCHEMA, make_violation, normalize, register_adapter,  # noqa: E402
                        validate_violation)
from .graph import Fixer, Gate, Graph, Stage, load_graph  # noqa: E402
from .checkpoint import (add_decision, add_question, atomic_write_json, atomic_write_text,  # noqa: E402
                         compute_status, load_checkpoint, save_checkpoint, stage_reached)
from .tools import ToolResult, run_tool  # noqa: E402
from .runner import run_gate, run_stage, run_stages  # noqa: E402
from .repair import repair  # noqa: E402
from .regress import run_regress  # noqa: E402
from .boundary import scan_boundary  # noqa: E402
from .brief import brief  # noqa: E402

__all__ = [
    "__version__", "HarnessError", "VIOLATION_SCHEMA", "make_violation", "normalize", "register_adapter",
    "validate_violation", "Fixer", "Gate", "Graph", "Stage", "load_graph", "add_decision", "add_question",
    "atomic_write_json", "atomic_write_text", "compute_status", "load_checkpoint", "save_checkpoint",
    "stage_reached", "ToolResult", "run_tool", "run_gate", "run_stage", "run_stages", "repair", "run_regress",
    "scan_boundary", "brief",
]
