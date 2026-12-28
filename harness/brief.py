"""``harness brief``: a compact Markdown resume meant to replace chat history (section 3)."""
from __future__ import annotations

import json
from pathlib import Path

from .checkpoint import compute_status, hdir, stage_reached
from .violation import load_violations

_RANK = {"error": 0, "warning": 1, "info": 2}


def brief(design, graph, ck, top=5, decisions=5) -> tuple:
    """Return (markdown, data). Statuses are recomputed now, so stale stages show as stale."""
    design = Path(design)
    st = compute_status(graph, ck, design)
    reached = stage_reached(graph, st)
    nxt = next((k for k in graph.order if st[k] != "pass"
                and all(st[d] == "pass" for d in graph.stages[k].depends_on)), None)
    lines = [f"# Brief: {graph.name}", "", f"- Stage reached: **{reached or 'none'}**",
             f"- Next stage to work on: {nxt or 'none (all passed)'}", f"- Checkpoint updated: {ck.get('updated')}",
             "", "| Stage | Status | Gates |", "|---|---|---|"]
    failing = []
    for k in graph.order:
        rec = ck["stages"].get(k) or {}
        gates = rec.get("gates", [])
        lines.append(f"| {k} | {st[k]} | " + ("; ".join(f"{g['name']}: {g['status']}" for g in gates) or "-") + " |")
        if st[k] == "fail":
            for g in gates:
                if g["status"] == "fail":
                    vs = sorted(load_violations(design / g["violations_file"]),
                                key=lambda v: _RANK.get(v.get("severity"), 3))
                    failing.append({"stage": k, "gate": g["name"], "route_to": rec.get("route_to", k),
                                    "violations": vs[:top], "total": len(vs)})
    if failing:
        lines += ["", "## Failing gates", ""]
        for f in failing:
            route = f" (route back to {f['route_to']})" if f["route_to"] != f["stage"] else ""
            lines.append(f"- {f['stage']} / {f['gate']}{route}: {f['total']} violation(s)")
            for v in f["violations"]:
                loc = ", ".join(f"{a}={b}" for a, b in (v.get("location") or {}).items())
                mech = " [mechanical fix]" if any(x.get("mechanical") for x in v.get("fix", [])) else ""
                lines.append(f"  - {v.get('severity')} `{v.get('id')}`: {v.get('message')}"
                             + (f" ({loc})" if loc else "") + mech)
    blocker = hdir(design) / "blocker.json"
    if blocker.is_file():
        try:
            b = json.loads(blocker.read_text(encoding="utf-8"))
            lines += ["", "## Blocker", "", f"- Stage {b.get('stage')}: stopped on {b.get('reason')}. "
                      f"{b.get('suggested_action', '')} See .harness/blocker.md."]
        except ValueError:
            pass
    qs = ck.get("open_questions", [])
    lines += ["", "## Open questions", ""] + ([f"- [{q.get('stage')}] {q.get('question')} (owner: "
                                                f"{q.get('owner') or '?'}, {q.get('at')})" for q in qs] or ["- none"])
    ds = ck.get("decisions", [])[-decisions:]
    lines += ["", "## Last decisions", ""]
    lines += [f"- {d.get('at')} [{d.get('stage')}] {d.get('decision')}"
              + (f"; rejected: {', '.join(d['rejected'])}" if d.get("rejected") else "")
              + (f"; why: {d['why']}" if d.get("why") else "") for d in ds] or ["- none"]
    data = {"design": graph.name, "stage_reached": reached, "next": nxt, "statuses": st, "failing": failing,
            "open_questions": qs, "decisions": ds}
    return "\n".join(lines) + "\n", data
