import json

from harness.tests.conftest import PY, write

TOOL = """
import json, sys
# a toy checker: flags 'bad' in the fixture, prints the id, optionally writes violation JSON
text = open(sys.argv[1]).read()
viols = [{'id': 'fab.comment-without-mpn', 'message': 'bare value'}] if 'bad' in text else []
if len(sys.argv) > 2:
    json.dump(viols, open(sys.argv[2], 'w'))
for v in viols:
    print(v['id'])
sys.exit(1 if viols else 0)
"""


def _case(design, cid, fixture, expect_exit, status="active", reason="", via_file=False, expect=None):
    tail = " {violations}" if via_file else ""
    body = f"""
        id = "{cid}"
        origin = "knowledge/vendor_package.md (lesson 2026-12-12)"
        description = "toy"
        run = '{PY} -I ../../../tool.py fixture.txt{tail}'
        expect_exit = {expect_exit}
        status = "{status}"
    """
    if reason:
        body += f'reason = "{reason}"\n'
    if expect:
        body += f"expect_violations = {json.dumps(expect)}\n"
    write(design, f"regress/cases/{cid}/case.toml", body)
    write(design, f"regress/cases/{cid}/fixture.txt", fixture)


def test_regress_all_outcomes(design, cli):
    write(design, "tool.py", TOOL)
    _case(design, "catches-bad", "bad\n", 1, expect=["fab.comment-without-mpn"], via_file=True)
    _case(design, "catches-bad-text", "bad\n", 1, expect=["fab.comment-without-mpn"])
    _case(design, "regressed", "good\n", 1, expect=["fab.comment-without-mpn"])
    _case(design, "known-gap", "good\n", 1, status="expected-fail", reason="checker cannot see 01005 yet")
    _case(design, "gap-closed", "bad\n", 1, status="expected-fail", reason="was a gap")
    code, out = cli("regress", "--json", str(design / "r.json"))
    assert code == 1
    data = json.loads((design / "r.json").read_text())
    res = {c["id"]: c["result"] for c in data["cases"]}
    assert res == {"catches-bad": "pass", "catches-bad-text": "pass", "regressed": "fail",
                   "known-gap": "expected-fail", "gap-closed": "unexpected-pass"}
    assert data["totals"]["pass"] == 2 and data["totals"]["fail"] == 1 and "seconds" in data["totals"]
    assert "1 unexpected-pass" in out and all("seconds" in c for c in data["cases"])
    assert cli("regress", "--case", "catches-bad")[0] == 0
    assert cli("regress", "--case", "known-gap")[0] == 0
    assert cli("regress", "--case", "gap-closed")[0] == 1
    assert cli("regress", "--case", "missing")[0] == 2


def test_regress_usage_errors(design, cli):
    assert cli("regress")[0] == 2  # no regress/cases folder
    write(design, "tool.py", TOOL)
    _case(design, "no-reason", "good\n", 1, status="expected-fail")
    assert cli("regress")[0] == 2
    write(design, "regress/cases/no-reason/case.toml", 'id = "other"\norigin = "x"\nrun = "x"\n')
    assert cli("regress")[0] == 2
    write(design, "regress/cases/no-reason/case.toml", 'id = "no-reason"\norigin = "x"\nrun = "x"\nwhen = 1\n')
    code, out = cli("regress")
    assert code == 2 and "unknown key" in out
