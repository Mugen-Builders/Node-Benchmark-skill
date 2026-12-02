# Battery — the authoritative tester-app benchmark test list

This is what the scripts run. It is pinned so releases compare. Each entry maps to the alpha.13
`QA-Platform-infra-test-results` tester tab and/or the app's `docs/inputs.md` command catalog
(IDs `OUT-*/INP-*/EGR-*/TRM-*/INS-*/FOR-*/SMK-*`). Encodings are the exact `cast` calls the app's
own `tests/machine/harness.py` uses, so what we drive is what the app is tested with.

Defaults match the alpha.13 run so the numbers are comparable; change a default only deliberately
and record it in the compare file.

---

## Lane 1 — Performance  (`scripts/perf_run.py`)

| # | Measurement | How it is driven | Metric(s) captured | alpha.13 reference |
|---|---|---|---|---|
| P1 | Soak — input processing | one input every `--cadence`s for `--duration`, alternating `echo`/`emitNotice` (accept) and `reject` (reject), with a deposit every `--deposit-every` | inputs processed, accepted/rejected counts, node input count vs InputBox count (missing/extra) | 7h49m, cadence 120s, 251 processed (235 acc / 16 rej), count 254 = InputBox |
| P2 | Soak — deposits + inspect | `depositErc20Tokens` every `--deposit-every`; `ledger_getBalance`/`qa_info` inspects throughout | deposits credited, inspect correctness, inspect p95 | 16 credited; inspect 98/98; p95 2.94s |
| P3 | Stress burst | `--burst` deposits (default 100) submitted back-to-back in as few blocks as possible | total drain time, per-input latency curve (scan-growth: first vs last s/deposit) | 100-acct burst: 485s drain, 1.7s→8.7s per deposit |
| P4 | Stress burst (large) | optional `--burst 250` — the incident reproduction | drain time, whether app marked FAILED (advance-deadline), recovery time on re-enable | 250-acct burst tripped FAILED at 180s deadline (infra CPU), recovered |
| P5 | Co-tenant latency | if a co-tenant app exists on the node, sample this app's input latency while P3 burst runs | this-app latency under co-tenant load (serial-advancer signal) | tester inputs waited up to 488s behind erc20 bursts |
| P6 | JSON-RPC availability | count every JSON-RPC call made across the run | calls, answered %, p95 | 13,729 calls, 100%, p95 ≤1.16s |
| P7 | Mined→processed latency | timestamp each input mined on L1 vs processed by node | median minutes (read-policy dependent) | ~13–15 min (FINALIZED) |
| P8 | Epoch acceptance (consensus) | time from epoch close to acceptance | hours (Authority: ~instant; PRT: long) | PRT ~9h after close |

Raw per-sample data → `samples/`. Script emits a metrics JSON block; the coordinator does not
re-derive any of these by hand.

---

## Lane 2 — Functional coverage  (`scripts/func_run.py`)

Each row: send the encoded input, read the node's application + input status and output/report
counts, assert against the expected terminal state (`docs/inputs.md` "Terminal states" table).
Result ∈ {PASS, PASS(finding), FAIL} with the observed values attached.

### 2a. Output emission + boundaries
| # | Input | Expect | Catalog |
|---|---|---|---|
| F1 | `emitNotices(1, 2097056, 0)` | ACCEPTED, 1 notice (the max notice payload) | OUT-002 |
| F2 | `emitNotices(1, 2097057, 0)` | REJECTED `{"error":"unable to emit notice #0","code":-105}` (-ENOBUFS) | OUT-002 boundary |
| F3 | `emitReports(20000, 16, 3)` | ACCEPTED, report count as requested (≤65,536 cap) | OUT-009 |
| F4 | `emitVouchers(N, dest, 0, payload)` | ACCEPTED, N vouchers | OUT-003 |
| F5 | `emitDelegateCallVoucher(dest, payload)` | ACCEPTED, 1 delegate-call voucher | OUT-006 |
| F6 | `emitRawOutput(bytes)` | ACCEPTED, raw output (no ABI framing) | OUT-005 |
| F7 | `batch([emitNotice, emitNotice])` | ACCEPTED, runs in order, stops at first non-accept | OUT-007 |

