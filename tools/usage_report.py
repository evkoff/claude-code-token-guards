"""Token spend of one project's Claude Code sessions, for a before/after check of a setup change.

Spend is weighted by API prices: input 1, cache write 1.25, cache read 0.1, output 5.
Counts main sessions and their subagents. A request is counted once (by message id).

    python3 -I usage_report.py                                  # all sessions of the current folder
    python3 -I usage_report.py --project-dir ~/.claude/projects/<folder>   # another project
    python3 -I usage_report.py --since 2026-10-24 --until 2026-11-06
    python3 -I usage_report.py --since 2026-10-24 --stop-reasons   # also list each Stop hook send-back
    python3 -I usage_report.py --since 2026-11-19 --breakdown      # also spend per day, session and agent type

Claude Code deletes transcripts older than cleanupPeriodDays (default 30 days), so a window older
than that undercounts: the report prints the oldest transcript it still has.
"""
import glob
import json
import os
import re
import statistics
import sys
from collections import defaultdict

def default_project_dir():
    """Return the Claude Code transcript folder of the current folder.

    Claude Code names it after the folder path: every character that is not a
    letter, a digit or "-" becomes "-".
    """
    return os.path.expanduser("~/.claude/projects/" + re.sub(r"[^A-Za-z0-9-]", "-", os.getcwd()))


PROJECT = default_project_dir()   # replaced by --project-dir in the main block
WEIGHTS = {"input_tokens": 1, "cache_creation_input_tokens": 1.25,
           "cache_read_input_tokens": 0.1, "output_tokens": 5}
REWRITE = 100_000       # one cache write above this = whole conversation re-cached


def requests(path):
    seen = set()
    for line in open(path, errors="ignore"):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        m = e.get("message")
        if e.get("type") != "assistant" or not isinstance(m, dict) or not m.get("usage"):
            continue
        key = m.get("id") or e.get("requestId") or e.get("uuid")
        if key in seen:
            continue
        seen.add(key)
        u = m["usage"]
        tok = {k: u.get(k, 0) or 0 for k in WEIGHTS}
        yield {"ts": e.get("timestamp", ""), "model": m.get("model", "?"), **tok,
               "ctx": tok["input_tokens"] + tok["cache_creation_input_tokens"] + tok["cache_read_input_tokens"],
               "cost": sum(tok[k] * w for k, w in WEIGHTS.items())}


def stop_hook_denials(path):
    """Answers the Stop hook sent back: (timestamp, reason). Judge by hand which were false alarms."""
    for line in open(path, errors="ignore"):
        if "Stop hook feedback" not in line:
            continue
        e = json.loads(line)
        text = (e.get("message") or {}).get("content")
        if e.get("isMeta") and isinstance(text, str) and text.startswith("Stop hook feedback"):
            yield e.get("timestamp", ""), text.rsplit("]: ", 1)[-1].strip()


def agent_type(sub_path):
    """Return the subagent's type from its .meta.json, or '?' when the file has none."""
    try:
        return json.load(open(sub_path[:-6] + ".meta.json")).get("agentType") or "?"
    except (OSError, ValueError):
        return "?"


def print_breakdown(rows, total):
    """Purpose: show where the spend goes, to find what to cut. Tables of days, sessions and agent types."""
    def table(title, key, top=None):
        acc = defaultdict(lambda: [0, 0.0])
        for r in rows:
            acc[key(r)][0] += 1
            acc[key(r)][1] += r["cost"]
        items = sorted(acc.items(), key=lambda x: -x[1][1])[:top] if top else sorted(acc.items())
        print(f"\n| {title} | Requests | Spend | Share |\n|---|---|---|---|")
        for k, (n, c) in items:
            print(f"| {k} | {n} | {c / 1e6:.1f}M | {100 * c / total:.0f}% |")
    table("Day", lambda r: r["ts"][:10])
    table("Session (top 10)", lambda r: r["sid"], 10)
    table("Agent type (top 10)", lambda r: r.get("agent", "main"), 10)


