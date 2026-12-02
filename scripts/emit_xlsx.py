#!/usr/bin/env python3
"""Render results/<release>/run.json into results.xlsx — Overview + tester tabs, in the shape of
QA-Platform-infra-test-results.xlsx so a benchmark run is drop-in comparable with the manual sheet.

Usage: emit_xlsx.py <run_dir>        # reads <run_dir>/run.json, writes <run_dir>/results.xlsx
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

HDR = Font(bold=True)
TITLE = Font(bold=True, size=14)
WRAP = Alignment(wrap_text=True, vertical="top")
FILL = {"pass": "C6EFCE", "pass_finding": "FFEB9C", "finding": "FFEB9C", "fail": "FFC7CE",
        "error": "FFC7CE", "blocked": "D9D9D9"}


def _fill(result):
    c = FILL.get(result)
    return PatternFill("solid", fgColor=c) if c else None


def _flatten(prefix, obj, rows):
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(f"{prefix}.{k}" if prefix else k, v, rows)
    elif isinstance(obj, list):
        rows.append((prefix, json.dumps(obj)[:300]))
    else:
        rows.append((prefix, obj))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    args = ap.parse_args()
    d = Path(args.run_dir)
    run = json.loads((d / "run.json").read_text())

    wb = openpyxl.Workbook()

    # ---- Overview ----
    ov = wb.active
    ov.title = "Overview"
    ov.append([f"qa-release-benchmark — {run['release']} (tester app)"])
    ov["A1"].font = TITLE
    env = run.get("environment", {})
    ov.append([f"Network: {env.get('network')} · Node: {env.get('node')} · read: {env.get('read_policy')} · "
               f"consensus: {env.get('consensus')} · app: {env.get('app')}"])
    ov.append([f"Captured {run.get('captured')} · schema {run.get('schema')}"])
    ov.append([])
    ov.append(["Verdict", run.get("verdict", "")])
    ov["A5"].font = HDR
    fsum = run.get("functional", {}).get("summary", {})
    ov.append(["Functional", " · ".join(f"{k}={v}" for k, v in fsum.items())])
    ov.append([])
    ov.append(["Open findings"])
    ov["A8"].font = HDR
    ov.append(["ID", "Area", "Severity", "Summary"])
    for c in ov[9]:
        c.font = HDR
    for f in run.get("findings", []):
        ov.append([f.get("id"), f.get("area"), f.get("severity"), f.get("summary")])
        fill = _fill("finding" if f.get("severity") == "finding" else "fail")
        if fill:
            ov.cell(ov.max_row, 3).fill = fill
    ov.column_dimensions["A"].width = 16
    ov.column_dimensions["B"].width = 14
    ov.column_dimensions["D"].width = 80

    # ---- tester (performance metrics + functional checks) ----
    ws = wb.create_sheet("tester")
    ws.append(["Performance metrics"])
    ws["A1"].font = TITLE
    ws.append(["Metric", "Value"])
    for c in ws[2]:
        c.font = HDR
    prows = []
    _flatten("", run.get("performance", {}), prows)
    for k, v in prows:
        ws.append([k, v])
    ws.append([])
    r0 = ws.max_row + 1
    ws.append(["Functional checks"])
    ws.cell(r0, 1).font = TITLE
    ws.append(["#", "Name", "Result", "Expected", "Observed", "Note"])
    for c in ws[ws.max_row]:
        c.font = HDR
    for chk in run.get("functional", {}).get("checks", []):
        ws.append([chk.get("id"), chk.get("name"), chk.get("result"),
                   json.dumps(chk.get("expected"))[:120], json.dumps(chk.get("observed"))[:200], chk.get("note", "")])
        fill = _fill(chk.get("result"))
        if fill:
            ws.cell(ws.max_row, 3).fill = fill
    for col, w in (("A", 8), ("B", 42), ("C", 14), ("D", 28), ("E", 48), ("F", 50)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows():
        for c in row:
            c.alignment = WRAP

    out = d / "results.xlsx"
    wb.save(out)
    print(f"results.xlsx -> {out}")


if __name__ == "__main__":
    main()
