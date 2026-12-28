import json

from harness.tests.conftest import PY, write

GATE = """
import json, sys
mode, out = sys.argv[1], sys.argv[2]
value = open('bom.csv').read().strip()
n = open('n.txt').read().strip() if mode == 'drift' else ''
viols = []
if value != 'good':
    params = {'file': 'bom.csv', 'value': 'good'} if mode != 'drift' else {'file': 'bom.csv', 'value': 'v' + n}
    viols.append({'id': 'bom.value', 'message': 'value is ' + value, 'location': {'file': 'bom.csv'},
                  'fix': [{'action': 'set-value', 'params': params, 'confidence': float(sys.argv[3]),
                           'touches': sys.argv[4].split(','), 'mechanical': True}], 'reverify': ['bom']})
json.dump(viols, open(out, 'w'))
sys.exit(1 if viols else 0)
"""
FIXER = """
import sys
f, value = sys.argv[1], sys.argv[2]
open(f, 'w').write(value)
if len(sys.argv) > 3:
    open(sys.argv[3], 'w').write('oops')
if value.startswith('v'):
    open('n.txt', 'w').write(str(int(open('n.txt').read()) + 1))
"""


def _design(design, mode="fix", confidence=0.9, touches="bom.csv", extra=""):
    write(design, "gate.py", GATE)
    write(design, "fixer.py", FIXER)
    write(design, "bom.csv", "bad\n")
    write(design, "n.txt", "0")
    write(design, "stages.toml", f"""
        [[stage]]
        key = "bom"
        inputs = ["bom.csv"]
        [[gate]]
        stage = "bom"
        name = "values"
        run = '{PY} -I gate.py {mode} {{violations}} {confidence} {touches}'
        [[fixer]]
        action = "set-value"
        run = '{PY} -I fixer.py {{file}} {{value}} {extra}'
        idempotent = true
    """)


def _blocker(design):
    return json.loads((design / ".harness/blocker.json").read_text())


def test_repair_reaches_green(design, cli):
    _design(design)
    code, out = cli("repair", "bom")
    assert code == 0 and "green" in out and "1 -> 0" in out
    assert (design / "bom.csv").read_text() == "good"
    assert not (design / ".harness/blocker.md").exists()
    ops = [json.loads(x) for x in (design / ".harness/ops.jsonl").read_text().splitlines()]
    assert any(o["op_id"].startswith("fix:bom:1:set-value") for o in ops)
    ck = json.loads((design / ".harness/checkpoint.json").read_text())
    assert ck["stages"]["bom"]["status"] == "pass"


def test_repair_stops_on_no_progress(design, cli):
    _design(design, mode="drift", touches="bom.csv,n.txt")
    code, out = cli("repair", "bom", "--max-iter", "10")
    b = _blocker(design)
    assert code == 1 and b["reason"] == "no progress" and b["error_history"] == [1, 1, 1]
    assert len(b["tried"]) == 2 and b["remaining"][0]["id"] == "bom.value"
    md = (design / ".harness/blocker.md").read_text()
    assert "Stopped: no progress" in md and "Suggested human action" in md and "bom.value" in md


def test_repair_stops_on_budget(design, cli):
    _design(design)
    code, _ = cli("repair", "bom", "--budget-s", "0")
    assert code == 1 and _blocker(design)["reason"] == "budget"
    assert (design / "bom.csv").read_text().strip() == "bad"


def test_repair_stops_on_max_iter(design, cli):
    _design(design)
    code, _ = cli("repair", "bom", "--max-iter", "0")
    assert code == 1 and _blocker(design)["reason"] == "max-iter"


def test_low_confidence_is_not_applied(design, cli):
    _design(design, confidence=0.5)
    code, _ = cli("repair", "bom")
    assert code == 1 and _blocker(design)["reason"] == "no applicable fix" and _blocker(design)["tried"] == []
    code, _ = cli("repair", "bom", "--min-confidence", "0.4")
    assert code == 0


def test_fix_touching_outside_design_is_refused(design, cli):
    _design(design, touches="../elsewhere.csv")
    code, _ = cli("repair", "bom")
    assert code == 1 and _blocker(design)["reason"] == "no applicable fix"


def test_fixer_writing_outside_touches_stops(design, cli):
    _design(design, extra="other.txt")
    code, _ = cli("repair", "bom")
    b = _blocker(design)
    assert code == 1 and b["reason"] == "touched outside"
    assert "other.txt" in b["tried"][0]["outside_touches"]


def test_dry_run_changes_nothing(design, cli):
    _design(design)
    code, out = cli("repair", "bom", "--dry-run")
    assert code == 1 and "would apply set-value" in out
    assert (design / "bom.csv").read_text().strip() == "bad" and not (design / ".harness/blocker.md").exists()


def test_fixer_placeholder_covered_by_var(tmp_path):
    """A {NAME} in a fixer command is satisfied by --var NAME=... as well as by the fix params (v0.1.1)."""
    from types import SimpleNamespace
    from harness.repair import pick_fixes
    fixers = {"tidy": SimpleNamespace(run="python {bdgen}/tools/tidy.py --ref {ref}", idempotent=True)}
    viol = {"id": "x", "fix": [{"action": "tidy", "params": {"ref": "R1"}, "confidence": 0.9,
                                "touches": ["board.kicad_pcb"], "mechanical": True}]}
    assert pick_fixes([viol], fixers, 0.7, [], tmp_path) == []
    assert len(pick_fixes([viol], fixers, 0.7, [], tmp_path, vars={"bdgen": "/fw"})) == 1
