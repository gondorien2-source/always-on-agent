#!/usr/bin/env python3
"""Token / turn / wall-time report for one eval run, read from Claude Code transcripts.

  python3 scripts/usage_report.py evals/runs/<ts>            # prints a table, writes usage.json
  python3 scripts/usage_report.py evals/runs/<ts> --markdown # table as markdown

Transcripts live in ~/.claude/projects/<workspace path with / -> ->/. Each top-level
session is classified by its first prompt: the orchestrator ("Read ROUTINE.md"), the
judge ("independent evaluator", excluded from system cost) or other. Subagents are
grouped by agentType from their .meta.json; the model is read from each message
(so tiering is verified, not assumed). Assistant lines are deduped by message.id.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
COLS = ("input", "cache_write", "cache_read", "output")


def project_dir(workspace: Path) -> Path:
    return PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(workspace.resolve()))


def ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def first_prompt(path: Path) -> str:
    for line in path.open():
        d = json.loads(line)
        if d.get("type") == "user":
            c = d["message"]["content"]
            return c if isinstance(c, str) else " ".join(b.get("text", "") for b in c if isinstance(b, dict))
    return ""


def tally(path: Path) -> dict:
    seen, usage, models = set(), defaultdict(int), defaultdict(int)
    turns, times = 0, []
    for line in path.open():
        d = json.loads(line)
        if "timestamp" in d:
            times.append(ts(d["timestamp"]))
        if d.get("type") != "assistant":
            continue
        m = d["message"]
        if m.get("id") in seen:
            continue
        seen.add(m.get("id"))
        u = m.get("usage") or {}
        turns += 1
        models[m.get("model", "?")] += 1
        usage["input"] += u.get("input_tokens", 0)
        usage["cache_write"] += u.get("cache_creation_input_tokens", 0)
        usage["cache_read"] += u.get("cache_read_input_tokens", 0)
        usage["output"] += u.get("output_tokens", 0)
    return {"usage": dict(usage), "turns": turns, "models": dict(models),
            "start": min(times) if times else None, "end": max(times) if times else None}


def report(run_dir: Path) -> dict:
    pdir = project_dir(run_dir / "workspace")
    if not pdir.exists():
        raise SystemExit(f"no transcripts at {pdir}")
    rows: dict[str, dict] = {}
    spans = []
    orch_span = None
    for sess in sorted(pdir.glob("*.jsonl")):
        prompt = first_prompt(sess)
        role = ("judge" if "independent evaluator" in prompt
                else "orchestrator" if "ROUTINE.md" in prompt else "other")
        t = tally(sess)
        add(rows, role, t)
        if role == "orchestrator":
            orch_span = (t["start"], t["end"])
        if role == "judge":
            continue  # its subagents (if any) are not system cost either
        for sub in sorted((pdir / sess.stem / "subagents").glob("*.jsonl")):
            meta_f = sub.with_suffix(".meta.json")
            meta = json.loads(meta_f.read_text()) if meta_f.exists() else {}
            st = tally(sub)
            add(rows, meta.get("agentType", "subagent?"), st, spawned=True)
            if st["start"]:
                spans.append((st["start"], st["end"]))

    system = {k: 0 for k in COLS}
    agents = 0
    turns = 0
    by_model: dict[str, dict] = defaultdict(lambda: {k: 0 for k in COLS})
    for name, r in rows.items():
        if name == "judge":
            continue
        for k in COLS:
            system[k] += r["usage"].get(k, 0)
        agents += r["spawned"]
        turns += r["turns"]
        for model, k_usage in r["by_model"].items():
            for k in COLS:
                by_model[model][k] += k_usage.get(k, 0)

    busy = sum((e - s).total_seconds() for s, e in spans)
    wall = (orch_span[1] - orch_span[0]).total_seconds() if orch_span and orch_span[0] else None
    return {"rows": rows, "system": system, "by_model": dict(by_model), "agents_spawned": agents,
            "turns": turns, "wall_seconds": wall, "subagent_busy_seconds": busy,
            "parallelism": round(busy / wall, 2) if wall else None}


def add(rows: dict, name: str, t: dict, spawned: bool = False) -> None:
    r = rows.setdefault(name, {"usage": {k: 0 for k in COLS}, "turns": 0, "spawned": 0,
                               "models": defaultdict(int), "by_model": defaultdict(lambda: {k: 0 for k in COLS})})
    for k in COLS:
        r["usage"][k] += t["usage"].get(k, 0)
    r["turns"] += t["turns"]
    r["spawned"] += int(spawned)
    for m, n in t["models"].items():
        r["models"][m] += n
    # Attribute tokens to the dominant model of this transcript (one model per session in practice).
    if not t["models"]:
        return
    main = max(t["models"], key=t["models"].get)
    for k in COLS:
        r["by_model"][main][k] += t["usage"].get(k, 0)


def fmt(n) -> str:
    return f"{n:,}".replace(",", " ")


def to_markdown(rep: dict) -> str:
    out = ["| Agent | spawned | turns | model(s) | input | cache write | cache read | output |",
           "|---|---|---|---|---|---|---|---|"]
    for name, r in sorted(rep["rows"].items(), key=lambda kv: -sum(kv[1]["usage"].values())):
        models = ", ".join(sorted(m.replace("claude-", "") for m in r["models"]))
        u = r["usage"]
        label = f"_{name} (excluded)_" if name == "judge" else name
        out.append(f"| {label} | {r['spawned'] or '—'} | {r['turns']} | {models} | "
                   + " | ".join(fmt(u[k]) for k in COLS) + " |")
    s = rep["system"]
    out.append(f"| **total (system)** | **{rep['agents_spawned']}** | **{rep['turns']}** | | "
               + " | ".join(f"**{fmt(s[k])}**" for k in COLS) + " |")
    out += ["", "| Model | input | cache write | cache read | output |", "|---|---|---|---|---|"]
    for m, u in sorted(rep["by_model"].items()):
        out.append(f"| {m} | " + " | ".join(fmt(u[k]) for k in COLS) + " |")
    if rep["wall_seconds"]:
        out += ["", f"Wall time (orchestrator session): **{rep['wall_seconds'] / 60:.1f} min** · "
                    f"subagent busy time {rep['subagent_busy_seconds'] / 60:.1f} min · "
                    f"parallelism ×{rep['parallelism']}"]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_dir")
    ap.add_argument("--markdown", action="store_true")
    args = ap.parse_args()
    run_dir = Path(args.run_dir).resolve()
    rep = report(run_dir)
    (run_dir / "usage.json").write_text(json.dumps(rep, indent=2, default=str))
    print(to_markdown(rep))


if __name__ == "__main__":
    main()
