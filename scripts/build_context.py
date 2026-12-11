#!/usr/bin/env python3
"""Deterministic context builder for the ops-agent workflow.

For a ticket, gathers everything a specialist needs, with no LLM involved:
  - the ticket itself
  - every recent deploy, with its signed offset to the incident start
    (negative = deployed BEFORE the incident, i.e. a possible cause)
  - the best-matching runbook(s), with their full text
  - candidate related tickets (same runbook / shared code frames)

Usage:
  python3 scripts/build_context.py PROD-4487 [--started-at 2026-05-20T07:25:00Z]
  python3 scripts/build_context.py --all          # one JSON object per ticket
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ISSUES = ROOT / "issues"
RUNBOOKS = ROOT / "runbooks"
DEPLOYS = ROOT / "deploys" / "recent.json"

# Keywords that point at each runbook. Scored on ticket title + body.
RUNBOOK_KEYWORDS = {
    "payment-service-degraded.md": [
        "checkout", "payment", "paymentservice", "charge", "stripe", "spinner",
    ],
    "auth-502-windows.md": ["login", "/auth", "502", "auth service", "upstream timeout"],
    "cdn-upload-latency.md": ["upload", "cdn", "image", "photo"],
}

# Which runbook maps to which specialist route.
RUNBOOK_ROUTE = {
    "payment-service-degraded.md": "payments",
    "auth-502-windows.md": "identity",
    "cdn-upload-latency.md": "edge",
}

# Start times extracted from prose ("over the last 14 minutes") are approximate,
# so a deploy within this many minutes of the start is "near", not "after".
NEAR_MINUTES = 30

FRAME_RE = re.compile(r"\(([A-Za-z0-9_]+\.(?:java|py|ts|tsx|go)):(\d+)\)")


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def load_issue(issue_id: str) -> dict:
    path = ISSUES / f"{issue_id}.json"
    if not path.exists():
        sys.exit(f"unknown ticket: {issue_id}")
    return json.loads(path.read_text())


def all_issue_ids() -> list[str]:
    return sorted(p.stem for p in ISSUES.glob("*.json"))


def ticket_text(issue: dict) -> str:
    return f"{issue.get('title', '')}\n{issue.get('body', '')}".lower()


def score_runbooks(issue: dict) -> list[dict]:
    text = ticket_text(issue)
    scored = []
    for name, keywords in RUNBOOK_KEYWORDS.items():
        hits = [k for k in keywords if k in text]
        if hits:
            scored.append({"runbook": name, "score": len(hits), "hits": hits})
    scored.sort(key=lambda r: -r["score"])
    return scored


def stack_frames(issue: dict) -> list[dict]:
    return [{"file": f, "line": int(n)} for f, n in FRAME_RE.findall(issue.get("body", ""))]


def deploy_timeline(reference: datetime, issue: dict) -> list[dict]:
    opened = parse_ts(issue["opened_at"])
    deploys = json.loads(DEPLOYS.read_text())["deploys"]
    text = ticket_text(issue)
    frame_files = {f["file"] for f in stack_frames(issue)}
    out = []
    for d in deploys:
        at = parse_ts(d["deployed_at"])
        delta_min = round((at - reference).total_seconds() / 60)
        touches_frames = sorted(frame_files & set(d.get("files_changed", [])))
        out.append({
            **d,
            "offset_minutes": delta_min,
            "offset_from_opened_minutes": round((at - opened).total_seconds() / 60),
            "relation": ("near_start" if abs(delta_min) <= NEAR_MINUTES
                         else "before_incident" if delta_min < 0 else "after_incident"),
            # A deploy clearly AFTER the incident start can never be its root cause.
            "can_be_cause": delta_min <= NEAR_MINUTES,
            "service_named_in_ticket": d["service"].lower() in text,
            "touches_stack_frames": touches_frames,
        })
    # Most relevant first: possible causes, closest in time.
    out.sort(key=lambda d: (not d["can_be_cause"], abs(d["offset_minutes"])))
    return out


def related_tickets(issue: dict) -> list[dict]:
    mine_rb = {r["runbook"] for r in score_runbooks(issue)}
    mine_frames = {f["file"] for f in stack_frames(issue)}
    related = []
    for other_id in all_issue_ids():
        if other_id == issue["id"]:
            continue
        other = load_issue(other_id)
        reasons = []
        shared_rb = mine_rb & {r["runbook"] for r in score_runbooks(other)}
        if shared_rb:
            reasons.append(f"same runbook: {', '.join(sorted(shared_rb))}")
        shared_frames = mine_frames & {f["file"] for f in stack_frames(other)}
        if shared_frames:
            reasons.append(f"shared stack frames: {', '.join(sorted(shared_frames))}")
        if reasons:
            related.append({"id": other_id, "title": other["title"],
                            "opened_at": other["opened_at"], "reasons": reasons})
    return related


def build(issue_id: str, started_at: str | None = None) -> dict:
    issue = load_issue(issue_id)
    reference = parse_ts(started_at) if started_at else parse_ts(issue["opened_at"])
    runbooks = score_runbooks(issue)
    for rb in runbooks:
        rb["route"] = RUNBOOK_ROUTE[rb["runbook"]]
        rb["text"] = (RUNBOOKS / rb["runbook"]).read_text()
    return {
        "ticket": issue,
        "reference_time": reference.isoformat().replace("+00:00", "Z"),
        "reference_source": "started_at" if started_at else "opened_at",
        "stack_frames": stack_frames(issue),
        "suggested_route": runbooks[0]["route"] if runbooks else None,
        "runbooks": runbooks,
        "deploys": deploy_timeline(reference, issue),
        "related_tickets": related_tickets(issue),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ticket", nargs="?")
    ap.add_argument("--started-at", help="ISO timestamp of incident start, if known (else opened_at)")
    ap.add_argument("--all", action="store_true", help="build context for every ticket")
    args = ap.parse_args()
    if args.all:
        print(json.dumps([build(i) for i in all_issue_ids()], indent=2))
    elif args.ticket:
        print(json.dumps(build(args.ticket, args.started_at), indent=2))
    else:
        ap.error("give a ticket id or --all")


if __name__ == "__main__":
    main()
