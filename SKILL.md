---
name: qa-release-benchmark
description: >-
  Run a reusable, release-over-release infrastructure benchmark of a Cartesi rollups-node
  release using the qa-tester-app (Mugen-Builders/qa-tester-app) deployed on the node. The
  SKILL (agent) owns orchestration, release-adaptation, interpretation and reporting; pinned
  measurement scripts own the numbers so releases stay comparable. Scope: the tester app only,
  performance (soak / stress / latency / availability) + functional coverage (command catalog
  terminal states, size boundaries, inspect matrix, voucher execution, snapshot policy). Emits a
  release-tagged run.json + results.xlsx (the QA-Platform-infra-test-results sheet layout) and a
  cross-release comparison against a baseline (alpha.13 seeded). Use when asked to benchmark,
  re-benchmark, performance-test, soak, or infra-qualify a new rollups-node release with the
  tester app, or to compare a release against a prior run. NOT for custody (foreclosure/refund/
  withdraw — erc20-withdrawal app) or fee/economic analysis (sequencer app); those are other apps.
---

# qa-release-benchmark — reusable rollups-node release benchmark (tester app)

You are the COORDINATOR. You run the benchmark procedure, adapt it to the release under test,
interpret the results, and write the report. You do NOT invent numbers: every metric and every
pass/fail comes from a pinned script in `scripts/`, run against the live node. Your judgement is
spent on orchestration, release-drift adaptation, and finding classification — never on producing
a measurement by eye. This is the line that makes a skill a *benchmark* instead of a demo.

This benchmark reproduces, release-over-release, the tester-app half of the alpha.13
`QA-Platform-infra-test-results` campaign (the "tester" tab). Custody (foreclosure → refund →
withdraw) and fee/economic behaviour are OUT of scope here — they belong to the erc20-withdrawal
and canonical-sequencer apps respectively, not the tester app. If asked for those, say so and
point to a sibling run.

## The app under test

`Mugen-Builders/qa-tester-app` — a C++ Cartesi Rollups app that is *told, input by input, what to
do*: emit N notices/reports of a chosen size, emit vouchers and delegate-call vouchers, emit a raw
blob, echo bytes, reject after reporting, raise a guest exception, halt, yield with a bogus reason,
corrupt the outputs Merkle root, burn cycles, set a deposit policy, keep a libcma ledger of portal
deposits in a provable accounts drive. Classic and sequencer variants. The command catalog, inspect
methods, size caps and terminal-state table are in the app's `docs/inputs.md`; `references/battery.md`
pins exactly which of them this benchmark exercises and what each one asserts. Default consensus for
a fast benchmark is **Authority**; PRT is an opt-in fidelity lane (slower epochs).

## Inputs you need (ask once, at preflight)

Record them in the run's `environment` block; never print secret values.

- **release** — the rollups-node release tag under test (e.g. `v2.0.0-alpha.15`). Resolve its pins
  (node image, contracts, emulator, CLI/SDK) the way `cartesi-release-review` does; record them.
- **node endpoints** — JSON-RPC and inspect base URLs of the node hosting the app. For the
  platform-team hosted node these are their endpoints; for a local/dedicated node they are yours.
  (GraphQL is OUT of scope — it is being deprecated in favour of the JSON-RPC API; benchmark the
  JSON-RPC surface only.)
- **app addresses** + **token** — deployed tester-app address(es) on the node, and the accounts-drive
  ERC-20 token address. Ask for a **separate app per lane** (one for perf, one for functional) so the
  lanes don't contaminate each other. The **destructive terminal-state tests (F11–F16) do NOT need
  hosted throwaway apps** — they run on a local prt-stack node this skill spins up and
  auto-provisions (see App isolation); the hosted node only ever sees non-destructive traffic. If
  the hosted apps are not yet deployed, deploy/register them first (classic, Authority) and record
  the addresses; do not benchmark an app the node reports as anything but enabled/OK. Verify the
  configured accounts-drive token actually has code on the target chain (a devnet token address is
  often dead on testnet, silently routing deposits to the multi-asset region).
