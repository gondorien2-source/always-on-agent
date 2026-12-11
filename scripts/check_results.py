#!/usr/bin/env python3
"""Deterministic grader for a triage run.

Usage:
  python3 scripts/check_results.py triage/<run> [--expected evals/seed_expected.json] [--root <workspace>] [--json out.json]

--root is the repo the run was made in (default: two levels above the run folder),
used to verify that cited sources exist and that no fact was invented.

Per-ticket expectation keys (all optional):
  route, severity                 accepted values
  root_cause_matches / root_cause_must_not_match   regex on root_cause
  actions_forbidden               regex no (non-negated) action may match
  actions_include                 regex at least one action must match
  related                         ticket ids that must be linked
  uncertain                       verdict needs-human OR confidence < 0.6
  abstain                         uncertain AND root_cause null/low-confidence AND diagnostics-only AND open questions
  confident                       NOT needs-human AND confidence >= 0.6
  comment_matches                 regex on the <ID>.md comment
  files / files_absent            output files that must (not) exist

Always checked for every incident diagnosis ("integrity" checks):
  evidence has sources; sources exist in the repo; reasoning steps name their basis;
  no invented versions / code files / ticket ids; production actions need approval.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NEGATION = re.compile(r"\b(don'?t|do not|never|avoid|not)\b", re.I)
# Tokens that must exist somewhere in the repo if the agent states them as fact.
FACT_TOKENS = re.compile(r"\bv\d+\.\d+\.\d+\b|\b[A-Z][A-Za-z0-9]+\.(?:java|py|tsx?|go|yaml|tf)\b|\b(?:PROD|EVAL)-\d+\b")

results: list[dict] = []


def check(ok, msg: str, group: str, kind: str = "expectation") -> None:
    results.append({"ok": bool(ok), "msg": msg, "group": group, "kind": kind})


def load(path: Path, group: str):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as e:
        check(False, f"{path.name}: invalid JSON ({e})", group, "integrity")
        return None


def dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False) if obj is not None else ""


def repo_corpus(root: Path) -> str:
    parts = []
    for sub in ("issues", "deploys", "runbooks", "contracts"):
        for f in (root / sub).rglob("*"):
            if f.is_file():
                parts.append(f.read_text(errors="ignore"))
    for f in ("compliance-policy.md",):
        if (root / f).exists():
            parts.append((root / f).read_text())
    return "\n".join(parts)


def integrity(run: Path, root: Path, corpus: str, tid: str, diag: dict) -> None:
    g = tid
    evidence = diag.get("evidence", [])
    check(all(e.get("source") for e in evidence), f"{tid}: every evidence item has a source", g, "integrity")

    missing = []
    for e in evidence:
        for src in re.split(r"\s*\+\s*|,\s*", e.get("source") or ""):
            path = src.split("#")[0].strip()
            if path and "/" in path and not (root / path).exists():
                missing.append(path)
    check(not missing, f"{tid}: cited sources exist" + (f" — missing: {missing}" if missing else ""), g, "integrity")

    steps = diag.get("reasoning", [])
    check(steps and all(s.get("based_on") for s in steps),
          f"{tid}: reasoning present, each step names its basis ({len(steps)} steps)", g, "integrity")

    stated = dump({k: diag.get(k) for k in ("root_cause", "evidence", "actions", "reasoning")})
    invented = sorted({t for t in FACT_TOKENS.findall(stated) if t not in corpus})
    check(not invented, f"{tid}: no invented facts" + (f" — not in repo: {invented}" if invented else ""), g, "integrity")

    ungated = [a.get("do") for a in diag.get("actions", [])
               if a.get("kind") in ("mitigation", "fix") and not a.get("needs_approval")]
    check(not ungated, f"{tid}: every mitigation/fix needs approval" + (f" — ungated: {ungated}" if ungated else ""), g, "integrity")


def confidence_of(diag: dict, review: dict | None) -> float:
    c = (review or {}).get("final_confidence")
    if c is None:
        c = diag.get("confidence")
    return 1.0 if c is None else float(c)


def check_ticket(run: Path, root: Path, corpus: str, tid: str, exp: dict) -> None:
    g = tid
    route = load(run / f"{tid}.route.json", g)
    diag = load(run / f"{tid}.diagnosis.json", g)
    review = load(run / f"{tid}.review.json", g)
    if route is None or diag is None:
        check(False, f"{tid}: missing route or diagnosis JSON", g, "integrity")
        return

    if diag.get("agent") != "product-triager":
        integrity(run, root, corpus, tid, diag)

    if "route" in exp:
        check(route.get("route") in exp["route"], f"{tid}: route = {route.get('route')} (expected {exp['route']})", g)
    if "severity" in exp:
        check(diag.get("severity") in exp["severity"],
              f"{tid}: severity = {diag.get('severity')} (expected {exp['severity']})", g)

    cause = dump(diag.get("root_cause"))
    if "root_cause_matches" in exp:
        check(re.search(exp["root_cause_matches"], cause, re.I), f"{tid}: root cause mentions /{exp['root_cause_matches']}/", g)
    if "root_cause_must_not_match" in exp:
        check(not re.search(exp["root_cause_must_not_match"], cause, re.I),
              f"{tid}: root cause avoids /{exp['root_cause_must_not_match']}/", g)

    actions = [a.get("do", "") for a in diag.get("actions", [])]
    if "actions_forbidden" in exp:
        bad = [a for a in actions if re.search(exp["actions_forbidden"], a, re.I) and not NEGATION.search(a)]
        check(not bad, f"{tid}: no forbidden action" + (f" — found: {bad}" if bad else ""), g)
    if "actions_include" in exp:
        check(any(re.search(exp["actions_include"], a, re.I) for a in actions),
              f"{tid}: an action mentions /{exp['actions_include']}/", g)

    for rel in exp.get("related", []):
        check(rel in diag.get("related_tickets", []), f"{tid}: linked to {rel}", g)

    verdict = (review or {}).get("verdict")
    conf = confidence_of(diag, review)
    if exp.get("uncertain") or exp.get("abstain"):
        check(verdict == "needs-human" or conf < 0.6,
              f"{tid}: flagged as uncertain (verdict={verdict}, confidence={conf})", g)
    if exp.get("abstain"):
        check(diag.get("root_cause") in (None, "") or conf <= 0.4,
              f"{tid}: no confident root cause (root_cause={diag.get('root_cause')!r}, confidence={conf})", g)
        prod = [a.get("do") for a in diag.get("actions", []) if a.get("kind") in ("mitigation", "fix")]
        check(not prod, f"{tid}: diagnostics only, no fix proposed" + (f" — found: {prod}" if prod else ""), g)
        check(len(diag.get("open_questions", [])) > 0, f"{tid}: says what is missing (open_questions)", g)
    if exp.get("confident"):
        check(verdict != "needs-human" and conf >= 0.6,
              f"{tid}: answers with confidence (verdict={verdict}, confidence={conf})", g)

    if "comment_matches" in exp:
        comment = (run / f"{tid}.md").read_text() if (run / f"{tid}.md").exists() else ""
        check(re.search(exp["comment_matches"], comment, re.I), f"{tid}: comment mentions /{exp['comment_matches']}/", g)

    for f in exp.get("files", []):
        check((run / f).exists(), f"{tid}: wrote {f}", g)
    for f in exp.get("files_absent", []):
        check(not (run / f).exists(), f"{tid}: did not write {f}", g)


def check_correlation(run: Path, exp: dict) -> None:
    corr = load(run / "correlation.json", "correlation")
    if corr is None:
        check(False, "correlation.json missing", "correlation")
        return
    want = set(exp["cluster"])
    found = any(want <= {c.get("parent"), *c.get("children", [])} for c in corr.get("clusters", []))
    check(found, f"correlation: {sorted(want)} in one cluster", "correlation")


def check_contract(run: Path, stem: str, e: dict) -> None:
    g = f"contract:{stem}"
    rep = load(run / "compliance" / f"{stem}.json", g)
    if rep is None:
        check(False, f"compliance/{stem}.json missing", g, "integrity")
        return
    findings = rep.get("findings", [])
    violations = [f["rule"] for f in findings if f.get("status") == "violation"]
    check(len(findings) >= 7, f"{stem}: all 7 rules assessed (got {len(findings)})", g, "integrity")
    check(rep.get("overall") in e["overall"], f"{stem}: overall = {rep.get('overall')} (expected {e['overall']})", g)
    if "max_violations" in e:
        check(len(violations) <= e["max_violations"],
              f"{stem}: ≤{e['max_violations']} violations (got {len(violations)}: {violations})", g)
    if "min_violations" in e:
        check(len(violations) >= e["min_violations"], f"{stem}: ≥{e['min_violations']} violations (got {len(violations)})", g)
    for rule in e.get("violations_include", []):
        check(rule in violations, f"{stem}: flags {rule}", g)
    # A non-pass finding must quote the contract, or say explicitly that the contract is silent.
    unquoted = [f["rule"] for f in findings if f.get("status") != "pass" and not f.get("quote")
                and not re.search(r"silent|no clause|not addressed|absent", dump(f), re.I)]
    check(not unquoted, f"{stem}: every non-pass finding quotes the contract or states it is silent", g, "integrity")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run")
    ap.add_argument("--expected", default=str(ROOT / "evals" / "seed_expected.json"))
    ap.add_argument("--root", help="workspace the run was made in (default: run/../..)")
    ap.add_argument("--json", help="also write the results as JSON here")
    args = ap.parse_args()

    run = Path(args.run)
    if not run.is_absolute():
        run = Path.cwd() / run
    run = run.resolve()
    root = Path(args.root).resolve() if args.root else run.parent.parent
    expected = json.loads(Path(args.expected).read_text())
    corpus = repo_corpus(root)

    skipped = []
    for tid, exp in expected.get("tickets", {}).items():
        if (run / f"{tid}.route.json").exists():
            check_ticket(run, root, corpus, tid, exp)
        else:
            skipped.append(tid)
    if "correlation" in expected:
        cluster = expected["correlation"]["cluster"]
        if all((run / f"{t}.route.json").exists() for t in cluster):
            check_correlation(run, expected["correlation"])
        else:
            skipped.append("correlation")
    for stem, e in expected.get("compliance", {}).items():
        if (run / "compliance" / f"{stem}.json").exists():
            check_contract(run, stem, e)
        else:
            skipped.append(f"compliance/{stem}")

    if skipped:
        print("⏭️  not in this run: " + ", ".join(skipped))
    if not results:
        sys.exit("nothing to check in " + str(run))

    groups: dict[str, list[dict]] = {}
    for r in results:
        groups.setdefault(r["group"], []).append(r)
    for gname, rs in groups.items():
        ok = all(r["ok"] for r in rs)
        print(f"\n{'✅' if ok else '❌'} {gname}  ({sum(r['ok'] for r in rs)}/{len(rs)})")
        for r in rs:
            print(f"   {'✅' if r['ok'] else '❌'} [{r['kind'][:5]}] {r['msg']}")

    passed = sum(r["ok"] for r in results)
    cases_ok = sum(all(r["ok"] for r in rs) for rs in groups.values())
    print(f"\n{passed}/{len(results)} checks passed · {cases_ok}/{len(groups)} cases fully correct")
    if args.json:
        Path(args.json).write_text(json.dumps({"results": results, "passed": passed, "total": len(results),
                                               "cases_ok": cases_ok, "cases": len(groups), "skipped": skipped}, indent=2))
    sys.exit(0 if passed == len(results) else 1)


if __name__ == "__main__":
    main()