### 2b. Input size boundary (InputBox)
| # | Input | Expect | xlsx row |
|---|---|---|---|
| F8 | 65,216-byte payload | ACCEPTED | tester #6 |
| F9 | 65,217-byte payload | refused `InputTooLarge` | tester #6 |

### 2c. Terminal states
| # | Input | Expect application / input status | Catalog |
|---|---|---|---|
| F10 | `reject(report)` | app unchanged; input `REJECTED` (reports kept) | INP-002 |
| F11 | `raiseException(payload)` | `GUEST_EXCEPTION` / `EXCEPTION` | TRM-001 |
| F12 | `halt(0)` | `MACHINE_HALTED` | TRM-002 |
| F13 | `manualYield(8, 0)` | `UNEXPECTED_YIELD` | TRM-003 |
| F14 | `corruptOutputsRoot(0)` | `INVALID_OUTPUTS_ROOT` ("mismatch at input N") | TRM-005 |
| F15 | `corruptOutputsRoot(1)` | `INVALID_OUTPUTS_ROOT` ("expected root in tx buffer") | TRM-005 |
| F16 | `crash(0)` | `MACHINE_HALTED` payload 134 (not GUEST_EXCEPTION) | TRM-001 (C++) |
| F17 | `burnCycles(1e6, 1)` | ACCEPTED with progress yields | TRM-004/007 |

Each terminal-state row confirms the app recovers / co-tenants are unaffected where documented, and
that the node's reported status matches the emulator-CLI text in the table.

### 2d. Inspect matrix
| # | Inspect | Expect | Catalog |
|---|---|---|---|
| F18 | `ledger_getBalance [user, token]` | 32-byte big-endian balance = credited amount | INS |
| F19 | `ledger_getBalance [unseen-account]` | inspect rejected `Account not found` | INS |
| F20 | `qa_info` | config, selectors, counters | INS |
| F21 | `qa_fee [exponent]` | `fee::to_linear(exponent)`, 32-byte BE | INS |
| F22 | non-JSON 2 MiB payload | echoed back as one report | INS-001 |
| F23 | `qa_exception [hex]` | inspect exception | INS-008 |

### 2e. Voucher lifecycle → L1
| # | Step | Expect | xlsx row |
|---|---|---|---|
| F24 | emit vouchers (2c helpers), wait epoch acceptance | vouchers queryable with proof | tester #5 |
| F25 | `executeOutput` each on L1 | status 1, on-chain effect verified | tester #5 |
| F26 | second `executeOutput` of each | refused (replay protection) | tester #5 |

### 2f. Snapshot policy
| # | Check | Expect | Finding |
|---|---|---|---|
| F27 | under `EVERY_EPOCH`, an epoch ending on a REJECTED input | a usable snapshot survives; restart does NOT replay from template | suspected snapshot bug (snapshot written on rejected row, usable one deleted) |

F27 needs node-side snapshot-dir/log visibility; if the hosted node does not expose it, record as
`PASS(finding)`/`BLOCKED` with the reason, exactly as the manual campaign did.

### 2g. Consensus sanity (records, not pass/fail unless diverged)
| # | Check | Record | xlsx row |
|---|---|---|---|
| F28 | per-epoch tournament/claim state during the run | epochs + status (CLAIM_ACCEPTED), commitments, matches, tournament length | tester #10 |

---

## Not in scope (other apps — do not run here)
- Custody: guardian foreclosure → `issueRefund` → prove+`withdraw`  → **erc20-withdrawal app**.
- Fee/economic: per-frame fee decode, batch cadence, pricing source → **canonical-sequencer app**.
- RVP-style functional unit assertions on a throwaway echo dapp → that is the separate RVP platform.
