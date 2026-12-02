# run.json schema (`qa-release-benchmark/run@1`)

One file per release under `results/<release>/run.json`. The baseline (`baselines/alpha13.json`) is
the same shape, so any run compares against any other. `compare.py` aligns on **exact keys**, so
keep metric key names stable across releases — that is what makes the benchmark comparable.

```jsonc
{
  "schema": "qa-release-benchmark/run@1",
  "release": "v2.0.0-alpha.15",
  "captured": "2026-11-20",
  "environment": {
    "network": "ethereum-sepolia",      // or local-devnet
    "node": "...",                        // endpoint label (no secrets)
    "read_policy": "finalized|latest|safe",
    "consensus": "authority|prt",
    "app": "0x...",                       // tester-app address
    "token": "0x..."
  },
  "performance": {                        // keys = what perf_run.py emits; KEEP STABLE
    "P1_soak":  { "duration_s", "cadence_s", "sent", "deposits", "node_processed", "inputbox_count", "reconciled" },
    "P2_inspect": { "samples", "p50_s", "p95_s", "max_s" },
    "P3_burst_100": { "accounts", "submitted", "drain_s", "per_input_first_s", "per_input_last_s", "scan_growth" },
    "P4_burst_250": { ... },             // optional heavier burst (incident repro)
    "P5_co_tenant": { "max_wait_s" },    // only on a shared node
    "P6_jsonrpc_availability": { "calls", "answered_pct", "p50_s", "p95_s", "max_s" },
    "P6_l1_availability": { ... },
    "P7_mined_to_processed": { "median_min" },
    "P8_consensus": { "mode", "epoch_length", "claim_staging_period" }
  },
  "functional": {
    "summary": { "pass", "pass_finding", "fail", "blocked", "error" },
    "checks": [ { "id": "F1", "name", "result", "expected", "observed", "note" } ],
    "node_availability": { ... },
    "inspect_availability": { ... }
  },
  "findings": [ { "id", "area", "severity", "summary", "observed?" } ],
  "verdict": "PASS | PASS (finding) | FAIL: ..."
}
```

## Comparison rules (`compare.py`)
- **Performance**: numeric leaves are flattened to dotted keys; shared keys are diffed. A change past
  `--pct` (default 20%) is a **regression** when a lower-is-better metric rises or a higher-is-better
  metric falls. Direction is inferred from the key name (`LOWER_BETTER`/`HIGHER_BETTER` in the script);
  add a key there if one is misclassified. Non-shared keys are listed as context, not errors.
- **Functional**: checks are matched by `id`; a differing `result` is reported (e.g. a fix flips
  `blocked|fail → pass`). New ids are listed separately.
- **Findings**: diffed by `id` into new / persisted / closed.

## Keeping runs comparable
Changing a perf default (cadence, burst size, duration) changes the numbers. Change one only
deliberately and record it in the compare file's preamble. Adding a new metric is safe (it shows as
run-only until the next baseline); **renaming** an existing metric key breaks the trend — don't.
