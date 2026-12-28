<!-- doc: title="harness runtime" status=draft date=2026-12-28 owner=futureproofbear -->
# harness runtime (v0.1.1)

Common runtime for the design frameworks (bdgen, picchain, the FPGA framework). Each framework vendors this folder
**byte-identical** as `harness/`; never edit a vendored copy. Extend through the design's `stages.toml`,
`.harness/boundary.toml`, `regress/cases/` and violation adapters. Standard library only, Python 3.11+.

```
python -m harness validate|status|brief [--design DIR] [--file stages.toml] [--json OUT]
python -m harness run STAGE|--next|--all [--resume] [--quick] [--var NAME=VALUE]
python -m harness repair STAGE [--max-iter 5] [--budget-s 1800] [--min-confidence 0.7] [--dry-run]
python -m harness note decision "TEXT" --stage S [--rejected X]... [--why W]
python -m harness note question "TEXT" --stage S [--owner O]
python -m harness regress [--case ID]
python -m harness boundary [--terms FILE]...
```
Exit codes: 0 pass, 1 criteria not met, 2 usage or environment error (bad `stages.toml`, cycle, unknown key,
missing file).

## Files in the design directory

| Path | What |
|---|---|
| `stages.toml` | `[design]`, `[[stage]]`, `[[gate]]`, `[[fixer]]`. Unknown keys are an error. |
| `.harness/checkpoint.json` | stage records with input/output hashes, decisions, open questions (atomic writes) |
| `.harness/violations/<stage>.<gate>.json` | normalized `harness.violation/1` list per gate |
| `.harness/ops.jsonl` | one line per tool attempt (gates, fixers, regression cases) |
| `.harness/blocker.md`, `.json` | written when `repair` stops without green; removed on green |
| `.harness/boundary.toml` | `terms_file` (outside the tree), `exclude` globs |
| `regress/cases/<id>/case.toml` | regression cases, fixtures beside them |

## stages.toml

Keys: `[[stage]]` key, title, description, depends_on, inputs, outputs, on_fail, tools (name = version command).
`[[gate]]` stage, name, run *or* signoff (+ contains), timeout (600), heavy, idempotent (true), retries (2),
transient_patterns, adapter ("auto"). `[[fixer]]` action, run, timeout, idempotent (false), retries,
transient_patterns.

The bdgen `tools/stage_gate.py` format (only `[design]` and `[[gate]]`) stays valid: stages are implied in order of
first appearance, with no `depends_on`. Its `{bdgen}` placeholder is filled with `--var bdgen=PATH` or the
environment variable `HARNESS_VAR_BDGEN`.

Run placeholders: `{violations}` (file the gate may write), `{design}`, `{stage}`, `{gate}`, `--var` names; fixers
also get the fix's `params` (shell-quoted). Other `{...}` text is left alone.

Rules: a stage with no gates never passes; a stage runs only when every `depends_on` is passed; a failed stage
records `route_to` (its `on_fail`, default itself). A passed stage becomes `stale` when its inputs (declared inputs
plus signoff files), its gate definitions or an upstream run changed. `stage_reached` is the last stage in
topological order with every stage up to it passed. `--quick` skips heavy gates and leaves the stage `not-run`.

## Adapters: native findings to violations

A gate's exit code decides pass or fail. If the gate wrote JSON to `{violations}` (a list, a `{"violations": [...]}`
object, or one object), the gate's `adapter` converts it:

- `auto` (default): harness violations as they are, bdgen `Violation.to_dict()` items (with `rule`) mapped.
- `bdgen`, `harness`: those shapes only.
- `"package.module:function"`: imported with the design directory on `sys.path`.
- A name registered in code: `harness.register_adapter("vivado", fn)` from a framework wrapper that then calls
  `harness.cli.main()`.

An adapter is `fn(payload, ctx) -> iterable of dict` (`ctx` = stage, criterion). Partial dicts are fine: defaults
are filled, severity aliases (warn, critical...) coerced, and an invalid item becomes `harness.bad-violation`. A
failed gate with no error violation gets one `<stage>.gate-failed` violation with the output tail.

For `repair`, a fix is applied only if `mechanical: true`, confidence >= `--min-confidence`, a `[[fixer]]` exists
for its action, its `params` cover the fixer's placeholders, and `touches` is non-empty and inside the design. A
fixer that changes any file outside `touches` stops the loop (`touched outside`).

## Python API

`load_graph`, `load_checkpoint`, `save_checkpoint`, `compute_status`, `stage_reached`, `run_gate`, `run_stage`,
`run_stages`, `repair`, `run_tool`, `run_regress`, `scan_boundary`, `brief`, `make_violation`, `normalize`,
`validate_violation`, `register_adapter`, `atomic_write_json`, `atomic_write_text`, `add_decision`, `add_question`.

Tests: `python -m pytest -q harness/tests`.

## Changes

- 0.1.1 (2026-12-28): fixer placeholders may be covered by `--var` / `HARNESS_VAR_*` values, not only fix params (found integrating fpga-ai-framework). Files normalised to LF.