def main(since, until, show_reasons=False, breakdown=False):
    in_window = lambda r: r["ts"][:10] >= since and r["ts"][:10] <= until
    rows, starts, per_session, oldest = [], [], defaultdict(float), "9999"
    for f in glob.glob(PROJECT + "/*.jsonl"):
        sid = os.path.basename(f)[:8]
        all_rows = list(requests(f))
        oldest = min([oldest] + [r["ts"] for r in all_rows if r["ts"]])
        main_rows = [dict(r, sid=sid) for r in all_rows if in_window(r)]
        if not main_rows:
            continue
        starts.append(min(main_rows, key=lambda r: r["ts"])["ctx"])
        sub_rows = [dict(r, sub=True, sid=sid, agent=agent_type(s)) for s in glob.glob(f"{f[:-6]}/subagents/*.jsonl")
                    for r in requests(s) if in_window(r)]
        for r in main_rows + sub_rows:
            per_session[sid] += r["cost"]
        rows += main_rows + sub_rows
    if not rows:
        sys.exit("no requests in this window")
    total = sum(r["cost"] for r in rows)
    pct = lambda x: f"{100 * x / total:.0f}%"
    part = lambda pred: sum(r["cost"] for r in rows if pred(r))
    by_part = {k: sum(r[k] * w for r in rows) for k, w in WEIGHTS.items()}
    by_model = defaultdict(float)
    for r in rows:
        by_model[r["model"]] += r["cost"]
    main_only = [r for r in rows if not r.get("sub")]
    rewrites = [r for r in main_only if r["cache_creation_input_tokens"] > REWRITE]
    top5 = sorted(per_session.values(), reverse=True)[:5]

    print(f"Window {since} .. {until}: {len(starts)} sessions, {len(rows)} requests (oldest transcript kept: {oldest[:10]})\n")
    print("| Fact | Value |\n|---|---|")
    print(f"| 5 longest sessions | {pct(sum(top5))} of spend |")
    print(f"| Requests with context > 300K | {pct(part(lambda r: r['ctx'] > 300_000))} "
          f"(> 600K: {pct(part(lambda r: r['ctx'] > 600_000))}) |")
    print(f"| Largest context | {max(r['ctx'] for r in main_only) // 1000}K |")
    print(f"| Cache rewrites > 100K at once | {len(rewrites)} times, "
          f"{pct(sum(r['cost'] for r in rewrites))} of spend |")
    print(f"| Session start, before first message | median {statistics.median(starts) // 1000:.0f}K |")
    print(f"| Cache read / cache write / output | {pct(by_part['cache_read_input_tokens'])} / "
          f"{pct(by_part['cache_creation_input_tokens'])} / {pct(by_part['output_tokens'])} |")
    print(f"| Subagents | {pct(part(lambda r: r.get('sub')))} |")
    print("| Models | " + ", ".join(f"{m} {pct(c)}" for m, c in
                                    sorted(by_model.items(), key=lambda x: -x[1]) if c / total >= 0.01) + " |")
    print(f"| Total weighted spend | {total / 1e6:.1f}M |")

    denials = [(sid, ts, reason) for f in glob.glob(PROJECT + "/*.jsonl")
               for ts, reason in stop_hook_denials(f) if since <= ts[:10] <= until
               for sid in [os.path.basename(f)[:8]]]
    print(f"| Stop hook sent an answer back | {len(denials)} times |")
    if show_reasons:
        print("\nStop hook reasons (mark the false alarms):")
        for sid, ts, reason in sorted(denials, key=lambda d: d[1]):
            print(f"- {ts[:16]} {sid}: {reason[:200]}")
    if breakdown:
        print_breakdown(rows, total)


if __name__ == "__main__":
    flags = {"--stop-reasons", "--breakdown"}
    argv = [a for a in sys.argv[1:] if a not in flags]
    args = dict(zip(argv[0::2], argv[1::2]))
    PROJECT = os.path.expanduser(args.get("--project-dir", PROJECT))
    main(args.get("--since", "0000"), args.get("--until", "9999"),
         "--stop-reasons" in sys.argv, "--breakdown" in sys.argv)
