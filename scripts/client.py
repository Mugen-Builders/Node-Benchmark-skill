"""Self-contained client for the qa-release-benchmark skill.

Vendored and adapted from qa-traffic-bot's app-agnostic primitives (node JSON-RPC + inspect,
L1/web3 reads, output decoding, receipt parsing, voucher proof execution), with the SQLite/alerts
coupling removed and replaced by in-memory availability + latency counters a benchmark needs. The
wallet-app input encoders are replaced by the qa-tester-app command catalog (docs/inputs.md).

Deps: web3, eth-account, eth-abi, eth-utils, requests  (same as qa-traffic-bot).

Secrets (funder key, RPC URLs) are passed in by the caller from the environment. This module never
reads os.environ and never logs a key.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import requests
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import function_signature_to_4byte_selector, keccak, to_checksum_address
from web3 import Web3
from web3.exceptions import ContractLogicError, TransactionNotFound

ABI_DIR = Path(__file__).resolve().parent / "abis"
GWEI = 10**9


# ========================================================================================
# ABI / encoding helpers
# ========================================================================================

@lru_cache(maxsize=None)
def abi(name: str) -> list:
    return json.loads((ABI_DIR / f"{name}.json").read_text())


def selector(signature: str) -> bytes:
    return function_signature_to_4byte_selector(signature)


def topic(signature: str) -> bytes:
    return keccak(text=signature)


# ========================================================================================
# qa-tester-app command catalog (advance inputs). Encodings mirror docs/inputs.md and the
# app's own tests/machine/harness.py cast calls.
# ========================================================================================

class TesterInputs:
    """Build the ABI calldata the tester app acts on. Each returns raw bytes for
    InputBox.addInput(app, <bytes>)."""

    @staticmethod
    def _enc(sig: str, types: list[str], args: list) -> bytes:
        return selector(sig) + (abi_encode(types, args) if types else b"")

    # --- outputs ---
    @classmethod
    def emit_notices(cls, count: int, size: int, pattern: int = 0) -> bytes:
        return cls._enc("emitNotices(uint32,uint32,uint8)", ["uint32", "uint32", "uint8"], [count, size, pattern])

    @classmethod
    def emit_notice(cls, payload: bytes) -> bytes:
        return cls._enc("emitNotice(bytes)", ["bytes"], [payload])

    @classmethod
    def emit_reports(cls, count: int, size: int, pattern: int = 0) -> bytes:
        return cls._enc("emitReports(uint32,uint32,uint8)", ["uint32", "uint32", "uint8"], [count, size, pattern])

    @classmethod
    def emit_report(cls, payload: bytes) -> bytes:
        return cls._enc("emitReport(bytes)", ["bytes"], [payload])

    @classmethod
    def emit_vouchers(cls, count: int, destination: str, value: int, payload: bytes) -> bytes:
        return cls._enc("emitVouchers(uint32,address,uint256,bytes)", ["uint32", "address", "uint256", "bytes"],
                        [count, to_checksum_address(destination), value, payload])

    @classmethod
    def emit_delegate_call_voucher(cls, destination: str, payload: bytes) -> bytes:
        return cls._enc("emitDelegateCallVoucher(address,bytes)", ["address", "bytes"],
                        [to_checksum_address(destination), payload])

    @classmethod
    def emit_raw_output(cls, output: bytes) -> bytes:
        return cls._enc("emitRawOutput(bytes)", ["bytes"], [output])

    @classmethod
    def echo(cls, data: bytes) -> bytes:
        return cls._enc("echo(bytes)", ["bytes"], [data])

    @classmethod
    def batch(cls, calls: list[bytes]) -> bytes:
        return cls._enc("batch(bytes[])", ["bytes[]"], [calls])

    # --- terminal / fault ---
    @classmethod
    def reject(cls, report: bytes = b"") -> bytes:
        return cls._enc("reject(bytes)", ["bytes"], [report])

    @classmethod
    def raise_exception(cls, payload: bytes = b"") -> bytes:
        return cls._enc("raiseException(bytes)", ["bytes"], [payload])

    @classmethod
    def halt(cls, mode: int = 0) -> bytes:
        return cls._enc("halt(uint8)", ["uint8"], [mode])

    @classmethod
    def manual_yield(cls, reason: int, data: int = 0) -> bytes:
        return cls._enc("manualYield(uint16,uint32)", ["uint16", "uint32"], [reason, data])

    @classmethod
    def corrupt_outputs_root(cls, mode: int = 0) -> bytes:
        return cls._enc("corruptOutputsRoot(uint8)", ["uint8"], [mode])

    @classmethod
    def burn_cycles(cls, iterations: int, progress: int = 0) -> bytes:
        return cls._enc("burnCycles(uint64,uint8)", ["uint64", "uint8"], [iterations, progress])

    @classmethod
    def crash(cls, kind: int = 0) -> bytes:
        return cls._enc("crash(uint8)", ["uint8"], [kind])

    @classmethod
    def set_deposit_policy(cls, policy: int) -> bytes:
        return cls._enc("setDepositPolicy(uint8)", ["uint8"], [policy])

    @classmethod
    def progress(cls, n: int) -> bytes:
        return cls._enc("progress(uint32)", ["uint32"], [n])


def inspect_payload(method: str, params: list) -> str:
    return json.dumps({"method": method, "params": params})


# ========================================================================================
# Output decoding + receipt parsing (app-agnostic; from qa-traffic-bot contracts.py)
# ========================================================================================

VOUCHER_SEL = selector("Voucher(address,uint256,bytes)")
DELEGATE_CALL_VOUCHER_SEL = selector("DelegateCallVoucher(address,bytes)")
NOTICE_SEL = selector("Notice(bytes)")
TOPIC_INPUT_ADDED = topic("InputAdded(address,uint256,bytes)")
TOPIC_OUTPUT_EXECUTED = topic("OutputExecuted(uint64,bytes)")


@dataclass(frozen=True)
class DecodedOutput:
    kind: str
    destination: str | None = None
    value: int = 0
    payload: bytes = b""


def decode_output(raw: bytes) -> DecodedOutput:
    sel, body = bytes(raw[:4]), bytes(raw[4:])
    try:
        if sel == VOUCHER_SEL:
            dest, value, payload = abi_decode(["address", "uint256", "bytes"], body)
            return DecodedOutput("voucher", to_checksum_address(dest), value, payload)
        if sel == DELEGATE_CALL_VOUCHER_SEL:
            dest, payload = abi_decode(["address", "bytes"], body)
            return DecodedOutput("delegate_call_voucher", to_checksum_address(dest), 0, payload)
        if sel == NOTICE_SEL:
            return DecodedOutput("notice", payload=abi_decode(["bytes"], body)[0])
    except Exception:  # noqa: BLE001
        pass
    return DecodedOutput("unknown", payload=bytes(raw))


def _t(x) -> bytes:
    return bytes(x) if not isinstance(x, str) else bytes.fromhex(x[2:] if x.startswith("0x") else x)


def input_indexes_from_receipt(receipt, input_box: str, app: str) -> list[int]:
    out = []
    app_topic = b"\x00" * 12 + bytes.fromhex(app[2:])
    for log in receipt["logs"]:
        if log["address"].lower() != input_box.lower() or not log["topics"]:
            continue
        topics = [_t(t) for t in log["topics"]]
        if topics[0] == TOPIC_INPUT_ADDED and len(topics) >= 3 and topics[1] == app_topic:
            out.append(int.from_bytes(topics[2], "big"))
    return out


def executed_outputs_from_receipt(receipt, app: str) -> list[int]:
    out = []
    for log in receipt["logs"]:
        if log["address"].lower() != app.lower() or len(log["topics"]) < 2:
            continue
        topics = [_t(t) for t in log["topics"]]
        if topics[0] == TOPIC_OUTPUT_EXECUTED:
            out.append(int.from_bytes(topics[1], "big"))
    return out


@lru_cache(maxsize=None)
def _error_table() -> dict:
    table = {}
    for name in ("Application", "InputBox", "Erc20Portal", "Consensus", "TestUsdc"):
        try:
            entries = abi(name)
        except FileNotFoundError:
            continue
        for e in entries:
            if e["type"] != "error":
                continue
            types = [i["type"] for i in e.get("inputs", [])]
            table[selector(f"{e['name']}({','.join(types)})")] = (e["name"], types)
    table[selector("Error(string)")] = ("Error", ["string"])
    return table


def decode_revert(data) -> str | None:
    if data is None:
        return None
    if isinstance(data, str):
        if not data.startswith("0x"):
            return data
        try:
            data = bytes.fromhex(data[2:])
        except ValueError:
            return data
    if len(data) < 4:
        return None
    ent = _error_table().get(bytes(data[:4]))
    if not ent:
        return "0x" + bytes(data[:4]).hex()
    name, types = ent
    try:
        args = abi_decode(types, bytes(data[4:])) if types else ()
        if name == "Error":
            return f"Error({args[0]!r})"
        return f"{name}({', '.join(str(a) for a in args)})"
    except Exception:  # noqa: BLE001
        return name


# ========================================================================================
# Availability / latency meter (what a benchmark needs instead of a DB)
# ========================================================================================

@dataclass
class Meter:
    calls: int = 0
    ok: int = 0
    fail: int = 0
    latencies: list[float] = field(default_factory=list)

    def record(self, ok: bool, elapsed: float):
        self.calls += 1
        self.ok += 1 if ok else 0
        self.fail += 0 if ok else 1
        if ok:
            self.latencies.append(elapsed)

    def summary(self) -> dict:
        lat = sorted(self.latencies)
        def pct(p):
            return round(lat[min(len(lat) - 1, int(p * len(lat)))], 4) if lat else None
        return {"calls": self.calls, "answered_pct": round(100.0 * self.ok / self.calls, 3) if self.calls else None,
                "p50_s": pct(0.50), "p95_s": pct(0.95), "max_s": round(lat[-1], 4) if lat else None}


# ========================================================================================
# Node JSON-RPC + inspect client
# ========================================================================================

class NodeError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class NodeUnavailable(Exception):
    pass


def _hx(n: int) -> str:
    return hex(int(n))


def _un(v):
    if v is None:
        return None
    if isinstance(v, int):
        return v
    return int(v, 16) if isinstance(v, str) and v.startswith("0x") else int(v)


class Node:
    def __init__(self, rpc_url: str, inspect_url: str, app: str):
        self.rpc_url = rpc_url.rstrip("/")
        self.inspect_url = inspect_url.rstrip("/")
        self.app = app
        self.session = requests.Session()
        self.meter = Meter()
        self.inspect_meter = Meter()
        self._id = 0

    def _reset_session(self):
        try:
            self.session.close()
        except Exception:  # noqa: BLE001
            pass
        self.session = requests.Session()

    def rpc(self, method: str, params: dict, _retries: int = 2):
        self._id += 1
        last = None
        for _ in range(_retries + 1):
            t0 = time.time()
            try:
                r = self.session.post(self.rpc_url, json={"jsonrpc": "2.0", "id": self._id, "method": method,
                                                          "params": params}, timeout=30)
                body = r.json()
                self.meter.record(r.status_code < 500 and r.status_code != 429, time.time() - t0)
            except (requests.RequestException, ValueError) as e:
                # Transport failure or unparseable body — drop the (possibly poisoned) connection and retry.
                self.meter.record(False, time.time() - t0)
                last = e
                self._reset_session()
                time.sleep(1)
                continue
            if body.get("error"):
                err = body["error"]
                raise NodeError(err.get("code"), err.get("message", ""))
            res = body.get("result")
            return res.get("data") if isinstance(res, dict) and "data" in res else res
        raise NodeUnavailable(str(last)) from last

    def application(self):
        return self.rpc("cartesi_getApplication", {"application": self.app})

    def processed_input_count(self) -> int:
        return _un(self.rpc("cartesi_getProcessedInputCount", {"application": self.app}))

    def get_input(self, index: int):
        try:
            return self.rpc("cartesi_getInput", {"application": self.app, "input_index": _hx(index)})
        except NodeError as e:
            if "not found" in e.message.lower() or e.code in (-32004, -32001, 404):
                return None
            raise

    def _list_all(self, method: str, params: dict, page: int = 500) -> list:
        out, offset = [], 0
        while True:
            res = self.rpc(method, dict(params, application=self.app, limit=page, offset=offset)) or []
            out.extend(res)
            if len(res) < page:
                return out
            offset += page

    def outputs_for_input(self, index: int) -> list:
        return sorted(self._list_all("cartesi_listOutputs", {"input_index": _hx(index)}), key=lambda o: _un(o["index"]))

    def reports_for_input(self, index: int) -> list:
        return sorted(self._list_all("cartesi_listReports", {"input_index": _hx(index)}), key=lambda o: _un(o["index"]))

    def get_output(self, index: int):
        try:
            return self.rpc("cartesi_getOutput", {"application": self.app, "output_index": _hx(index)})
        except NodeError as e:
            if "not found" in e.message.lower():
                return None
            raise

    def get_epoch(self, index: int):
        try:
            return self.rpc("cartesi_getEpoch", {"application": self.app, "epoch_index": _hx(index)})
        except NodeError as e:
            if "not found" in e.message.lower():
                return None
            raise

    def last_accepted_epoch(self):
        try:
            return _un(self.rpc("cartesi_getLastAcceptedEpochIndex", {"application": self.app}))
        except NodeError:
            return None

    def inspect(self, payload, _retries=2):
        body = payload.encode() if isinstance(payload, str) else payload
        last = None
        for _ in range(_retries + 1):
            t0 = time.time()
            try:
                r = self.session.post(f"{self.inspect_url}/{self.app}", data=body, timeout=35)
                self.inspect_meter.record(r.status_code < 500, time.time() - t0)
                if r.status_code >= 400:
                    # A deterministic server response (e.g. 400 on an oversized body) — do NOT retry.
                    raise NodeError(r.status_code, r.text[:200])
                return r.json()
            except requests.RequestException as e:
                # Transport failure (reset / broken pipe / pool exhausted). A large request can poison
                # the pooled connection and cascade into the next calls, so drop the session and retry
                # on a fresh one before giving up.
                self.inspect_meter.record(False, time.time() - t0)
                last = e
                self._reset_session()
                time.sleep(1)
        raise NodeUnavailable(str(last)) from last


# ========================================================================================
# L1 client + simple synchronous tx sender + deposit / voucher execution
# ========================================================================================

class Reverted(Exception):
    def __init__(self, reason, data=None):
        super().__init__(reason or "execution reverted")
        self.reason = reason
        self.data = data


@dataclass
class TxResult:
    tx_hash: str
    status: int
    block: int
    gas_used: int
    effective_gas_price: int
    receipt: dict


class L1:
    """web3 wrapper: reads, a fee-capped synchronous sender, and the deposit / execute-voucher
    helpers. Single endpoint; a benchmark run points at one RPC it controls."""

    def __init__(self, rpc_url: str, chain_id: int, max_fee_gwei: float = 200.0):
        self.w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
        self.cid = chain_id
        self.max_fee_gwei = max_fee_gwei
        self.meter = Meter()

    def _m(self, fn):
        t0 = time.time()
        try:
            out = fn()
            self.meter.record(True, time.time() - t0)
            return out
        except ContractLogicError as e:
            self.meter.record(True, time.time() - t0)
            raise Reverted(decode_revert(getattr(e, "data", None)) or str(e), getattr(e, "data", None)) from e
        except Exception:
            self.meter.record(False, time.time() - t0)
            raise

    def _c(self, name, address):
        return self.w3.eth.contract(address=Web3.to_checksum_address(address), abi=abi(name))

    # reads
    def block_number(self) -> int:
        return self._m(lambda: self.w3.eth.block_number)

    def block(self, ident="latest"):
        return self._m(lambda: self.w3.eth.get_block(ident))

    def base_fee(self) -> int:
        return int(self.block("latest").get("baseFeePerGas", 0))

    def nonce(self, addr: str, block="pending") -> int:
        return self._m(lambda: self.w3.eth.get_transaction_count(Web3.to_checksum_address(addr), block))

    def eth_balance(self, addr: str) -> int:
        return self._m(lambda: self.w3.eth.get_balance(Web3.to_checksum_address(addr)))

    def token_balance(self, token: str, addr: str) -> int:
        return self._m(lambda: self._c("TestUsdc", token).functions.balanceOf(Web3.to_checksum_address(addr)).call())

    def allowance(self, token: str, owner: str, spender: str) -> int:
        return self._m(lambda: self._c("TestUsdc", token).functions.allowance(
            Web3.to_checksum_address(owner), Web3.to_checksum_address(spender)).call())

    def number_of_inputs(self, input_box: str, app: str, block="latest") -> int:
        return self._m(lambda: self._c("InputBox", input_box).functions.getNumberOfInputs(
            Web3.to_checksum_address(app)).call(block_identifier=block))

    def was_output_executed(self, app: str, index: int) -> bool:
        return self._m(lambda: self._c("Application", app).functions.wasOutputExecuted(index).call())

    def validate_output(self, app: str, raw: bytes, index: int, siblings: list) -> None:
        self._m(lambda: self._c("Application", app).functions.validateOutput(raw, (index, siblings)).call())

    def consensus_timing(self, app: str):
        try:
            caddr = self._m(lambda: self._c("Application", app).functions.getOutputsMerkleRootValidator().call())
            c = self._c("Consensus", caddr)
            return (self._m(lambda: c.functions.getEpochLength().call()),
                    self._m(lambda: c.functions.getClaimStagingPeriod().call()))
        except (Reverted, ValueError):
            return None, None

    def receipt(self, tx_hash: str):
        def f():
            try:
                return self.w3.eth.get_transaction_receipt(tx_hash)
            except TransactionNotFound:
                return None
        return self._m(f)

    # synchronous send
    def _fees(self, urgent=False):
        base = self.base_fee()
        tip = (2 if urgent else 1) * GWEI
        cap = int(self.max_fee_gwei * GWEI)
        return min(base * 2 + tip, cap), tip

    def send(self, key: bytes, to: str, data: bytes = b"", value: int = 0, gas: int | None = None,
             gas_mult: float = 1.3, wait: bool = True, timeout: int = 300,
             nonce: int | None = None) -> TxResult | str:
        acct = Account.from_key(key)
        txd = {"from": acct.address, "to": Web3.to_checksum_address(to), "value": value, "data": data,
               "chainId": self.cid}
        if gas is None:
            gas = int(self._m(lambda: self.w3.eth.estimate_gas(txd)) * gas_mult) + 10_000
        max_fee, tip = self._fees()
        tx = {"to": txd["to"], "value": value, "data": data, "chainId": self.cid,
              "nonce": self.nonce(acct.address) if nonce is None else nonce, "gas": gas, "maxFeePerGas": max_fee,
              "maxPriorityFeePerGas": tip, "type": 2}
        signed = Account.sign_transaction(tx, key)
        h = self._m(lambda: self.w3.eth.send_raw_transaction(signed.raw_transaction).to_0x_hex())
        if not wait:
            return h
        return self.wait(h, timeout)

    def wait(self, tx_hash: str, timeout: int = 300) -> TxResult:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.receipt(tx_hash)
            if r is not None:
                return TxResult(tx_hash, int(r["status"]), r["blockNumber"], r["gasUsed"],
                                int(r.get("effectiveGasPrice", 0)), dict(r))
            time.sleep(3)
        raise TimeoutError(f"receipt for {tx_hash} not seen within {timeout}s")

    # high-level helpers
    def add_input(self, key: bytes, input_box: str, app: str, payload: bytes, **kw) -> TxResult:
        data = self._c("InputBox", input_box).encode_abi("addInput", [Web3.to_checksum_address(app), payload])
        return self.send(key, input_box, bytes.fromhex(data[2:]), **kw)

    def approve_erc20(self, key: bytes, token: str, spender: str, amount: int, **kw) -> TxResult:
        data = self._c("TestUsdc", token).encode_abi("approve", [Web3.to_checksum_address(spender), amount])
        return self.send(key, token, bytes.fromhex(data[2:]), **kw)

    def deposit_erc20(self, key: bytes, token: str, portal: str, app: str, amount: int,
                      exec_layer_data: bytes = b"", approve: bool = True, **kw) -> TxResult:
        if approve:
            adata = self._c("TestUsdc", token).encode_abi("approve", [Web3.to_checksum_address(portal), amount])
            self.send(key, token, bytes.fromhex(adata[2:]))
        ddata = self._c("Erc20Portal", portal).encode_abi(
            "depositErc20Tokens", [Web3.to_checksum_address(token), Web3.to_checksum_address(app), amount, exec_layer_data])
        return self.send(key, portal, bytes.fromhex(ddata[2:]), **kw)

    def execute_output(self, key: bytes, app: str, raw_output: bytes, index: int, siblings: list, **kw) -> TxResult:
        data = self._c("Application", app).encode_abi("executeOutput", [raw_output, (index, siblings)])
        return self.send(key, app, bytes.fromhex(data[2:]), **kw)


def b_from_hex(hexstr: str) -> bytes:
    return bytes.fromhex(hexstr[2:] if hexstr.startswith("0x") else hexstr)


if __name__ == "__main__":
    # Offline self-test: encoders + decoders + selectors, no network.
    import sys
    t = TesterInputs
    assert selector("emitNotices(uint32,uint32,uint8)") == t.emit_notices(1, 10, 0)[:4]
    assert t.emit_notice(b"\x01")[:4] == selector("emitNotice(bytes)")
    assert t.batch([t.emit_notice(b"\x01"), t.corrupt_outputs_root(0)])[:4] == selector("batch(bytes[])")
    assert t.halt(0)[4:] == (0).to_bytes(32, "big")
    # round-trip a Notice output through decode_output
    note = NOTICE_SEL + abi_encode(["bytes"], [b"hello"])
    assert decode_output(note).kind == "notice" and decode_output(note).payload == b"hello"
    assert decode_revert("0x" + selector("Error(string)").hex() + abi_encode(["string"], ["boom"]).hex()) == "Error('boom')"
    print("client.py self-test OK:", len(_error_table()), "known errors")
    sys.exit(0)
