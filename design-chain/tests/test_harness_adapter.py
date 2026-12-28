"""The bridge to the harness runtime: violations, the fixer, the graphs, the suite.

Each test states the property it holds. The adapter decides which findings may be
changed without judgement, so most of what is asserted here is a boundary: what
is mechanical, what is not, and that a mechanical edit changes exactly one number
and keeps the reasoning written beside it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from picchain import harness_adapter as ha
from picchain.config import Design

ROOT = Path(__file__).resolve().parents[2]
MINIMAL = ROOT / "examples" / "minimal_ridge"
CASES = ROOT / "regress" / "cases"

harness = ha.import_harness()
needs_harness = pytest.mark.skipif(harness is None, reason="the vendored harness/ is not importable")


def _env_with_this_python() -> dict:
    """Gate and case commands call `python`; make it this interpreter."""
    env = dict(os.environ)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


def _convert(case: str, stages: str):
    d = CASES / case
    design = Design.load(d / "design.yaml")
    doc = json.loads((d / "metrics.json").read_text(encoding="utf-8"))
    return ha.metrics_violations(doc, design, "design.yaml", stages.split(","),
                                 ha.Ranges(d / "design.yaml"))


# --- violations --------------------------------------------------------------

@needs_harness
@pytest.mark.parametrize("case,stages", [
    ("kappa-crosscheck-unresolved", "fdtd"),
    ("drc-deck-not-run-is-not-a-pass", "drc"),
    ("drc-deck-rules-on-empty-layers", "drc"),
])
def test_every_violation_the_adapter_emits_is_valid_harness_schema(case, stages):
    viols = _convert(case, stages)
    assert viols
    for v in viols:
        assert harness.validate_violation(v) == [], v


def test_an_unresolved_kappa_comparison_is_not_reported_as_a_disagreement():
    """T018: a comparison the mesh cannot resolve establishes neither agreement
    nor disagreement, so it must not carry the disagreement finding."""
    ids = {v["id"] for v in _convert("kappa-crosscheck-unresolved", "fdtd")}
    assert "fdtd.bandstructure-unresolved" in ids
    assert "xcheck.kappa-disagreement" not in ids


def test_the_resolution_fix_is_mechanical_and_bounded():
    v = next(v for v in _convert("kappa-crosscheck-unresolved", "fdtd")
             if v["id"] == "fdtd.bandstructure-unresolved")
    fix = v["fix"][0]
    assert fix["mechanical"] and fix["action"] == "set-field"
    assert fix["params"]["assign"] == "fdtd.resolution=30"
    assert fix["touches"] == ["design.yaml"]


def test_a_converged_kappa_disagreement_is_a_finding_never_a_fix():
    """T025, T026: the disagreement is never closed by changing a number."""
    d = CASES / "kappa-crosscheck-unresolved"
    design = Design.load(d / "design.yaml")
    doc = json.loads((d / "metrics.json").read_text(encoding="utf-8"))
    doc["metrics"]["fdtd"]["convergence"].update(mesh_shift_per_cm=0.5, resolved=True)
    viols = ha.metrics_violations(doc, design, "design.yaml", ["fdtd"], ha.Ranges(d / "design.yaml"))
    v = next(v for v in viols if v["id"] == "xcheck.kappa-disagreement")
    assert v["severity"] == "warning"
    assert all(not f["mechanical"] for f in v["fix"])


def test_a_foundry_deck_that_did_not_run_fails_the_gate_even_when_the_smoke_rules_pass():
    viols = _convert("drc-deck-not-run-is-not-a-pass", "drc")
    errors = [v for v in viols if v["severity"] == "error"]
    assert [v["id"] for v in errors] == ["drc.deck-not-run"]


def test_a_span_too_narrow_is_widened_with_the_step_held():
    """The sweep is widened and its point spacing kept, so the width is resolved
    no more coarsely than before."""
    design = Design.load(CASES / "grating-span-never-reaches-half-power" / "design.yaml")
    sec = {"enabled": True, "fwhm_GHz": float("nan"), "peak_reflectivity": 0.66,
           "transform_limit_fwhm_GHz": 270.0}
    (v,) = ha._grating(sec, design, "design.yaml", ha.Ranges(MINIMAL / "design.yaml"))
    assert v["fix"][0]["params"]["assign"] == "grating.span_GHz=320.0;grating.points=801"


def test_the_span_fix_stops_at_the_end_of_its_range(tmp_path):
    (tmp_path / "fix_ranges.toml").write_text('[ranges]\n"grating.span_GHz" = [100.0, 160.0]\n')
    design = Design.load(CASES / "grating-span-never-reaches-half-power" / "design.yaml")
    sec = {"enabled": True, "fwhm_GHz": float("nan"), "peak_reflectivity": 0.66}
    (v,) = ha._grating(sec, design, "design.yaml", ha.Ranges(tmp_path / "design.yaml"))
    assert not v["fix"][0]["mechanical"]


def test_shortening_a_taper_is_mechanical_only_inside_a_declared_range(tmp_path):
    """Without a declared range the change alters the taper's adiabaticity,
    which is a judgement."""
    src = CASES / "preflight-taper-longer-than-feed"
    design = Design.load(src / "design.yaml")
    with_range = ha.preflight_violations(design, "design.yaml", ha.Ranges(src / "design.yaml"))
    without = ha.preflight_violations(design, "design.yaml", ha.Ranges(tmp_path / "design.yaml"))
    assert with_range[0]["fix"][0]["mechanical"] is True
    assert with_range[0]["fix"][0]["params"]["assign"] == "layout.taper_length_um=189.0"
    assert without[0]["fix"][0]["mechanical"] is False


def test_a_suspected_unit_error_is_suggested_and_never_applied():
    design = Design.load(CASES / "preflight-unit-magnitude" / "design.yaml")
    viols = ha.preflight_violations(design, "design.yaml", ha.Ranges(Path("nowhere/design.yaml")))
    v = next(v for v in viols if v["id"] == "preflight.declared_magnitudes_are_plausible")
    assert v["fix"][0]["action"] == "check-unit" and not v["fix"][0]["mechanical"]
    assert "1" in v["fix"][0]["params"]["suggestion"]


def test_a_partial_run_grades_only_the_targets_of_its_own_stages():
    """An unmet requirement is reported by the stage that computes it, and a
    stage that did not run is not charged with a missing metric."""
    design = Design.load(MINIMAL / "design.yaml")
    doc = {"status": "ok", "warning_records": [],
           "metrics": {"mode": {"n_guided_modes": 2}}}
    viols = ha.metrics_violations(doc, design, "design.yaml", ["mode"], ha.Ranges(MINIMAL / "x"))
    assert [(v["id"], v["location"]["ref"]) for v in viols] == [("target.unmet", "mode.n_guided_modes")]


# --- the fixer -----------------------------------------------------------------

YAML = """\
# top comment
grating:
  enabled: true
  span_GHz: 160.0               # why this number
  points: 401
