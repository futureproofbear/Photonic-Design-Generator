# Checkpoint, Resume, Repair and Regression

The chain is driven, over many sessions, by agents whose memory of the previous
session is whatever was written down. This document describes the runtime that
writes it down. The shared `harness` package, vendored byte-identical at the
repository root as [`harness/`](../harness/README.md), owns four things that are
not photonics: a stage graph with gates, a checkpoint of what passed against
which inputs, a bounded repair loop, and a regression suite. picchain owns the
physics, and [`picchain/harness_adapter.py`](../design-chain/src/picchain/harness_adapter.py)
is the only place where the two meet.

`harness/` is never edited in this repository. A defect in it is reported
upstream and fixed there.

## The Stage Graph

A design that uses the runtime carries a `stages.toml` beside its
`design.yaml`. Its stages are picchain's own stages, with the same dependency
map, preceded by `preflight`. Each gate calls the existing CLI:

| gate command | what it does |
|---|---|
| `python -m picchain.harness_adapter preflight design.yaml` | `picchain.preflight`, the design-file preconditions, before any solver |
| `python -m picchain.harness_adapter tools design.yaml --stages fem,drc` | the external tools those stages need: KLayout application, femwell, sax, meep |
| `python -m picchain.harness_adapter stage design.yaml --stages grating` | `picchain.cli run --stages grating`, then the metric tree graded |
| `python -m picchain.harness_adapter stage design.yaml` | the design's whole declared stage list: the acceptance gate |

The gate writes `harness.violation/1` JSON and exits 0 (pass), 1 (a criterion is
not met) or 2 (an environment problem: a missing binary, a timeout that survived
its retries). Violations whose id begins `env.` are environment failures and
are not to be cured by changing the design.

Two graphs are provided:

* [`examples/minimal_ridge/stages.toml`](../examples/minimal_ridge/stages.toml):
  `preflight -> mode -> grating -> verify`, run by CI.
* [`projects/_template/stages.toml`](../projects/_template/stages.toml): all
  seventeen stages. Copy it beside a design and delete what the design does not
  declare. The `fdtd` gate is marked heavy and `--quick` skips it.

```bash
# from the repository root; `python` must be the interpreter picchain is installed in
python -m harness validate --design examples/minimal_ridge
python -m harness run --all --design examples/minimal_ridge
python -m harness run --all --resume --design examples/minimal_ridge   # skips what passed, unchanged
python -m harness status --design examples/minimal_ridge               # pass / fail / not-run / stale
```

A stage gate grades more than `verify` does. The targets whose metric belongs to
the stage are evaluated as soon as the stage has run, so an unmet requirement is
reported by the stage that computes it. In addition the gate fails a result that
could not have been computed: a reflection sweep that never fell to half power
(FWHM `nan`), a taper staircase or a finite-element mesh that has not converged,
a band-structure comparison the mesh cannot resolve, a foundry deck that did not
run. picchain reports each of these as a finding and a run carrying them can
still pass `verify`; that gap is recorded as the expected-fail regression case
`picchain-verdict-ignores-nan-fwhm`.

## Checkpoint and Resume: `harness brief` Replaces the Chat History

Every gate run is recorded in `<design>/.harness/checkpoint.json`: the stage
status, the SHA-256 of every declared input, the gates with their violation
counts and the tool versions. A passed stage whose inputs, gate definitions or
upstream changed is reported `stale`. Tool attempts, including every
`picchain.cli run` the gates make and every KLayout runset execution, are logged
one line each to `.harness/ops.jsonl`.

A new session starts from the brief, not from a transcript:

```bash
python -m harness brief --design <design-dir>
```

It prints the stage reached, the next stage to work on, the failing gates with
their top violations, the open questions and the last decisions. The decisions
and questions are recorded as they are made, so that the next session does not
re-derive them:

