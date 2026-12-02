#!/usr/bin/env python3
"""Resumable voucher-execution lane (F24-F26) for a REAL PRT epoch (~12-24h settlement).

Phase 1 (once): emit one voucher to an EOA (value 0, empty payload), wait for it to be processed,
record {input_index, output_index, raw_data} to <out>/voucher.state.json.
Phase 2 (loop, resumable): poll cartesi_getOutput for the proof siblings and try validateOutput on
L1 until the epoch's claim is accepted; then executeOutput (F25) and attempt a replay (F26, expect
refusal). Results to <out>/voucher.json.

Because settlement is long, this is safe to kill and re-launch: it reloads the state file and keeps
polling the SAME output rather than emitting a new voucher. Non-destructive; needs the funder env
(QA_BENCH_FUNDER_KEY, QA_BENCH_L1_RPC_URL).
"""
from __future__ import annotations
import argparse, json, os, time
from pathlib import Path
from client import L1, Node, TesterInputs, input_indexes_from_receipt

T = TesterInputs


def b_from_hex(x): return bytes.fromhex(x[2:] if isinstance(x, str) and x.startswith("0x") else x)


def main():
    ap = argparse.ArgumentParser(description="resumable voucher lifecycle (F24-F26)")
    ap.add_argument("--node", required=True); ap.add_argument("--inspect", required=True)
    ap.add_argument("--app", required=True); ap.add_argument("--input-box", required=True)
    ap.add_argument("--l1-rpc", default=os.environ.get("QA_BENCH_L1_RPC_URL"))
    ap.add_argument("--chain-id", type=int, required=True)
    ap.add_argument("--deadline-h", type=float, default=30.0, help="max hours to wait for settlement")
    ap.add_argument("--poll-s", type=int, default=60)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    kh = os.environ.get("QA_BENCH_FUNDER_KEY")
    if not kh or not args.l1_rpc:
        raise SystemExit("QA_BENCH_FUNDER_KEY and QA_BENCH_L1_RPC_URL required")
    key = bytes.fromhex(kh[2:] if kh.startswith("0x") else kh)

    node = Node(args.node, args.inspect, args.app)
    l1 = L1(args.l1_rpc, args.chain_id)
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    statef = out / "voucher.state.json"
    dest = l1.w3.eth.account.from_key(key).address

    # ---- Phase 1: emit (only if no state) ----
    if statef.exists():
        st = json.loads(statef.read_text())
        print(f"[resume] state loaded: input={st['input_index']} output={st['output_index']}", flush=True)
    else:
        print("[emit] emitVouchers(1, funder_EOA, 0, 0x)", flush=True)
        rcpt = l1.add_input(key, args.input_box, args.app, T.emit_vouchers(1, dest, 0, b""))
        idxs = input_indexes_from_receipt(rcpt.receipt, args.input_box, args.app)
        input_index = idxs[0]
        print(f"[emit] input_index={input_index}; waiting for processing", flush=True)
        # wait for the input to be processed so the output exists
        proc_deadline = time.time() + 3600
        outs = []
        while time.time() < proc_deadline:
            try:
                outs = node.outputs_for_input(input_index)
                if outs:
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(args.poll_s)
        if not outs:
            raise SystemExit("voucher input not processed within 1h")
        o = outs[0]
        oidx = int(o["index"], 16) if isinstance(o["index"], str) else o["index"]
        st = {"input_index": input_index, "output_index": oidx, "raw_data": o["raw_data"],
              "dest": dest, "emitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        statef.write_text(json.dumps(st, indent=2))
        print(f"[emit] F24 PASS: voucher output_index={oidx} recorded", flush=True)

    oidx = st["output_index"]; raw = b_from_hex(st["raw_data"])
    result = {"F24_emitted": True, "output_index": oidx, "dest": st["dest"]}

    # ---- Phase 2: poll settlement, execute, replay ----
    deadline = time.time() + args.deadline_h * 3600
    sib = None
    while time.time() < deadline:
        try:
            full = node.get_output(oidx)
            full = (full or {}).get("data", full) or {}  # getOutput wraps the record in a {"data":{...}} envelope
            sib = full.get("output_hashes_siblings")
            if sib:
                l1.validate_output(args.app, raw, oidx, [b_from_hex(x) for x in sib])
                print("[settle] validateOutput PASSED — epoch accepted", flush=True)
                break
        except Exception:  # noqa: BLE001 - not accepted yet
            sib = None
        try:
            le = node.last_accepted_epoch()
        except Exception:  # noqa: BLE001 - transient RPC blip must NOT kill a multi-hour resumable poll
            le = "?"
        print(f"[wait] t+{round((time.time()-(deadline-args.deadline_h*3600))/60)}min last_accepted_epoch={le} proof={'yes' if sib else 'no'}", flush=True)
        time.sleep(args.poll_s)

    if not sib:
        result["verdict"] = "BLOCKED: epoch not accepted within deadline"
        (out / "voucher.json").write_text(json.dumps(result, indent=2))
        print("[done] BLOCKED (not settled in time)", flush=True)
        return

    tr = l1.execute_output(key, args.app, raw, oidx, [b_from_hex(x) for x in sib])
    result["F25_execute"] = {"status": tr.status, "tx": tr.tx_hash}
    print(f"[F25] executeOutput status={tr.status} tx={tr.tx_hash}", flush=True)
    try:
        l1.execute_output(key, args.app, raw, oidx, [b_from_hex(x) for x in sib])
        result["F26_replay"] = {"refused": False, "note": "replay SUCCEEDED (expected refusal) — FAIL"}
        print("[F26] FAIL: replay not refused", flush=True)
    except Exception as e:  # noqa: BLE001
        result["F26_replay"] = {"refused": True, "revert": str(getattr(e, "reason", e))[:160]}
        print(f"[F26] PASS: replay refused ({str(getattr(e,'reason',e))[:80]})", flush=True)
    result["verdict"] = "PASS" if (result.get("F25_execute", {}).get("status") == 1
                                   and result.get("F26_replay", {}).get("refused")) else "CHECK"
    (out / "voucher.json").write_text(json.dumps(result, indent=2))
    print(f"[done] verdict={result['verdict']}", flush=True)


if __name__ == "__main__":
    main()
