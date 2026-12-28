import json

import pytest

from harness import HarnessError, load_graph
from harness.tests.conftest import PY, fail_cmd, ok_cmd, write


def test_bdgen_gate_only_format(design, cli):
    write(design, "docs/requirements.md", "Status: agreed\n")
    write(design, "stages.toml", f"""
        [design]
        name = "my-board"

        [[gate]]
        stage = "requirements"
        name = "requirements agreed"
        signoff = "docs/requirements.md"
        contains = "Status: agreed"

        [[gate]]
        stage = "schematic"
        name = "erc"
        run = '{ok_cmd()}'
        timeout = 60
        heavy = false

        [[gate]]
        stage = "routing"
        name = "drc"
        run = '{fail_cmd()}'
        heavy = true

        [[gate]]
        stage = "requirements"
        name = "second"
        run = '{ok_cmd()}'
    """)
    g = load_graph(design)
    assert g.implied and g.order == ["requirements", "schematic", "routing"]
    assert all(not s.depends_on for s in g.stages.values())
    code, out = cli("run", "--all")
    assert code == 1 and "STAGE routing: fail" in out and "stage reached: schematic" in out
    code, out = cli("run", "--all", "--quick")
    assert "STAGE routing: not-run" in out
    ck = json.loads((design / ".harness/checkpoint.json").read_text())
    assert ck["stages"]["requirements"]["status"] == "pass" and ck["design"] == "my-board"


def test_dag_order_and_dependencies(design, cli):
    write(design, "stages.toml", f"""
        [[stage]]
        key = "layout"
        depends_on = ["schematic"]
        [[stage]]
        key = "requirements"
        [[stage]]
        key = "schematic"
        depends_on = ["requirements"]
        on_fail = "requirements"
        [[gate]]
        stage = "requirements"
        name = "r"
        run = '{fail_cmd()}'
        [[gate]]
        stage = "schematic"
        name = "s"
        run = '{ok_cmd()}'
        [[gate]]
        stage = "layout"
        name = "l"
        run = '{ok_cmd()}'
    """)
    g = load_graph(design)
    assert g.order == ["requirements", "schematic", "layout"] and g.upstream("layout") == ["requirements",
                                                                                          "schematic"]
    code, out = cli("run", "schematic")
    assert code == 1 and "blocked by requirements" in out
    assert not (design / ".harness/violations/schematic.s.json").exists()
    code, out = cli("run", "--all")
    assert "STAGE requirements: fail" in out and "STAGE layout: blocked by schematic" in out
    assert "STAGE schematic: blocked by requirements" in out


def test_route_to_on_fail(design, cli):
    write(design, "stages.toml", f"""
        [[stage]]
        key = "a"
        [[stage]]
        key = "b"
        depends_on = ["a"]
        on_fail = "a"
        [[gate]]
        stage = "a"
        name = "ok"
        run = '{ok_cmd()}'
        [[gate]]
        stage = "b"
        name = "bad"
        run = '{fail_cmd()}'
    """)
    code, out = cli("run", "--all")
    assert code == 1 and "STAGE b: fail (route to a)" in out


@pytest.mark.parametrize("body, msg", [
    ('[[stage]]\nkey = "a"\ndepends_on = ["b"]\n[[stage]]\nkey = "b"\ndepends_on = ["a"]\n', "cycle"),
    ('[[stage]]\nkey = "a"\ndepends_on = ["zz"]\n', "depends_on"),
    ('[[stage]]\nkey = "a"\non_fail = "zz"\n', "on_fail"),
    ('[[stage]]\nkey = "a"\nflavour = 1\n', "unknown key"),
    ('[[gate]]\nstage = "a"\nname = "g"\nrun = "x"\nretry = 3\n', "unknown key"),
    ('[design]\nname = "x"\nowner = "me"\n', "unknown key"),
    ('[[transition]]\nfrom = "a"\n', "unknown key"),
    ('[[stage]]\nkey = "a"\n[[gate]]\nstage = "b"\nname = "g"\nrun = "x"\n', "unknown stage"),
    ('[[gate]]\nstage = "a"\nname = "g"\nrun = "x"\nsignoff = "y"\n', "exactly one"),
    ('[[gate]]\nstage = "a"\nname = "g"\nrun = "x"\ntimeout = "long"\n', "wrong type"),
    ('[[fixer]]\naction = "set-field"\n', "required"),
    ('this is = not toml [', "stages.toml"),
])
def test_invalid_graphs_exit_2(design, cli, body, msg):
    write(design, "stages.toml", body)
    with pytest.raises(HarnessError, match=msg):
        load_graph(design)
    code, out = cli("status")
    assert code == 2 and msg in out


