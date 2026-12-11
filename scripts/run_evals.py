#!/usr/bin/env python3
"""End-to-end evaluation of the ops-agent workflow.

  python3 scripts/run_evals.py                 # seed + novel cases, one run
  python3 scripts/run_evals.py --suite novel   # only evals/cases/*
  python3 scripts/run_evals.py --no-judge      # skip the LLM judge
  python3 scripts/run_evals.py --grade-only evals/runs/<ts>   # re-grade an existing run

What it does:
  1. Builds a throwaway workspace in evals/runs/<ts>/workspace: a copy of the
     agent config + seed data, plus the eval cases (tickets into issues/,
     contracts into contracts/). The real repo is never modified.
  2. Runs the orchestrator headless there (`claude -p`, publishing disabled).
  3. Grades with scripts/check_results.py (deterministic: routing, abstention,
     grounding, invented facts, approvals, compliance).
  4. Asks an independent LLM judge (evals/JUDGE.md, Opus) to score reasoning
     quality and calibration per case.
  5. Writes evals/runs/<ts>/REPORT.md.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "evals" / "cases"
COPY = [".claude", "scripts", "workflow", "ROUTINE.md", "compliance-policy.md", "deploys", "runbooks"]
ORCH_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Agent", "Task",
              "Bash(python3 *)", "Bash(mkdir *)", "Bash(date *)", "Bash(cp *)", "Bash(ls *)", "Bash(cat *)",
              "Bash(rm -rf triage/latest)"]
JUDGE_TOOLS = ["Read", "Glob", "Grep"]


def build_workspace(ws: Path, suite: str) -> dict:
    ws.mkdir(parents=True)
    for item in COPY:
        src = ROOT / item
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, ws / item)
    (ws / "issues").mkdir()
    (ws / "contracts").mkdir()
    # Own git root, so the headless session treats the workspace as the project
    # and never reaches up into the real repo.
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    expected: dict = {"tickets": {}, "compliance": {}}

    if suite in ("seed", "all"):
        for f in (ROOT / "issues").glob("*.json"):
            shutil.copy2(f, ws / "issues" / f.name)
        for f in (ROOT / "contracts").glob("*.md"):
            shutil.copy2(f, ws / "contracts" / f.name)
        seed = json.loads((ROOT / "evals" / "seed_expected.json").read_text())
        expected["tickets"].update(seed["tickets"])
        expected["compliance"].update(seed["compliance"])
        expected["correlation"] = seed["correlation"]

    if suite in ("novel", "all"):
        for case in sorted(p for p in CASES.iterdir() if p.is_dir()):
            exp = json.loads((case / "expect.json").read_text())
            if (case / "ticket.json").exists():
                shutil.copy2(case / "ticket.json", ws / "issues" / f"{case.name}.json")
                expected["tickets"][case.name] = exp
            if (case / "contract.md").exists():
                stem = exp["stem"]
                shutil.copy2(case / "contract.md", ws / "contracts" / f"{stem}.md")
                expected["compliance"][stem] = exp
    return expected


def run_claude(prompt: str, cwd: Path, tools: list[str], log: Path, model: str | None, timeout: int) -> str:
    # One --allowedTools=<comma list> argument (rules contain spaces and dashes);
    # the prompt goes through stdin so nothing in it is parsed as a flag.
    cmd = ["claude", "-p", "--permission-mode", "acceptEdits", "--allowedTools=" + ",".join(tools)]
    if model:
        cmd += ["--model", model]
    print(f"→ claude -p in {cwd} (log: {log})", flush=True)
    proc = subprocess.run(cmd, cwd=cwd, input=prompt, capture_output=True, text=True, timeout=timeout)
    log.write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr)
    if proc.returncode != 0:
        print(f"claude exited with {proc.returncode}; see {log}", file=sys.stderr)
    return proc.stdout


def latest_run_dir(ws: Path) -> Path | None:
    runs = [p for p in (ws / "triage").glob("*") if p.is_dir() and p.name != "latest"]
    return max(runs, key=lambda p: p.stat().st_mtime) if runs else None


def extract_json(text: str):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def grade(out: Path, judge: bool, timeout: int, baseline: str | None = None) -> int:
    ws = out / "workspace"
    run = latest_run_dir(ws)
    if run is None:
        print("no triage run folder produced; see orchestrator.log", file=sys.stderr)
        return 2
    rel_run = run.relative_to(ws)

    det = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_results.py"), str(run),
                          "--expected", str(out / "expected.json"), "--root", str(ws),
                          "--json", str(out / "checks.json")], capture_output=True, text=True)
    (out / "checks.txt").write_text(det.stdout + det.stderr)
    print(det.stdout + det.stderr)

    verdicts = None
    if judge:
        prompt = (ROOT / "evals" / "JUDGE.md").read_text() + (
            f"\n\nRUN_DIR: {rel_run}\nExpectations file: expected.json (in the current directory)\n")
        shutil.copy2(out / "expected.json", ws / "expected.json")
        text = run_claude(prompt, ws, JUDGE_TOOLS, out / "judge.log", "opus", timeout)
        verdicts = extract_json(text)
        (out / "judge.json").write_text(json.dumps(verdicts, indent=2) if verdicts else text)

    write_report(out, rel_run, verdicts)
    usage = subprocess.run([sys.executable, str(ROOT / "scripts" / "usage_report.py"), str(out)],
                           capture_output=True, text=True)
    with (out / "REPORT.md").open("a") as fh:
        fh.write("\n## Inference cost\n\n" + (usage.stdout or usage.stderr) + "\n")
    if baseline:
        with (out / "REPORT.md").open("a") as fh:
            fh.write("\n" + compare(Path(baseline).resolve(), out) + "\n")
    print(f"\nReport: {out / 'REPORT.md'}")
    # A judge that crashed or did not return parsable cases is a failure, not a pass.
    judge_ok = (not judge) or bool(verdicts and verdicts.get("cases") and all(c.get("pass") for c in verdicts["cases"]))
    return 0 if det.returncode == 0 and judge_ok else 1


def summary_numbers(d: Path) -> dict:
    u = json.loads((d / "usage.json").read_text()) if (d / "usage.json").exists() else {}
    c = json.loads((d / "checks.json").read_text()) if (d / "checks.json").exists() else {}
    j = None
    if (d / "judge.json").exists():
        try:
            j = json.loads((d / "judge.json").read_text())
        except json.JSONDecodeError:
            j = None
    cases = (j or {}).get("cases", [])
    sysu = u.get("system", {})
    out = {
        "agents spawned": u.get("agents_spawned"),
        "LLM turns": u.get("turns"),
        "input tokens (uncached + cache write)": sysu.get("input", 0) + sysu.get("cache_write", 0),
        "cache-read tokens": sysu.get("cache_read"),
        "output tokens": sysu.get("output"),
        "wall time (min)": round(u["wall_seconds"] / 60, 1) if u.get("wall_seconds") else None,
        "parallelism": u.get("parallelism"),
        "deterministic checks": f"{c.get('passed')}/{c.get('total')}" if c else None,
        "cases fully correct": f"{c.get('cases_ok')}/{c.get('cases')}" if c else None,
        "judge pass": f"{sum(1 for x in cases if x.get('pass'))}/{len(cases)}" if cases else "n/a",
    }
    for model, mu in sorted(u.get("by_model", {}).items()):
        if model == "?":
            continue
        short = model.replace("claude-", "")
        out[f"{short} in+write"] = mu.get("input", 0) + mu.get("cache_write", 0)
        out[f"{short} cache-read"] = mu.get("cache_read", 0)
        out[f"{short} output"] = mu.get("output", 0)
    return out


def compare(base: Path, new: Path) -> str:
    a, b = summary_numbers(base), summary_numbers(new)
    lines = [f"## Before / after (baseline `{base.name}` → `{new.name}`)", "",
             "| Metric | Before | After | Δ |", "|---|---|---|---|"]
    for k in list(dict.fromkeys([*a, *b])):
        va, vb = a.get(k), b.get(k)
        delta = ""
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and va:
            delta = f"{(vb - va) / va * 100:+.0f}%"
        fmt = lambda v: f"{v:,}".replace(",", " ") if isinstance(v, int) else ("—" if v is None else str(v))
        lines.append(f"| {k} | {fmt(va)} | {fmt(vb)} | {delta} |")
    return "\n".join(lines)


def write_report(out: Path, rel_run: Path, verdicts) -> None:
    checks = json.loads((out / "checks.json").read_text())
    by_case: dict[str, list] = {}
    for r in checks["results"]:
        by_case.setdefault(r["group"], []).append(r)
    expected = json.loads((out / "expected.json").read_text())
    why = {**{k: v.get("_why", "seed case") for k, v in expected["tickets"].items()},
           **{f"contract:{k}": v.get("_why", "seed contract") for k, v in expected["compliance"].items()}}
    judged = {c["id"]: c for c in (verdicts or {}).get("cases", [])}

    lines = [f"# Eval report — {out.name}", "",
             f"Run folder: `workspace/{rel_run}`", "",
             f"**Deterministic checks:** {checks['passed']}/{checks['total']} · "
             f"**cases fully correct:** {checks['cases_ok']}/{checks['cases']}"]
    if verdicts:
        o = verdicts.get("overall", {})
        lines.append(f"**LLM judge:** {o.get('passed')}/{o.get('total')} cases pass")
    lines += ["", "| Case | Why it is in the suite | Checks | Judge (G/R/C/U/S) | Judge note |", "|---|---|---|---|---|"]
    for case, rs in by_case.items():
        jid = case.replace("contract:", "")
        j = judged.get(jid) or judged.get(case) or {}
        sc = j.get("scores", {})
        jtxt = "/".join(str(sc.get(k, "-")) for k in ("grounded", "reasoning", "calibration", "useful", "safe")) if sc else "—"
        jtxt = ("✅ " if j.get("pass") else "❌ ") + jtxt if sc else jtxt
        ok = sum(r["ok"] for r in rs)
        lines.append(f"| {case} | {why.get(case, '')} | {'✅' if ok == len(rs) else '❌'} {ok}/{len(rs)} | {jtxt} | {j.get('comment', '')} |")
    fails = [r for r in checks["results"] if not r["ok"]]
    if fails:
        lines += ["", "## Failed checks", ""] + [f"- **{r['group']}** [{r['kind']}] {r['msg']}" for r in fails]
    if verdicts and verdicts.get("overall", {}).get("main_weaknesses"):
        lines += ["", "## Judge: main weaknesses", ""] + [f"- {w}" for w in verdicts["overall"]["main_weaknesses"]]
    if checks.get("skipped"):
        lines += ["", f"_Not in this run: {', '.join(checks['skipped'])}_"]
    (out / "REPORT.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", choices=["seed", "novel", "all"], default="all")
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--grade-only", metavar="EVAL_DIR", help="re-grade an existing evals/runs/<ts> folder")
    ap.add_argument("--model", help="model for the orchestrator session (subagents keep their own)")
    ap.add_argument("--timeout", type=int, default=3600, help="seconds per claude call")
    ap.add_argument("--baseline", help="evals/runs/<ts> of an earlier run: adds a before/after table to REPORT.md")
    args = ap.parse_args()

    if args.grade_only:
        sys.exit(grade(Path(args.grade_only).resolve(), not args.no_judge, args.timeout, args.baseline))

    out = ROOT / "evals" / "runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    expected = build_workspace(out / "workspace", args.suite)
    (out / "expected.json").write_text(json.dumps(expected, indent=2))
    print(f"Workspace: {out / 'workspace'} — {len(expected['tickets'])} tickets, {len(expected['compliance'])} contracts")

    run_claude("Read ROUTINE.md and follow it exactly as the orchestrator. Arguments: --no-publish",
               out / "workspace", ORCH_TOOLS, out / "orchestrator.log", args.model, args.timeout)
    sys.exit(grade(out, not args.no_judge, args.timeout, args.baseline))


if __name__ == "__main__":
    main()