- **consensus** — `authority` (default) or `prt`. Records which lane ran; it does not change the
  battery, only the epoch-acceptance timings you will observe.
- **funder key / L1 RPC** — via environment only (`QA_BENCH_FUNDER_KEY`, `QA_BENCH_L1_RPC_URL`),
  for deposits and voucher execution. Never echoed, never committed, never put in run.json.
- **baseline** — the run to compare against. Defaults to `baselines/alpha13.json`. For a trend,
  pass the previous release's `run.json`.

## Procedure

Re-read `references/battery.md` before phase 1 and phase 2; it is the authoritative test list.

### 0. Preflight
Confirm all three endpoints answer; confirm the app row is present and enabled/OK on the node
(`cartesi_getApplication` / JSON-RPC); record `environment` (release + resolved pins, network,
read policy, consensus, app, token, start time). Fund the benchmark wallet(s) from the funder key
for the deposits and vouchers the battery will send. If anything is missing, stop and report what
is needed — a benchmark on an unverified target is not a benchmark.

### 1. Performance lane  — `scripts/perf_run.py`
Deterministic load with fixed parameters (defaults match the alpha.13 run so the numbers compare):
- **soak**: one input every `--cadence` seconds for `--duration`, alternating accept/reject commands
  and a periodic deposit; assert every processed input's status against expectation and that the
  node's input count equals the InputBox count (no missing/extra).
- **stress burst**: `--burst` inputs (deposits by default) submitted back-to-back; record total
  drain time and the per-input latency curve (the account-scan-growth signal).
- **inspect latency**: sample `qa_info` / `ledger_getBalance` inspects throughout; record p50/p95/max.
- **availability**: every JSON-RPC call is counted; record answered % and p95.
- **mined→processed latency** and, for PRT, epoch-acceptance delay.
The script writes raw samples to `samples/` and a metrics block to stdout as JSON. You do not
summarise by hand — you collect what it emits.

### 1b. Stress / breaking-point lane — `scripts/stress_run.py`
Orthogonal to the comparable P-series. Where the P-series sends gentle, fixed traffic so numbers
compare release-over-release, the **S-series RAMPS load until something degrades, errors, throttles
or dies, and reports the knee**. It deliberately does **not** retry failed calls — a retry hides the
breaking point, which is the entire point. Keep the P-series defaults frozen for comparison; reach
for the S-series when asked to find the node's limits, its request ceiling, or its breaking point.

Each test prints its blast-radius `risk`:
- `free` — read/inspect plane only; no gas; the node sheds with HTTP 503/413 rather than dying.
  Safe on a shared hosted node.
- `gas` — spends L1 gas (hard-capped by `--max-gas-inputs`); does not by itself endanger the node.
- `harm` — can **OOM / wedge the node for other tenants** (report/output byte amplification,
  connection floods). **GATED behind `--allow-node-harm`; run on a LOCAL disposable node**
  (prt-stack lab), never a shared hosted one, unless the user explicitly authorises the hosted node
  and only then as the very last test.

The battery:
- **S1 inspect concurrency** (free) — ramp concurrent `qa_info` inspects to the knee.
- **S2 read-RPC concurrency** (free) — ramp `getInput`/`listOutputs`/`listReports`/`getProcessedInputCount`.
- **S3 inspect compute** (free) — `qa_burn [iters]` ladder; latency vs emulator work per request.
- **S4 inspect size** (free) — raw-blob INS-001 path 1 KB→16 MB; find the 413 reject boundary.
- **S6 input size** (gas) — advance-input size sweep; find the `InputTooLarge` / tx-won't-form boundary.
- **S7 drain-rate** (gas) — capped back-to-back burst; the **curve slope** is the true internal rate;
  the end-to-end figure is epoch-cadence-bound on finalized reads, not throughput.
- **S8 mixed load** (gas) — read ramp *while* a write burst drains; isolates whether inspect latency
  is advancer-bound (on alpha.14 it was not — inspect latency is concurrency-bound).