def test_missing_stages_file_and_unknown_stage(design, cli):
    assert cli("status")[0] == 2
    write(design, "stages.toml", f'[[gate]]\nstage = "a"\nname = "g"\nrun = \'{ok_cmd()}\'\n')
    assert cli("run", "nope")[0] == 2


def test_stage_without_gates_never_passes(design, cli):
    write(design, "stages.toml", '[[stage]]\nkey = "empty"\n')
    code, out = cli("run", "empty")
    assert code == 1 and "STAGE empty: fail" in out


def test_gate_violations_file_and_vars(design, cli):
    write(design, "tools/check.py", """
        import json, sys
        out, root = sys.argv[1], sys.argv[2]
        json.dump({"violations": [{"rule": "bom.x", "severity": "error", "message": root, "refs": ["R1"]}]},
                  open(out, "w"))
        sys.exit(1)
    """)
    write(design, "stages.toml", f"""
        [[gate]]
        stage = "bom"
        name = "bom check"
        run = '{PY} -I tools/check.py {{violations}} {{fw}}'
    """)
    code, out = cli("run", "bom", "--var", "fw=FRAMEWORK_ROOT")
    assert code == 1
    vs = json.loads((design / ".harness/violations/bom.bom-check.json").read_text())
    assert len(vs) == 1 and vs[0]["id"] == "bom.x" and vs[0]["message"] == "FRAMEWORK_ROOT"
    assert vs[0]["criterion"] == "bom check" and vs[0]["location"]["ref"] == "R1"


def test_failed_gate_without_violations_gets_one(design, cli):
    write(design, "stages.toml", f'[[gate]]\nstage = "a"\nname = "g"\nrun = \'{fail_cmd(3)}\'\n')
    cli("run", "a")
    vs = json.loads((design / ".harness/violations/a.g.json").read_text())
    assert vs[0]["id"] == "a.gate-failed" and "exit 3" in vs[0]["message"]


def test_validate_and_entry_point(design):
    import subprocess
    import sys
    from pathlib import Path
    write(design, "stages.toml", f'[[gate]]\nstage = "a"\nname = "g"\nrun = \'{ok_cmd()}\'\n')
    pkg_root = Path(__file__).resolve().parents[2]
    r = subprocess.run([sys.executable, "-m", "harness", "validate", "--design", str(design)], cwd=pkg_root,
                       capture_output=True, text=True)
    assert r.returncode == 0 and "a: 1 gate(s)" in r.stdout
    r = subprocess.run([sys.executable, "-m", "harness", "frobnicate"], cwd=pkg_root, capture_output=True)
    assert r.returncode == 2


def test_paths_with_spaces_and_literal_braces(tmp_path, capsys):
    from harness.cli import main
    d = tmp_path / "my design"
    write(d, "stages.toml", f"""
        [[gate]]
        stage = "a"
        name = "g"
        run = '''{PY} -c "import json,sys; d={{'k': 1}}; json.dump([], open(sys.argv[1],'w'))" {{violations}}'''
    """)
    assert main(["run", "a", "--design", str(d)]) == 0
    assert (d / ".harness/violations/a.g.json").read_text().strip() == "[]"
