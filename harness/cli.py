"""``python -m harness <command> [--design DIR]``. Exit 0 = pass, 1 = criteria not met, 2 = usage/environment."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import HarnessError, __version__
from .boundary import scan_boundary
from .brief import brief
from .checkpoint import add_decision, add_question, atomic_write_json, compute_status, load_checkpoint
from .checkpoint import save_checkpoint, stage_reached
from .graph import load_graph
from .regress import run_regress
from .repair import repair
from .runner import env_vars, run_stages


def _parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--design", default=".", help="design directory (default: current directory)")
    common.add_argument("--file", default="stages.toml", help="stage graph file in the design (default stages.toml)")
    common.add_argument("--json", metavar="OUT", help="also write the result as JSON to OUT")
    common.add_argument("--var", action="append", default=[], metavar="NAME=VALUE",
                        help="placeholder {NAME} in run commands (also env HARNESS_VAR_NAME)")
    ap = argparse.ArgumentParser(prog="python -m harness", description=__doc__)
    ap.add_argument("--version", action="version", version=f"harness {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate", parents=[common], help="check stages.toml and print the stage order")
    sub.add_parser("status", parents=[common], help="recompute hashes; report pass/fail/not-run/stale")
    r = sub.add_parser("run", parents=[common], help="run STAGE, --next or --all")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("stage", nargs="?")
    g.add_argument("--next", action="store_true", help="first stage not passed whose dependencies passed")
    g.add_argument("--all", action="store_true", help="every stage in topological order")
    r.add_argument("--resume", action="store_true", help="skip stages passed with unchanged inputs")
    r.add_argument("--quick", action="store_true", help="skip heavy gates (the stage is then not-run)")
    rp = sub.add_parser("repair", parents=[common], help="bounded repair loop on STAGE")
    rp.add_argument("stage")
    rp.add_argument("--max-iter", type=int, default=5)
    rp.add_argument("--budget-s", type=float, default=1800)
    rp.add_argument("--min-confidence", type=float, default=0.7)
    rp.add_argument("--dry-run", action="store_true")
    n = sub.add_parser("note", parents=[common], help="append a decision or an open question to the checkpoint")
    n.add_argument("kind", choices=["decision", "question"])
    n.add_argument("text")
    n.add_argument("--stage", default="")
    n.add_argument("--rejected", action="append", default=[], help="decision: an option rejected (repeatable)")
    n.add_argument("--why", default="")
    n.add_argument("--owner", default="")
    b = sub.add_parser("brief", parents=[common], help="compact Markdown resume of the checkpoint")
    b.add_argument("--top", type=int, default=5, help="violations shown per failing gate")
    rg = sub.add_parser("regress", parents=[common], help="run regress/cases/*/case.toml")
    rg.add_argument("--case")
    bd = sub.add_parser("boundary", parents=[common], help="scan the tree for proprietary terms")
    bd.add_argument("--terms", action="append", default=[], help="terms file outside the tree (repeatable)")
    return ap


def _out(o, data):
    if o.json:
        atomic_write_json(Path(o.json), data)


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    o = _parser().parse_args(argv)
    try:
        return _dispatch(o)
    except HarnessError as e:
        print(f"harness: {e}", file=sys.stderr)
        return 2


def _dispatch(o) -> int:
    design = Path(o.design).resolve()
    if not design.is_dir():
        raise HarnessError(f"design directory not found: {design}")
    vars = env_vars(o.var)
    if o.cmd == "regress":
        res = run_regress(design, o.case, vars)
        for c in res["cases"]:
            print(f"{c['result']:15s} {c['id']} ({c['seconds']:.1f} s): {c['why']}")
        t = res["totals"]
        print(f"{t['pass']} pass, {t['fail']} fail, {t['expected-fail']} expected-fail, "
              f"{t['unexpected-pass']} unexpected-pass in {t['seconds']:.1f} s")
        _out(o, res)
        return 0 if res["ok"] else 1
    if o.cmd == "boundary":
        res = scan_boundary(design, o.terms)
        for h in res["hits"]:
            print(f"{h['file']}:{h['line']}: term {h['term']!r}: {h['text']}")
        print(("FAIL" if res["hits"] else "PASS") + f"  {len(res['hits'])} hit(s) in {res['files']} files "
              f"against {res['terms']} terms")
        _out(o, res)
        return 1 if res["hits"] else 0
    graph = load_graph(design, o.file)
    ck = load_checkpoint(design, graph.name)
    ck["design"] = graph.name

    def save():
        save_checkpoint(design, ck)

    if o.cmd == "validate":
        for k in graph.order:
            s = graph.stages[k]
            print(f"{k}: {len(s.gates)} gate(s)" + (f", after {', '.join(s.depends_on)}" if s.depends_on else ""))
        _out(o, {"design": graph.name, "order": graph.order, "implied": graph.implied})
        return 0
    if o.cmd == "status":
        st = compute_status(graph, ck, design)
        reached = stage_reached(graph, st)
        for k in graph.order:
            print(f"{k:20s} {st[k]}")
        print(f"stage reached: {reached or 'none'}")
        _out(o, {"design": graph.name, "statuses": st, "stage_reached": reached})
        return 0 if all(v == "pass" for v in st.values()) else 1
    if o.cmd == "run":
        if o.stage and o.stage not in graph.stages:
            raise HarnessError(f"unknown stage {o.stage!r}; stages: {', '.join(graph.order)}")
        mode = "all" if o.all else "next" if o.next else "one"
        res = run_stages(design, graph, ck, target=o.stage, mode=mode, resume=o.resume, vars=vars, quick=o.quick,
                         save=save)
        for k, v in res["results"].items():
            rec = ck["stages"].get(k) or {}
            route = rec.get("route_to") if v == "fail" and rec.get("route_to") != k else None
            print(f"STAGE {k}: {v}" + (f" (route to {route})" if route else ""))
            if v in ("pass", "fail", "not-run"):
                for g in rec.get("gates", []):
                    print(f"  {g['name']}: {g['status']} ({g['violations']} violation(s))")
        if not res["results"]:
            print("nothing to run" + (": every stage passed" if all(x == "pass" for x in res["statuses"].values())
                                      else ": no runnable stage"))
        print(f"stage reached: {res['stage_reached'] or 'none'}")
        _out(o, res)
        ran = list(res["results"].values())
        if mode == "all":
            return 0 if all(v == "pass" for v in res["statuses"].values()) else 1
        if mode == "next" and not ran:
            return 0 if all(v == "pass" for v in res["statuses"].values()) else 1
        return 0 if all(v == "pass" or v.startswith("skipped") for v in ran) else 1
    if o.cmd == "repair":
        if o.stage not in graph.stages:
            raise HarnessError(f"unknown stage {o.stage!r}; stages: {', '.join(graph.order)}")
        st = compute_status(graph, ck, design)
        blocked = [d for d in graph.stages[o.stage].depends_on if st[d] != "pass"]
        if blocked:
            print(f"STAGE {o.stage}: blocked by {', '.join(blocked)}")
            return 1
        res = repair(design, graph, ck, o.stage, max_iter=o.max_iter, budget_s=o.budget_s,
                     min_confidence=o.min_confidence, dry_run=o.dry_run, vars=vars, save=save)
        print(f"REPAIR {o.stage}: {res['status']} ({res['reason']}); errors per run: "
              f"{' -> '.join(map(str, res['error_history']))}")
        for p in res["plan"]:
            print(f"  would apply {p['action']} {p['params']} for {p['violation']}")
        if res["status"] == "blocked":
            print("  see .harness/blocker.md")
        _out(o, res)
        return 0 if res["status"] == "green" else 1
    if o.cmd == "note":
        if o.stage and o.stage not in graph.stages:
            raise HarnessError(f"unknown stage {o.stage!r}")
        if o.kind == "decision":
            add_decision(ck, o.stage, o.text, o.rejected, o.why)
        else:
            add_question(ck, o.stage, o.text, o.owner)
        save()
        _out(o, ck)
        return 0
    if o.cmd == "brief":
        md, data = brief(design, graph, ck, top=o.top)
        print(md, end="")
        _out(o, data)
        return 0
    raise HarnessError(f"unknown command {o.cmd}")  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
