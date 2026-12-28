import json
import os

import pytest

from harness import atomic_write_json, compute_status, load_checkpoint, load_graph
from harness.tests.conftest import PY, fail_cmd, ok_cmd, write

COUNTER = f"{PY} -I count.py"


def _design(design, a_cmd=None):
    write(design, "count.py", """
        import sys
        p = 'runs.txt'
        try:
            n = int(open(p).read())
        except OSError:
            n = 0
        open(p, 'w').write(str(n + 1))
    """)
    write(design, "hw/a.kicad_sch", "v1\n")
    write(design, "docs/req.md", "Status: agreed\n")
    write(design, "stages.toml", f"""
        [design]
        name = "ck-board"
        [[stage]]
        key = "requirements"
        [[stage]]
        key = "schematic"
        depends_on = ["requirements"]
        inputs = ["hw/*.kicad_sch"]
        outputs = ["out/*.net"]
        [[stage]]
        key = "layout"
        depends_on = ["schematic"]
        [[gate]]
        stage = "requirements"
        name = "agreed"
        signoff = "docs/req.md"
        contains = "Status: agreed"
        [[gate]]
        stage = "schematic"
        name = "erc"
        run = '''{a_cmd or COUNTER}'''
        [[gate]]
        stage = "layout"
        name = "drc"
        run = '{ok_cmd()}'
    """)


def _status(design):
    g = load_graph(design)
    return compute_status(g, load_checkpoint(design), design)


def test_atomic_write(tmp_path, monkeypatch):
    p = tmp_path / ".harness" / "checkpoint.json"
    atomic_write_json(p, {"a": 1})
    assert json.loads(p.read_text()) == {"a": 1}

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_json(p, {"a": 2})
    assert json.loads(p.read_text()) == {"a": 1}
    assert [x.name for x in p.parent.iterdir()] == ["checkpoint.json"]


def test_checkpoint_contents(design, cli):
    _design(design)
    assert cli("run", "--all")[0] == 0
    ck = json.loads((design / ".harness/checkpoint.json").read_text())
    assert ck["schema"] == "harness.checkpoint/1" and ck["harness"] == "0.1.1" and ck["design"] == "ck-board"
    assert ck["stage_reached"] == "layout" and ck["updated"].endswith("Z")
    s = ck["stages"]["schematic"]
    assert list(s["inputs"]) == ["hw/a.kicad_sch"] and len(s["inputs"]["hw/a.kicad_sch"]) == 64
    g = s["gates"][0]
    assert g["name"] == "erc" and g["status"] == "pass" and g["exit"] == 0 and g["violations"] == 0
    assert g["violations_file"] == ".harness/violations/schematic.erc.json"
    ops = (design / ".harness/ops.jsonl").read_text().splitlines()
    assert {"op_id", "cmd", "start", "seconds", "exit", "classification"} <= set(json.loads(ops[0]))


def test_stale_after_input_edit_and_upstream(design, cli):
    _design(design)
    cli("run", "--all")
    assert set(_status(design).values()) == {"pass"}
    write(design, "hw/a.kicad_sch", "v2\n")
    st = _status(design)
    assert st == {"requirements": "pass", "schematic": "stale", "layout": "stale"}
    code, out = cli("status")
    assert code == 1 and "stage reached: requirements" in out
    cli("run", "schematic")
    st = _status(design)
    assert st["schematic"] == "pass" and st["layout"] == "stale"  # upstream re-ran with new inputs
    write(design, "docs/req.md", "Status: agreed (edited)\n")
    assert _status(design)["requirements"] == "stale"


def test_gate_edit_makes_stale(design, cli):
    _design(design)
    cli("run", "--all")
    text = (design / "stages.toml").read_text().replace('name = "drc"', 'name = "drc v2"')
    (design / "stages.toml").write_text(text)
    assert _status(design)["layout"] == "stale"


def test_resume_skips_unchanged(design, cli):
    _design(design)
    cli("run", "--all")
    assert (design / "runs.txt").read_text() == "1"
    code, out = cli("run", "--all", "--resume")
    assert code == 0 and "skipped (pass, unchanged)" in out and (design / "runs.txt").read_text() == "1"
    cli("run", "--all")
    assert (design / "runs.txt").read_text() == "2"
    write(design, "hw/a.kicad_sch", "v3\n")
    code, out = cli("run", "--all", "--resume")
    assert (design / "runs.txt").read_text() == "3" and "STAGE requirements: skipped" in out


def test_run_next(design, cli):
    _design(design)
    code, out = cli("run", "--next")
    assert code == 0 and "STAGE requirements: pass" in out and "schematic" not in out.split("stage reached")[0]
    cli("run", "--next")
    cli("run", "--next")
    code, out = cli("run", "--next")
    assert code == 0 and "every stage passed" in out


def test_notes_and_brief(design, cli):
    viol = (f"{PY} -c \"import json,sys; json.dump([{{'id':'erc.pin-open','message':'U1.3 open',"
            f"'location':{{'ref':'U1'}}}}], open(sys.argv[1],'w')); sys.exit(1)\" {{violations}}")
    _design(design, a_cmd=viol)
    cli("run", "--all")
    assert cli("note", "decision", "Use 0402 passives", "--stage", "schematic", "--rejected", "0201",
               "--why", "assembly yield")[0] == 0
    assert cli("note", "question", "Which connector?", "--stage", "layout", "--owner", "owner")[0] == 0
    assert cli("note", "question", "x", "--stage", "nope")[0] == 2
    code, out = cli("brief", "--json", str(design / "brief.json"))
    assert code == 0
    assert "Stage reached: **requirements**" in out and "Next stage to work on: schematic" in out
    assert "erc.pin-open" in out and "ref=U1" in out
    assert "Which connector? (owner: owner" in out and "Use 0402 passives; rejected: 0201; why: assembly yield" in out
    data = json.loads((design / "brief.json").read_text())
    assert data["failing"][0]["gate"] == "erc" and data["statuses"]["layout"] == "not-run"


def test_corrupt_checkpoint_is_exit_2(design, cli):
    _design(design)
    write(design, ".harness/checkpoint.json", "{not json")
    assert cli("status")[0] == 2


def test_fail_status_and_json(design, cli):
    _design(design, a_cmd=fail_cmd())
    code, _ = cli("run", "--all", "--json", str(design / "r.json"))
    data = json.loads((design / "r.json").read_text())
    assert code == 1 and data["statuses"]["schematic"] == "fail" and data["stage_reached"] == "requirements"
