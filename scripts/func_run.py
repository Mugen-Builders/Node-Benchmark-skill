#!/usr/bin/env python3
"""Functional lane (F1-F28) — the tester-app command/terminal-state battery.

Each check sends an encoded input (or inspect), waits for the node to process it, reads the
application/input status and output/report counts, and asserts against docs/inputs.md. Results are
written to <out>/functional.json as a list of {id, name, result, expected, observed, note}.

result ∈ {pass, pass_finding, fail, blocked, error}. The script never decides a number by eye; it
records what the node reported. The skill (agent) interprets borderline results afterwards.

Secrets from env: QA_BENCH_FUNDER_KEY. Everything else is a flag.

NOTE: the node status strings are read defensively (`_status`); confirm them against the release's
JSON-RPC schema on first run and adjust `_TERMINAL` if a tag differs.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from client import (L1, Node, NodeError, NodeUnavailable, TesterInputs, b_from_hex, decode_output,
                    input_indexes_from_receipt, inspect_payload)

T = TesterInputs
POLL_S = 5
# input-status tags we treat as "processed" (terminal). Uppercased before compare.
_TERMINAL = {"ACCEPTED", "REJECTED", "EXCEPTION", "MACHINE_HALTED", "UNEXPECTED_YIELD", "INVALID_OUTPUTS_ROOT"}
# an input status that means the whole application machine has stopped — nothing after it advances.
_APP_HALTING = {"MACHINE_HALTED", "UNEXPECTED_YIELD", "INVALID_OUTPUTS_ROOT"}


class AppTerminal(Exception):
    """Raised when the application machine is terminal, so a pending input can never be processed."""


def _json_default(o):
    if isinstance(o, set):
        return sorted(o)
    return str(o)


def _status(d) -> str | None:
    if not d:
        return None
    for k in ("status", "state", "input_status", "completion_status"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().upper()
    return None


class Functional:
    def __init__(self, node: Node, l1: L1, key: bytes, input_box: str, app: str, token: str, portal: str,
                 timeout: int, out: Path | None = None, disposable_apps: list[str] | None = None):
        self.node, self.l1, self.key = node, l1, key
        self.input_box, self.app, self.token, self.portal = input_box, app, token, portal
        self.timeout = timeout
        self.out = out
        self.halted = False  # set once the app machine is observed terminal; short-circuits later sends
        # Throwaway apps consumed one-per-destructive-terminal-test. These tests PERMANENTLY end the
        # machine, so they must never run on `app` (the benchmark app) or share an app with each other.
        self.disposable_apps = list(disposable_apps or [])
        self.results: list[dict] = []

    # ---- plumbing ----
    def _app_terminal(self) -> bool:
        """Cheap probe: a halted app answers inspect with a terminal error. Latches self.halted."""
        if self.halted:
            return True
        try:
            self.node.inspect(inspect_payload("qa_info", []))
            return False
        except NodeError as e:
            if "terminal" in str(e).lower() or getattr(e, "code", None) == 503:
                self.halted = True
                return True
            return False
        except Exception:  # noqa: BLE001 - a transient inspect failure is not proof of terminality
            return False

    def _wait_processed(self, index: int):
        if self.halted:
            raise AppTerminal(f"app already terminal; input {index} will not be processed")
        deadline = time.time() + self.timeout
        since_check = 0
        while time.time() < deadline:
            try:
                inp = self.node.get_input(index)
            except (NodeError, NodeUnavailable):
                inp = None
            st = _status(inp)
            if st in _TERMINAL:
                if st in _APP_HALTING:
                    self.halted = True  # this input halted the machine
                return inp
            # Don't burn the full timeout once the app has halted behind us.
            since_check += 1
            if since_check >= 12:  # ~once a minute
                since_check = 0
                if self._app_terminal():
                    raise AppTerminal(f"app terminal before input {index} processed")
            time.sleep(POLL_S)
        raise TimeoutError(f"input {index} not processed within {self.timeout}s")

    def _send(self, payload: bytes):
        if self.halted:
            raise AppTerminal("app terminal; not submitting further inputs")
        tr = self.l1.add_input(self.key, self.input_box, self.app, payload)
        idxs = input_indexes_from_receipt(tr.receipt, self.input_box, self.app)
        if not idxs:
            raise RuntimeError("addInput receipt carried no InputAdded log for this app")
        index = idxs[-1]
        inp = self._wait_processed(index)
        outs = self.node.outputs_for_input(index)
        reps = self.node.reports_for_input(index)
        return index, inp, outs, reps

    def _add(self, tid, name, result, expected, observed, note=""):
        row = {"id": tid, "name": name, "result": result, "expected": expected,
               "observed": observed, "note": note}
        self.results.append(row)
        print(f"[{result.upper():12}] {tid:6} {name}", flush=True)
        # Persist each row as it lands so a late crash never discards the whole run.
        if self.out is not None:
            try:
                with (self.out / "functional.partial.jsonl").open("a") as fh:
                    fh.write(json.dumps(row, default=_json_default) + "\n")
            except Exception:  # noqa: BLE001 - persistence is best-effort, never fail a case on it
                pass

    def _case(self, tid, name, payload, expect_status, assert_fn=None):
        """A command-input case: send, wait, assert status (and optionally outputs/reports)."""
        try:
            index, inp, outs, reps = self._send(payload)
            got = _status(inp)
            ok = got == expect_status
            extra = ""
            if ok and assert_fn is not None:
                ok, extra = assert_fn(outs, reps)
            self._add(tid, name, "pass" if ok else "fail", {"status": expect_status},
                      {"status": got, "outputs": len(outs), "reports": len(reps), "input": index},
                      extra)
        except AppTerminal as e:
            self._add(tid, name, "blocked", {"status": expect_status},
                      {"note": f"app terminal — {e}"}, "earlier halt/crash left the machine terminal")
        except Exception as e:  # noqa: BLE001
            self._add(tid, name, "error", {"status": expect_status}, {"exception": f"{type(e).__name__}: {e}"[:200]})

    # ---- 2a. outputs + boundaries ----
    def outputs(self):
        self._case("F1", "emitNotices max notice (2097056B)", T.emit_notices(1, 2097056, 0), "ACCEPTED",
                   lambda o, r: (len(o) == 1, f"{len(o)} notice(s)"))
        self._case("F2", "emitNotices one byte over boundary", T.emit_notices(1, 2097057, 0), "REJECTED",
                   lambda o, r: (True, "reject expected (-ENOBUFS); confirm code -105 in report"))
        self._case("F3", "emitReports 20000x16", T.emit_reports(20000, 16, 3), "ACCEPTED",
                   lambda o, r: (len(r) == 20000, f"{len(r)} reports (cap 65536)"))
        self._case("F4", "emitVouchers x3", T.emit_vouchers(3, self.app, 0, b""), "ACCEPTED",
                   lambda o, r: (len(o) == 3, f"{len(o)} vouchers"))
        self._case("F5", "emitDelegateCallVoucher", T.emit_delegate_call_voucher(self.app, b"\xaa"), "ACCEPTED",
                   lambda o, r: (len(o) == 1 and decode_output(b_from_hex(o[0]["raw_data"])).kind == "delegate_call_voucher",
                                 "one delegate-call voucher"))
        self._case("F6", "emitRawOutput", T.emit_raw_output(b"\x01\x02\x03"), "ACCEPTED",
                   lambda o, r: (len(o) == 1, "one raw output (no ABI framing)"))
        self._case("F7", "batch(emitNotice,emitNotice)", T.batch([T.emit_notice(b"\x01"), T.emit_notice(b"\x02")]),
                   "ACCEPTED", lambda o, r: (len(o) == 2, f"{len(o)} notices, in order"))

    # ---- 2b. input size boundary ----
    def input_boundary(self):
        # F8 accept 65216: an echo whose encoded calldata reaches but does not exceed the InputBox cap.
        try:
            idx, inp, outs, _ = self._send(T.echo(b"\x00" * 65100))
            self._add("F8", "input near InputBox cap accepted", "pass" if _status(inp) == "ACCEPTED" else "fail",
                      {"status": "ACCEPTED"}, {"status": _status(inp), "input": idx})
        except Exception as e:  # noqa: BLE001
            self._add("F8", "input near InputBox cap accepted", "error", {"status": "ACCEPTED"},
                      {"exception": f"{type(e).__name__}: {e}"[:200]})
        # F9 over-cap: the InputBox addInput reverts InputTooLarge on L1 (never reaches the node).
        try:
            self.l1.add_input(self.key, self.input_box, self.app, T.echo(b"\x00" * 70000))
            self._add("F9", "over-cap input refused InputTooLarge", "fail", {"revert": "InputTooLarge"},
                      {"revert": "none — addInput succeeded"})
        except Exception as e:  # noqa: BLE001
            reason = getattr(e, "reason", str(e))
            ok = "InputTooLarge" in str(reason)
            self._add("F9", "over-cap input refused InputTooLarge", "pass" if ok else "pass_finding",
                      {"revert": "InputTooLarge"}, {"revert": str(reason)[:120]})

    # ---- 2c. terminal states ----
    def _terminal_case(self, tid, name, payload, expect_status, app_addr):
        """Run ONE destructive terminal-state command on a dedicated throwaway app.

        These commands (raiseException/halt/crash/manualYield/corruptOutputsRoot) each drive the
        machine to a permanent terminal state with no recovery under snapshot policy NONE. So each
        runs against its own `app_addr`, never the benchmark app and never a shared one; the first
        such command on any app ends it. We retarget node+app for this one case, then restore."""
        saved = (self.node, self.app, self.halted)
        try:
            self.node = Node(self.node.rpc_url, self.node.inspect_url, app_addr)
            self.app = app_addr
            self.halted = False
            self._case(tid, name, payload, expect_status)
            self.results[-1]["note"] = (self.results[-1].get("note") or "") + f" [disposable app {app_addr}]"
        finally:
            self.node, self.app, self.halted = saved

    def terminal_states(self):
        # F10 (reject) and F17 (burnCycles) are NON-destructive — a rejected or accepted input does
        # not end the machine — so they run safely on the benchmark app.
        self._case("F10", "reject keeps reports", T.reject(b"bye"), "REJECTED",
                   lambda o, r: (len(r) >= 1, f"{len(r)} report(s) kept"))
        self._case("F17", "burnCycles with progress", T.burn_cycles(1_000_000, 1), "ACCEPTED")
        # DESTRUCTIVE terminal-state battery: each permanently terminates its app, so each needs its
        # OWN throwaway app (--disposable-apps). Without one, the case is SKIPPED (blocked) — it is
        # NEVER run on the benchmark app, which is what previously bricked a live run (F11 exception
        # left the shared app in GUEST_EXCEPTION and cascaded through every later case).
        destructive = [
            ("F11", "raiseException -> GUEST_EXCEPTION", T.raise_exception(b"x"), "EXCEPTION"),
            ("F12", "halt(0) -> MACHINE_HALTED", T.halt(0), "MACHINE_HALTED"),
            ("F13", "manualYield(8) -> UNEXPECTED_YIELD", T.manual_yield(8, 0), "UNEXPECTED_YIELD"),
            ("F14", "corruptOutputsRoot(0) -> INVALID_OUTPUTS_ROOT", T.corrupt_outputs_root(0), "INVALID_OUTPUTS_ROOT"),
            ("F15", "corruptOutputsRoot(1) -> INVALID_OUTPUTS_ROOT", T.corrupt_outputs_root(1), "INVALID_OUTPUTS_ROOT"),
            ("F16", "crash(0) -> MACHINE_HALTED (not GUEST_EXCEPTION)", T.crash(0), "MACHINE_HALTED"),
        ]
        for i, (tid, name, payload, expect) in enumerate(destructive):
            if i < len(self.disposable_apps):
                self._terminal_case(tid, name, payload, expect, self.disposable_apps[i])
            else:
                self._add(tid, name, "blocked", {"status": expect},
                          {"note": "destructive terminal-state test needs its own throwaway app; "
                                   "none supplied via --disposable-apps, so NOT run on the benchmark app"},
                          "provide one disposable app per destructive case to measure this")

    # ---- 2d. inspect matrix ----
    def inspect_matrix(self):
        def ins(tid, name, payload, check):
            try:
                res = self.node.inspect(payload)
                ok, extra = check(res)
                self._add(tid, name, "pass" if ok else "fail", {"inspect": "ok"},
                          {"status": res.get("status"), "reports": len(res.get("reports") or [])}, extra)
            except Exception as e:  # noqa: BLE001
                self._add(tid, name, "error", {"inspect": "ok"}, {"exception": f"{type(e).__name__}: {e}"[:160]})
        ins("F20", "qa_info", inspect_payload("qa_info", []),
            lambda res: (res.get("status") == "Accepted" and bool(res.get("reports")), "config/selectors/counters"))
        ins("F21", "qa_fee[0]", inspect_payload("qa_fee", [0]),
            lambda res: (res.get("status") == "Accepted" and bool(res.get("reports")), "32-byte BE fee"))
        ins("F18", "ledger_getBalance (seen account)", inspect_payload("ledger_getBalance", [self.app, self.token]),
            lambda res: (res.get("status") in ("Accepted", "Rejected"), "balance or Account not found"))
        ins("F19", "ledger_getBalance (unseen) -> Account not found",
            inspect_payload("ledger_getBalance", ["0x000000000000000000000000000000000000dEaD", self.token]),
            lambda res: ("not found" in json.dumps(res).lower() or res.get("status") == "Rejected", "Account not found"))
        ins("F22", "non-JSON 2MiB echoed as one report", b"\x41" * (2 * 1024 * 1024),
            lambda res: (len(res.get("reports") or []) == 1, "one report"))
        ins("F23", "qa_exception inspect", inspect_payload("qa_exception", ["0x"]),
            lambda res: (res.get("status") is not None, "inspect exception path"))

    # ---- 2e. voucher lifecycle -> L1 ----
    def voucher_lifecycle(self):
        try:
            # Emit a voucher to an EOA (the funder) with value 0 / empty payload: executeOutput then
            # makes the Application call an EOA, which always succeeds, so F25/F26 test the node's
            # proof+execute+replay lifecycle rather than a destination contract's fallback. (A voucher
            # to self.app with empty calldata reverts on execute and would fail F25 spuriously.)
            dest = self.l1.w3.eth.account.from_key(self.key).address
            index, inp, outs, _ = self._send(T.emit_vouchers(1, dest, 0, b""))
            if _status(inp) != "ACCEPTED" or not outs:
                self._add("F24", "voucher emitted", "fail", {"outputs": ">=1"}, {"status": _status(inp), "outputs": len(outs)})
                return
            o = outs[0]
            oidx = int(o["index"], 16) if isinstance(o["index"], str) else o["index"]
            raw = b_from_hex(o["raw_data"])
            # wait for the node's proof + on-chain claim acceptance
            deadline = time.time() + self.timeout
            sib = None
            while time.time() < deadline:
                full = self.node.get_output(oidx)
                sib = (full or {}).get("output_hashes_siblings")
                if sib:
                    try:
                        self.l1.validate_output(self.app, raw, oidx, [b_from_hex(x) for x in sib])
                        break
                    except Exception:  # noqa: BLE001 - not accepted on chain yet
                        sib = None
                time.sleep(POLL_S)
            if not sib:
                self._add("F24", "voucher executable", "blocked", {"validateOutput": "passes"},
                          {"note": "epoch not accepted within timeout (PRT settlement is long)"})
                return
            tr = self.l1.execute_output(self.key, self.app, raw, oidx, [b_from_hex(x) for x in sib])
            self._add("F25", "executeOutput on L1", "pass" if tr.status == 1 else "fail",
                      {"status": 1}, {"status": tr.status, "tx": tr.tx_hash})
            try:
                self.l1.execute_output(self.key, self.app, raw, oidx, [b_from_hex(x) for x in sib])
                self._add("F26", "replay refused", "fail", {"revert": "OutputNotReexecutable"}, {"revert": "none"})
            except Exception as e:  # noqa: BLE001
                self._add("F26", "replay refused", "pass", {"revert": "re-execution refused"},
                          {"revert": str(getattr(e, "reason", e))[:120]})
        except Exception as e:  # noqa: BLE001
            self._add("F24", "voucher lifecycle", "error", {}, {"exception": f"{type(e).__name__}: {e}"[:200]})

    # ---- 2f / 2g ----
    def snapshot_and_consensus(self):
        self._add("F27", "EVERY_EPOCH snapshot policy", "blocked",
                  {"invariant": "usable snapshot survives a rejected-tail epoch"},
                  {"note": "needs node-side snapshot dir/logs; record from platform (suspected snapshot-on-rejected-row bug)"},
                  "set snapshot policy EVERY_EPOCH, end an epoch on a REJECTED input, restart, check no template replay")
        try:
            last = self.node.last_accepted_epoch()
            ep = self.node.get_epoch(last) if last is not None else None
            self._add("F28", "consensus / epoch acceptance", "pass" if ep else "blocked",
                      {"invariant": "epochs CLAIM_ACCEPTED"}, {"last_accepted_epoch": last, "epoch": bool(ep)})
        except Exception as e:  # noqa: BLE001
            self._add("F28", "consensus / epoch acceptance", "error", {}, {"exception": str(e)[:160]})

    def run(self):
        # Non-destructive groups first; the terminal-state battery (halt/crash/corrupt) runs LAST
        # because a clean halt drives the whole app machine terminal (no recovery under snapshot NONE),
        # which would otherwise cascade timeouts/errors through every later case on a shared app.
        self.outputs()
        self.input_boundary()
        self.inspect_matrix()
        self.voucher_lifecycle()
        self.snapshot_and_consensus()
        self.terminal_states()
        return self.results


def main():
    ap = argparse.ArgumentParser(description="qa-release-benchmark functional lane")
    ap.add_argument("--node", required=True, help="node JSON-RPC base URL")
    ap.add_argument("--inspect", required=True, help="node inspect base URL")
    ap.add_argument("--app", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--input-box", required=True)
    ap.add_argument("--portal", required=True)
    ap.add_argument("--l1-rpc", default=os.environ.get("QA_BENCH_L1_RPC_URL"))
    ap.add_argument("--chain-id", type=int, required=True)
    ap.add_argument("--timeout", type=int, default=1200, help="per-input processing timeout (FINALIZED is slow)")
    ap.add_argument("--disposable-apps", default="",
                    help="comma-separated throwaway app addresses, one consumed per DESTRUCTIVE terminal-state "
                         "test in order (F11,F12,F13,F14,F15,F16). Each is permanently terminated by its test, "
                         "so never reuse one or point at the benchmark app. Omit to SKIP those tests.")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", help="comma-separated group: outputs,input_boundary,terminal_states,inspect_matrix,voucher_lifecycle,snapshot_and_consensus")
    args = ap.parse_args()

    key_hex = os.environ.get("QA_BENCH_FUNDER_KEY")
    if not key_hex:
        raise SystemExit("QA_BENCH_FUNDER_KEY not set (never pass the key on the command line)")
    key = bytes.fromhex(key_hex[2:] if key_hex.startswith("0x") else key_hex)
    if not args.l1_rpc:
        raise SystemExit("QA_BENCH_L1_RPC_URL (or --l1-rpc) required")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    node = Node(args.node, args.inspect, args.app)
    l1 = L1(args.l1_rpc, args.chain_id)
    disposable = [a.strip() for a in args.disposable_apps.split(",") if a.strip()]
    if any(a.lower() == args.app.lower() for a in disposable):
        raise SystemExit("--disposable-apps must not include the benchmark app (--app); they get terminated")
    if len(disposable) != len(set(a.lower() for a in disposable)):
        raise SystemExit("--disposable-apps must be distinct; a terminal-state test cannot reuse an app")
    f = Functional(node, l1, key, args.input_box, args.app, args.token, args.portal, args.timeout,
                   out=out, disposable_apps=disposable)

    def _persist():
        # Results are sorted by case number (F1..F28) regardless of execution order.
        def _key(r):
            try:
                return int("".join(c for c in str(r.get("id", "")) if c.isdigit()) or 0)
            except ValueError:
                return 0
        payload = {"lane": "functional", "app": args.app,
                   "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "node_availability": node.meter.summary(), "inspect_availability": node.inspect_meter.summary(),
                   "results": sorted(f.results, key=_key)}
        (out / "functional.json").write_text(json.dumps(payload, indent=2, default=_json_default))

    try:
        if args.only:
            for g in args.only.split(","):
                getattr(f, g.strip())()
        else:
            f.run()
    finally:
        # Always persist whatever we have, even if a case or the run raised.
        _persist()

    n_fail = sum(1 for r in f.results if r["result"] in ("fail", "error"))
    print(f"\nfunctional: {len(f.results)} checks, {n_fail} fail/error -> {out / 'functional.json'}")


if __name__ == "__main__":
    main()