# a comment between blocks
cavity:
  enabled: false
"""


def test_a_scalar_is_replaced_and_its_comment_kept():
    out, old = ha.set_yaml_scalar(YAML, "grating.span_GHz", "320.0", "harness repair")
    assert old == "160.0"
    assert "  span_GHz: 320.0  # why this number; harness repair, was 160.0\n" in out
    assert out.replace("320.0  # why this number; harness repair, was 160.0",
                       "160.0               # why this number") == YAML


def test_an_absent_key_is_inserted_in_its_own_block():
    out, old = ha.set_yaml_scalar(YAML, "cavity.feed_length_um", "500.0")
    assert old is None
    assert "cavity:\n  enabled: false\n  feed_length_um: 500.0\n" in out
    out, _ = ha.set_yaml_scalar(YAML, "taper.n_slices", "32")
    assert out.endswith("taper:\n  n_slices: 32\n")
    out, _ = ha.set_yaml_scalar(YAML, "grating.order", "1")
    assert "  points: 401\n  order: 1\n# a comment between blocks" in out


def test_an_inline_mapping_is_refused_rather_than_rewritten():
    with pytest.raises(ValueError):
        ha.set_yaml_scalar("electrodes: {enabled: false}\n", "electrodes.gap_um", "5.0")


def test_the_fixer_changes_the_design_and_nothing_else(tmp_path):
    shutil.copy(MINIMAL / "design.yaml", tmp_path / "design.yaml")
    before = (tmp_path / "design.yaml").read_text(encoding="utf-8")
    p = str(tmp_path / "design.yaml")
    assert ha.main(["set-field", p, "--assign", "grating.span_GHz=7000.0;grating.points=4668",
                    "--reason", "test"]) == 0
    d = Design.load(tmp_path / "design.yaml")
    assert d.grating.span_GHz == 7000.0 and d.grating.points == 4668
    after = (tmp_path / "design.yaml").read_text(encoding="utf-8")
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert len(changed) == 2 and len(before.splitlines()) == len(after.splitlines())
    assert sorted(x.name for x in tmp_path.iterdir()) == ["design.yaml"]


def test_the_fixer_refuses_an_edit_that_breaks_the_design(tmp_path):
    shutil.copy(MINIMAL / "design.yaml", tmp_path / "design.yaml")
    before = (tmp_path / "design.yaml").read_text(encoding="utf-8")
    assert ha.main(["set-field", str(tmp_path / "design.yaml"), "--assign", "grating.order=abc"]) == 1
    assert (tmp_path / "design.yaml").read_text(encoding="utf-8") == before
    assert sorted(x.name for x in tmp_path.iterdir()) == ["design.yaml"]


# --- the stage graphs ----------------------------------------------------------

@needs_harness
@pytest.mark.parametrize("where", [MINIMAL, ROOT / "projects" / "_template"])
def test_the_stage_graph_mirrors_the_chain(where):
    """Every harness stage is a picchain stage (or preflight), and every picchain
    dependency of a stage is upstream of it in the graph."""
    from picchain.stages import DEPENDENCIES, STAGES
    g = harness.load_graph(where)
    assert g.order[0] == "preflight"
    for key in g.order[1:]:
        assert key in STAGES, key
        up = set(g.upstream(key))
        for dep in DEPENDENCIES[key]:
            if dep in g.stages:
                assert dep in up, (key, dep)
    for s in g.stages.values():
        for gate in s.gates:
            assert "picchain.harness_adapter" in gate.run
    assert set(g.fixers) == {"set-field"}


@needs_harness
def test_the_minimal_graph_names_the_stages_the_design_declares():
    g = harness.load_graph(MINIMAL)
    d = Design.load(MINIMAL / "design.yaml")
    assert g.order == ["preflight"] + list(d.stages)


@needs_harness
def test_the_repair_loop_widens_a_narrow_span_and_goes_green(tmp_path, monkeypatch):
    """End to end on a coarse-mesh copy: the grating gate fails on a nan FWHM,
    the loop applies the one mechanical fix, and the gate passes."""
    for f in ("stages.toml", "fix_ranges.toml"):
        shutil.copy(MINIMAL / f, tmp_path / f)
    shutil.copy(CASES / "grating-span-never-reaches-half-power" / "design.yaml", tmp_path / "design.yaml")
    monkeypatch.setenv("PATH", _env_with_this_python()["PATH"])
    g = harness.load_graph(tmp_path)
    ck = harness.load_checkpoint(tmp_path, g.name)
    res = harness.run_stages(tmp_path, g, ck, mode="all")
    assert res["statuses"]["grating"] == "fail"
    out = harness.repair(tmp_path, g, ck, "grating")
    assert out["status"] == "green", out
    assert [t["action"] for t in out["tried"]] == ["set-field"]
    assert out["tried"][0]["changed"] == ["design.yaml"]
    text = (tmp_path / "design.yaml").read_text(encoding="utf-8")
    assert "span_GHz: 320.0  # the default, too narrow for a 500 um mirror; harness repair" in text


# --- the regression suite ------------------------------------------------------

@needs_harness
def test_the_regression_suite_passes(tmp_path):
    """`python -m harness regress` over regress/cases: every active case passes
    and every expected failure still fails for its stated reason."""
    out = tmp_path / "regress.json"
    p = subprocess.run([sys.executable, "-m", "harness", "regress", "--json", str(out)], cwd=ROOT,
                       env=_env_with_this_python(), capture_output=True, text=True, timeout=900)
    assert p.returncode == 0, p.stdout + p.stderr
    res = json.loads(out.read_text(encoding="utf-8"))
    assert res["totals"]["fail"] == 0 and res["totals"]["unexpected-pass"] == 0
    assert len(res["cases"]) >= 6
