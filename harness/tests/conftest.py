import sys
import textwrap
from pathlib import Path

import pytest

from harness.cli import main

PY = '"' + sys.executable.replace("\\", "/") + '"'


def ok_cmd():
    return f"{PY} -c \"import sys; sys.exit(0)\""


def fail_cmd(code=1):
    return f"{PY} -c \"import sys; sys.exit({code})\""


def write(base: Path, rel: str, text: str) -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return p


@pytest.fixture
def design(tmp_path):
    d = tmp_path / "design"
    d.mkdir()
    return d


@pytest.fixture
def cli(design, capsys):
    def run(*args):
        code = main([*args, "--design", str(design)] if args and args[0] != "--version" else list(args))
        out = capsys.readouterr()
        return code, out.out + out.err
    return run
