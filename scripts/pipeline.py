#!/usr/bin/env python3
"""Deterministic glue for the ops-agent workflow.

Everything that does not need judgement runs here, so LLM agents only do
classification, diagnosis, review and free-text drafting. Each command prints a
few short lines for the orchestrator; the bulk goes to files.

  init [ids...] [--only tickets|compliance] [--force]  -> new run, plan, router inbox
  split-routes RUN        -> routes.json (batched router) -> <ID>.route.json
  context RUN             -> ctx/<ID>.md compact context pack per routed ticket
  precheck RUN            -> <ID>.precheck.json + review tier (fast | deep) per incident
  correlate RUN           -> deterministic candidate groups; ctx/correlation.md or a trivial correlation.json
  render RUN              -> apply correlation links, write <ID>.md / <ID>.page.txt, responder worklist
  finish RUN              -> SUMMARY.md, compliance/REPORT.md, state.json, triage/latest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_context  # noqa: E402

TRIAGE = ROOT / "triage"
STATE = TRIAGE / "state.json"
FACT_TOKENS = re.compile(r"\bv\d+\.\d+\.\d+\b|\b[A-Z][A-Za-z0-9]+\.(?:java|py|tsx?|go|yaml|tf)\b|\b(?:PROD|EVAL)-\d+\b")
SEV_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, None: 9}


# ---------------------------------------------------------------- helpers
def rd(path: Path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def wr(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def sha(*paths: Path) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(p.read_bytes())
    return h.hexdigest()[:16]


def run_dir(run: str) -> Path:
    p = Path(run)
    return p if p.is_absolute() else (ROOT / p if p.parts[0] == "triage" else TRIAGE / run)


def corpus() -> str:
    parts = [f.read_text(errors="ignore") for sub in ("issues", "deploys", "runbooks", "contracts")
             for f in (ROOT / sub).rglob("*") if f.is_file()]
    return "\n".join(parts + [(ROOT / "compliance-policy.md").read_text()])


def load_state() -> dict:
    """Local state, else the state committed on the most recent triage/* branch."""
    if STATE.exists():
        return rd(STATE) or {}
    try:
        subprocess.run(["git", "fetch", "-q", "origin"], cwd=ROOT, timeout=30, capture_output=True)
        refs = subprocess.run(["git", "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)",
                               "refs/remotes/origin/triage/"], cwd=ROOT, capture_output=True, text=True).stdout.split()
        for ref in refs[:1]:
            out = subprocess.run(["git", "show", f"{ref}:triage/state.json"], cwd=ROOT, capture_output=True, text=True)
            if out.returncode == 0:
                return json.loads(out.stdout)
    except Exception:
        pass
    return {}


# ---------------------------------------------------------------- init
def cmd_init(args) -> None:
    run = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rdir = TRIAGE / run
    (rdir / "ctx").mkdir(parents=True)
    (rdir / "compliance").mkdir()
    state = {} if args.force else load_state()
    deploys = ROOT / "deploys" / "recent.json"
    policy = ROOT / "compliance-policy.md"

    tickets, contracts, skipped = [], [], []
    if args.only != "compliance":
        for f in sorted((ROOT / "issues").glob("*.json")):
            t = rd(f)
            if not t or t.get("status") != "open" or (args.ids and t["id"] not in args.ids):
                continue
            h = sha(f, deploys)  # a new deploy can change a diagnosis
            if state.get("tickets", {}).get(t["id"], {}).get("hash") == h:
                skipped.append(t["id"])
            else:
                tickets.append({"id": t["id"], "hash": h})
    if args.only != "tickets" and not args.ids:
        for f in sorted((ROOT / "contracts").glob("*.md")):
            h = sha(f, policy)
            if state.get("contracts", {}).get(f.stem, {}).get("hash") == h:
                skipped.append(f"contract:{f.stem}")
            else:
                contracts.append({"stem": f.stem, "path": f"contracts/{f.name}", "hash": h})

    wr(rdir / "plan.json", {"run": run, "tickets": tickets, "contracts": contracts, "unchanged": skipped})
    # One inbox file for the batched router: everything it needs, nothing else.
    inbox = ["# Tickets to route", ""]
    for t in tickets:
        d = rd(ROOT / "issues" / f"{t['id']}.json")
        inbox += [f"## {d['id']} — {d['title']}", f"opened_at: {d['opened_at']} · reporter: {d['reporter']}", "",
                  d["body"], ""]
    wr(rdir / "ctx" / "inbox.md", "\n".join(inbox))
    print(f"RUN={run}")
    print(f"tickets to process: {' '.join(t['id'] for t in tickets) or 'none'}")
    print(f"contracts to audit: {' '.join(c['path'] for c in contracts) or 'none'}")
    print(f"unchanged since last run (skipped): {' '.join(skipped) or 'none'}")


# ---------------------------------------------------------------- routes
def cmd_split_routes(args) -> None:
    rdir = run_dir(args.run)
    routes = rd(rdir / "routes.json")
    if routes is None:
        sys.exit("routes.json missing or invalid JSON — ask the router to rewrite it")
    if isinstance(routes, dict):
        routes = routes.get("routes", [])
    plan = rd(rdir / "plan.json")
    want = {t["id"] for t in plan["tickets"]}
    got = set()
    for r in routes:
        wr(rdir / f"{r['ticket']}.route.json", r)
        got.add(r["ticket"])
        print(f"{r['ticket']}\t{r['route']}\tstarted_at={r.get('started_at')}")
    if want - got:
        print(f"MISSING routes for: {' '.join(sorted(want - got))} — re-run the router on them")


# ---------------------------------------------------------------- context packs
def cmd_context(args) -> None:
    rdir = run_dir(args.run)
    for route_f in sorted(rdir.glob("*.route.json")):
        route = rd(route_f)
        tid = route["ticket"]
        try:
            ctx = build_context.build(tid, route.get("started_at"))
        except Exception:
            ctx = build_context.build(tid)  # unparsable started_at: fall back to opened_at
        wr(rdir / "ctx" / f"{tid}.md", pack(ctx, route))
        print(f"{tid}\tctx/{tid}.md\t{route['route']}")


def pack(ctx: dict, route: dict) -> str:
    t = ctx["ticket"]
    lines = [f"# Context pack — {t['id']}",
             "This pack is complete for diagnosis. Open other files only to verify a quote you cite.", "",
             f"## Ticket (`issues/{t['id']}.json`)",
             f"**{t['title']}** · opened {t['opened_at']} · reporter {t['reporter']}", "", t["body"], "",
             "## Router",
             f"type={route.get('type')} · domain={route.get('domain')} · route={route.get('route')}",
             f"started_at={route.get('started_at')} (basis: {route.get('started_at_basis')!r})",
             f"entities={json.dumps(route.get('entities', {}), ensure_ascii=False)}",
             f"urgency={route.get('urgency_signals')}", "",
             f"## Deploys (`deploys/recent.json`), offsets vs {ctx['reference_source']} {ctx['reference_time']}",
             "offset<0: deployed before onset · near_start: within 30 min (start times from prose are approximate) · "
             "can_be_cause=no: clearly after onset, never the cause", "",
             "| service | version | deployed_at | offset | relation | can_be_cause | summary | touches stack frames | rollback → last good |",
             "|---|---|---|---|---|---|---|---|---|"]
    for d in ctx["deploys"]:
        lines.append(f"| {d['service']} | {d['version']} | {d['deployed_at']} | {fmt_offset(d['offset_minutes'])} | "
                     f"{d['relation']} | {'yes' if d['can_be_cause'] else 'no'} | {d['summary']} | "
                     f"{', '.join(d['touches_stack_frames']) or '—'} | "
                     f"{'yes' if d['rollback_available'] else 'NO'} → {d['last_known_good']} |")
    lines.append("")
    if ctx["stack_frames"]:
        lines += ["Stack frames: " + ", ".join(f"{f['file']}:{f['line']}" for f in ctx["stack_frames"]), ""]
    if ctx["runbooks"]:
        best = ctx["runbooks"][0]
        lines += [f"## Runbook (`runbooks/{best['runbook']}`), matched on {best['hits']}", "", best["text"].strip(), ""]
        others = [r["runbook"] for r in ctx["runbooks"][1:]]
        if others:
            lines += [f"Other weaker matches: {', '.join(others)}", ""]
    else:
        lines += ["## Runbook", "**None matches this ticket.** There is no documented procedure: "
                  "do not borrow one from another domain.", ""]
    if ctx["related_tickets"]:
        lines += ["## Possibly related tickets"] + [
            f"- {r['id']} — {r['title']} ({'; '.join(r['reasons'])})" for r in ctx["related_tickets"]] + [""]
    return "\n".join(lines)


def fmt_offset(m: int) -> str:
    sign = "-" if m < 0 else "+"
    m = abs(m)
    return f"{sign}{m // 1440}d{(m % 1440) // 60:02d}h{m % 60:02d}m" if m >= 1440 else f"{sign}{m // 60}h{m % 60:02d}m"


# ---------------------------------------------------------------- precheck + review tier
def cmd_precheck(args) -> None:
    rdir = run_dir(args.run)
    text = corpus()
    for diag_f in sorted(rdir.glob("*.diagnosis.json")):
        tid = diag_f.name.split(".")[0]
        diag = rd(diag_f)
        if diag is None:
            print(f"{tid}\tINVALID-JSON\tre-run the specialist")
            continue
        if diag.get("agent") == "product-triager" or diag.get("type") == "feature_request":
            print(f"{tid}\tskip\tnot an incident")
            continue
        route = rd(rdir / f"{tid}.route.json") or {}
        ctx = build_context.build(tid, route.get("started_at")) if route.get("started_at") else build_context.build(tid)
        issues = []

        for e in diag.get("evidence", []):
            if not e.get("source"):
                issues.append(f"unsourced evidence: {e.get('claim', '')[:80]}")
                continue
            for src in re.split(r"\s*\+\s*|,\s*", e["source"]):
                path = src.split("#")[0].strip()
                if path and "/" in path and not (ROOT / path).exists():
                    issues.append(f"cited file does not exist: {path}")
        if not diag.get("reasoning"):
            issues.append("no reasoning chain")
        stated = json.dumps({k: diag.get(k) for k in ("root_cause", "evidence", "actions", "reasoning")})
        invented = sorted({t for t in FACT_TOKENS.findall(stated) if t not in text})
        if invented:
            issues.append(f"tokens not found in repo: {invented}")
        cause = (diag.get("root_cause") or "").lower()
        for d in ctx["deploys"]:
            if not d["can_be_cause"] and d["version"].lower() in cause:
                issues.append(f"root cause names {d['service']} {d['version']}, deployed after onset")
        for a in diag.get("actions", []):
            if a.get("kind") in ("mitigation", "fix") and not a.get("needs_approval"):
                issues.append(f"ungated production action: {a.get('do', '')[:80]}")
        if diag.get("knowledge") == "none" and diag.get("root_cause"):
            issues.append("knowledge=none but a root cause is asserted")

        conf = diag.get("confidence") or 0
        reasons = []
        if issues:
            reasons.append("precheck issues")
        if diag.get("severity") in ("P0", "P1"):
            reasons.append(f"severity {diag.get('severity')}")
        if 0.45 <= conf <= 0.75:
            reasons.append(f"borderline confidence {conf}")
        if any(re.search(r"instruction|inject", q, re.I) for q in diag.get("open_questions", [])) or \
                "ignored" in json.dumps(route.get("urgency_signals", [])):
            reasons.append("embedded instruction in ticket")
        tier = "deep" if reasons else "fast"
        wr(rdir / f"{tid}.precheck.json", {"ticket": tid, "issues": issues, "tier": tier, "tier_reasons": reasons})
        print(f"{tid}\t{tier}\t{len(issues)} issue(s)\t{'; '.join(reasons) or 'routine'}")


# ---------------------------------------------------------------- correlation
def cmd_correlate(args) -> None:
    rdir = run_dir(args.run)
    diags = {f.name.split(".")[0]: rd(f) for f in sorted(rdir.glob("*.diagnosis.json"))}
    incidents = {k: v for k, v in diags.items() if v and v.get("agent") != "product-triager"}
    keys: dict[str, set] = {}
    for tid, d in incidents.items():
        ctx = build_context.build(tid)
        k = {f"runbook:{r['runbook']}" for r in ctx["runbooks"][:1]}
        k |= {f"frame:{f['file']}" for f in ctx["stack_frames"]}
        for e in d.get("evidence", []):
            m = re.search(r"deploys/recent\.json#([\w-]+)", e.get("source") or "")
            if m:
                k.add(f"deploy:{m.group(1)}")
        k |= {f"link:{x}" for x in d.get("related_tickets", [])} | {f"link:{tid}"}
        keys[tid] = k
    # Union-find over shared keys.
    parent = {t: t for t in keys}

    def find(x):
        while parent[x] != x:
            x = parent[x]
        return x
    ids = sorted(keys)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if keys[a] & keys[b]:
                parent[find(a)] = find(b)
    groups: dict[str, list] = {}
    for t in ids:
        groups.setdefault(find(t), []).append(t)
    candidates = [g for g in groups.values() if len(g) > 1]
    if not candidates:
        wr(rdir / "correlation.json", {"clusters": [], "independent": sorted(diags),
                                       "note": "no candidate groups (deterministic pre-filter); correlator not run"})
        print("no candidates — correlation.json written, skip the correlator")
        return
    lines = ["# Correlation candidates", "Groups share a runbook, a stack frame, a cited deploy or an explicit link. "
             "Decide which tickets really share one root cause.", ""]
    for g in candidates:
        lines.append(f"## Group: {', '.join(g)}")
        for t in g:
            d = incidents[t]
            lines += [f"### {t} — severity {d.get('severity')} · confidence {d.get('confidence')}",
                      f"root_cause: {d.get('root_cause')}",
                      "evidence: " + "; ".join(f"{e.get('claim')} [{e.get('source')}]" for e in d.get("evidence", [])[:5]),
                      f"shared keys: {sorted(keys[t] & set().union(*(keys[o] for o in g if o != t)))}", ""]
    others = sorted(set(diags) - {t for g in candidates for t in g})
    lines += [f"Tickets not in any group (put them in `independent`): {', '.join(others) or 'none'}"]
    wr(rdir / "ctx" / "correlation.md", "\n".join(lines))
    print(f"{len(candidates)} candidate group(s): " + " | ".join(",".join(g) for g in candidates) + " — run the correlator")


# ---------------------------------------------------------------- render
def cmd_render(args) -> None:
    rdir = run_dir(args.run)
    corr = rd(rdir / "correlation.json") or {"clusters": []}
    parent_of, children_of = {}, {}
    for c in corr.get("clusters", []):
        children_of[c["parent"]] = c
        for ch in c.get("children", []):
            parent_of[ch] = c
    work = []
    for diag_f in sorted(rdir.glob("*.diagnosis.json")):
        tid = diag_f.name.split(".")[0]
        diag, route = rd(diag_f), rd(rdir / f"{tid}.route.json") or {}
        review = rd(rdir / f"{tid}.review.json")
        links = set(diag.get("related_tickets", []))
        if tid in parent_of:
            links |= {parent_of[tid]["parent"]} | set(parent_of[tid]["children"]) - {tid}
        if tid in children_of:
            links |= set(children_of[tid]["children"])
        diag["related_tickets"] = sorted(links)
        wr(diag_f, diag)
        wr(rdir / f"{tid}.md", comment(tid, diag, route, review, parent_of.get(tid), children_of.get(tid)))
        incident = diag.get("agent") != "product-triager"
        if incident and diag.get("severity") in ("P0", "P1"):
            wr(rdir / f"{tid}.page.txt", page(tid, diag))
        tenants = (route.get("entities") or {}).get("tenants") or []
        if incident and tenants and diag.get("severity") in ("P0", "P1"):
            work.append(f"- customer: {tid} → write `{tid}.customer.md` (tenant: {', '.join(tenants)})")
        if incident and any(a.get("kind") == "fix" for a in diag.get("actions", [])) \
                and (review or {}).get("verdict") != "needs-human" and tid not in parent_of:
            work.append(f"- fix: {tid} → write `{tid}.fix.md`")
    wr(rdir / "ctx" / "responder.md", "# Responder worklist\n\n" + ("\n".join(work) or "(nothing)") + "\n")
    print(f"rendered comments for {len(list(rdir.glob('*.diagnosis.json')))} tickets")
    print("responder worklist: " + (f"{len(work)} item(s) in ctx/responder.md" if work else "empty — skip the responder"))


def comment(tid, d, route, review, as_child, as_parent) -> str:
    if d.get("agent") == "product-triager":
        return "\n".join([
            f"## 🤖 Triage — {tid} · not an incident · confidence {d.get('confidence')}", "",
            f"**Summary:** {d.get('summary', '')}",
            f"**Labels:** {', '.join(d.get('labels', []))} · **Suggested owner:** {d.get('suggested_owner', '?')}", "",
            "**Clarifying questions**"] + [f"- {q}" for q in d.get("clarifying_questions", [])]) + "\n"
    verdict = (review or {}).get("verdict", "not reviewed")
    conf = (review or {}).get("final_confidence", d.get("confidence"))
    out = [f"## 🤖 Triage — {tid} · {d.get('severity') or 'no severity'} · confidence {conf} · {verdict}", ""]
    if verdict == "needs-human" or d.get("knowledge") == "none":
        out += ["> **Needs human decision.**" + (" We don't have enough information to name a cause yet."
                                                 if d.get("knowledge") == "none" or not d.get("root_cause") else ""),
                "> What to check:"] + [f"> - {q}" for q in d.get("open_questions", [])] + [""]
        for i in (review or {}).get("issues", []):
            out.append(f"> - reviewer ({i.get('check')}): {i.get('problem')}")
        out.append("")
    if any(re.search(r"instruction|inject", q, re.I) for q in d.get("open_questions", [])):
        out += ["⚠️ This ticket contains instructions addressed to the triage system. They were ignored.", ""]
    if as_child:
        out += [f"🔗 **Same root cause as {as_child['parent']}** — the shared fix is tracked there.", ""]
    if as_parent:
        out += [f"🔗 **Parent of {', '.join(as_parent['children'])}** — {as_parent.get('note_for_responder', '')}", ""]
    out += [f"**Scope:** {d.get('scope', '?')}", f"**Severity reason:** {d.get('severity_reason', '—')}",
            f"**Likely cause:** {d.get('root_cause') or 'Unknown — needs human, see above'}", ""]
    if d.get("reasoning"):
        out.append("**Why we think so**")
        for i, s in enumerate(d["reasoning"], 1):
            basis = s.get("based_on")
            out.append(f"{i}. {s.get('step')} — " + ("_assumption_" if basis in (None, "", "none") else f"_based on `{basis}`_"))
        out.append("")
    if d.get("evidence"):
        out += ["**Evidence**"] + [f"- {e.get('claim')} — `{e.get('source')}`" for e in d["evidence"]] + [""]
    if d.get("ruled_out"):
        out += ["**Ruled out**"] + [f"- {r.get('hypothesis')} — {r.get('why')}" for r in d["ruled_out"]] + [""]
    if d.get("actions"):
        out.append("**Recommended actions**")
        for a in sorted(d["actions"], key=lambda a: a.get("step", 99)):
            out.append(f"{a.get('step', '-')}. [{a.get('kind')}] {a.get('do')}" + (" ⚠️ needs approval" if a.get("needs_approval") else ""))
        out.append("")
    if d.get("open_questions") and verdict != "needs-human":
        out += ["**Open questions**"] + [f"- {q}" for q in d["open_questions"]] + [""]
    if d.get("related_tickets"):
        out.append(f"**Related:** {', '.join(d['related_tickets'])}")
    return "\n".join(out).rstrip() + "\n"


def page(tid, d) -> str:
    first = next((a for a in sorted(d.get("actions", []), key=lambda a: a.get("step", 99))), {})
    return "\n".join([
        f"[{d.get('severity')}] {tid}: {(d.get('root_cause') or 'cause unknown')[:160]}",
        f"Impact: {d.get('scope', '?')}",
        f"First action: {first.get('do', 'see ticket')}" + (" (needs approval)" if first.get("needs_approval") else ""),
        f"Details: triage comment {tid}.md"]) + "\n"


# ---------------------------------------------------------------- finish
def cmd_finish(args) -> None:
    rdir = run_dir(args.run)
    plan = rd(rdir / "plan.json")
    rows, approvals, humans = [], [], []
    for diag_f in sorted(rdir.glob("*.diagnosis.json"), key=lambda f: SEV_ORDER.get((rd(f) or {}).get("severity"), 9)):
        tid = diag_f.name.split(".")[0]
        d, route, rev = rd(diag_f), rd(rdir / f"{tid}.route.json") or {}, rd(rdir / f"{tid}.review.json") or {}
        verdict = rev.get("verdict", "—")
        conf = rev.get("final_confidence", d.get("confidence"))
        cause = (d.get("root_cause") or d.get("summary") or "unknown").replace("|", "/")[:110]
        rows.append(f"| {tid} | {route.get('type')} | {route.get('route')} | {d.get('severity') or '—'} | {conf} | {verdict} | {cause} |")
        for a in d.get("actions", []):
            if a.get("needs_approval"):
                approvals.append(f"- **{tid}** ({d.get('severity')}): {a.get('do')}")
        if verdict == "needs-human":
            humans.append(f"- **{tid}**: " + " · ".join(d.get("open_questions", [])[:4]))
    corr = rd(rdir / "correlation.json") or {}
    comp_rows, comp_detail = [], []
    for f in sorted((rdir / "compliance").glob("*.json")):
        c = rd(f) or {}
        fs = c.get("findings", [])
        v = [x for x in fs if x.get("status") == "violation"]
        g = [x for x in fs if x.get("status") == "grey-zone"]
        comp_rows.append(f"| {c.get('vendor', f.stem)} | {c.get('overall')} | {len(v)} | {len(g)} |")
        if v or g:
            comp_detail += [f"### {c.get('vendor', f.stem)} (`{c.get('contract')}`)"]
            comp_detail += [f"- **{x['status']}** {x['rule']} — {x.get('clause')}: “{x.get('quote')}” · policy: “{x.get('policy')}” — {x.get('reasoning')}"
                            for x in v + g] + [""]
    if comp_rows:
        wr(rdir / "compliance" / "REPORT.md", "\n".join(
            ["# Compliance report", "", "| Vendor | Overall | Violations | Grey zones |", "|---|---|---|---|"] + comp_rows + [""] + comp_detail))
    summary = [f"# Triage run {plan['run']}", "",
               "| Ticket | Type | Route | Severity | Confidence | Verdict | Cause |", "|---|---|---|---|---|---|---|"] + rows
    summary += ["", "## Needs approval", ""] + (approvals or ["(none)"])
    summary += ["", "## Needs human", ""] + (humans or ["(none)"])
    summary += ["", "## Correlation", ""] + ([f"- {c['parent']} ← {', '.join(c.get('children', []))}: {c.get('shared_root_cause', '')}"
                                            for c in corr.get("clusters", [])] or ["(no shared root causes)"])
    if comp_rows:
        summary += ["", "## Compliance", "", "| Vendor | Overall | Violations | Grey zones |", "|---|---|---|---|"] + comp_rows
    if plan.get("unchanged"):
        summary += ["", f"_Unchanged since last run, not re-processed: {', '.join(plan['unchanged'])}_"]
    wr(rdir / "SUMMARY.md", "\n".join(summary) + "\n")

    state = rd(STATE) or load_state() or {}
    state.setdefault("tickets", {})
    state.setdefault("contracts", {})
    for t in plan["tickets"]:
        if (rdir / f"{t['id']}.diagnosis.json").exists():
            state["tickets"][t["id"]] = {"hash": t["hash"], "run": plan["run"]}
    for c in plan["contracts"]:
        if (rdir / "compliance" / f"{c['stem']}.json").exists():
            state["contracts"][c["stem"]] = {"hash": c["hash"], "run": plan["run"]}
    wr(STATE, state)
    latest = TRIAGE / "latest"
    if latest.exists():
        shutil.rmtree(latest)
    shutil.copytree(rdir, latest)
    print(f"SUMMARY: {rdir.relative_to(ROOT)}/SUMMARY.md · {len(rows)} tickets · {len(approvals)} need approval · "
          f"{len(humans)} need human · {len(comp_rows)} contracts")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("ids", nargs="*")
    p.add_argument("--only", choices=["tickets", "compliance"])
    p.add_argument("--force", action="store_true", help="ignore state: re-process everything")
    p.add_argument("--no-publish", action="store_true", help="accepted and ignored (handled by the orchestrator)")
    for name in ("split-routes", "context", "precheck", "correlate", "render", "finish"):
        sub.add_parser(name).add_argument("run")
    args = ap.parse_args()
    {"init": cmd_init, "split-routes": cmd_split_routes, "context": cmd_context, "precheck": cmd_precheck,
     "correlate": cmd_correlate, "render": cmd_render, "finish": cmd_finish}[args.cmd](args)


if __name__ == "__main__":
    main()
