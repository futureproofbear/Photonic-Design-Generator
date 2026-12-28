# picchain

The reference manual for this design chain is
**[PICCHAIN_REFERENCE.md](PICCHAIN_REFERENCE.md)**: what each stage computes, by
which method and with which tool, and what the chain does not compute.

Resuming a design across sessions, the bounded repair loop and the regression
suite are described in
**[../docs/harness_checkpoint_repair_regress.md](../docs/harness_checkpoint_repair_regress.md)**:

```bash
python -m harness run --all --resume --design examples/minimal_ridge   # from the repo root
python -m harness brief --design examples/minimal_ridge                # replaces the chat history
python -m harness repair grating --design examples/minimal_ridge       # mechanical fixes only
python -m harness regress                                              # failures already met
```

An operating manual for autonomous agents is maintained separately and is not
part of this repository.