- **S5 output byte-amplification** (harm, run **LAST**) — escalating `emitReports` bytes/input; detect
  OOM via **inspect liveness** (a dead advancer shows as 503/timeout in seconds, whereas
  `processed_input_count` lags ~14 min on finalized reads). Run dead last so a crash can't lose the
  other data; map the crash threshold to the input index it stalls on.

What the first live run (alpha.14, hosted Sepolia) established — reuse as interpretation priors:
- **The inspect plane is the weak surface.** ~10× slower than reads even idle; the node caps
  concurrent inspects (~8–10) and sheds with a graceful HTTP 503 body `Application inspect at
  capacity` — the node's **own backpressure**, not a proxy rate-limit (host is Fly.io) and not a
  crash. The read/DB plane scales cleanly to concurrency 128 (410 rps, p99 0.62 s).
- **Oversize inspect returns different codes on different paths**: raw-blob → **413** at 2,101,248 B;
  JSON-wrapped → **400** (the F22 case). Same ~2 MiB logical limit, two behaviours — a doc/consistency
  finding.
- **Advance-input cap is 65,536 B** (`InputTooLarge`); by ~256 KB the tx can't even form
  (EIP-7623 floor data gas).
- **Drain-rate end-to-end (~0.09 input/s for 100) is epoch-settlement cadence, not throughput** — the
  observed internal burst rate is ~3+ inputs/s.
- **Single-shot 64 MB/input report amplification did NOT OOM the hosted node.** Sustained
  report-flood is a separate experiment and belongs on a LOCAL disposable node where an OOM harms
  no one and the memory ceiling can be measured directly.

Harness notes: concurrency is real threads, one `requests.Session` per worker, no retries; latency
is p50/p95/p99 per level; the knee heuristic flags the first level with ok-rate < 0.98 or p99 > 3×
the level-1 p99 and auto-stops a ramp past 50% failures. Free tests need only `--node/--inspect/--app`;
gas/harm tests also need `--input-box/--chain-id` and the funder env. Writes `<out>/stress.json` and
raw per-call samples under `<out>/samples/stress/`.

### 2. Functional lane — `scripts/func_run.py`
Runs the catalog battery from `references/battery.md`: each row sends an encoded input (via the
same `cast` encodings the app's own `tests/machine/harness.py` uses) and asserts the node's
application/input status and output/report counts against the terminal-state table. Covers: output
emission + the 2,097,056-byte notice boundary and 65,536 caps; the input-size boundary
(65,216 accept / 65,217 `InputTooLarge`); every terminal state (`reject`, `raiseException`,
`halt`, `manualYield`, `corruptOutputsRoot`, `crash`); the inspect matrix (`ledger_getBalance`,
`qa_info`, `qa_fee`, 2 MiB echo, `Account not found`); voucher generation → L1 execution → replay
refusal; and the snapshot policy check. Each row yields PASS / PASS(finding) / FAIL + evidence.

#### App isolation — terminal-state tests are DESTRUCTIVE, and run on a LOCAL node
`raiseException`, `halt`, `crash`, `manualYield` and `corruptOutputsRoot` each drive the machine to
a **permanent terminal state** (`GUEST_EXCEPTION` / `MACHINE_HALTED` / `UNEXPECTED_YIELD` /
`INVALID_OUTPUTS_ROOT`). Under `snapshot_policy: NONE` there is **no recovery**: the node parks the
application, every later input sticks at status `NONE`, `processed_input_count` freezes, and
`inspect` returns `503 "application is terminal; inspect unavailable"`. The node *process* stays
healthy — only *that app* is dead. Confirm with `cartesi_getApplication` → `status` / `reason`.

**Default model: the destructive battery (F11–F16) runs on a LOCAL prt-stack node this skill spins
up, NOT on the hosted/shared node.** Verified 2026-11-28 on a local prt-node:2.0.0-alpha.14 lab: the
six terminal commands are cheap to provision locally (one throwaway app each, local anvil dev key),
terminating apps harms no one, and **terminal states are strictly per-app** — a live control app kept
processing (status `ACCEPTED`, inspect 200) while all six others were terminal, and the node
container never restarted (`RestartCount=0`). This is strictly better than renting hosted throwaway
apps; do destructive tests local-first and only touch the hosted node for the NON-destructive lanes.

How to run the battery (local):
1. Bring up a local node at the release under test via the `prt-stack` skill (Authority, snapshot
   NONE). **Emulator gotcha:** the qa-tester reference template targets emulator 0.21; alpha.14+
   refuses it — rebuild the template at the node's emulator version (`cartesi build --drives-only`
   + store with the matching `cartesi/sdk` cartesi-machine) once and reuse its stored machine.
