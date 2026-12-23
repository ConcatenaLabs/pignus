#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""What the liquidation bot decides, and everything it decides against.

`bin/pignus-liquidator` spends real fees on somebody else's collateral, so the
interesting half of it is the refusals: a loan baked to an oracle it does not
watch, an attestation at the wrong price scale, a price signed an hour ago, a
seizure worth less than the fee, a coin that is not the vault its terms compile
to. Each of those is money moving on a number nobody checked if the bot gets it
wrong, and none of them is visible from a successful run.

A real oracle process signs the prices here -- the point is partly that the bot
verifies what the oracle serves -- but the node is a stub. A dry run must reach
the node for nothing except reading the coins, and asserting that is easier when
every RPC is counted than when a regtest is answering.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

import ports                                                # noqa: E402  (tests/)
from pignus import oracle as O                # noqa: E402
from pignus.terms import LoanTerms            # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.join(HERE, "..")
COIN = 100_000_000
PASS = FAIL = 0

COINS = {}          # (txid, vout) -> what gettxout answers
SEEN = []           # every RPC method the bot called


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


class StubNode(BaseHTTPRequestHandler):
    """A Sequentia node that owns some coins and will do nothing else."""

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(n).decode())
        # A batch -- a JSON array of requests -- is answered with an array,
        # one answer per request, as a node does.
        if isinstance(req, list):
            body = json.dumps([self._answer(r) for r in req]).encode()
        else:
            body = json.dumps(self._answer(req)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _answer(self, req):
        method, params = req["method"], req.get("params") or []
        SEEN.append(method)
        result, error = None, None
        if method == "getblockcount":
            result = 1000
        elif method == "getblockchaininfo":
            result = {"chain": "elementsregtest", "mediantime": int(time.time())}
        elif method == "getaddressinfo":
            result = {"scriptPubKey": "0014" + "11" * 20,
                      "unconfidential": params[0]}
        elif method == "gettxout":
            result = COINS.get((params[0], int(params[1])))
        elif method == "getblockhash":
            result = "00" * 32
        elif method == "getblock":
            result = {"tx": []}
        elif method in ("getrawmempool", "listunspent"):
            result = []
        elif method == "dumpassetlabels":
            result = {"gold": "aa" * 32, "usdx": "bb" * 32}
        elif method == "getfeeexchangerates":
            result = {"gold": COIN, "usdx": COIN}
        elif method == "getnetworkinfo":
            result = {"relayfee": 0.000001}
        else:
            error = {"code": -32601, "message": f"stub has no {method}"}
        return {"result": result, "error": error, "id": req.get("id")}


def free_port():
    return ports.free_port()


def main():
    work = tempfile.mkdtemp(prefix="pignus-liquidator-")
    oport, nport = free_port(), free_port()
    node_url = f"http://127.0.0.1:{nport}"
    oracle_url = f"http://127.0.0.1:{oport}"

    cfg = os.path.join(work, "oracle.json")
    with open(cfg, "w") as f:
        json.dump({"keyfile": os.path.join(work, "o.key"),
                   "logfile": os.path.join(work, "att.log"),
                   "listen": f"127.0.0.1:{oport}", "interval": 2,
                   "price_scale": 100_000, "markets": ["GOLD/USDX"],
                   "precisions": {"GOLD": 8, "USDX": 8},
                   "source": {"type": "static",
                              "prices": {"GOLD": 3000, "USDX": 1}}}, f)
    log = open(os.path.join(work, "oracle.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(REPO, "bin", "pignus-oracle"),
         "--config", cfg], stdout=log, stderr=subprocess.STDOUT)
    srv = ThreadingHTTPServer(("127.0.0.1", nport), StubNode)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def run(*extra, loans_file, expect_exit=0):
        cmd = [sys.executable, os.path.join(REPO, "bin", "pignus-liquidator"),
               "--loans", loans_file, "--oracle", oracle_url, "--rpc", node_url,
               "--taker-spk", "0014" + "22" * 20, "--once", *extra]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != expect_exit:
            print(f"  (exit {p.returncode}, wanted {expect_exit})\n"
                  + "\n".join("   | " + x for x in p.stderr.splitlines()))
        return p.returncode, p.stderr

    try:
        ox = None
        for _ in range(80):
            try:
                with urllib.request.urlopen(oracle_url + "/v1/pubkey",
                                            timeout=2) as r:
                    ox = json.loads(r.read().decode())["oracle_x"]
                break
            except Exception:
                time.sleep(0.25)
        if ox is None:
            print("the oracle never came up", file=sys.stderr)
            return 1
        other = O.xonly_pubkey(O.generate_key()).hex()

        def terms(**kw):
            base = dict(collateral_asset="aa" * 32, debt_asset="bb" * 32,
                        collateral_amount=10 * COIN, principal=1450 * COIN,
                        debt=1500 * COIN, borrower_x="dd" * 32,
                        lender_x="ee" * 32, market="GOLD/USDX", oracle_x=ox,
                        strike=3500 * 100_000, not_before=1, maturity=100_000,
                        recover_after=143_200, max_price=10 ** 6 * 100_000)
            base.update(kw)
            return LoanTerms(**base)

        seq = [0]

        def loans_file(*rows, spk=None):
            seq[0] += 1
            path = os.path.join(work, f"loans{seq[0]}.json")
            out = []
            for i, t in enumerate(rows):
                txid = "%064x" % (seq[0] * 100 + i)
                COINS[(txid, 0)] = {
                    "scriptPubKey": {"hex": (spk or t.script_pubkey().hex())},
                    "value": t.collateral_amount / 1e8,
                    "asset": t.collateral_asset, "confirmations": 6}
                out.append({"terms": json.loads(t.to_json()), "txid": txid,
                            "vout": 0, "single_leaf": False})
            with open(path, "w") as fh:
                json.dump(out, fh)
            return path

        print("a loan under its strike is a liquidation target")
        f = loans_file(terms())
        rc, err = run("--dry-run", loans_file=f)
        check("the bot exits 0", rc == 0, err[-200:])
        check("it says liquidate", "liquidate:" in err, err[-200:])
        check("at the price the oracle signed", "price=300000000" in err)
        check("and a dry run broadcasts nothing", "broadcast" not in err)
        check("and never asks the node to sign",
              "signrawtransactionwithwallet" not in SEEN)

        print("a loan baked to ANOTHER oracle key is not touched")
        rc, err = run("--dry-run", loans_file=loans_file(terms(oracle_x=other)))
        check("no target", rc == 0 and "liquidate:" not in err, err[-200:])

        print("an attestation at another price scale is refused, with a reason")
        rc, err = run("--dry-run", loans_file=loans_file(
            terms(price_scale=10 ** 6, strike=3500 * 10 ** 6,
                  max_price=10 ** 6 * 10 ** 6)))
        check("no target", rc == 0 and "liquidate:" not in err)
        check("and it names the scale, not just 'no price'",
              "price scale" in err, err[-200:])

        print("--min-profit refuses a seizure worth less than it")
        rc, err = run("--dry-run", "--min-profit", str(10 ** 12),
                      loans_file=loans_file(terms()))
        check("skipped, and the number is quoted back",
              "--min-profit" in err, err[-200:])

        print("a fee paid in another asset is still a cost, not zero")
        # `--min-profit 0` promises "never take one at a loss", and a fee paid
        # in anything but the debt asset used to be dropped from the sum -- so
        # exactly the seizures that promise covers were taken at one. Atoms of
        # one asset are not atoms of another, but the node's table preserves
        # fee VALUE across them, so the exit is re-priced at the debt asset's
        # own published rate rather than ignored.
        rc, err = run("--dry-run", "--fee-asset", "gold",
                      loans_file=loans_file(terms()))
        check("the fee is stated in the units the profit is measured in",
              "fee=" in err and "fee=? " not in err, err[-300:])
        check("...and says plainly that it was paid in a different asset, so "
              "the number is not one an operator can look up in their wallet",
              "paid as" in err, err[-300:])
        # ...and when the debt asset has no rate at all there is no honest
        # conversion, so the comparison is refused rather than decided on a
        # sum that is missing a term.
        rc, err = run("--dry-run", "--fee-asset", "gold",
                      loans_file=loans_file(terms(debt_asset="cc" * 32)))
        check("an unpriceable debt asset refuses rather than guessing",
              "liquidate:" not in err or "cannot be restated" in err
              or "no fee rate" in err, err[-300:])

        print("a stale attestation is not acted on")
        f = loans_file(terms())
        rc, err = run("--dry-run", "--max-attestation-age", "-1", loans_file=f)
        check("it says how old the price is", "was signed" in err, err[-200:])
        check("and does not liquidate against it", "liquidate:" not in err)
        rc, err = run("--dry-run", "--max-attestation-age", "-1",
                      "--allow-stale", loans_file=f)
        check("--allow-stale is what overrides that, deliberately",
              "liquidate:" in err, err[-200:])

        print("a coin that is not what the terms compile to is ignored")
        rc, err = run("--dry-run",
                      loans_file=loans_file(terms(), spk="0014" + "99" * 20))
        check("it is ignored", "is not what these terms compile to" in err,
              err[-200:])
        check("and nothing is watched", "watching 0 loan(s)" in err, err[-200:])

        print("a misconfigured start-up is one line, not a traceback")
        rc, err = run("--dry-run", "--book", "http://127.0.0.1:1", loans_file=f,
                      expect_exit=1)
        check("an unreachable book exits 1",
              rc == 1 and "Traceback" not in err, err[-200:])
        rc, err = run("--dry-run", "--fee-amount", "5000", loans_file=f,
                      expect_exit=2)
        check("--fee-amount without --fee-asset exits 2",
              rc == 2 and "--fee-amount needs --fee-asset" in err, err[-200:])
        rc, err = run("--dry-run", "--fee-asset", "gold", "--fee-amount", "0",
                      loans_file=f, expect_exit=2)
        check("--fee-amount 0 exits 2",
              rc == 2 and "--fee-amount must be at least 1 atom" in err,
              err[-200:])

        p = subprocess.run(
            [sys.executable, os.path.join(REPO, "bin", "pignus-liquidator"),
             "--oracle", oracle_url, "--taker-spk", "0014" + "22" * 20,
             "--once"], capture_output=True, text=True)
        check("neither --loans nor --book exits 2",
              p.returncode == 2 and "need --loans or --book" in p.stderr,
              p.stderr[-200:])

        print("an oracle that goes away mid-run is a skipped round, not a crash")
        proc.terminate()
        proc.wait(timeout=20)
        rc, err = run("--dry-run", loans_file=f, expect_exit=1)
        check("one line, no traceback", rc == 1 and "Traceback" not in err,
              err[-200:])
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=20)
        log.close()
        srv.shutdown()
        import shutil
        shutil.rmtree(work, ignore_errors=True)

    v2_economics_cases()
    v2_composed_floor_cases()

    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


