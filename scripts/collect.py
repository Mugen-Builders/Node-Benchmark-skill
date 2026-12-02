#!/usr/bin/env python3
"""Merge the two lane outputs into results/<release>/run.json (schema run@1).

Usage:
  collect.py <run_dir> [--release TAG] [--env-json env.json]

<run_dir> must contain performance.json and/or functional.json (missing lanes are recorded empty).
An env.json (any subset of the environment block) is merged in; --release overrides the tag.
Findings are derived from functional fails/findings and performance reconciliation failures.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path


def load(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def derive_findings(functional, performance) -> list[dict]:
    out = []
    for r in (functional or {}).get("checks", []):
        if r["result"] in ("fail", "error"):
            out.append({"id": r["id"], "area": "functional", "severity": "fail", "summary": r["name"],
                        "observed": r.get("observed")})
        elif r["result"] == "pass_finding":
            out.append({"id": r["id"], "area": "functional", "severity": "finding", "summary": r["name"]})
    for key, m in (performance or {}).items():
        if isinstance(m, dict) and m.get("reconciled") is False:
            out.append({"id": key, "area": "performance", "severity": "finding",
                        "summary": "node processed count != InputBox count", "observed": m})
    return out


def verdict(functional, findings) -> str:
    checks = (functional or {}).get("checks", [])
    if any(r["result"] in ("fail", "error") for r in checks):
        return "FAIL: one or more functional checks failed — see findings"
    if findings:
        return "PASS (finding): all pass/fail checks matched expectation; open findings need review"
    return "PASS: all checks matched expectation"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--release")
    ap.add_argument("--env-json")
    args = ap.parse_args()

    d = Path(args.run_dir)
    perf = load(d / "performance.json")
    func = load(d / "functional.json")

    env = {"network": None, "node": None, "read_policy": None, "consensus": None, "app": None, "token": None}
    if args.env_json and Path(args.env_json).exists():
        env.update(json.loads(Path(args.env_json).read_text()))
    if perf:
        env["consensus"] = env.get("consensus") or perf.get("consensus")
        env["app"] = env["app"] or perf.get("app")
    if func:
        env["app"] = env["app"] or func.get("app")

    functional = None
    if func:
        checks = func.get("results", [])
        summary = {k: sum(1 for r in checks if r["result"] == k)
                   for k in ("pass", "pass_finding", "fail", "blocked", "error")}
        functional = {"summary": summary, "checks": checks,
                      "node_availability": func.get("node_availability"),
                      "inspect_availability": func.get("inspect_availability")}
    performance = (perf or {}).get("metrics", {})

    findings = derive_findings(functional, performance)
    run = {
        "schema": "qa-release-benchmark/run@1",
        "release": args.release or env.get("release") or "unknown",
        "captured": time.strftime("%Y-%m-%d", time.gmtime()),
        "source": "qa-release-benchmark skill",
        "environment": env,
        "performance": performance,
        "functional": functional or {"summary": {}, "checks": []},
        "findings": findings,
        "verdict": verdict(functional, findings),
    }
    (d / "run.json").write_text(json.dumps(run, indent=2))
    print(f"run.json -> {d / 'run.json'}")
    print(f"  verdict: {run['verdict']}")
    print(f"  findings: {len(findings)}")


if __name__ == "__main__":
    main()