2. Deploy/register the tester template as **one app per terminal test** (F11–F16), each proven
   healthy (a benign echo processes) first.
3. For each: send the destructive command on its own app, assert `cartesi_getApplication.status`
   against the terminal table, confirm inspect→503 terminal, and that a trailing benign input never
   processes (frozen under NONE). `func_run.py --only terminal_states --disposable-apps <6 local
   apps>` does this; with no disposable apps the cases are **skipped as `blocked`** (never run on a
   benchmark app). F10 (`reject`) and F17 (`burnCycles`) are non-destructive and stay inline.

Expected terminal statuses: raiseException→GUEST_EXCEPTION (input EXCEPTION), halt/crash→MACHINE_HALTED,
manualYield(8,0)→UNEXPECTED_YIELD, corruptOutputsRoot→INVALID_OUTPUTS_ROOT. **Caveat found:**
`corruptOutputsRoot(0)` on the 0.22-rebuilt template emitted a correct-LENGTH (32-byte) wrong-VALUE
root that was **ACCEPTED** at advance time (only the wrong-LENGTH variant, mode 1, was caught) — but
this was passive/no-claimer, so it is a template/mode caveat to re-check in active mode, NOT a
confirmed node defect. Don't report it without an active-mode re-run.

Other isolation rules the harness enforces:
- **Perf and functional lanes must use SEPARATE apps.** Sharing one app lets the lanes contaminate
  each other's latencies and breaks `reconciled` (perf counts the func lane's inputs). Give each
  lane its own `--app`, or run them sequentially.
- **Always `--smoke`/`--only` smoke-test a lane before a full, gas-spending run.**

### 3. Collect — `scripts/collect.py` then `scripts/emit_xlsx.py`
`collect.py` merges the two lanes into `results/<release>/run.json` (schema in
`references/run-schema.md`). `emit_xlsx.py` renders `results/<release>/results.xlsx` with an
Overview tab and a tester tab in the same shape as `QA-Platform-infra-test-results.xlsx`, so the
output is drop-in comparable with the manual campaign.

### 4. Compare — `scripts/compare.py <baseline> <run.json>`
Emits `results/<release>/compare-<baseline>.md`: metric deltas (regression / improvement /
unchanged, with thresholds), and finding diffs (new / persisted / closed). This is the headline
artefact for a release decision.

### 5. Interpret & report
Now your judgement earns its place. Classify each finding as confirm-or-document vs defect using
the same bar as the QA cycle; relate regressions to known node behaviours (e.g. the serial-advancer
co-tenant wait, the EVERY_EPOCH snapshot-on-rejected-row issue); write a short verdict (AMBER/GREEN-style) at the top of the compare file. Never
move a number; argue about what it means. Flag anything that should become a finding in the
findings repo, but file nothing without the user's go-ahead.

## Output contract
```
results/<release>/
  run.json                 # machine-readable, every metric + pass/fail + finding (schema pinned)
  results.xlsx             # Overview + tester tab, QA-Platform-infra-test-results layout
  compare-<baseline>.md    # deltas + finding diff + verdict
  stress/stress.json       # S-series breaking-point lane: knees, limits, crash thresholds (optional)
  samples/                 # raw latency/availability samples (provenance for the numbers)
  logs/                    # node + script logs captured during the run
```

