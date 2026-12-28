import pytest

from harness import HarnessError, make_violation, normalize, register_adapter, validate_violation
from harness.tests.conftest import write


def test_make_and_validate():
    v = make_violation("bom.tolerance-mismatch", "R1001 tolerance", stage="bom", criterion="BOM tolerance",
                       location={"file": "bom/proto.csv", "ref": "R1001", "line": 12},
                       fix=[{"action": "set-field", "params": {"ref": "R1001"}, "confidence": 0.9,
                             "touches": ["bom/proto.csv"], "mechanical": True}], reverify=["bom"])
    assert v["schema"] == "harness.violation/1"
    assert validate_violation(v) == []
    bad = dict(v, severity="fatal", fix=[{"action": "x", "params": {}, "confidence": 2, "touches": [],
                                          "mechanical": True}])
    errs = validate_violation(bad)
    assert any("severity" in e for e in errs) and any("confidence" in e for e in errs)


def test_normalize_fills_defaults_and_aliases():
    out = normalize({"violations": [{"id": "a.b", "message": "m", "severity": "WARN"}]}, stage="s",
                    criterion="c")
    assert out[0]["severity"] == "warning" and out[0]["stage"] == "s" and out[0]["criterion"] == "c"
    assert out[0]["fix"] == [] and validate_violation(out[0]) == []


def test_bdgen_violation_to_dict():
    raw = [{"rule": "pin.unconnected", "severity": "error", "message": "U1 pin 3 open", "refs": ["U1"],
            "nets": ["VCC"], "fix": {"action": "connect", "net": "VCC"}}]
    for adapter in ("auto", "bdgen"):
        v = normalize(raw, stage="schematic", adapter=adapter)[0]
        assert v["id"] == "pin.unconnected" and v["location"]["ref"] == "U1" and v["location"]["net"] == "VCC"
        assert v["fix"][0]["action"] == "connect" and v["fix"][0]["mechanical"] is False
        assert v["fix"][0]["params"] == {"net": "VCC"}


def test_invalid_item_is_kept_as_bad_violation():
    out = normalize([{"id": "x", "message": "m", "fix": [{"params": {}}]}, "junk"], stage="s")
    assert [v["id"] for v in out] == ["harness.bad-violation", "harness.bad-violation"]


def test_registered_and_module_adapters(tmp_path):
    register_adapter("picchain-test", lambda payload, ctx: ({"id": f"pic.{r['check']}", "message": r["msg"]}
                                                            for r in payload["results"] if not r["ok"]))
    out = normalize({"results": [{"check": "loss", "ok": False, "msg": "3 dB"}, {"check": "x", "ok": True}]},
                    adapter="picchain-test")
    assert [v["id"] for v in out] == ["pic.loss"]
    write(tmp_path, "my_adapters_mod.py", """
        def vivado(payload, ctx):
            for line in payload["lines"]:
                yield {"id": "fpga.timing", "message": line, "severity": "critical"}
    """)
    out = normalize({"lines": ["WNS -0.1"]}, adapter="my_adapters_mod:vivado", design=tmp_path)
    assert out[0]["id"] == "fpga.timing" and out[0]["severity"] == "error"
    with pytest.raises(HarnessError):
        normalize([], adapter="nope")
