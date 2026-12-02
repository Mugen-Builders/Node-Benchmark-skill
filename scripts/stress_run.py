#!/usr/bin/env python3
"""Stress / breaking-point lane (S1-S8) — find the node's limits, not its idle numbers.

Orthogonal to perf_run.py (the comparable P-series). This lane RAMPS load until something
degrades, errors, throttles or dies, and reports the knee. It deliberately does NOT retry
failed calls: a retry hides the breaking point, which is the whole point of this lane.

Blast-radius classes (printed in each test's result as "risk"):
  free   - read/inspect plane only; no gas; node rejects/throttles rather than dies. Safe on
           a shared hosted node.
  gas    - spends L1 gas (bounded by --max-gas-inputs); does not by itself endanger the node.
  harm   - can OOM / wedge the node for OTHER tenants (report/output byte amplification,
           connection floods). GATED behind --allow-node-harm; meant for a LOCAL disposable
           node, not a shared hosted one.

Free tests (S1-S4) need only --node/--inspect/--app. Gas/harm tests also need the L1 client
and QA_BENCH_FUNDER_KEY / QA_BENCH_L1_RPC_URL.

Writes <out>/stress.json and raw per-call samples under <out>/samples/stress/.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from client import L1, TesterInputs, input_indexes_from_receipt

T = TesterInputs
USDC = 10**6
KB = 1024
MB = 1024 * 1024

# Concurrency ladders. Overridable via --levels.
DEFAULT_LEVELS = [1, 2, 4, 8, 16, 32, 64, 128]
# Payload-size ladder (bytes) for S4/S6. 2 MiB is the observed inspect-400 boundary (F22).
SIZE_LADDER = [1 * KB, 64 * KB, 256 * KB, 512 * KB, 1 * MB, 2 * MB,
               2 * MB + 4 * KB, 3 * MB, 4 * MB, 8 * MB, 16 * MB]


# ----------------------------------------------------------------------------------------
# Direct, no-retry, status-capturing HTTP callers (one Session per worker thread).
# ----------------------------------------------------------------------------------------
class Call:
    __slots__ = ("ok", "status", "elapsed", "bytes", "err")

    def __init__(self, ok, status, elapsed, nbytes=0, err=None):
        self.ok, self.status, self.elapsed, self.bytes, self.err = ok, status, elapsed, nbytes, err


class Worker:
    """Thread-local client. NO retries — we want the raw failure surface."""

    def __init__(self, rpc_url: str, inspect_url: str, app: str, timeout: float = 35.0):
        self.rpc_url = rpc_url.rstrip("/")
        self.inspect_url = inspect_url.rstrip("/")
        self.app = app
        self.timeout = timeout
        self.s = requests.Session()
        self._id = 0

    def inspect(self, body: bytes) -> Call:
        t0 = time.time()
        try:
            r = self.s.post(f"{self.inspect_url}/{self.app}", data=body, timeout=self.timeout)
            dt = time.time() - t0
            return Call(r.status_code < 400, r.status_code, dt, len(r.content))
        except requests.RequestException as e:
            return Call(False, 0, time.time() - t0, 0, f"{type(e).__name__}")

    def rpc(self, method: str, params: dict) -> Call:
        self._id += 1
        t0 = time.time()
        try:
            r = self.s.post(self.rpc_url, json={"jsonrpc": "2.0", "id": self._id,
                                                "method": method, "params": params}, timeout=self.timeout)
            dt = time.time() - t0
            nb = len(r.content)
            if r.status_code >= 400:
                return Call(False, r.status_code, dt, nb)
            try:
                body = r.json()
            except ValueError:
                return Call(False, r.status_code, dt, nb, "BadJSON")
            if body.get("error"):
                return Call(False, r.status_code, dt, nb, f"rpc:{body['error'].get('code')}")
            return Call(True, r.status_code, dt, nb)
        except requests.RequestException as e:
            return Call(False, 0, time.time() - t0, 0, f"{type(e).__name__}")

    def close(self):
        try:
            self.s.close()
        except Exception:  # noqa: BLE001
            pass


def _pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 4)


def _agg(calls: list[Call]) -> dict:
    lat = [c.elapsed for c in calls]
    ok = [c for c in calls if c.ok]
    status_hist: dict = {}
    err_hist: dict = {}
    for c in calls:
        status_hist[str(c.status)] = status_hist.get(str(c.status), 0) + 1
        if c.err:
            err_hist[c.err] = err_hist.get(c.err, 0) + 1
    span = max((c.elapsed for c in calls), default=0)
    return {
        "calls": len(calls),
        "ok": len(ok),
        "ok_rate": round(len(ok) / len(calls), 4) if calls else None,
        "p50_s": _pct(lat, .5), "p95_s": _pct(lat, .95), "p99_s": _pct(lat, .99),
        "max_s": round(max(lat), 4) if lat else None,
        "resp_bytes_max": max((c.bytes for c in calls), default=0),
        "status": status_hist,
        "errors": err_hist,
    }


class Stress:
    def __init__(self, rpc_url, inspect_url, app, out: Path, l1: L1 | None = None,
                 key: bytes | None = None, input_box=None, token=None, portal=None,
                 allow_harm=False, max_gas_inputs=0):
        self.rpc_url, self.inspect_url, self.app = rpc_url, inspect_url, app
        self.l1, self.key = l1, key
        self.input_box, self.token, self.portal = input_box, token, portal
        self.allow_harm, self.max_gas_inputs = allow_harm, max_gas_inputs
        self.out = out
        self.sdir = out / "samples" / "stress"
        self.sdir.mkdir(parents=True, exist_ok=True)
        self.metrics: dict = {}
        self._gas_used = 0

    def _sample(self, name, row):
        with (self.sdir / f"{name}.jsonl").open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    # -- core: hold `conc` workers firing `make_call(worker)` for `window` seconds --
    def _level(self, conc: int, window: float, make_call) -> dict:
        calls: list[Call] = []
        lock = threading.Lock()
        stop = time.time() + window
        workers = [Worker(self.rpc_url, self.inspect_url, self.app) for _ in range(conc)]

        def run(w: Worker):
            local = []
            while time.time() < stop:
                local.append(make_call(w))
            with lock:
                calls.extend(local)

        with ThreadPoolExecutor(max_workers=conc) as ex:
            futs = [ex.submit(run, w) for w in workers]
            for f in as_completed(futs):
                f.result()
        for w in workers:
            w.close()
        a = _agg(calls)
        a["concurrency"] = conc
        a["window_s"] = window
        a["throughput_rps"] = round(a["calls"] / window, 1) if window else None
        return a

    def _ramp(self, label: str, levels: list[int], window: float, make_call,
              risk="free") -> dict:
        print(f"[{label}] ramp {levels} window={window}s risk={risk}", flush=True)
        rows = []
        base_p99 = None
        knee = None
        for conc in levels:
            a = self._level(conc, window, make_call)
            if base_p99 is None and a["p99_s"]:
                base_p99 = a["p99_s"]
            degraded = ((a["ok_rate"] is not None and a["ok_rate"] < 0.98) or
                        (base_p99 and a["p99_s"] and a["p99_s"] > 3 * base_p99))
            a["degraded"] = bool(degraded)
            if degraded and knee is None:
                knee = conc
            rows.append(a)
            self._sample(label, a)
            print(f"  conc={conc:<4} rps={a['throughput_rps']:<8} p50={a['p50_s']} "
                  f"p95={a['p95_s']} p99={a['p99_s']} ok={a['ok_rate']} "
                  f"status={a['status']}", flush=True)
            if degraded and a["ok_rate"] is not None and a["ok_rate"] < 0.5:
                print(f"  [{label}] >50% failures at conc={conc}; stopping ramp", flush=True)
                break
        return {"risk": risk, "levels": rows, "knee_concurrency": knee,
                "ceiling_rps": max((r["throughput_rps"] or 0 for r in rows), default=0)}

    # ---- S1: inspect concurrency ramp (cheap payload) ----
    def s1_inspect_concurrency(self, levels, window):
        body = json.dumps({"method": "qa_info", "params": []}).encode()
        self.metrics["S1_inspect_concurrency"] = self._ramp(
            "S1", levels, window, lambda w: w.inspect(body), risk="free")

    # ---- S2: read-RPC concurrency ramp (DB/read path) ----
    def s2_read_rpc_concurrency(self, levels, window, max_index):
        import random
        methods = [
            lambda w, i: w.rpc("cartesi_getInput", {"application": self.app, "input_index": hex(i)}),
            lambda w, i: w.rpc("cartesi_listOutputs", {"application": self.app, "input_index": hex(i), "limit": 50, "offset": 0}),
            lambda w, i: w.rpc("cartesi_listReports", {"application": self.app, "input_index": hex(i), "limit": 50, "offset": 0}),
            lambda w, i: w.rpc("cartesi_getProcessedInputCount", {"application": self.app}),
        ]

        def call(w):
            m = random.choice(methods)
            return m(w, random.randint(0, max(0, max_index)))

        self.metrics["S2_read_rpc_concurrency"] = self._ramp(
            "S2", levels, window, call, risk="free")

    # ---- S3: inspect compute amplification (emulator work per request) ----
    def s3_inspect_compute(self, window, work_ladder):
        print(f"[S3] inspect compute amplification ladder={work_ladder}", flush=True)
        rows = []
        for iters in work_ladder:
            body = json.dumps({"method": "qa_burn", "params": [iters]}).encode()
            a = self._level(4, window, lambda w, b=body: w.inspect(b))
            a["burn_iterations"] = iters
            rows.append(a)
            self._sample("S3", a)
            print(f"  burn={iters:<12} p50={a['p50_s']} p99={a['p99_s']} ok={a['ok_rate']} "
                  f"status={a['status']}", flush=True)
        self.metrics["S3_inspect_compute"] = {"risk": "free", "concurrency": 4, "levels": rows}

    # ---- S4: inspect payload-size latency curve + accept/reject boundary ----
    # Uses the documented INS-001 path: a non-JSON payload is echoed back as one report, so the
    # request body size itself is what the node must ingest/handle. This is the F22 2 MiB boundary.
    def s4_inspect_size(self, window, ladder):
        print(f"[S4] inspect size sweep {[s // KB for s in ladder]}KB", flush=True)
        rows = []
        boundary = None
        for size in ladder:
            blob = b"a" * size  # raw, non-JSON -> echoed as one report (INS-001)
            a = self._level(2, window, lambda w, b=blob: w.inspect(b))
            a["req_bytes"] = len(blob)
            rows.append(a)
            self._sample("S4", a)
            rejected = a["ok_rate"] is not None and a["ok_rate"] < 0.5
            if rejected and boundary is None:
                boundary = len(blob)
            print(f"  size={size // KB:<6}KB req={a['req_bytes']:<9} p50={a['p50_s']} "
                  f"ok={a['ok_rate']} status={a['status']}", flush=True)
        self.metrics["S4_inspect_size"] = {"risk": "free", "reject_boundary_bytes": boundary, "levels": rows}

    # ================= GAS / HARM tests (need L1 + key) =================
    def _ensure_gas(self, n: int) -> bool:
        if not (self.l1 and self.key and self.input_box):
            print("  [skip] gas test needs L1 client + key + input_box", flush=True)
            return False
        if self.max_gas_inputs and self._gas_used + n > self.max_gas_inputs:
            print(f"  [skip] would exceed --max-gas-inputs ({self.max_gas_inputs}); used={self._gas_used}", flush=True)
            return False
        return True

    # ---- S5: output/report BYTE amplification (advancer OOM class) — HARM ----
    # OOM shows up as the node refusing inspect (503 / transport error / timeout) within seconds,
    # long before processed-count would move (~14 min finalized lag). So we detect harm by polling
    # inspect liveness after each escalating input, and record the threshold where the node falls over.
    def s5_output_amplification(self, byte_ladder, watch_s=180):
        if not self.allow_harm:
            self.metrics["S5_output_amplification"] = {"risk": "harm", "status": "gated",
                                                       "note": "needs --allow-node-harm"}
            print("[S5] GATED (needs --allow-node-harm)", flush=True)
            return
        if not self._ensure_gas(len(byte_ladder)):
            self.metrics["S5_output_amplification"] = {"risk": "harm", "status": "skipped"}
            return
        print(f"[S5] output byte amplification {[b // MB for b in byte_ladder]}MB/input (HARM) — LAST", flush=True)
        rows = []
        for total in byte_ladder:
            # node caps: <=65536 reports/input, <=2,097,056 B per notice. Stay well under both.
            size = min(64 * KB, total)
            count = max(1, min(60000, total // size))
            payload = T.emit_reports(count, size, 0)
            t0 = time.time()
            before = self._processed()
            try:
                rcpt = self.l1.add_input(self.key, self.input_box, self.app, payload)
                self._gas_used += 1
                idxs = input_indexes_from_receipt(rcpt.receipt, self.input_box, self.app)
            except Exception as e:  # noqa: BLE001
                rows.append({"total_bytes": total, "error": f"{type(e).__name__}: {e}"[:160]})
                self._sample("S5", rows[-1])
                continue
            # poll inspect liveness for watch_s seconds; record the min latency and any failure
            alive, worst_lat, first_fail = True, 0.0, None
            end = time.time() + watch_s
            samples = 0
            while time.time() < end:
                c = self._alive_probe()
                samples += 1
                worst_lat = max(worst_lat, c.elapsed)
                if not c.ok:
                    alive = False
                    first_fail = {"status": c.status, "err": c.err, "after_s": round(time.time() - t0, 1)}
                    break
                time.sleep(3)
            processed_now = self._processed()
            rows.append({"total_bytes": total, "report_count": count, "report_size": size,
                         "input_index": idxs[0] if idxs else None,
                         "node_alive": alive, "worst_inspect_s": round(worst_lat, 2),
                         "first_fail": first_fail, "probes": samples,
                         "processed_before": before, "processed_after": processed_now,
                         "elapsed_s": round(time.time() - t0, 1)})
            self._sample("S5", rows[-1])
            print(f"  total={total // MB}MB count={count} alive={alive} worst_inspect={worst_lat:.1f}s "
                  f"fail={first_fail}", flush=True)
            if not alive:
                print(f"  [S5] node stopped answering inspect at {total // MB}MB — CRASH THRESHOLD", flush=True)
                break
        self.metrics["S5_output_amplification"] = {"risk": "harm", "status": "ran", "levels": rows}

    def _alive_probe(self):
        w = Worker(self.rpc_url, self.inspect_url, self.app, timeout=20)
        try:
            return w.inspect(json.dumps({"method": "qa_info", "params": []}).encode())
        finally:
            w.close()

    # ---- S6: input payload-size sweep (advance accept boundary) — GAS ----
    # Fire every size back-to-back (L1 accept/reject is the immediate signal), then ONE drain sweep
    # at the end — per-size blocking waits would each cost the ~14 min finalized-read lag.
    def s6_input_size(self, ladder):
        if not self._ensure_gas(len(ladder)):
            self.metrics["S6_input_size"] = {"risk": "gas", "status": "skipped"}
            return
        print(f"[S6] input size sweep {[s // KB for s in ladder]}KB (GAS)", flush=True)
        from client import Account
        addr = Account.from_key(self.key).address
        base_nonce = self.l1.nonce(addr)
        before = self._processed() or 0
        rows, accepted = [], 0
        for k, size in enumerate(ladder):
            payload = T.echo(b"a" * size)
            rec = {"req_bytes": len(payload), "approx_input_kb": size // KB}
            try:
                self.l1.add_input(self.key, self.input_box, self.app, payload,
                                  wait=False, nonce=base_nonce + k)
                self._gas_used += 1
                accepted += 1
                rec["accepted_l1"] = True
            except Exception as e:  # noqa: BLE001
                rec.update({"accepted_l1": False, "error": f"{type(e).__name__}: {e}"[:160]})
            rows.append(rec)
            self._sample("S6", rec)
            print(f"  size={size // KB}KB {rec}", flush=True)
        # one combined drain sweep (best-effort; finalized lag dominates)
        processed, alive = self._watch_drain(before + accepted, deadline=1200)
        self.metrics["S6_input_size"] = {"risk": "gas", "status": "ran", "levels": rows,
                                         "all_processed": processed, "node_alive": alive}

    # ---- S7: sustained ingestion / drain-rate under a gas cap — GAS ----
    def s7_drain_rate(self, n: int):
        if not self._ensure_gas(n):
            self.metrics["S7_drain_rate"] = {"risk": "gas", "status": "skipped"}
            return
        from client import Account
        addr = Account.from_key(self.key).address
        base_nonce = self.l1.nonce(addr)
        print(f"[S7] firing {n} inputs back-to-back for drain-rate (GAS)", flush=True)
        submit = time.time()
        sent = 0
        for j in range(n):
            try:
                self.l1.add_input(self.key, self.input_box, self.app, T.echo(f"s7-{j}".encode()),
                                  wait=False, nonce=base_nonce + j)
                sent += 1
                self._gas_used += 1
            except Exception as e:  # noqa: BLE001
                self._sample("S7", {"j": j, "error": f"{type(e).__name__}: {e}"[:160]})
        before = self._processed() or 0
        target = before + sent
        curve, last, deadline = [], before, time.time() + 3600
        while time.time() < deadline:
            p = self._processed()
            if p is not None and p > last:
                curve.append({"t_s": round(time.time() - submit, 1), "processed": p, "delta": p - last})
                last = p
            if p is not None and p >= target:
                break
            time.sleep(5)
        self._sample("S7_curve", {"curve": curve})
        rate = round(sent / (curve[-1]["t_s"]), 2) if curve and curve[-1]["t_s"] else None
        self.metrics["S7_drain_rate"] = {"risk": "gas", "status": "ran", "submitted": sent,
                                         "drain_s": curve[-1]["t_s"] if curve else None,
                                         "sustained_inputs_per_s": rate}

    # ---- S8: read-plane latency WHILE the advancer drains a write burst — GAS+free ----
    def s8_mixed_load(self, n: int, levels, window):
        levels = [c for c in levels if c <= 64] or levels  # keep the mixed read ramp modest
        if not self._ensure_gas(n):
            self.metrics["S8_mixed_load"] = {"risk": "gas", "status": "skipped"}
            return
        from client import Account
        addr = Account.from_key(self.key).address
        base_nonce = self.l1.nonce(addr)
        print(f"[S8] background write burst ({n}) + concurrent read ramp (GAS)", flush=True)

        def fire():
            for j in range(n):
                try:
                    self.l1.add_input(self.key, self.input_box, self.app, T.echo(f"s8-{j}".encode()),
                                      wait=False, nonce=base_nonce + j)
                    self._gas_used += 1
                except Exception:  # noqa: BLE001
                    pass

        th = threading.Thread(target=fire, daemon=True)
        th.start()
        body = json.dumps({"method": "qa_info", "params": []}).encode()
        self.metrics["S8_mixed_load"] = dict(
            self._ramp("S8", levels, window, lambda w: w.inspect(body), risk="gas"),
            background_inputs=n)
        th.join(timeout=5)

    # -- helpers --
    def _processed(self):
        # Use the real Node client so the {"data": hex} JSON-RPC envelope is unwrapped correctly.
        from client import Node
        try:
            return Node(self.rpc_url, self.inspect_url, self.app).processed_input_count()
        except Exception:  # noqa: BLE001
            return None

    def _watch_drain(self, target: int, deadline: float):
        end = time.time() + deadline
        while time.time() < end:
            p = self._processed()
            if p is not None and p >= target:
                return True, True
            time.sleep(5)
        # did not advance in time — is the node still answering at all?
        alive = self._processed() is not None
        return False, alive


ALL = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]
FREE = ["S1", "S2", "S3", "S4"]


def main():
    ap = argparse.ArgumentParser(description="qa-release-benchmark STRESS / breaking-point lane")
    ap.add_argument("--node", required=True)
    ap.add_argument("--inspect", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="", help="comma list of S1..S8 (default: free tier S1-S4)")
    ap.add_argument("--levels", default="", help="concurrency ladder, e.g. 1,2,4,8,16,32,64")
    ap.add_argument("--window", type=float, default=15.0, help="seconds to hold each level")
    ap.add_argument("--max-index", type=int, default=0, help="highest input index to read in S2")
    ap.add_argument("--smoke", action="store_true", help="tiny profile: levels 1,2,4 window 5s")
    # gas/harm wiring
    ap.add_argument("--token", default="")
    ap.add_argument("--input-box", default="")
    ap.add_argument("--portal", default="")
    ap.add_argument("--l1-rpc", default=os.environ.get("QA_BENCH_L1_RPC_URL"))
    ap.add_argument("--chain-id", type=int, default=0)
    ap.add_argument("--max-gas-inputs", type=int, default=0, help="hard cap on L1 inputs this run may send")
    ap.add_argument("--allow-node-harm", action="store_true", help="ENABLE S5 (can OOM a shared node)")
    ap.add_argument("--drain-n", type=int, default=100, help="S7 burst size")
    ap.add_argument("--s8-n", type=int, default=30, help="S8 background write-burst size")
    args = ap.parse_args()

    tests = [t.strip().upper() for t in args.only.split(",") if t.strip()] or list(FREE)
    levels = ([int(x) for x in args.levels.split(",")] if args.levels
              else ([1, 2, 4] if args.smoke else DEFAULT_LEVELS))
    window = 5.0 if args.smoke else args.window

    l1 = key = None
    need_gas = any(t in ("S5", "S6", "S7", "S8") for t in tests)
    if need_gas:
        kh = os.environ.get("QA_BENCH_FUNDER_KEY")
        if kh and args.l1_rpc and args.chain_id:
            key = bytes.fromhex(kh[2:] if kh.startswith("0x") else kh)
            l1 = L1(args.l1_rpc, args.chain_id)
            if args.token and args.portal:
                from client import Account
                owner = Account.from_key(key).address
                need = 1_000_000 * USDC
                if l1.allowance(args.token, owner, args.portal) < need:
                    l1.approve_erc20(key, args.token, args.portal, need)
        else:
            print("[warn] gas tests requested but key/l1-rpc/chain-id incomplete — they will skip", flush=True)

    out = Path(args.out)
    s = Stress(args.node, args.inspect, args.app, out, l1=l1, key=key,
               input_box=args.input_box or None, token=args.token or None, portal=args.portal or None,
               allow_harm=args.allow_node_harm, max_gas_inputs=args.max_gas_inputs)

    for t in tests:
        if t == "S1":
            s.s1_inspect_concurrency(levels, window)
        elif t == "S2":
            s.s2_read_rpc_concurrency(levels, window, args.max_index)
        elif t == "S3":
            s.s3_inspect_compute(window, [1_000, 10_000, 100_000, 1_000_000, 10_000_000])
        elif t == "S4":
            s.s4_inspect_size(window, SIZE_LADDER)
        elif t == "S5":
            s.s5_output_amplification([1 * MB, 4 * MB, 16 * MB, 64 * MB])
        elif t == "S6":
            s.s6_input_size([1 * KB, 16 * KB, 64 * KB, 128 * KB, 256 * KB])
        elif t == "S7":
            s.s7_drain_rate(args.drain_n)
        elif t == "S8":
            s.s8_mixed_load(args.s8_n, levels, window)
        else:
            print(f"[warn] unknown test {t}", flush=True)

    payload = {"lane": "stress", "app": args.app,
               "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "gas_inputs_used": s._gas_used, "metrics": s.metrics}
    out.mkdir(parents=True, exist_ok=True)
    (out / "stress.json").write_text(json.dumps(payload, indent=2))
    print(f"\nstress -> {out / 'stress.json'}  (gas inputs used: {s._gas_used})")


if __name__ == "__main__":
    main()
