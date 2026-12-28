import json

from harness.tests.conftest import write


def _tree(design, tmp_path):
    write(design, "README.md", "A generic framework.\nBuilt for AcmeSat by the team.\n")
    write(design, "docs/notes.md", "nothing here\nACMEX is a different word\nproject-zeta-7 leaked\n")
    write(design, "projects/acme/plan.md", "AcmeSat lives here legitimately\n")
    (design / "blob.bin").write_bytes(b"\0\0AcmeSat\0")
    write(design, ".harness/checkpoint.json", '{"x": "AcmeSat"}')
    return write(tmp_path, "secret/terms.txt", """
        # proprietary terms, kept outside the tree
        AcmeSat
        ACME   # short acronym, word boundary
        re:project-zeta-\\d+
        NeverUsedTerm
    """)


def test_boundary_hits(design, tmp_path, cli):
    terms = _tree(design, tmp_path)
    code, out = cli("boundary", "--terms", str(terms), "--json", str(tmp_path / "b.json"))
    assert code == 1
    assert "README.md:2:" in out and "docs/notes.md:3:" in out and "projects/acme/plan.md:1:" in out
    assert "docs/notes.md:2:" not in out and "blob.bin" not in out and "checkpoint.json" not in out
    assert "NeverUsedTerm" not in out  # the terms file is never printed in full
    data = json.loads((tmp_path / "b.json").read_text())
    assert data["terms"] == 4 and len(data["hits"]) == 3


def test_boundary_config_and_exclude(design, tmp_path, cli):
    _tree(design, tmp_path)
    rel = "../secret/terms.txt"
    write(design, ".harness/boundary.toml", f'terms_file = "{rel}"\nexclude = ["projects/*", "README.md"]\n')
    code, out = cli("boundary")
    assert code == 1 and "docs/notes.md:3:" in out and "projects/" not in out and "README.md" not in out
    write(design, "docs/notes.md", "clean\n")
    code, out = cli("boundary")
    assert code == 0 and "PASS" in out


def test_boundary_usage_errors(design, tmp_path, cli):
    _tree(design, tmp_path)
    assert cli("boundary")[0] == 2  # no terms file given
    inside = write(design, "terms.txt", "AcmeSat\n")
    code, out = cli("boundary", "--terms", str(inside))
    assert code == 2 and "inside the scanned tree" in out
    assert cli("boundary", "--terms", str(tmp_path / "missing.txt"))[0] == 2
    write(design, ".harness/boundary.toml", 'terms = "x"\n')
    assert cli("boundary")[0] == 2
