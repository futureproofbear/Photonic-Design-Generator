import json
import sys

from harness import run_tool
from harness.tests.conftest import PY, write

FLAKY = """
import sys
p = 'n.txt'
try:
    n = int(open(p).read())
except OSError:
    n = 0
open(p, 'w').write(str(n + 1))
if n < int(sys.argv[1]):
    print(sys.argv[2], file=sys.stderr)
    sys.exit(3)
"""


def _ops(tmp_path):
    return [json.loads(x) for x in (tmp_path / ".harness/ops.jsonl").read_text().splitlines()]


def _run(tmp_path, fails, msg, **kw):
    write(tmp_path, "flaky.py", FLAKY)
    kw.setdefault("idempotent", True)
    return run_tool(f'{PY} -I flaky.py {fails} "{msg}"', op_id="t", timeout=30, cwd=str(tmp_path), backoff_s=0,
                    **kw)


def test_ok_logged_once(tmp_path):
    r = _run(tmp_path, 0, "x")
    assert r.ok and r.attempts == 1 and r.exit == 0
    ops = _ops(tmp_path)
    assert len(ops) == 1 and ops[0]["classification"] == "ok" and ops[0]["op_id"] == "t"


def test_transient_retried_until_ok(tmp_path):
    r = _run(tmp_path, 2, "FlexLM: license server unavailable")
    assert r.ok and r.attempts == 3
    assert [o["classification"] for o in _ops(tmp_path)] == ["transient", "transient", "ok"]


def test_transient_gives_up_after_retries(tmp_path):
    r = _run(tmp_path, 9, "Connection refused", retries=1)
    assert r.classification == "transient" and r.attempts == 2


def test_logical_not_retried(tmp_path):
    r = _run(tmp_path, 9, "SyntaxError in design file")
    assert r.classification == "logical" and r.attempts == 1 and r.exit == 3


def test_custom_transient_pattern(tmp_path):
    r = _run(tmp_path, 1, "solver busy, try later", transient_patterns=[r"solver busy"])
    assert r.ok and r.attempts == 2


def test_non_idempotent_needs_check_before_retry(tmp_path):
    r = _run(tmp_path, 1, "network is unreachable", idempotent=False)
    assert r.attempts == 1 and r.classification == "transient"
    (tmp_path / "n.txt").unlink()
    calls = []
    r = _run(tmp_path, 1, "network is unreachable", idempotent=False,
             check_before_retry=lambda: calls.append(1) or False)
    assert r.attempts == 1 and calls == [1]
    (tmp_path / "n.txt").unlink()
    r = _run(tmp_path, 1, "network is unreachable", idempotent=False, check_before_retry=lambda: True)
    assert r.ok and r.attempts == 2


def test_timeout_is_transient(tmp_path):
    r = run_tool([sys.executable, "-c", "import time; time.sleep(20)"], op_id="slow", idempotent=True, timeout=1,
                 retries=0, cwd=str(tmp_path))
    assert r.exit is None and r.classification == "transient" and r.seconds < 15
    assert _ops(tmp_path)[0]["exit"] is None


def test_missing_program_is_logical(tmp_path):
    r = run_tool(["definitely-not-a-program-xyz"], op_id="x", idempotent=True, timeout=5, cwd=str(tmp_path))
    assert r.classification == "logical" and r.attempts == 1
