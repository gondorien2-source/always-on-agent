#!/usr/bin/env python3
"""Build the "Niveau -2" web visualiser from a triage run.

  python3 scripts/build_viz.py triage/latest                       # run made in this repo
  python3 scripts/build_viz.py evals/runs/<ts>/workspace/triage/<run>   # run made in an eval workspace

Writes viz/dist/index.html: viz/template.html with the run's data embedded as JSON.
The workspace root (issues/, deploys/) is taken as two levels above the run folder.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def rd(p: Path):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def txt(p: Path):
    return p.read_text() if p.exists() else None


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    run = Path(sys.argv[1]).resolve()
    ws = run.parent.parent
    corr = rd(run / "correlation.json") or {"clusters": []}
    tickets = []
    for route_f in sorted(run.glob("*.route.json")):
        tid = route_f.name.split(".")[0]
        issue = rd(ws / "issues" / f"{tid}.json") or {}
        route = rd(route_f) or {}
        diag = rd(run / f"{tid}.diagnosis.json") or {}
        review = rd(run / f"{tid}.review.json")
        tickets.append({
            "id": tid,
            "title": issue.get("title", ""),
            "body": issue.get("body", ""),
            "opened_at": issue.get("opened_at"),
            "reporter": issue.get("reporter"),
            "type": route.get("type"),
            "route": route.get("route"),
            "started_at": route.get("started_at"),
            "urgency": route.get("urgency_signals", []),
            "severity": diag.get("severity"),
            "confidence": (review or {}).get("final_confidence", diag.get("confidence")),
            "knowledge": diag.get("knowledge"),
            "verdict": (review or {}).get("verdict"),
            "review_issues": (review or {}).get("issues", []),
            "root_cause": diag.get("root_cause"),
            "summary": diag.get("summary"),
            "scope": diag.get("scope"),
            "reasoning": diag.get("reasoning", []),
            "evidence": diag.get("evidence", []),
            "ruled_out": diag.get("ruled_out", []),
            "actions": diag.get("actions", []),
            "open_questions": diag.get("open_questions", []) or diag.get("clarifying_questions", []),
            "related": diag.get("related_tickets", []),
            "customer": txt(run / f"{tid}.customer.md"),
            "fix": txt(run / f"{tid}.fix.md"),
            "page": txt(run / f"{tid}.page.txt"),
        })
    contracts = []
    for f in sorted((run / "compliance").glob("*.json")):
        c = rd(f) or {}
        contracts.append({"stem": f.stem, "vendor": c.get("vendor", f.stem), "overall": c.get("overall"),
                          "findings": c.get("findings", [])})
    deploys = (rd(ws / "deploys" / "recent.json") or {}).get("deploys", [])
    data = {"run": run.name, "tickets": tickets, "contracts": contracts, "correlation": corr, "deploys": deploys}

    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = (ROOT / "viz" / "template.html").read_text().replace("/*__DATA__*/null", blob)
    out = ROOT / "viz" / "dist" / "index.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html)
    print(f"{out} — {len(tickets)} tickets, {len(contracts)} contracts, {len(html) // 1024} KB")


if __name__ == "__main__":
    main()