def v2_economics_cases():
    """Version 2 liquidation economics: profitability floor, bait vaults,
    fee restatement across assets, and threshold vaults."""
    from urllib.parse import parse_qs, urlparse
    from pignus import liquidator_v2 as L2
    from pignus import vault2 as V2
    from pignus.sequentia_oracle import attestation as AF

    print("\nversion 2 liquidation profitability and underwater refusal")
    s1 = bytes.fromhex("21" * 32)
    s2 = bytes.fromhex("22" * 32)
    s3 = bytes.fromhex("23" * 32)
    k1, k2, k3 = AF.xonly_pubkey(s1).hex(), AF.xonly_pubkey(s2).hex(), AF.xonly_pubkey(s3).hex()
    b_asset1, b_asset2, b_asset3 = "c1" * 32, "c2" * 32, "c3" * 32
    nonce1, nonce2, nonce3 = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32
    spk1, _ = V2.recreate_witness(k1, nonce1.hex())
    spk2, _ = V2.recreate_witness(k2, nonce2.hex())
    spk3, _ = V2.recreate_witness(k3, nonce3.hex())
    prog1, prog2, prog3 = bytes(spk1).hex()[4:], bytes(spk2).hex()[4:], bytes(spk3).hex()[4:]

    def v2_terms(**kw):
        base = dict(collateral_asset="aa" * 32, debt_asset="bb" * 32,
                    oracle_x=k1, beacon_asset=b_asset1, precision=8,
                    liq_bp=12500, target_bp=15000, bonus_bp=10500,
                    maturity=1_900_000_000, recover_after=1_902_592_000,
                    lender_spk="0014" + "11" * 20, borrower_spk="5120" + "22" * 32,
                    market="GOLD/USDX")
        base.update(kw)
        return V2.V2Terms(**base)

    t = v2_terms()

    class EconNode:
        def __init__(self, rates=None, mtp=1_800_000_000):
            self.rates = {"gold": COIN, "usdx": COIN} if rates is None else rates
            self.mtp = mtp
            self.coins = {}

        def getblockchaininfo(self):
            return {"chain": "elementsregtest", "mediantime": self.mtp}

        def dumpassetlabels(self):
            return {"gold": "aa" * 32, "usdx": "bb" * 32}

        def getfeeexchangerates(self):
            return dict(self.rates)

        def getnetworkinfo(self):
            return {"relayfee": 0.000001}

        def gettxout(self, txid, vout, include_mempool=True):
            return self.coins.get((txid, int(vout)))

    enode = EconNode()

    # 1. A 1-atom collateral bait vault with a huge debt closes under water:
    # `liquidation_plan` asks for the whole debt in exchange for 1 atom, and
    # `liquidation_economics` refuses fail-closed even at `--min-profit 0`.
    bait_plan = V2.liquidation_plan(t, 1, 10_000 * COIN, 55_000_000)
    ok, _fa, _atoms, _fcost, _prof, why = L2.liquidation_economics(
        enode, t, bait_plan, 55_000_000, min_profit=0)
    check("a 1-atom collateral bait vault is refused fail-closed",
          not ok and "unprofitable" in why, why)

    # 2. A deeply underwater vault (worth 50 against 100 debt) is refused.
    uw_plan = V2.liquidation_plan(t, 100 * COIN, 100 * COIN, 50_000_000)
    ok, _fa, _atoms, _fcost, _prof, why = L2.liquidation_economics(
        enode, t, uw_plan, 50_000_000, min_profit=0)
    check("an underwater vault worth less than the debt repaid is refused",
          not ok and "unprofitable" in why, why)

    # 3. A tiny vault whose 5% bonus is smaller than the network fee is refused.
    tiny_plan = V2.liquidation_plan(t, 3_500, 1_600, 55_000_000)
    ok, _fa, _atoms, _fcost, _prof, why = L2.liquidation_economics(
        enode, t, tiny_plan, 55_000_000, min_profit=0)
    check("a partial liquidation whose bonus does not cover the fee is refused",
          tiny_plan is not None and not ok and "unprofitable" in why, why)

    # 4. A profitable partial liquidation passes up to `profit`, and fails 1 atom past it.
    good_plan = V2.liquidation_plan(t, 350 * COIN, 160 * COIN, 55_000_000)
    ok, _fa, _atoms, fcost, prof, _why = L2.liquidation_economics(
        enode, t, good_plan, 55_000_000, min_profit=0)
    check("a healthy bonus above the fee passes with positive profit",
          ok and prof > 0 and fcost > 0, f"profit={prof}, fee={fcost}")
    ok_exact = L2.liquidation_economics(
        enode, t, good_plan, 55_000_000, min_profit=prof)[0]
    ok_over, *_rest, why_over = L2.liquidation_economics(
        enode, t, good_plan, 55_000_000, min_profit=prof + 1)
    check("--min-profit accepts at exact profit and refuses one atom higher",
          ok_exact and not ok_over and "--min-profit" in why_over, why_over)

    # 5. Cross-asset fee restatement and fail-closed missing fee rates.
    enode_fx = EconNode(rates={"gold": COIN, "usdx": 2 * COIN})
    ok_fx, _fa, fa_atoms, fcost_fx, _prof_fx, _ = L2.liquidation_economics(
        enode_fx, t, good_plan, 55_000_000, min_profit=0,
        fee_asset="aa" * 32, fee_amount=10_000)
    check("a fee in another asset is restated into debt-asset atoms",
          ok_fx and fa_atoms == 10_000 and fcost_fx == 5_000,
          f"fa_atoms={fa_atoms}, fcost_fx={fcost_fx}")
    ok_expensive = L2.liquidation_economics(
        enode_fx, t, good_plan, 55_000_000, min_profit=0,
        fee_asset="aa" * 32, fee_amount=100 * COIN)[0]
    check("a large cross-asset fee makes the seizure unprofitable and refuses it",
          not ok_expensive)
    ok_unpriced, *_r, why_unpriced = L2.liquidation_economics(
        EconNode(rates={"gold": COIN}), t, good_plan, 55_000_000,
        min_profit=0, fee_asset="aa" * 32)
    check("an unpriceable debt-asset fee rate fails closed rather than assuming zero",
          not ok_unpriced and "no fee rate" in why_unpriced, why_unpriced)

    # 6. End-to-end `bin/pignus-liquidator --book ... --dry-run` on v2 single and
    # threshold vaults, proving CLI flags reach `L2.round_v2` and `_threshold_one`.
    now_i = int(time.time())
    att_time = now_i - 60
    last_time = att_time - 300
    COINS.clear()
    COINS[("b1" * 32, 0)] = {"scriptPubKey": {"hex": "5120" + prog1},
                             "value": 1 / 1e8, "asset": b_asset1, "confirmations": 6}
    COINS[("b2" * 32, 0)] = {"scriptPubKey": {"hex": "5120" + prog2},
                             "value": 1 / 1e8, "asset": b_asset2, "confirmations": 6}
    COINS[("b3" * 32, 0)] = {"scriptPubKey": {"hex": "5120" + prog3},
                             "value": 1 / 1e8, "asset": b_asset3, "confirmations": 6}

    def make_log_entry(sec, key_hex, nonce):
        msg = b"\x01" + bytes.fromhex(key_hex) + (0).to_bytes(8, "little") + nonce
        sig = AF.schnorr_sign(sec, AF.tagged_hash("Sequentia/oracle/beacon", msg))
        return {"epoch": 0, "nonce": nonce.hex(), "program": (
            bytes(V2.recreate_witness(key_hex, nonce.hex())[0]).hex()[4:]),
            "signature": sig.hex()}

    beacons_by_key = {
        k1: {"key": k1, "asset": b_asset1, "epochs": [make_log_entry(s1, k1, nonce1)],
             "coins": [{"txid": "b1" * 32, "vout": 0, "program": prog1, "amount": 1}]},
        k2: {"key": k2, "asset": b_asset2, "epochs": [make_log_entry(s2, k2, nonce2)],
             "coins": [{"txid": "b2" * 32, "vout": 0, "program": prog2, "amount": 1}]},
        k3: {"key": k3, "asset": b_asset3, "epochs": [make_log_entry(s3, k3, nonce3)],
             "coins": [{"txid": "b3" * 32, "vout": 0, "program": prog3, "amount": 1}]},
    }
    records_by_key = {
        k1: [AF.AttestationV2(bytes.fromhex(k1), AF.asset_from_display("aa" * 32),
                              AF.asset_from_display("bb" * 32), 55_000_000, 8,
                              att_time, bytes.fromhex(prog1)).sign(s1).to_dict()],
        k2: [AF.AttestationV2(bytes.fromhex(k2), AF.asset_from_display("aa" * 32),
                              AF.asset_from_display("bb" * 32), 55_000_000, 8,
                              att_time, bytes.fromhex(prog2)).sign(s2).to_dict()],
        k3: [AF.AttestationV2(bytes.fromhex(k3), AF.asset_from_display("aa" * 32),
                              AF.asset_from_display("bb" * 32), 55_000_000, 8,
                              att_time, bytes.fromhex(prog3)).sign(s3).to_dict()],
    }
    live_v2_loans = []

    class StubV2Book(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/v1/loans":
                payload = {"loans": []}
            elif u.path == "/v2/loans":
                payload = {"loans": list(live_v2_loans)}
            elif u.path.startswith("/v2/records/"):
                ox = (q.get("oracle", [""])[0] or "").lower()
                payload = {"records": records_by_key.get(ox, [])}
            elif u.path == "/v2/beacon":
                ox = (q.get("oracle", [""])[0] or "").lower()
                payload = beacons_by_key[ox]
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    nport, bport = free_port(), free_port()
    nsrv = ThreadingHTTPServer(("127.0.0.1", nport), StubNode)
    bsrv = ThreadingHTTPServer(("127.0.0.1", bport), StubV2Book)
    threading.Thread(target=nsrv.serve_forever, daemon=True).start()
    threading.Thread(target=bsrv.serve_forever, daemon=True).start()
    node_url = f"http://127.0.0.1:{nport}"
    book_url = f"http://127.0.0.1:{bport}"

    def add_v2_loan(lid, tm, coll, debt):
        txid = "%064x" % (0x7700 + len(live_v2_loans))
        spk = V2.vault_spk(tm, debt, last_time)
        COINS[(txid, 0)] = {"scriptPubKey": {"hex": spk}, "value": coll / 1e8,
                            "asset": tm.collateral_asset, "confirmations": 6}
        live_v2_loans.append({
            "loan_id": lid, "terms": tm.to_json(), "state": "LIVE",
            "line": [{"txid": txid, "vout": 0, "amount": coll,
                      "asset": tm.collateral_asset, "spk": spk,
                      "debt": debt, "last_time": last_time}]})

    def run_v2(*extra):
        cmd = [sys.executable, os.path.join(REPO, "bin", "pignus-liquidator"),
               "--book", book_url, "--rpc", node_url,
               "--taker-spk", "0014" + "22" * 20, "--once", "--dry-run", *extra]
        p = subprocess.run(cmd, capture_output=True, text=True)
        return p.returncode, p.stderr

    try:
        # Bait vault (1 atom collateral, 5000 USDX debt) alongside a profitable
        # single-oracle vault and a profitable 2-of-3 threshold vault.
        t_thresh = v2_terms(oracle_x="", beacon_asset="",
                            oracles=[k1, k2, k3],
                            beacon_assets=[b_asset1, b_asset2, b_asset3],
                            threshold=2)
        add_v2_loan("bait00000001", t, 1, 5_000 * COIN)
        add_v2_loan("good00000002", t, 350 * COIN, 160 * COIN)
        add_v2_loan("thre00000003", t_thresh, 350 * COIN, 160 * COIN)

        rc, err = run_v2()
        check("v2 CLI dry-run exits 0 without touching wallet_payout",
              rc == 0, err[-300:])
        check("v2 CLI refuses the 1-atom bait vault as unprofitable",
              "bait00000001: unprofitable:" in err, err[-400:])
        check("v2 CLI plans the profitable single-oracle vault",
              "good00000002: would repay" in err, err[-400:])
        check("v2 CLI plans the profitable 2-of-3 threshold vault",
              "thre00000003: would repay" in err, err[-400:])

        rc, err = run_v2("--min-profit", str(10 ** 14))
        check("v2 CLI passes --min-profit to both single and threshold vaults",
              rc == 0 and "would repay" not in err
              and "good00000002: unprofitable:" in err
              and "thre00000003: unprofitable:" in err, err[-400:])

        rc, err = run_v2("--fee-asset", "gold", "--fee-amount", str(100 * COIN))
        check("v2 CLI passes --fee-asset and --fee-amount to v2 profitability check",
              rc == 0 and "would repay" not in err
              and "good00000002: unprofitable:" in err
              and "thre00000003: unprofitable:" in err, err[-400:])

        rc, err = run_v2("--max-attestation-age", "5")
        check("v2 CLI enforces --max-attestation-age on threshold vaults too",
              rc == 0 and "would repay" not in err
              and "thre00000003: 2-of-3: the newest shared record" in err,
              err[-400:])
    finally:
        nsrv.shutdown()
        bsrv.shutdown()


def v2_composed_floor_cases():
    """The profit floor holds for the transaction actually built: composed at
    the fee it was judged at, every wallet send that prepares an explicit coin
    priced in BEFORE it is broadcast, and the finished transaction's own fee,
    repayment and seizure checked against the floor before it is signed."""
    from pignus import liquidator_v2 as L2
    from pignus import vault as V
    from pignus import vault2 as V2

    print("\nversion 2 liquidation: the floor covers the transaction built")
    m, _ = V2._tf()
    gold, usdx = "aa" * 32, "bb" * 32
    taker = "0014" + "22" * 20
    t = V2.V2Terms(collateral_asset=gold, debt_asset=usdx, oracle_x="11" * 32,
                   beacon_asset="cc" * 32, precision=8, liq_bp=12500, target_bp=15000,
                   bonus_bp=10500, maturity=1_900_000_000, recover_after=1_902_592_000,
                   lender_spk="0014" + "11" * 20, borrower_spk="5120" + "22" * 32,
                   market="GOLD/USDX")
    price = 55_000_000

    class Node:
        """A wallet node: preparing coins is createrawtransaction, then
        fundrawtransaction (which picks the fee, `prep_fee` atoms of the
        asset named), blind, sign, send. A sent preparation's outputs
        become explicit coins."""

        def __init__(self):
            self.rates = {"gold": COIN, "usdx": COIN}
            self.sent = 0
            self.signed = 0
            self.unspent = []
            self.prep_fee = 700
            self.funded = []

        def createrawtransaction(self, inputs, outs):
            return json.dumps({"outs": outs, "fee": None})

        def fundrawtransaction(self, raw, opts):
            tx = json.loads(raw)
            tx["fee"] = [opts["fee_asset"], self.prep_fee]
            self.funded.append(tx)
            return {"hex": json.dumps(tx), "fee": self.prep_fee / COIN,
                    "changepos": -1}

        def decoderawtransaction(self, raw):
            tx = json.loads(raw)
            vout = [{"value": float(v), "asset": o["asset"], "n": i,
                     "scriptPubKey": {"hex": "0014" + "00" * 20}}
                    for i, o in enumerate(tx["outs"])
                    for k, v in o.items() if k != "asset"]
            if tx["fee"]:
                vout.append({"value": tx["fee"][1] / COIN, "asset": tx["fee"][0],
                             "n": len(vout), "scriptPubKey": {"hex": "", "type": "fee"}})
            return {"vout": vout}

        def blindrawtransaction(self, raw):
            return raw

        def signrawtransactionwithwallet(self, raw):
            self.signed += 1
            return {"hex": raw, "complete": True}

        def sendrawtransaction(self, raw):
            self.sent += 1
            for o in json.loads(raw)["outs"]:
                amount = next(v for k, v in o.items() if k != "asset")
                self.unspent.append({"txid": "%064x" % (1000 + len(self.unspent)),
                                     "vout": 0, "spendable": True,
                                     "asset": o["asset"], "amount": amount})
            return "%064x" % self.sent

        def dumpassetlabels(self):
            return {"gold": gold, "usdx": usdx}

        def getfeeexchangerates(self):
            return dict(self.rates)

        def getnetworkinfo(self):
            return {"relayfee": 0.000001}

        def listunspent(self, minconf=0):
            return list(self.unspent)

        def lockunspent(self, unlock, coins):
            return True

        def getnewaddress(self, *a):
            return "addr"

        def getaddressinfo(self, a):
            return {"unconfidential": a}

    node = Node()
    plan = V2.liquidation_plan(t, 350 * COIN, 160 * COIN, price)
    ok, fa, fa_atoms, fee_cost, profit, why = L2.liquidation_economics(
        node, t, plan, price, min_profit=0, fee_asset=gold)
    check("a cross-asset fee is judged, and the atoms it was judged at come back",
          ok and fa == gold and fa_atoms > 0, why)

    def spend_of(fee, seized=None, repaid=None, fee_asset=None):
        tx = m.CTransaction()
        tx.vout = [V2._out(m, 350 * COIN - plan["seized"], "5120" + "33" * 32, gold),
                   V2._out(m, plan["repaid"] if repaid is None else repaid, t.lender_spk, usdx),
                   V2._out(m, 1, "5120" + "44" * 32, "cc" * 32),
                   V2._out(m, plan["seized"] if seized is None else seized, taker, gold),
                   V2._fee(m, fee, fee_asset or gold)]
        return type("S", (), {"tx": tx, "summary": {}})()

    seen = {}

    def compose(fee_asset=None, fee_amount=None, before_prepare=None):
        seen.update(fee_asset=fee_asset, fee_amount=fee_amount)
        fee = fee_amount if fee_amount is not None else V2.fee_for(node, fee_asset, "liquidate")
        return spend_of(fee)

    node.rates = {"gold": COIN // 4, "usdx": COIN}      # gold fees now cost 4x the atoms
    check("(the rate moved: the same fee priced now is larger)",
          V2.fee_for(node, gold, "liquidate") > fa_atoms)
    s, why = L2._compose_checked(node, t, plan, price, 0, fa, fa_atoms,
                                 bytes.fromhex(taker), compose)
    check("composition is handed the fee the liquidation was judged at, not "
          "one priced again", seen.get("fee_amount") == fa_atoms and s is not None,
          f"{seen} {why}")
    node.rates = {"gold": 4 * COIN, "usdx": COIN}       # each gold atom worth 4x the debt
    ok2, _fa, _at, _fc, prof2, _w = L2.liquidation_economics(
        Node(), t, plan, price, min_profit=0, fee_asset=gold, fee_amount=fa_atoms)
    s, why = L2._compose_checked(node, t, plan, price, prof2, fa, fa_atoms,
                                 bytes.fromhex(taker), compose)
    check("a fee whose value moved past the floor since it was judged is "
          "refused before signing", s is None and "unprofitable as composed" in why, why)
    node.rates = {"gold": COIN, "usdx": COIN}

    ok_c, prof_c, why_c = L2.composed_economics(node, t, spend_of(fa_atoms), plan, price,
                                                taker, fa, fa_atoms, min_profit=profit)
    check("the composed transaction at exactly the judged numbers clears the floor",
          ok_c and prof_c == profit, why_c)
    for label, sp in (("a different fee", spend_of(fa_atoms + 1)),
                      ("a fee in another asset", spend_of(fa_atoms, fee_asset=usdx)),
                      ("a smaller seizure", spend_of(fa_atoms, seized=plan["seized"] - 1)),
                      ("a larger repayment", spend_of(fa_atoms, repaid=plan["repaid"] + 1))):
        ok_x, _p, why_x = L2.composed_economics(node, t, sp, plan, price, taker, fa,
                                                fa_atoms, min_profit=0)
        check(f"a composed transaction with {label} than judged is refused",
              not ok_x, why_x)
    ok_e, _p, why_e = L2.composed_economics(node, t, spend_of(fa_atoms), plan, price,
                                            taker, fa, fa_atoms, min_profit=profit,
                                            extra_cost=1)
    check("and coins prepared for it count against the floor",
          not ok_e and "preparing coins" in why_e, why_e)

    # The wallet holds only blinded coins, so funding means preparing explicit
    # ones first -- two sends, each with a fee of its own.
    node.unspent = [{"txid": "d1" * 32, "vout": 0, "spendable": True, "asset": usdx,
                     "amount": 1_000, "amountblinder": "11" * 32},
                    {"txid": "d2" * 32, "vout": 0, "spendable": True, "asset": gold,
                     "amount": 1_000, "amountblinder": "11" * 32}]
    need = {usdx: plan["repaid"], gold: fa_atoms}

    def compose_funded(fee_asset=None, fee_amount=None, before_prepare=None):
        V.select_funding(node, need, prep_fee_asset=fee_asset, before_prepare=before_prepare)
        return spend_of(fee_amount)

    node.sent = 0
    try:
        L2._compose_checked(node, t, plan, price, profit, fa, fa_atoms,
                            bytes.fromhex(taker), compose_funded)
        check("preparing coins that would take the profit under the floor is "
              "refused", False, "composed")
    except V2.V2Error as e:
        check("preparing coins that would take the profit under the floor is "
              "refused before anything is broadcast",
              node.sent == 0 and node.signed == 0
              and "not preparing coins" in str(e), str(e))

    # The guard is handed the fee the funded preparing transaction carries,
    # not the static estimate for a `fund` send -- and that fee, as paid, is
    # what the composed transaction is then judged with.
    from pignus import fees as F
    estimate = F.fee_atoms(F.fee_table(node)["rates"][gold], F.VSIZE["fund"])
    blinded = list(node.unspent)
    for prep_fee, label in ((estimate * 7, "far above"), (estimate // 3, "below")):
        node.unspent = list(blinded)
        node.prep_fee = prep_fee
        node.sent = node.signed = 0
        node.funded.clear()
        seen_fee = []
        spent = {"cost": 0}
        inner = L2._prep_guard(node, t, plan, price, 0, fa, fa_atoms, spent)

        def watching(asset, atoms_, wants, inner=inner, seen_fee=seen_fee):
            seen_fee.append((asset, atoms_))
            return inner(asset, atoms_, wants)
        V.select_funding(node, need, prep_fee_asset=fa, before_prepare=watching)
        check(f"a preparing fee {label} the estimate is the one the guard "
              f"judges", seen_fee == [(gold, prep_fee)] and node.sent == 1
              and len(node.funded) == 1 and node.funded[0]["fee"] == [gold, prep_fee],
              f"{seen_fee} {node.funded}")
        check(f"and the one counted against the floor ({label})",
              spent["cost"] == L2.fee_in_debt_atoms(node, t, gold, prep_fee),
              str(spent))
    check("one preparing transaction pays every asset short",
          sorted(o["asset"] for o in node.funded[0]["outs"]) == sorted(need),
          str(node.funded[0]["outs"]))

    node.unspent = list(blinded)
    node.prep_fee = estimate * 5
    node.sent = 0
    s, why = L2._compose_checked(node, t, plan, price, 0, fa, fa_atoms,
                                 bytes.fromhex(taker), compose_funded)
    paid = L2.fee_in_debt_atoms(node, t, gold, estimate * 5)
    check("the composed transaction is judged with the preparing fee actually "
          "paid", s is not None and node.sent == 1
          and s.summary["prepare_cost"] == paid
          and s.summary["profit"] == profit - paid,
          f"{why} {getattr(s, 'summary', None)} paid={paid}")
    node.unspent = list(blinded)
    node.sent = 0
    try:
        L2._compose_checked(node, t, plan, price, profit - paid + 1, fa,
                            fa_atoms, bytes.fromhex(taker), compose_funded)
        check("a preparing fee that leaves the profit one atom under the "
              "floor is never broadcast", False, "composed")
    except V2.V2Error as e:
        check("a preparing fee that leaves the profit one atom under the "
              "floor is never broadcast", node.sent == 0, str(e))

    node.unspent = list(blinded)
    node.sent = node.signed = 0

    def refuse(*_a):
        raise RuntimeError("no")
    try:
        V.prepare_explicit(node, {usdx: 5_000}, gold, before_send=refuse)
        check("prepare_explicit stops before signing when told to", False)
    except RuntimeError:
        check("prepare_explicit stops before signing when told to",
              node.signed == 0 and node.sent == 0)
    spent = {"cost": 0}
    guard = L2._prep_guard(node, t, plan, price, 0, fa, fa_atoms, spent)
    guard(gold, 500, {usdx: 1})
    guard(usdx, 300, {gold: 1})
    check("a preparing fee the profit can carry is accepted and counted, in "
          "the debt asset", spent["cost"] == 800, str(spent))
    try:
        guard(gold, 10 ** 15, {usdx: 1})
        check("and one it cannot is not", False)
    except V2.V2Error:
        check("and one it cannot is not", spent["cost"] == 800)


if __name__ == "__main__":
    sys.exit(main())
