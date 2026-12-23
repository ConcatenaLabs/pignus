#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""What a native-BTC seizure is judged on, and what the book may say about it.

Tier B has no covenant: the oracle's co-signature IS the seizure, so every
check it makes before signing is the whole of the borrower's protection, and
every way of fooling one of them is a way of taking repaid collateral.

  1. The repayment address is built from the borrower's Sequentia payout,
     which is in no Bitcoin script. It is believed only under the borrower's
     own signed acceptance of the take, and a seizure whose repayment address
     cannot be derived from that is refused -- never judged without the check.
  2. A take is matched to the loan by the payment hash the lender reported and
     the lender key the vault names. A borrower's own offer carrying a real
     loan's hash inside its `loan` cannot stand in for the real take, and the
     book keeps nothing in an offer's `loan` the lender did not sign.
  3. One missed `gettxout` does not unfund a take or end it, and nothing that
     decided on an older status overwrites a newer one.
  4. Repayments are scanned on a thread of the book's own, one pass at a time;
     a listing serves what the last pass found and never runs one.
  5. A book with no Sequentia node records no repayment on a report alone.
"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, ROOT)

from pignus import adaptor as A                  # noqa: E402
from pignus import btc_collateral as BC          # noqa: E402
from pignus import btc_relay as R                # noqa: E402
from pignus.book import Book                     # noqa: E402