## How to run
Invoke `/qa-release-benchmark` with the release tag and endpoints, or ask in words ("benchmark
alpha.15 against alpha.13"). Secrets come from the environment:
```
export QA_BENCH_FUNDER_KEY=...        # never printed or stored
export QA_BENCH_L1_RPC_URL=...
# then, per phase, the scripts take explicit flags:
python scripts/perf_run.py  --node <jsonrpc> --inspect <inspect> --app <addr> --token <addr> \
                            --cadence 120 --duration 2h --burst 100 --out results/<release>
# hosted functional lane: NO --disposable-apps, so the destructive battery is skipped as `blocked`
# and the hosted node sees only non-destructive traffic:
python scripts/func_run.py  --node <jsonrpc> --inspect <inspect> --app <func_app> --token <addr> \
                            --out results/<release>
# destructive terminal states (F11-F16): run on a LOCAL prt-stack node (see App isolation), with
# six locally-deployed throwaway apps:
python scripts/func_run.py  --node <local_jsonrpc> --inspect <local_inspect> --app <local_func_app> \
                            --token <local_token> --only terminal_states \
                            --disposable-apps <local_F11>,<local_F12>,<local_F13>,<local_F14>,<local_F15>,<local_F16> \
                            --out results/<release>/terminal-local
# stress / breaking-point lane (optional; find the limits, not the comparable baseline):
#   free tier — zero gas, safe on a shared hosted node:
python scripts/stress_run.py --node <jsonrpc> --inspect <inspect> --app <addr> \
                            --only S1,S2,S3,S4 --levels 1,2,4,8,16,32,64,128 --window 30 \
                            --max-index <processed_count> --out results/<release>/stress
#   gas tier + S5 LAST — bounded spend; --allow-node-harm ONLY on a LOCAL node (or hosted with
#   explicit permission, run strictly last):
python scripts/stress_run.py --node <jsonrpc> --inspect <inspect> --app <addr> \
                            --input-box <addr> --chain-id <id> --only S6,S7,S8,S5 \
                            --max-gas-inputs 150 --drain-n 100 --s8-n 30 --allow-node-harm \
                            --out results/<release>/stress
python scripts/collect.py   results/<release> && python scripts/emit_xlsx.py results/<release>
python scripts/compare.py   baselines/alpha13.json results/<release>/run.json
```
Use a **different `--app` for perf vs functional** (see App isolation above). On the hosted node,
omit `--disposable-apps` so the destructive battery is skipped as `blocked` and the shared node stays
clean; run that battery separately on a **local prt-stack node** with six locally-deployed throwaway
apps passed via `--disposable-apps`.

A full soak is long; run `perf_run.py` as a supervised background job and poll its JSON heartbeat,
never block on it. Smoke-test **both** lanes before a full, gas-spending run: `perf_run.py --smoke`
(10 m soak, burst 10) and `func_run.py --only outputs` (or a single disposable app) prove the
pipeline — and the app-isolation wiring — end to end first.

## How to maintain
- **App or node interface drifts** → edit `references/battery.md` (the test list) and the affected
  `scripts/*`; the schema and xlsx layout stay put so old runs still compare.
- **New release** → run the skill; nothing to edit unless the battery changed.
- **New baseline** → point `--baseline` at the chosen prior `run.json`; keep `baselines/alpha13.json`
  as the historical seed.
- The numbers' comparability depends on the perf defaults staying fixed — change a default only
  deliberately, and note it in the compare file when you do.

## Safety
- Real-network runs cost gas and are observable. Confirm the target and the spend before a live run;
  default to a local/dedicated node unless the user names the hosted one.
- Secrets (funder key, L1 RPC, any webhook) live in the environment only. Never print them, never
  write them to run.json, logs, or the sheet.
- Do NOT foreclose the tester app or run custody/destructive flows here — out of scope and
  irreversible; that is the erc20-withdrawal app's benchmark.
- Read-only toward any co-tenant app on a shared node; a co-tenant latency probe observes, it does
  not drive another app's custody.
- Nothing outward (filing findings, posting, pushing) without the user's explicit go-ahead.

## Scope boundary (decided with the user)
Vehicle: skill + pinned measurement scripts. App: tester only. Areas: performance (comparable
P-series) + stress/breaking-point (S-series, find-the-limits) + functional.
Custody and fee are explicitly excluded (different apps). Authority is the fast default; PRT is an
opt-in fidelity lane that changes only observed timings, not the battery.