```bash
python -m harness note decision "keep the first-order mirror" --stage grating \
    --rejected "third order" --why "radiation loss of the high orders is not modelled (L004)"
python -m harness note question "is the 2 % Bragg tolerance the client's or ours?" --stage verify --owner pm
```

`.harness/` is ignored by Git. A design that wants its checkpoint under version
control un-ignores its own.

## The Repair Loop

```bash
python -m harness repair grating --design <design-dir>              # at most 5 rounds, 30 minutes
python -m harness repair grating --design <design-dir> --dry-run    # what would be applied
```

The loop runs the stage's gates, applies every fix marked mechanical with a
confidence of at least 0.7 through the registered `set-field` fixer, and runs the
gates again. It stops on green, on no progress, on its budget, or when nothing
mechanical remains; without green it writes `.harness/blocker.md` naming what
remains, what was tried and what a person should do.

The adapter marks a fix mechanical only where no judgement is involved:

| violation | mechanical fix | bound |
|---|---|---|
| `grating.span-too-narrow` | double `grating.span_GHz`, scale `grating.points` to hold the step | built-in, or `fix_ranges.toml` |
| `taper.staircase-unconverged` | double `taper.n_slices` | 4 to 512 |
| `fem.mesh-unconverged` | `fem.resolution_max_um` x 0.7 | 0.05 to 1.0 um |
| `fdtd.bandstructure-unresolved` | `fdtd.resolution` x 1.5 (hours per round) | 8 to 80 |
| `preflight.taper_fits_in_the_feed` | shorten `layout.taper_length_um` to leave 10 % of the feed straight | **only** inside a range declared in `fix_ranges.toml` |

Everything else carries a suggested action and stays with a person: an unmet
target, a foundry deck violation, an empty deck layer, a release condition, a
suspected unit error (the plausible value is suggested, never applied), and above
all a disagreement between two methods. No fix ever closes a gap between a model
and a measurement or between two solvers by changing a correction; that is the
failure recorded at LESSONS T025 and T026.

The fixer edits one scalar at a time in the design file and keeps every comment,
appending the old value to the comment beside the new one. It refuses an edit
after which the file no longer loads as a design, and it touches no other file;
the loop stops if any fixer does.

`fix_ranges.toml`, beside the design, is the designer's statement that any value
in a range is acceptable:

```toml
[ranges]
"grating.span_GHz" = [160.0, 20000.0]
"layout.taper_length_um" = [100.0, 300.0]
```

## The Regression Suite

[`regress/cases/<id>/case.toml`](../regress/cases/) holds one case per failure
this chain has already had, each with an `origin` naming the lesson or document
where it was learned. The cases need neither FDTD nor the KLayout application:
those that concern an expensive stage convert a recorded metrics file rather
than solve.

```bash
python -m harness regress                 # every case, about 20 s
python -m harness regress --case ip-boundary-leak
```

A case marked `expected-fail` records a defect that is known and not yet fixed,
with the reason. It turns into `unexpected-pass` when the defect is fixed, which
fails the suite until the case is made active. CI runs the suite, and
`design-chain/tests/test_harness_adapter.py` runs it as a test as well.

A new failure is added as a case before it is fixed, with the smallest fixture
that reproduces it. The three homes of a finding in CONTRIBUTING.md become four:
the test for the property, the lesson for the reasoning, the design file for the
number, and the regression case for the failure as it actually happened.

## The IP Boundary

`tools/check_ip_boundary.py` remains the check, unchanged, and CI still runs it.
`python -m harness boundary` ports its matching rules but requires the terms file
to lie outside the scanned tree, while this repository keeps each scope's
`proprietary_terms.txt` inside `projects/<scope>/` and excludes that folder from
the scan, and supports the submodule arrangement. Delegating would therefore
change the semantics, so the tool is kept as it is. The regression cases
`ip-boundary-leak` and `ip-boundary-submodule` confirm that it still finds a
planted leak under both arrangements.