BIN = os.path.join(ROOT, "bin")
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def load(name, path):
    spec = importlib.util.spec_from_loader(
        name, importlib.machinery.SourceFileLoader(name, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def offer_terms(lender_x, **over):
    """A lender's half of a loan: exactly the fields an offer signs."""
    d = dict(btc_amount=20_000, lender_x=lender_x, oracle_x="22" * 32,
             recover_after=104_600, debt_asset="11" * 32, debt=10_500_000_000,
             principal=10_000_000_000, repay_deadline=143_200,
             abort_after=100_300, upgrade_fee=10_000, d_refund=100_720,
             lender_prog="cc" * 20, lender_ver=0, market="BTC/USDX",
             strike=42_000 * 100_000, price_scale=100_000)
    d.update(over)
    return d


class Party:
    """A loan as taken: the lender's offer, the borrower's acceptance."""

    def __init__(self, lots=2):
        self.lsec, self.bsec = A.new_secret(), A.new_secret()
        self.lender_x = A.xonly_pubkey(self.lsec).hex()
        self.borrower_x = A.xonly_pubkey(self.bsec).hex()
        self.h_w = BC.sha256(os.urandom(32)).hex()
        self.t = os.urandom(32)
        self.payment_hash = BC.sha256(self.t).hex()
        self.lots = lots
        self.offer = offer_terms(self.lender_x)
        self.market = self.offer["market"]
        self.offer_sig = R.sign_offer(self.lsec, self.offer, self.market, lots)
        self.oid = R.offer_id(self.offer, self.market, lots)
        self.prevault = ("%064x" % int.from_bytes(os.urandom(8), "big"), 0)
        self.prog, self.ver = "dd" * 20, 0
        self.take_auth = R.sign_take(
            self.bsec, btc_offer_id=self.oid, borrower_x=self.borrower_x,
            h_w=self.h_w, borrower_prog=self.prog, borrower_ver=self.ver,
            prevault_txid=self.prevault[0], prevault_vout=self.prevault[1])

    def loan(self, **over):
        d = dict(self.offer, borrower_x=self.borrower_x, h_w=self.h_w,
                 borrower_prog=self.prog, borrower_ver=self.ver,
                 payment_hash=self.payment_hash)
        d.update(over)
        return BC.loan_from_dict(d)


class FakeSeq:
    """A Sequentia node holding, at most, one confirmed repayment."""

    def __init__(self, tip=100_000):
        self.tip = tip
        self.paid = None            # (spk hex, atoms, asset)
        self.calls = []

    def getblockcount(self):
        return self.tip

    def getdescriptorinfo(self, d):
        return {"descriptor": d}

    def scantxoutset(self, action, descs):
        self.calls.append("scantxoutset")
        want = {d[4:d.index(")")] for d in descs}
        out = []
        if self.paid and self.paid[0] in want:
            out.append({"txid": "ab" * 32, "vout": 0, "amount": self.paid[1] / 1e8,
                        "asset": self.paid[2], "height": self.tip - 2})
        return {"success": True, "height": self.tip, "unspents": out}

    def getrawmempool(self):
        return []

    def getblockhash(self, h):
        return "%064x" % h

    def getblock(self, bh, verbosity=2):
        return {"hash": bh, "tx": []}

    def gettxout(self, txid, vout, mempool=True):
        return None


# ---------------------------------------------------------------- the payout

def payout_cases(oracle_mod):
    print("\n== the repayment address comes only from what the borrower signed ==")
    p = Party()
    loan = p.loan()
    got = BC.borrower_payout_from_take(loan, p.take_auth, p.lots, *p.prevault)
    check("the borrower's own payout is read from their acceptance",
          got == (p.prog, p.ver), str(got))

    def refused(ln, auth=None, lots=None, prevault=None, why=""):
        try:
            BC.borrower_payout_from_take(
                ln, p.take_auth if auth is None else auth,
                p.lots if lots is None else lots, *(prevault or p.prevault))
            return False
        except ValueError as e:
            return why in str(e)

    check("a borrower_prog the lender substituted does not verify",
          refused(p.loan(borrower_prog="ab" * 20), why="does not verify"))
    check("nor does a witness version the borrower never chose",
          refused(p.loan(borrower_prog="dd" * 32, borrower_ver=1),
                  why="does not verify"))
    check("an omitted borrower_prog is refused, not skipped",
          refused(p.loan(borrower_prog=""), why="cannot be derived"))
    check("and so is a request with no acceptance at all",
          refused(loan, auth="", why="take_auth"))
    check("an acceptance under another offer's lot count does not verify",
          refused(loan, lots=p.lots + 1, why="does not verify"))
    check("nor one over another pre-vault outpoint",
          refused(loan, prevault=("ee" * 32, 0), why="does not verify"))
    req = BC.seize_request(loan, "aa" * 32, 0, b"\x00\x14" + b"\xee" * 20, 1000)
    req.update(take_auth=p.take_auth, offer_lots=p.lots,
               prevault_txid=p.prevault[0], prevault_vout=p.prevault[1])
    check("a seizure request yields the same payout",
          BC.seize_request_payout(req) == (p.prog, p.ver))
    swapped = BC.loan_from_dict(dict(BC.loan_to_dict(loan), borrower_prog="ab" * 20))
    check("swapping the payout leaves the seizure sighash unchanged, which is "
          "why the sighash could never catch it",
          BC.seize_sighash(swapped, "aa" * 32, 0, b"\x00\x14" + b"\xee" * 20, 1000)
          == BC.seize_sighash(loan, "aa" * 32, 0, b"\x00\x14" + b"\xee" * 20, 1000))

    node = FakeSeq()
    try:
        BC.repayment_on_chain(node, p.loan(borrower_prog=""))
        check("a repayment scan with no payout to build the address from "
              "raises rather than reporting nothing found", False, "returned")
    except ValueError:
        check("a repayment scan with no payout to build the address from "
              "raises rather than reporting nothing found",
              "scantxoutset" not in node.calls)

    print("\n== the oracle refuses a seizure it cannot check for repayment ==")
    o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
    o.node = FakeSeq()
    o.node.paid = (loan.repayment_spk().hex(), int(loan.debt), loan.debt_asset)
    kw = dict(take_auth=p.take_auth, offer_lots=p.lots,
              prevault_txid=p.prevault[0], prevault_vout=p.prevault[1])

    def outcome(loan_d, **k):
        try:
            o._repayment_absent_on_chain(loan_d, **{**kw, **k})
            return "clear"
        except SystemExit as e:
            return str(e)

    got = outcome(BC.loan_to_dict(loan))
    check("a repaid loan, read at the address the borrower signed, is refused",
          "shows a repayment" in got, got[:160])
    got = outcome(BC.loan_to_dict(swapped))
    check("the same loan with the lender's own borrower_prog is refused, not "
          "co-signed against an address nobody paid",
          "cannot be derived" in got and "shows a repayment" not in got, got[:160])
    got = outcome(dict(BC.loan_to_dict(loan), borrower_prog=""))
    check("and so is one that leaves borrower_prog out",
          "cannot be derived" in got, got[:160])
    got = outcome(BC.loan_to_dict(loan), take_auth="")
    check("and one with no borrower acceptance", "cannot be derived" in got,
          got[:160])
    o.node.paid = None
    check("an unpaid loan under a genuine acceptance is clear",
          outcome(BC.loan_to_dict(loan)) == "clear")


# ------------------------------------------------------------ the take match

def match_cases(oracle_mod):
    print("\n== a take is the loan's only on the lender's hash and key ==")
    p = Party()
    loan = BC.loan_to_dict(p.loan())
    attacker = A.xonly_pubkey(A.new_secret()).hex()
    genuine = {"take_id": "real", "status": "live", "payment_hash": p.payment_hash,
               "loan": dict(loan)}
    # The borrower's own offer, under their own lender key, carrying the real
    # loan's hash and commitment inside `loan` -- and a take of it parked at
    # the first step, which is what used to block every seizure.
    spoof_inner = {"take_id": "spoof1", "status": "requested", "payment_hash": "",
                   "borrower_x": p.borrower_x,
                   "loan": dict(offer_terms(attacker), borrower_x=p.borrower_x,
                                h_w=p.h_w, payment_hash=p.payment_hash)}
    spoof_top = {"take_id": "spoof2", "status": "requested",
                 "payment_hash": p.payment_hash, "borrower_x": p.borrower_x,
                 "loan": dict(offer_terms(attacker), borrower_x=p.borrower_x)}
    wrong_lender_only = {"take_id": "spoof3", "status": "requested",
                         "payment_hash": "",
                         "loan": dict(loan, payment_hash=p.payment_hash)}
    takes = [spoof_inner, spoof_top, wrong_lender_only, genuine]
    got = oracle_mod.Oracle._takes_of(loan, takes)
    check("only the take under the loan's own lender key and reported hash "
          "matches", [t["take_id"] for t in got] == ["real"],
          str([t["take_id"] for t in got]))
    check("no take matches a loan naming no payment hash",
          oracle_mod.Oracle._takes_of(dict(loan, payment_hash=""), takes) == [])

    o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
    o.book = "http://book.invalid"
    o.BOOK_SCAN_WAIT, o.BOOK_SCAN_POLL = 0.5, 0.02
    answers = []
    o._book_takes = lambda: answers.pop(0) if len(answers) > 1 else answers[0]

    def judge(*bodies):
        answers[:] = list(bodies)
        try:
            return o._take_is_live(loan)
        except SystemExit as e:
            return str(e)

    got = judge({"takes": takes})
    check("a borrower's spoofed take beside the real one does not hold the "
          "seizure off", isinstance(got, dict) and got["take_id"] == "real",
          str(got)[:160])
    got = judge({"takes": [spoof_inner, spoof_top]})
    check("and without the real one the book serves no take for the loan",
          isinstance(got, str) and "serves no take" in got, str(got)[:160])

    print("\n== the oracle acts only on a book that has looked since it asked ==")
    stale = dict(genuine, repay_checked_at=90.0)
    fresh = dict(genuine, repay_checked_at=101.0)
    scan = {"started_at": 90.0, "finished_at": 91.0}
    got = judge({"takes": [stale], "now": 100.0, "repayment_scan": scan},
                {"takes": [stale], "now": 100.5, "repayment_scan": scan},
                {"takes": [fresh], "now": 102.0, "repayment_scan": scan})
    check("a live take checked before the question is asked about again, and "
          "judged once it has been checked since",
          isinstance(got, dict) and got.get("repay_checked_at") == 101.0,
          str(got)[:160])
    claimed = dict(genuine, status="claimed", claim_txid="cd" * 32,
                   repay_checked_at=101.0)
    got = judge({"takes": [stale], "now": 100.0, "repayment_scan": scan},
                {"takes": [claimed], "now": 102.0, "repayment_scan": scan})
    check("and a repayment the fresh pass found is refused",
          isinstance(got, str) and "records a repayment" in got, str(got)[:160])
    got = judge({"takes": [stale], "now": 100.0, "repayment_scan": scan})
    check("a book that never gets round to the loan is refused, not believed",
          isinstance(got, str) and "has not checked" in got, str(got)[:160])
    got = judge({"takes": [genuine]})
    check("a book that watches no Sequentia node is judged on its word alone",
          isinstance(got, dict) and got["take_id"] == "real", str(got)[:160])
    signed = dict(genuine, status="signed")
    t0 = time.monotonic()
    got = judge({"takes": [signed], "now": 100.0, "repayment_scan": scan})
    check("a take that is not live is refused at once, without waiting",
          isinstance(got, str) and "not live" in got
          and time.monotonic() - t0 < 0.4, str(got)[:160])


# -------------------------------------------------- a funding that blinks

class FakeBtc:
    def __init__(self):
        self.utxos = {}
        self.fail = False

    def gettxout(self, txid, vout, mempool=True):
        if self.fail:
            raise RuntimeError("node restarting")
        return self.utxos.get((txid, int(vout)))


def funding_cases(pignusd):
    print("\n== a missed gettxout does not unfund or end a take ==")
    work = tempfile.mkdtemp(prefix="pignus-funding-")
    try:
        book = Book(os.path.join(work, "book.json"))
        p = Party()
        book.put_btc_offer({"btc_offer_id": p.oid, "loan": dict(p.offer),
                            "market": p.market, "lots": 4, "status": "open"})
        s = pignusd.Service.__new__(pignusd.Service)
        s.book = book
        s.btc_node = FakeBtc()
        s._btc_funding_checked = {}
        s._btc_funding_misses = {}
        ln = p.loan()
        coin = {"value": ln.prevault_value() / 1e8,
                "scriptPubKey": {"hex": ln.prevault_spk().hex()},
                "confirmations": 0}
        t0 = 1_800_000_000

        def take(tid, signed_at, prevault):
            book.btc_takes[tid] = {
                "take_id": tid, "btc_offer_id": p.oid, "status": "signed",
                "created": signed_at, "signed_at": signed_at,
                "loan": BC.loan_to_dict(ln), "borrower_x": p.borrower_x,
                "prevault_txid": prevault, "prevault_vout": 0}
            return tid

        def probe(tid, at):
            return s.check_btc_take_funded(book.btc_take(tid), force=True, now=at)

        a = take("a", t0 - 100, "a1" * 32)
        s.btc_node.utxos[("a1" * 32, 0)] = coin
        probe(a, t0)
        check("a pre-vault on Bitcoin marks the take funded",
              book.btc_take(a).get("btc_funded") is True)
        del s.btc_node.utxos[("a1" * 32, 0)]
        kept = probe(a, t0 + 10)
        check("one miss keeps it funded", kept and book.btc_take(a)["btc_funded"])
        probe(a, t0 + 20)
        probe(a, t0 + 30)
        check("three quick misses inside a minute still keep it",
              book.btc_take(a)["btc_funded"] is True)
        s.btc_node.utxos[("a1" * 32, 0)] = coin
        probe(a, t0 + 40)
        check("an answer again resets the count",
              "a" not in s._btc_funding_misses and book.btc_take(a)["btc_funded"])
        del s.btc_node.utxos[("a1" * 32, 0)]
        for at in (t0 + 50, t0 + 80, t0 + 120):
            probe(a, at)
        rec = book.btc_take(a)
        check("misses confirmed over a minute unfund it -- but a take signed "
              "minutes ago is not ended", rec["btc_funded"] is False
              and rec["status"] == "signed", str(rec.get("status")))
        s.btc_node.fail = True
        before = s._btc_funding_misses.get(a)
        probe(a, t0 + 200)
        check("a node that cannot answer is not counted as a miss",
              s._btc_funding_misses.get(a) == before)
        s.btc_node.fail = False

        b = take("b", t0 - 2000, "b1" * 32)
        probe(b, t0)
        check("a long-unfunded signed take survives a single miss",
              book.btc_take(b)["status"] == "signed")
        for at in (t0 + 30, t0 + 61):
            probe(b, at)
        check("and expires once the misses are confirmed",
              book.btc_take(b)["status"] == "expired")

        c = take("c", t0 - 2000, "c1" * 32)
        old_copy = book.btc_take(c)
        book.update_btc_take(c, status="disbursed", disbursement_txid="dd" * 32)
        for at in (t0, t0 + 30, t0 + 61):
            s.check_btc_take_funded(old_copy, force=True, now=at)
        check("a take that went on to be disbursed while it was being looked "
              "at is never expired", book.btc_take(c)["status"] == "disbursed",
              book.btc_take(c)["status"])
        d = take("d", t0 - 2000, "d1" * 32)
        book.update_btc_take(d, btc_funded=True)
        funded_copy = book.btc_take(d)
        book.update_btc_take(d, status="live")
        for at in (t0, t0 + 30, t0 + 61):
            s.check_btc_take_funded(funded_copy, force=True, now=at)
        check("nor is a live one's funding flag cleared by a stale read",
              book.btc_take(d)["status"] == "live"
              and book.btc_take(d)["btc_funded"] is True)

        print("\n== the book's own compare-and-set ==")
        e = take("e", t0 - 2000, "e1" * 32)
        check("expire_unfunded_signed ends an old unfunded signed take",
              book.expire_unfunded_signed(e, 900, now=t0) is True
              and book.btc_take(e)["status"] == "expired")
        f = take("f", t0 - 100, "f1" * 32)
        check("but not a young one", not book.expire_unfunded_signed(f, 900, now=t0))
        book.update_btc_take(f, btc_funded=True)
        check("nor a funded one",
              not book.expire_unfunded_signed(f, 900, now=t0 + 5000))
        book.update_btc_take(f, status="live")
        check("nor one that has moved on",
              not book.expire_unfunded_signed(f, 900, now=t0 + 5000)
              and book.btc_take(f)["status"] == "live")
        check("update_btc_take_if writes nothing when the status has moved",
              book.update_btc_take_if(f, "signed", btc_funded=False) is None
              and book.btc_take(f)["btc_funded"] is True)
        check("and writes when it has not",
              book.update_btc_take_if(f, "live", note="x")["note"] == "x")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------- one scan at a time, off-path

def scan_unit_cases(pignusd):
    print("\n== a scan already in progress is waited out, not reported ==")

    class Busy:
        def __init__(self, busy, other=None):
            self.busy, self.other, self.n = busy, other, 0

        def scantxoutset(self, action, descs):
            self.n += 1
            if self.other:
                raise RuntimeError(self.other)
            if self.n <= self.busy:
                raise RuntimeError("Scan already in progress, use action "
                                   "\"abort\" or \"status\"")
            return {"height": 7, "unspents": []}

    n = Busy(2)
    check("two busy answers, then the scan",
          BC.scan_utxos(n, ["raw(00)"], wait=0)["height"] == 7 and n.n == 3)
    try:
        BC.scan_utxos(Busy(0, other="Invalid descriptor"), ["raw(zz)"], wait=0)
        check("any other failure propagates", False, "swallowed")
    except RuntimeError:
        check("any other failure propagates", True)
    try:
        BC.scan_utxos(Busy(99), ["raw(00)"], retries=2, wait=0)
        check("a node busy for longer than the retries is a failure", False)
    except RuntimeError:
        check("a node busy for longer than the retries is a failure", True)

    s = pignusd.Service.__new__(pignusd.Service)
    s._lock = threading.RLock()
    s._repay_scan_lock = threading.Lock()
    s._repay_scan_wake = threading.Event()
    s._repay_scan = {"running_since": None, "started_at": None,
                     "finished_at": None, "checked": 0, "failed": 0}
    s._repay_checked = {}
    s.poll_interval = 3600
    s.node = object()
    work = tempfile.mkdtemp(prefix="pignus-scan-")
    try:
        s.book = Book(os.path.join(work, "book.json"))
        runs = []
        s.sync_btc_repayments = lambda takes=None, started=None: (
            runs.append(started) or (0, 0))
        s._repay_scan_lock.acquire()
        check("a pass already running is never joined by a second",
              s.scan_btc_repayments() is False and runs == [])
        s._repay_scan_lock.release()
        check("and runs once it is not", s.scan_btc_repayments() is True
              and len(runs) == 1 and s.repay_scan_view()["started_at"] == runs[0])
        s.request_btc_repay_scan()
        check("asking for a pass only wakes the scanner",
              s._repay_scan_wake.is_set() and len(runs) == 1)
        s.node = None
        check("a book with no node runs none and says so",
              s.scan_btc_repayments() is False and s.repay_scan_view() is None)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------- against pignusd

def _rpc_server(handler_fn):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
            try:
                res, err = handler_fn(req["method"], req.get("params") or []), None
            except Exception as e:                      # noqa: BLE001
                res, err = None, {"code": -1, "message": str(e)}
            raw = json.dumps({"result": res, "error": err, "id": req.get("id")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def _http(method, url, body=None, timeout=20):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _start_pignusd(work, book_path, rpc_url=None, tag="d"):
    port = free_port()
    cfg = {"listen": f"127.0.0.1:{port}", "book": book_path, "oracle": "",
           "registry": "", "markets": [], "poll": 3600,
           "trusted_proxies": ["127.0.0.1"]}
    if rpc_url:
        cfg["rpc"] = {"url": rpc_url}
    cfg_path = os.path.join(work, f"{tag}.json")
    json.dump(cfg, open(cfg_path, "w"))
    proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                             "--config", cfg_path], stdout=subprocess.DEVNULL,
                            stderr=open(os.path.join(work, f"{tag}.log"), "w"))
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if _http("GET", base + "/healthz")[0] in (200, 503):
                break
        except Exception:                               # noqa: BLE001
            time.sleep(0.25)
    return proc, base


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _seed_book(path, parties, status="live"):
    """A book holding each party's offer and one take of it at `status`."""
    raw = {"btc_offers": {}, "btc_takes": {}}
    now = int(time.time())
    for i, p in enumerate(parties):
        raw["btc_offers"][p.oid] = {
            "btc_offer_id": p.oid, "loan": dict(p.offer), "market": p.market,
            "lots": p.lots, "offer_sig": p.offer_sig, "status": "open",
            "created": now, "lots_taken": 0}
        tid = f"take{i:04d}"
        raw["btc_takes"][tid] = {
            "take_id": tid, "btc_offer_id": p.oid, "status": status,
            "loan": BC.loan_to_dict(p.loan()), "borrower_x": p.borrower_x,
            "payment_hash": p.payment_hash, "take_auth": p.take_auth,
            "prevault_txid": p.prevault[0], "prevault_vout": p.prevault[1],
            "created": now, "updated": now, "signed_at": now}
    json.dump(raw, open(path, "w"))


def offline_book_cases():
    print("\n== a book without a node: offers trimmed, repayments not taken on "
          "a word ==")
    work = tempfile.mkdtemp(prefix="pignus-nonode-")
    proc = None
    try:
        p = Party()
        book_path = os.path.join(work, "book.json")
        _seed_book(book_path, [p])
        proc, base = _start_pignusd(work, book_path)

        txid = "ab" * 32
        code, body = _http("POST", base + "/v1/btc/repaid", {
            "take_id": "take0000", "txid": txid, "vout": 0,
            "auth": R.sign_report(p.bsec, R.REPAID_TAG, "take0000",
                                  txid=txid, vout=0)})
        _, tk = _http("GET", base + "/v1/btc/take/take0000")
        check("a borrower-signed repayment report is refused by a book that "
              "cannot check it on chain", code == 503 and "no Sequentia node"
              in body.get("error", ""), f"{code} {body}")
        check("and records nothing on the take", tk["status"] == "live"
              and not tk.get("repay_txid") and not tk.get("repaid_txid"),
              json.dumps(tk)[:200])
        _, listing = _http("GET", base + "/v1/btc/takes?oracle_x=" + "22" * 32)
        check("its listing says nothing about scans it does not run",
              "repayment_scan" not in listing and "now" not in listing)

        q = Party()
        stuffed = dict(q.offer, payment_hash=p.payment_hash, h_w=p.h_w,
                       borrower_x=p.borrower_x, junk="x" * 50)
        code, rec = _http("POST", base + "/v1/btc/offers", {
            "loan": stuffed, "lots": q.lots, "market": q.market,
            "offer_sig": R.sign_offer(q.lsec, stuffed, q.market, q.lots)})
        check("an offer with fields beside its signed terms is accepted",
              code == 200, f"{code} {rec}")
        _, got = _http("GET", base + f"/v1/btc/offer/{rec.get('btc_offer_id')}")
        kept = set((got.get("loan") or {}))
        check("but stored with exactly the terms its signature covers",
              kept <= set(R.OFFER_FIELDS)
              and not kept & {"payment_hash", "h_w", "borrower_x", "junk"},
              str(sorted(kept)))
        check("under the id and signature of those terms",
              got.get("btc_offer_id") == R.offer_id(got["loan"], q.market, q.lots)
              and R.verify_offer(got["loan"], q.market, q.lots, got["offer_sig"]))

        # A take of that offer carries none of it into its own loan.
        bsec = A.new_secret()
        bx = A.xonly_pubkey(bsec).hex()
        hw = BC.sha256(os.urandom(32)).hex()
        ptx = "%064x" % 0x7777
        ln0 = BC.loan_from_dict(dict(got["loan"], borrower_x=bx, h_w=hw,
                                     borrower_prog="dd" * 20, borrower_ver=0))
        oid = got["btc_offer_id"]
        code, tk = _http("POST", base + "/v1/btc/take", {
            "btc_offer_id": oid, "borrower_x": bx,
            "borrower_seq_spk": "0014" + "dd" * 20,
            "borrower_prog": "dd" * 20, "borrower_ver": 0, "h_w": hw,
            "w_seq": 0, "prevault_txid": ptx, "prevault_vout": 0,
            "prevault_value": str(ln0.prevault_value()),
            "reclaim_dest": "0014" + "44" * 20, "reclaim_fee": 3000,
            "take_auth": R.sign_take(bsec, btc_offer_id=oid, borrower_x=bx,
                                     h_w=hw, borrower_prog="dd" * 20,
                                     borrower_ver=0, prevault_txid=ptx,
                                     prevault_vout=0)})
        check("a take of the trimmed offer carries no hash it was not given",
              code == 200 and not (tk.get("loan") or {}).get("payment_hash")
              and not tk.get("payment_hash"), f"{code} {json.dumps(tk)[:200]}")
    finally:
        if proc is not None:
            _stop(proc)
        shutil.rmtree(work, ignore_errors=True)


def scanner_cases():
    print("\n== repayments are scanned off the request path, one pass at a "
          "time ==")
    work = tempfile.mkdtemp(prefix="pignus-scanner-")
    proc = srv = None
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "scans": 0, "busy": 0,
             "paid": None, "tip": 100_000}

    def rpc(m, params):
        if m == "getblockcount":
            return state["tip"]
        if m == "getdescriptorinfo":
            return {"descriptor": params[0]}
        if m == "scantxoutset":
            with lock:
                if state["active"]:
                    state["busy"] += 1
                    raise RuntimeError("Scan already in progress")
                state["active"] += 1
                state["scans"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            try:
                time.sleep(0.2)
                want = {d[4:d.index(")")] for d in params[1]}
                out = []
                paid = state["paid"]
                if paid and paid[0] in want:
                    out.append({"txid": "cd" * 32, "vout": 0,
                                "amount": paid[1] / 1e8, "asset": paid[2],
                                "height": state["tip"] - 1})
                return {"success": True, "height": state["tip"], "unspents": out}
            finally:
                with lock:
                    state["active"] -= 1
        if m in ("getrawmempool", "listunspent"):
            return []
        if m == "gettxout":
            return None
        if m == "getblockhash":
            return "%064x" % int(params[0])
        if m == "getblock":
            return {"hash": params[0], "height": state["tip"], "tx": []}
        raise RuntimeError(f"method {m} not served here")

    try:
        srv, url = _rpc_server(rpc)
        parties = [Party() for _ in range(4)]
        for p in parties:
            p.offer["oracle_x"] = "22" * 32
        book_path = os.path.join(work, "book.json")
        _seed_book(book_path, parties)
        proc, base = _start_pignusd(work, book_path, rpc_url=url)
        q = base + "/v1/btc/takes?oracle_x=" + "22" * 32

        def timed_get(_):
            t0 = time.monotonic()
            code, body = _http("GET", q)
            return code, body, time.monotonic() - t0

        with ThreadPoolExecutor(max_workers=20) as ex:
            got = list(ex.map(timed_get, range(40)))
        slowest = max(d for _, _, d in got)
        check("forty concurrent listings all answer at once, none waiting on "
              "a scan", all(c == 200 for c, _, _ in got) and slowest < 1.5,
              f"slowest {slowest:.2f}s")
        first = got[0][1]
        check("each serves the book's clock and the scanner's state",
              isinstance(first.get("now"), (int, float))
              and isinstance(first.get("repayment_scan"), dict)
              and all("repay_checked_at" in t for t in first["takes"]),
              json.dumps(first)[:240])
        asked = max(b["now"] for _, b, _ in got)
        fresh = None
        for _ in range(80):
            code, body = _http("GET", q)
            if all((t.get("repay_checked_at") or 0) >= asked
                   for t in body["takes"]):
                fresh = body
                break
            time.sleep(0.25)
        check("a pass that began after the listings checks every live take",
              fresh is not None, json.dumps(body)[:240])
        passes = state["scans"] / len(parties)
        check("forty requests cost a pass or two, not forty",
              1 <= passes <= 3, f"{state['scans']} UTXO walks")
        check("and never two walks of the UTXO set at once",
              state["max_active"] == 1 and state["busy"] == 0,
              f"max {state['max_active']}, busy {state['busy']}")

        p = parties[0]
        ln = p.loan()
        state["paid"] = (ln.repayment_spk().hex(), int(ln.debt), ln.debt_asset)
        status = None
        for _ in range(80):
            _, body = _http("GET", q)
            tk = next(t for t in body["takes"] if t["take_id"] == "take0000")
            status = tk["status"]
            if status == "repaid":
                break
            time.sleep(0.25)
        check("a repayment nobody reported is found by the scanner and served",
              status == "repaid", str(status))
    finally:
        if proc is not None:
            _stop(proc)
        if srv is not None:
            srv.shutdown()
        shutil.rmtree(work, ignore_errors=True)


def main():
    oracle_mod = load("pignus_oracle_guards", os.path.join(BIN, "pignus-oracle"))
    pignusd = load("pignusd_guards", os.path.join(BIN, "pignusd"))
    payout_cases(oracle_mod)
    match_cases(oracle_mod)
    funding_cases(pignusd)
    scan_unit_cases(pignusd)
    offline_book_cases()
    scanner_cases()
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
