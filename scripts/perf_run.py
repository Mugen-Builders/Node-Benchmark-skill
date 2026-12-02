#!/usr/bin/env python3
"""Performance lane (P1-P8) — deterministic load + latency/throughput/availability metrics.

Defaults match the alpha.13 run so numbers compare. Writes <out>/performance.json and raw
samples under <out>/samples/. Long soaks should run as a supervised background job; the script
prints a JSON heartbeat each cadence so a watcher can poll without blocking.

Secrets from env: QA_BENCH_FUNDER_KEY, QA_BENCH_L1_RPC_URL.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from client import (L1, Node, NodeError, NodeUnavailable, TesterInputs, input_indexes_from_receipt)

T = TesterInputs
USDC = 10**6


def parse_duration(s: str) -> int:
    s = s.strip().lower()
    mult = {"s": 1, "m": 60, "h": 3600}.get(s[-1], 1)
    return int(float(s[:-1]) * mult) if s[-1] in "smh" else int(s)


class Perf:
    def __init__(self, node: Node, l1: L1, key: bytes, input_box: str, app: str, token: str, portal: str, out: Path):
        self.node, self.l1, self.key = node, l1, key
        self.input_box, self.app, self.token, self.portal = input_box, app, token, portal
        self.out = out
        (out / "samples").mkdir(parents=True, exist_ok=True)
        self.metrics: dict = {}

    def _sample(self, name, row):
        with (self.out / "samples" / f"{name}.jsonl").open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    # ---- P1/P2: soak ----
    def soak(self, cadence: int, duration: int, deposit_every: int):
        print(f"[soak] cadence={cadence}s duration={duration}s deposit_every={deposit_every}s")
        start = time.time()
        sent = accepted = rejected = deposits = 0
        inspect_lat: list[float] = []
        i = 0
        while time.time() - start < duration:
            i += 1
            is_deposit = deposit_every and (int(time.time() - start) // cadence) % max(1, deposit_every // cadence) == 0
            kind = "error"
            try:
                if is_deposit:
                    self.l1.deposit_erc20(self.key, self.token, self.portal, self.app, 1 * USDC, approve=False)
                    deposits += 1
                    kind = "deposit"
                else:
                    payload = T.echo(f"soak-{i}".encode()) if i % 2 else T.reject(b"soak-rej")
                    self.l1.add_input(self.key, self.input_box, self.app, payload)
                    kind = "echo" if i % 2 else "reject"
                sent += 1
            except Exception as e:  # noqa: BLE001
                self._sample("soak", {"t": time.time(), "i": i, "error": f"{type(e).__name__}: {e}"[:160]})
            # inspect latency sample
            t0 = time.time()
            try:
                self.node.inspect(json.dumps({"method": "qa_info", "params": []}))
                inspect_lat.append(time.time() - t0)
            except (NodeError, NodeUnavailable):
                pass
            hb = {"t": round(time.time() - start), "sent": sent, "deposits": deposits, "kind": kind}
            self._sample("soak", hb)
            print("HEARTBEAT " + json.dumps(hb), flush=True)
            time.sleep(max(0, cadence - (time.time() % cadence)))
        # reconcile against the node + InputBox
        try:
            processed = self.node.processed_input_count()
            onchain = self.l1.number_of_inputs(self.input_box, self.app)
        except Exception:  # noqa: BLE001
            processed = onchain = None
        self.metrics["P1_soak"] = {"duration_s": duration, "cadence_s": cadence, "sent": sent,
                                   "deposits": deposits, "node_processed": processed, "inputbox_count": onchain,
                                   "reconciled": (processed == onchain) if processed is not None else None}
        self.metrics["P2_inspect"] = {"samples": len(inspect_lat),
                                      "p50_s": _pct(inspect_lat, .5), "p95_s": _pct(inspect_lat, .95),
                                      "max_s": round(max(inspect_lat), 3) if inspect_lat else None}

    # ---- P3/P4: stress burst ----
    def burst(self, n: int):
        print(f"[burst] {n} deposits back-to-back")
        addr = self.l1.w3.eth.account.from_key(self.key).address
        # Allowance is granted once, up front, in main(); fire deposits with sequential nonces.
        base_nonce = self.l1.nonce(addr)
        submit = time.time()
        hashes = []
        for j in range(n):
            try:
                h = self.l1.deposit_erc20(self.key, self.token, self.portal, self.app, 1 * USDC,
                                          approve=False, wait=False, nonce=base_nonce + j)
                hashes.append(h)
            except Exception as e:  # noqa: BLE001
                self._sample("burst", {"j": j, "error": f"{type(e).__name__}: {e}"[:160]})
        # wait for all to mine, then watch the node drain, recording per-input processed time
        start_processed = _safe(self.node.processed_input_count)
        target = (start_processed or 0) + n
        curve = []
        last = start_processed or 0
        deadline = time.time() + 3600
        while time.time() < deadline:
            p = _safe(self.node.processed_input_count)
            if p is not None and p > last:
                now = time.time()
                for idx in range(last, p):
                    curve.append({"index": idx, "t_since_submit_s": round(now - submit, 2)})
                last = p
            if p is not None and p >= target:
                break
            time.sleep(5)
        per = [curve[k]["t_since_submit_s"] - (curve[k - 1]["t_since_submit_s"] if k else 0) for k in range(len(curve))]
        self._sample("burst_curve", {"curve": curve})
        self.metrics[f"P3_burst_{n}"] = {
            "accounts": n, "submitted": len(hashes), "drain_s": round(curve[-1]["t_since_submit_s"], 1) if curve else None,
            "per_input_first_s": round(per[0], 2) if per else None,
            "per_input_last_s": round(per[-1], 2) if per else None,
            "scan_growth": round(per[-1] / per[0], 2) if per and per[0] else None}

    # ---- P6/P7/P8: availability, latency, epoch ----
    def finalize(self, consensus: str):
        self.metrics["P6_jsonrpc_availability"] = self.node.meter.summary()
        self.metrics["P6_l1_availability"] = self.l1.meter.summary()
        el, sp = self.l1.consensus_timing(self.app)
        self.metrics["P8_consensus"] = {"mode": consensus, "epoch_length": el, "claim_staging_period": sp}


def _pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None


def _safe(fn):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return None


def main():
    ap = argparse.ArgumentParser(description="qa-release-benchmark performance lane")
    ap.add_argument("--node", required=True)
    ap.add_argument("--inspect", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--input-box", required=True)
    ap.add_argument("--portal", required=True)
    ap.add_argument("--l1-rpc", default=os.environ.get("QA_BENCH_L1_RPC_URL"))
    ap.add_argument("--chain-id", type=int, required=True)
    ap.add_argument("--consensus", default="authority")
    ap.add_argument("--cadence", type=int, default=120)
    ap.add_argument("--duration", default="2h")
    ap.add_argument("--deposit-every", type=int, default=1800)
    ap.add_argument("--burst", type=int, default=100)
    ap.add_argument("--smoke", action="store_true", help="tiny profile to prove the pipeline (10m soak, burst 10)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    key_hex = os.environ.get("QA_BENCH_FUNDER_KEY")
    if not key_hex:
        raise SystemExit("QA_BENCH_FUNDER_KEY not set")
    key = bytes.fromhex(key_hex[2:] if key_hex.startswith("0x") else key_hex)
    if not args.l1_rpc:
        raise SystemExit("QA_BENCH_L1_RPC_URL (or --l1-rpc) required")

    duration = 600 if args.smoke else parse_duration(args.duration)
    burst_n = 10 if args.smoke else args.burst

    node = Node(args.node, args.inspect, args.app)
    l1 = L1(args.l1_rpc, args.chain_id)
    out = Path(args.out)
    p = Perf(node, l1, key, args.input_box, args.app, args.token, args.portal, out)

    # One-time large allowance so every deposit (soak + burst) can pull tokens without a
    # per-deposit approve racing the deposit on a public RPC. Verify it actually landed.
    from client import Account  # re-exported from eth_account in client
    owner = Account.from_key(key).address
    need = 1_000_000 * USDC
    if l1.allowance(args.token, owner, args.portal) < need:
        l1.approve_erc20(key, args.token, args.portal, need)
    allow = 0
    for _ in range(20):
        allow = l1.allowance(args.token, owner, args.portal)
        if allow >= USDC:
            break
        time.sleep(3)
    print(f"[approve] allowance(portal) = {allow}", flush=True)

    p.soak(args.cadence, duration, args.deposit_every)
    p.burst(burst_n)
    p.finalize(args.consensus)

    payload = {"lane": "performance", "app": args.app, "consensus": args.consensus,
               "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "metrics": p.metrics}
    out.mkdir(parents=True, exist_ok=True)
    (out / "performance.json").write_text(json.dumps(payload, indent=2))
    print(f"\nperformance -> {out / 'performance.json'}")


if __name__ == "__main__":
    main()
