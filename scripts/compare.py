#!/usr/bin/env python3
"""Cross-release comparison — the headline artefact for a release decision.

Usage: compare.py <baseline.json> <run.json> [--pct 20] [--out compare.md]

Flattens the performance tree of both runs to numeric dotted keys, diffs the shared keys (a metric
is a regression when a lower-is-better value rises, or a higher-is-better value falls, by more than
--pct %), diffs functional checks by id, and diffs findings by id. Prints a markdown report.
Metric direction is inferred from the key name; override in LOWER/HIGHER below if a key is ambiguous.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

LOWER_BETTER = ("latency", "_s", "drain", "per_input", "p50", "p95", "max", "scan_growth", "rejected", "hours", "min")
HIGHER_BETTER = ("answered_pct", "accepted", "credited", "calls", "processed", "ok")


def flatten(prefix, obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            flatten(f"{prefix}.{k}" if prefix else k, v, out)
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        out[prefix] = obj


def direction(key: str) -> str:
    k = key.lower()
    if any(h in k for h in HIGHER_BETTER):
        return "higher"
    if any(l in k for l in LOWER_BETTER):
        return "lower"
    return "neutral"


def classify(key, base, cur, pct):
    if base in (None, 0):
        return "new", f"{cur} (no baseline)"
    delta = (cur - base) / abs(base) * 100.0
    tag = f"{delta:+.1f}%"
    d = direction(key)
    if abs(delta) < pct:
        return "unchanged", tag
    if d == "lower":
        return ("regression" if cur > base else "improvement"), tag
    if d == "higher":
        return ("regression" if cur < base else "improvement"), tag
    return "changed", tag


def findings_by_id(run):
    return {f.get("id"): f for f in run.get("findings", [])}


def checks_by_id(run):
    return {c.get("id"): c for c in run.get("functional", {}).get("checks", [])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("baseline")
    ap.add_argument("run")
    ap.add_argument("--pct", type=float, default=20.0, help="regression threshold (percent)")
    ap.add_argument("--out")
    args = ap.parse_args()

    base = json.loads(Path(args.baseline).read_text())
    cur = json.loads(Path(args.run).read_text())

    bperf, cperf = {}, {}
    flatten("", base.get("performance", {}), bperf)
    flatten("", cur.get("performance", {}), cperf)
    shared = sorted(set(bperf) & set(cperf))

    lines = []
    lines.append(f"# Benchmark comparison — {cur.get('release')} vs {base.get('release')}\n")
    lines.append(f"- baseline: `{base.get('release')}` ({base.get('captured')})")
    lines.append(f"- run: `{cur.get('release')}` ({cur.get('captured')}) — consensus "
                 f"{cur.get('environment', {}).get('consensus')}")
    lines.append(f"- regression threshold: ±{args.pct:.0f}%\n")

    # verdict line
    regressions = []
    rows = []
    for k in shared:
        verdict, tag = classify(k, bperf[k], cperf[k], args.pct)
        rows.append((k, bperf[k], cperf[k], verdict, tag))
        if verdict == "regression":
            regressions.append(k)

    lines.append(f"**Verdict:** {'⚠️ ' + str(len(regressions)) + ' performance regression(s)' if regressions else '✅ no performance regression'} "
                 f"over shared metrics.\n")

    lines.append("## Performance metrics (shared)\n")
    lines.append("| metric | baseline | run | Δ | verdict |")
    lines.append("|---|---|---|---|---|")
    mark = {"regression": "🔴", "improvement": "🟢", "unchanged": "⚪", "new": "🆕", "changed": "🔵"}
    for k, b, c, v, tag in rows:
        lines.append(f"| {k} | {b} | {c} | {tag} | {mark.get(v,'')} {v} |")
    only_run = sorted(set(cperf) - set(bperf))
    only_base = sorted(set(bperf) - set(cperf))
    if only_run:
        lines.append(f"\n_run-only metrics_: {', '.join(only_run)}")
    if only_base:
        lines.append(f"\n_baseline-only metrics_: {', '.join(only_base)}")

    # functional checks diff
    bc, cc = checks_by_id(base), checks_by_id(cur)
    lines.append("\n## Functional checks\n")
    changed = [(i, bc.get(i, {}).get("result"), cc[i]["result"]) for i in sorted(cc)
               if i in bc and bc[i].get("result") != cc[i]["result"]]
    if changed:
        lines.append("| check | baseline | run |")
        lines.append("|---|---|---|")
        for i, b, c in changed:
            lines.append(f"| {i} {cc[i]['name']} | {b} | {c} |")
    else:
        lines.append("All shared functional checks have the same result as baseline "
                     f"({len(set(bc) & set(cc))} shared).")
    new_checks = sorted(set(cc) - set(bc))
    if new_checks:
        lines.append(f"\n_new checks this run_: {', '.join(new_checks)}")

    # findings diff
    bf, cf = findings_by_id(base), findings_by_id(cur)
    lines.append("\n## Findings\n")
    new = sorted(set(cf) - set(bf))
    closed = sorted(set(bf) - set(cf))
    persisted = sorted(set(bf) & set(cf))
    lines.append(f"- **new**: {', '.join(new) if new else 'none'}")
    lines.append(f"- **persisted**: {', '.join(persisted) if persisted else 'none'}")
    lines.append(f"- **closed**: {', '.join(closed) if closed else 'none'}")
    for i in new:
        lines.append(f"  - 🆕 {i}: {cf[i].get('summary')}")
    for i in closed:
        lines.append(f"  - ✅ {i} (was: {bf[i].get('summary')})")

    report = "\n".join(lines) + "\n"
    out = Path(args.out) if args.out else Path(args.run).parent / f"compare-{base.get('release')}.md"
    out.write_text(report)
    print(report)
    print(f"\n-> {out}")


if __name__ == "__main__":
    main()
