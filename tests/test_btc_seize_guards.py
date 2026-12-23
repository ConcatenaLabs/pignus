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
  5. A book with no Sequentia node records no repayment on a report alone,
     and an oracle with no Sequentia node of its own does not take such a
     book's "live" as a repayment check.
  6. A repayment scan that could not complete -- an aborted UTXO scan, a
     mempool that could not be read, blocks not walked back to the loan's
     start -- is never read as "no repayment", and records nothing.
  7. What a scan finds is written only onto the take it looked at, with the
     time it looked, in one record: a report that landed while it looked is
     never erased, and a take's state is never served with another state's
     freshness.
  8. A repayment a reorg undoes puts the take back to live; a claim's secret
     is recorded once the claim is buried, by the scanner or a report.
  9. Funding checks of one take take turns; a client's unfunded takes are
     capped under the insert's lock and the cap survives a restart; a lender
     whose Bitcoin node cannot answer keeps every lot it signed held.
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
        h = int(bh, 16)
        b = {"hash": bh, "height": h, "tx": []}
        if h > 0:
            b["previousblockhash"] = "%064x" % (h - 1)
        return b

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
    check("an unpaid loan under a genuine acceptance, searched back to its "
          "start, is clear",
          outcome(BC.loan_to_dict(loan), repay_from=o.node.tip - 10) == "clear")
    got = outcome(BC.loan_to_dict(loan))
    check("but with nothing saying where the loan started, finding nothing "
          "is refused rather than read as unpaid",
          "searched in full" in got, got[:160])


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
    o.node = None
    o.BOOK_SCAN_WAIT, o.BOOK_SCAN_POLL = 0.5, 0.02
    answers = []
    o._book_takes = lambda: answers.pop(0) if len(answers) > 1 else answers[0]

    def judge(*bodies):
        answers[:] = list(bodies)
        try:
            return o._take_is_live(loan)
        except SystemExit as e:
            return str(e)

    watched = {"enabled": True, "started_at": 1.0, "finished_at": 2.0}
    fresh_all = [dict(t, repay_checked_at=10.0) for t in takes]
    got = judge({"takes": fresh_all, "now": 5.0, "repayment_scan": watched})
    check("a borrower's spoofed take beside the real one does not hold the "
          "seizure off", isinstance(got, dict) and got["take_id"] == "real",
          str(got)[:160])
    got = judge({"takes": [spoof_inner, spoof_top]})
    check("and without the real one the book serves no take for the loan",
          isinstance(got, str) and "serves no take" in got, str(got)[:160])

    print("\n== the oracle acts only on a book that has looked since it asked ==")
    stale = dict(genuine, repay_checked_at=90.0)
    fresh = dict(genuine, repay_checked_at=101.0)
    scan = {"enabled": True, "started_at": 90.0, "finished_at": 91.0}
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
    print("\n== a book that does not watch Sequentia is not a repayment check ==")
    got = judge({"takes": [genuine]})
    check("an RPC-less book (no repayment_scan) is refused by default",
          isinstance(got, str) and "does not watch Sequentia" in got,
          str(got)[:160])
    got = judge({"takes": [fresh], "now": 100.0,
                 "repayment_scan": {"enabled": False}})
    check("and so is one that says its scan is not enabled",
          isinstance(got, str) and "does not watch Sequentia" in got,
          str(got)[:160])
    got = judge({"takes": [fresh], "now": 100.0,
                 "repayment_scan": {"started_at": 90.0}})
    check("and one that serves a scan view without saying it is enabled",
          isinstance(got, str) and "does not watch Sequentia" in got,
          str(got)[:160])
    o.node = object()
    got = judge({"takes": [genuine]})
    check("an RPC-less book is taken for the take's status only beside this "
          "oracle's own Sequentia rpc",
          isinstance(got, dict) and got["take_id"] == "real", str(got)[:160])
    o.node = None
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
        s._lock = threading.Lock()
        s._btc_funding_checked = {}
        s._btc_funding_misses = {}
        s._btc_funding_locks = {}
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
            return {"success": True, "height": 7, "unspents": []}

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
    s.back_scan_cap = 200
    s.node = object()
    work = tempfile.mkdtemp(prefix="pignus-scan-")
    try:
        s.book = Book(os.path.join(work, "book.json"))
        runs = []
        s.sync_btc_repayments = lambda takes=None, started=None: (
            runs.append(started) or (0, 0, 0))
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
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass            # a daemon stopped mid-call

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
            h = int(params[0], 16)
            b = {"hash": params[0], "height": h, "tx": []}
            if h > 0:
                b["previousblockhash"] = "%064x" % (h - 1)
            return b
        if m == "getblockheader":
            h = int(params[0], 16)
            return {"hash": params[0], "height": h,
                    "mediantime": 1_700_000_000 + 60 * h}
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


# ------------------------------------------- a Sequentia node with history

class RpcErr(RuntimeError):
    """What pignus.node.Node raises: a message and the node's error code."""

    def __init__(self, code, message):
        super().__init__(f"RPC error {code}: {message}")
        self.code = code


class ChainSeq:
    """A Sequentia node with blocks, a mempool and a UTXO set, answering only
    as a node with no transaction index would. `hash_of` can be changed to
    model a reorg; `scan_answer` replaces scantxoutset's answer; `on_scan`
    runs in the middle of a UTXO scan, which is where another writer lands;
    `on_getblock(height)` runs as a block is read, which is where a reorg
    lands part-way through a walk."""

    def __init__(self, tip=10_000):
        self.tip = tip
        self.blocks = {}            # height -> [tx]
        self.utxos = {}             # (txid, vout) -> (txout dict, height | None)
        self.mempool = {}           # txid -> tx
        self.salt = {}              # height -> int, bumped to reorg a block
        self.scan_answer = None
        self.on_scan = None
        self.rawtx_error = None
        self.gettxout_error = None
        self.on_getblock = None
        self.calls = []

    def _hash(self, h):
        # A reorg at height h changes the hash of every block from h up.
        fork = sum(v for k, v in self.salt.items() if k <= h)
        return "%056x%08x" % (fork, h)

    def getblockcount(self):
        return self.tip

    def getblockhash(self, h):
        if not 0 <= int(h) <= self.tip:
            raise RpcErr(-8, "Block height out of range")
        return self._hash(int(h))

    def getblock(self, bh, verbosity=2):
        h = int(bh[-8:], 16)
        self.calls.append(("getblock", h))
        # The block as it was when its hash was handed out: its parent is
        # the block below on THAT chain, whatever the node names now.
        fork = int(bh[:-8], 16)
        prev = None if h == 0 else "%056x%08x" % (
            fork - self.salt.get(h, 0), h - 1)
        block = {"hash": bh, "height": h, "previousblockhash": prev,
                 "tx": list(self.blocks.get(h, []))}
        if self.on_getblock is not None:
            self.on_getblock(h)
        return block

    def getblockheader(self, bh, verbose=True):
        h = int(bh[-8:], 16)
        return {"hash": bh, "height": h, "mediantime": 1_700_000_000 + 60 * h,
                "confirmations": self.tip - h + 1}

    def getdescriptorinfo(self, d):
        return {"descriptor": d}

    def scantxoutset(self, action, descs):
        self.calls.append(("scantxoutset",))
        if self.on_scan:
            hook, self.on_scan = self.on_scan, None
            hook()
        if self.scan_answer is not None:
            return self.scan_answer
        want = {d[4:d.index(")")] for d in descs}
        out = []
        for (txid, vout), (o, h) in self.utxos.items():
            if h is not None and o["scriptPubKey"]["hex"] in want:
                out.append({"txid": txid, "vout": vout, "amount": o["value"],
                            "asset": o["asset"], "height": h})
        return {"success": True, "height": self.tip, "unspents": out}

    def getrawmempool(self):
        return list(self.mempool)

    def getrawtransaction(self, txid, verbose=True):
        if self.rawtx_error is not None:
            raise self.rawtx_error
        if txid in self.mempool:
            return self.mempool[txid]
        raise RpcErr(-5, "No such mempool transaction")

    def gettxout(self, txid, vout, mempool=True):
        if self.gettxout_error is not None:
            raise self.gettxout_error
        hit = self.utxos.get((txid, int(vout)))
        if hit is None:
            return None
        o, h = hit
        return dict(o, confirmations=0 if h is None else self.tip - h + 1)


def repay_out(loan, amount=None):
    return {"value": (int(loan.debt) if amount is None else amount) / 1e8,
            "asset": loan.debt_asset,
            "scriptPubKey": {"hex": loan.repayment_spk().hex()}}


def claim_tx(txid, repay_txid, secret):
    return {"txid": txid, "vin": [{"txid": repay_txid, "vout": 0,
                                   "txinwitness": [secret.hex(), "20" * 32]}],
            "vout": []}


def scan_service(pignusd, work, node, cap=100):
    s = pignusd.Service.__new__(pignusd.Service)
    s._lock = threading.Lock()
    s.node = node
    s.btc_node = None
    s.back_scan_cap = cap
    s.book = Book(os.path.join(work, "book.json"))
    return s


def seat(s, p, tid, status="live", **extra):
    """One party's offer and a take of it, at `status`, in `s.book`."""
    now = int(time.time())
    s.book.btc_offers[p.oid] = {
        "btc_offer_id": p.oid, "loan": dict(p.offer), "market": p.market,
        "lots": p.lots, "offer_sig": p.offer_sig, "status": "open",
        "created": now, "lots_taken": 0}
    rec = {"take_id": tid, "btc_offer_id": p.oid, "status": status,
           "loan": BC.loan_to_dict(p.loan()), "borrower_x": p.borrower_x,
           "payment_hash": p.payment_hash, "take_auth": p.take_auth,
           "prevault_txid": p.prevault[0], "prevault_vout": p.prevault[1],
           "created": now, "updated": now, "rev": 1}
    rec.update(extra)
    s.book.btc_takes[tid] = rec
    return tid


# -------------------------------------------- what a scan may conclude

def incomplete_scan_cases(pignusd):
    print("\n== an incomplete scan is never a negative answer ==")

    class Answer:
        def __init__(self, res):
            self.res = res

        def scantxoutset(self, action, descs):
            return self.res

    for label, res in (("success: false", {"success": False}),
                       ("an empty answer", {}),
                       ("no answer at all", None),
                       ("success without a list of unspents",
                        {"success": True, "unspents": None}),
                       ("success that is not exactly true",
                        {"success": "yes", "unspents": []})):
        try:
            BC.scan_utxos(Answer(res), ["raw(00)"], wait=0)
            check(f"scan_utxos refuses {label}", False, "returned")
        except BC.RepaymentScanIncomplete:
            check(f"scan_utxos refuses {label}", True)
    got = BC.scan_utxos(Answer({"success": True, "unspents": [], "height": 3}),
                        ["raw(00)"], wait=0)
    check("and passes a complete one through", got["height"] == 3)

    p = Party()
    loan = p.loan()
    node = ChainSeq()
    node.scan_answer = {"success": False}
    try:
        BC.repayment_on_chain(node, loan, since_height=node.tip - 5)
        check("repayment_on_chain does not read an aborted UTXO scan as no "
              "repayment", False, "returned")
    except BC.RepaymentScanIncomplete:
        check("repayment_on_chain does not read an aborted UTXO scan as no "
              "repayment", True)

    node = ChainSeq()
    node.mempool["ee" * 32] = {"txid": "ee" * 32, "vin": [], "vout": []}
    node.mempool["ef" * 32] = None      # listed, then gone

    real = node.getrawtransaction

    def evicted(txid, verbose=True):
        if txid == "ef" * 32:
            raise RpcErr(-5, "No such mempool or blockchain transaction")
        return real(txid, verbose)
    node.getrawtransaction = evicted
    check("a mempool transaction evicted between the listing and the lookup "
          "(RPC -5) is skipped",
          BC.repayment_on_chain(node, loan, since_height=node.tip - 5) is None)
    for err in (RpcErr(-28, "Loading block index"),
                ConnectionRefusedError("connection refused")):
        node = ChainSeq()
        node.mempool["ee" * 32] = {"txid": "ee" * 32, "vin": [], "vout": []}
        node.rawtx_error = err
        try:
            BC.repayment_on_chain(node, loan, since_height=node.tip - 5)
            check(f"a mempool lookup that fails with {type(err).__name__} "
                  f"propagates", False, "returned None")
        except type(err):
            check(f"a mempool lookup that fails with {type(err).__name__} "
                  f"propagates", True)

    work = tempfile.mkdtemp(prefix="pignus-incomplete-")
    try:
        node = ChainSeq()
        s = scan_service(pignusd, work, node)
        tid = seat(s, p, "t1", repay_start_height=node.tip - 10,
                   repay_txid="ab" * 32, repay_vout=0, repaid_txid="ab" * 32)
        node.scan_answer = {"success": False}
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("pignusd counts an aborted UTXO scan as a failed check",
              got == "failed", got)
        check("and neither stamps the take checked nor clears its hint",
              rec.get("repay_checked_at") is None
              and rec.get("repay_txid") == "ab" * 32, json.dumps(rec)[:200])
        node.scan_answer = None
        node.mempool["cc" * 32] = None
        node.rawtx_error = RpcErr(-28, "Verifying blocks")
        got = s.check_btc_repayment(tid)
        check("a mempool that cannot be read is a failed check too, the hint "
              "kept", got == "failed"
              and s.book.btc_take(tid).get("repay_txid") == "ab" * 32, got)
        node.rawtx_error = None
        node.mempool.clear()
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a complete scan that finds nothing clears the hint and stamps",
              got == "checked" and not rec.get("repay_txid")
              and rec.get("repay_checked_at"), json.dumps(rec)[:200])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def snapshot_cases(pignusd):
    print("\n== a take's state and its freshness are one snapshot, and a scan "
          "never erases a newer report ==")
    work = tempfile.mkdtemp(prefix="pignus-snapshot-")
    try:
        p = Party()
        loan = p.loan()
        node = ChainSeq()
        s = scan_service(pignusd, work, node)
        tid = seat(s, p, "t1", repay_start_height=node.tip - 10)

        # A repayment reported (and verified) while the scanner is half-way
        # through looking at the take as it was before.
        def borrower_reports():
            s.book.update_btc_take(tid, repay_txid="cd" * 32, repay_vout=0,
                                   repaid_txid="cd" * 32)
        node.on_scan = borrower_reports
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a scan whose take moved under it writes nothing",
              got == "moved" and rec.get("repay_txid") == "cd" * 32, got)
        check("and stamps nothing: the reported repayment is not served with "
              "the freshness of a look that never saw it",
              rec.get("repay_checked_at") is None, json.dumps(rec)[:200])
        listed = next(t for t in s.book.list_btc_takes() if t["take_id"] == tid)
        check("the listing copies the take and its stamp together",
              listed.get("repay_txid") == "cd" * 32
              and listed.get("repay_checked_at") is None)

        # A zero-confirmation hint X the scanner looks at -- and finds gone --
        # while the borrower reports a newer one, Y.
        s.book.update_btc_take(tid, repay_txid="ab" * 32, repaid_txid="ab" * 32)

        def newer_report():
            s.book.update_btc_take(tid, repay_txid="ef" * 32, repay_vout=1,
                                   repaid_txid="ef" * 32)
        node.on_scan = newer_report
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a scan that found its hint gone does not clear the newer hint "
              "the borrower reported during it",
              got == "moved" and rec.get("repay_txid") == "ef" * 32
              and rec.get("repay_vout") == 1, f"{got} {json.dumps(rec)[:200]}")

        # The next pass sees the newer hint, finds it in the mempool, and
        # stamps the take in the same write.
        node.mempool["ef" * 32] = {"txid": "ef" * 32, "vin": [], "vout": [
            dict(repay_out(loan), n=0), dict(repay_out(loan), n=1)]}
        node.utxos[("ef" * 32, 1)] = (repay_out(loan), None)
        t0 = time.time()
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a look that is not raced records what it found and when it "
              "looked, in one record", got == "checked"
              and rec.get("repay_txid") == "ef" * 32
              and (rec.get("repay_checked_at") or 0) >= t0,
              json.dumps(rec)[:240])
        q = Party()
        tid2 = seat(s, q, "t2", repay_start_height=node.tip - 10)
        rev = s.book.btc_take(tid2)["rev"]
        node.on_scan = lambda: s.book.update_btc_take(tid2, note="lender")
        got = s.check_btc_repayment(tid2)
        rec = s.book.btc_take(tid2)
        check("any write to the take during a scan moves its revision and "
              "voids the scan's write, stamp included",
              got == "moved" and rec["rev"] == rev + 1
              and rec.get("repay_checked_at") is None
              and not rec.get("repay_scan"), f"{got} {json.dumps(rec)[:200]}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def coverage_cases(pignusd, oracle_mod):
    print("\n== absence is believed only over every block since the loan "
          "began ==")
    p = Party()
    loan = p.loan()
    node = ChainSeq(tip=10_000)
    try:
        BC.repayment_on_chain(node, loan)
        check("with no start height, finding nothing is an incomplete scan",
              False, "returned None")
    except BC.RepaymentScanIncomplete:
        check("with no start height, finding nothing is an incomplete scan",
              True)
    try:
        BC.repayment_on_chain(node, loan, since_height=7_000, scan_depth=2000)
        check("a start further back than the window is an incomplete scan",
              False, "returned None")
    except BC.RepaymentScanIncomplete as e:
        check("a start further back than the window is an incomplete scan",
              "7000" in str(e), str(e))
    check("one inside the window is a complete one",
          BC.repayment_on_chain(node, loan, since_height=9_000,
                                scan_depth=2000) is None)
    # A repayment claimed long ago: in no UTXO set, in a block outside the
    # recent window.
    node.blocks[9_300] = [claim_tx("c1" * 32, "r1" * 32, p.t)]
    got = BC.repayment_on_chain(node, loan, since_height=9_000, scan_depth=2000)
    check("a claim older than the recent blocks is found when the walk "
          "reaches the loan's start", got and got["state"] == "claimed"
          and got["claim_txid"] == "c1" * 32, str(got))
    try:
        BC.repayment_on_chain(node, loan, since_height=9_000, scan_depth=500)
        check("and the same claim beyond a short window is never reported as "
              "absent", False, "returned")
    except BC.RepaymentScanIncomplete:
        check("and the same claim beyond a short window is never reported as "
              "absent", True)

    work = tempfile.mkdtemp(prefix="pignus-coverage-")
    try:
        node = ChainSeq(tip=10_000)
        s = scan_service(pignusd, work, node, cap=100)
        tid = seat(s, p, "t1", repay_start_height=9_500)
        node.blocks[9_640] = [claim_tx("c2" * 32, "r2" * 32, p.t)]
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        cov = rec.get("repay_scan") or {}
        check("a take whose blocks are more than one pass's walk is not "
              "stamped checked", got == "incomplete"
              and rec.get("repay_checked_at") is None and rec["status"] == "live",
              f"{got} {json.dumps(rec)[:200]}")
        check("but its watermark moves: the oldest blocks are walked and kept",
              cov.get("from") == 9_500 and cov.get("through") == 9_599
              and cov.get("hash") == node.getblockhash(9_599), str(cov))
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("the next pass walks on from the watermark and finds the old "
              "claim", got == "checked" and rec["status"] == "claimed"
              and rec.get("claim_txid") == "c2" * 32
              and rec.get("secret_t") == p.t.hex(), f"{got} {json.dumps(rec)[:240]}")

        q = Party()
        tid2 = seat(s, q, "t2", repay_start_height=9_950)
        got = s.check_btc_repayment(tid2)
        rec = s.book.btc_take(tid2)
        cov = rec.get("repay_scan") or {}
        margin = s.repay_reorg_margin()
        check("a young take is looked at in full in one pass, its watermark "
              "kept below the tip", got == "checked" and rec.get("repay_checked_at")
              and cov.get("through") == node.tip - margin, f"{got} {cov}")
        node.tip += 5
        node.calls.clear()
        s.check_btc_repayment(tid2)
        walked = sorted(c[1] for c in node.calls if c[0] == "getblock")
        check("and the next pass walks only from the watermark up",
              walked and walked[0] == node.tip - 5 - margin + 1, str(walked[:3]))
        node.salt[node.tip - 30] = 1        # a reorg deeper than the margin
        node.calls.clear()
        s.check_btc_repayment(tid2)
        walked = sorted(c[1] for c in node.calls if c[0] == "getblock")
        check("a reorg that moves the watermark's block walks again from the "
              "take's start", walked and walked[0] == 9_950, str(walked[:3]))

        r = Party()
        tid3 = seat(s, r, "t3")
        s.node = ChainSeq(tip=10_000)
        s.node.getblockheader = None            # no way to date the take
        got = s.check_btc_repayment(tid3)
        check("a take nothing says the start of is a failed check, never a "
              "clean one", got == "failed"
              and s.book.btc_take(tid3).get("repay_checked_at") is None, got)
        s.node = node
        got = s.check_btc_repayment(tid3)
        rec = s.book.btc_take(tid3)
        check("an older take is given a start from its creation time and the "
              "chain's median time, kept in its coverage",
              got == "checked" and (rec.get("repay_scan") or {}).get("from") is not None,
              f"{got} {rec.get('repay_scan')}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("\n== the oracle's own search reaches the loan's start, or refuses ==")
    o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
    o.node = ChainSeq(tip=10_000)
    kw = dict(take_auth=p.take_auth, offer_lots=p.lots,
              prevault_txid=p.prevault[0], prevault_vout=p.prevault[1])

    def outcome(take=None, **k):
        try:
            o._repayment_absent_on_chain(BC.loan_to_dict(loan), take=take,
                                         **{**kw, **k})
            return "clear"
        except SystemExit as e:
            return str(e)

    got = outcome(None)
    check("no take and no --repay-from-height: refused, not judged on the "
          "recent blocks", "searched in full" in got, got[:200])
    check("--repay-from-height inside the window: clear",
          outcome(None, repay_from=9_990) == "clear")
    got = outcome({"repay_start_height": 5_000})
    check("a take that began further back than the window: refused",
          "searched in full" in got, got[:200])
    covered = {"repay_start_height": 5_000,
               "repay_scan": {"from": 5_000, "through": 9_950,
                              "hash": o.node.getblockhash(9_950)}}
    check("unless the book walked its blocks up to a watermark this node "
          "agrees with", outcome(covered) == "clear")
    o.node.salt[9_950] = 7
    got = outcome(covered)
    check("and a watermark whose block this node does not have is not "
          "believed", "searched in full" in got, got[:200])
    got = outcome(covered, repay_scan_depth=6_000)
    check("a window deep enough to reach the start is searched in full",
          got == "clear", got[:200])
    o.node.blocks[6_000] = [claim_tx("c3" * 32, "r3" * 32, p.t)]
    got = outcome(covered, repay_scan_depth=6_000)
    check("and finds a repayment claimed long ago",
          "already claimed" in got and "c3" * 32 in got, got[:200])


def reorg_cases(pignusd):
    print("\n== a repayment a reorg undoes does not block a seizure for ever ==")
    work = tempfile.mkdtemp(prefix="pignus-reorg-")
    try:
        p = Party()
        loan = p.loan()
        node = ChainSeq(tip=10_000)
        s = scan_service(pignusd, work, node)
        tid = seat(s, p, "t1", repay_start_height=9_990)
        node.utxos[("aa" * 32, 0)] = (repay_out(loan), node.tip)
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("one confirmation makes a take repaid, remembering it was live",
              got == "checked" and rec["status"] == "repaid"
              and rec.get("repaid_from") == "live", json.dumps(rec)[:200])
        check("and a repaid take stays watched", s.btc_repay_watched(rec))
        node.gettxout_error = RpcErr(-28, "Loading block index")
        del node.utxos[("aa" * 32, 0)]
        got = s.check_btc_repayment(tid)
        check("a node that cannot answer does not undo a repayment",
              got == "failed" and s.book.btc_take(tid)["status"] == "repaid", got)
        node.gettxout_error = None
        node.scan_answer = {"success": False}
        got = s.check_btc_repayment(tid)
        check("nor does an incomplete scan",
              got == "failed" and s.book.btc_take(tid)["status"] == "repaid", got)
        node.scan_answer = None
        node.mempool["aa" * 32] = {"txid": "aa" * 32, "vin": [],
                                   "vout": [dict(repay_out(loan), n=0)]}
        node.utxos[("aa" * 32, 0)] = (repay_out(loan), None)
        got = s.check_btc_repayment(tid)
        check("a repayment back in the mempool keeps the take repaid",
              s.book.btc_take(tid)["status"] == "repaid", got)
        node.mempool.clear()
        del node.utxos[("aa" * 32, 0)]
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a repayment gone from the chain AND the mempool puts the take "
              "back to live, its repayment cleared",
              got == "checked" and rec["status"] == "live"
              and not rec.get("repay_txid") and not rec.get("repaid_txid")
              and (rec.get("repay_reorged") or {}).get("txid") == "aa" * 32,
              json.dumps(rec)[:240])
        try:
            s.book.update_btc_take(tid, status="repaid")
            s.book.update_btc_take(tid, status="live")
            check("a report still cannot move a take backwards", False)
        except Exception as e:                          # noqa: BLE001
            check("a report still cannot move a take backwards",
                  "already repaid" in str(e), str(e))

        q = Party()
        tid2 = seat(s, q, "t2", status="claimed", claim_txid="c9" * 32,
                    repay_start_height=9_990)
        check("a claimed take with no secret yet is still watched",
              s.btc_repay_watched(s.book.btc_take(tid2)))
        node.mempool["c9" * 32] = claim_tx("c9" * 32, "r9" * 32, q.t)
        s.check_btc_repayment(tid2)
        check("a claim seen only in the mempool publishes no secret",
              not s.book.btc_take(tid2).get("secret_t"))
        del node.mempool["c9" * 32]
        node.tip += 1
        node.blocks[node.tip] = [claim_tx("c9" * 32, "r9" * 32, q.t)]
        got = s.check_btc_repayment(tid2)
        rec = s.book.btc_take(tid2)
        check("once the claim is in a block the scanner records its secret",
              got == "checked" and rec.get("secret_t") == q.t.hex()
              and rec["status"] == "claimed", json.dumps(rec)[:200])
        check("and a claimed take with its secret is no longer watched",
              not s.btc_repay_watched(rec))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def watermark_cases(pignusd, oracle_mod):
    print("\n== the watermark covers only blocks a walk examined, on one "
          "chain ==")
    work = tempfile.mkdtemp(prefix="pignus-watermark-")
    try:
        # An early match walks nothing, so it moves nothing. Here anyone's
        # payment of exactly the debt to the repayment address confirms near
        # the tip while the lender's real claim of the borrower's repayment
        # sits in block 9640; the match is seen first, and the walk never
        # runs. Had the watermark moved to 9980 (the tip less the margin)
        # on that pass, a reorg taking the payment away would leave block
        # 9980 in place, the next pass would walk only from 9981, and the
        # take would go back to live with its claim never seen.
        p = Party()
        loan = p.loan()
        node = ChainSeq(tip=10_000)
        s = scan_service(pignusd, work, node, cap=1_000)
        before = {"from": 9_500, "through": None, "hash": None}
        tid = seat(s, p, "t1", repay_start_height=9_500,
                   repay_scan=dict(before))
        node.blocks[9_640] = [claim_tx("c4" * 32, "r4" * 32, p.t)]
        node.utxos[("a4" * 32, 0)] = (repay_out(loan), 9_990)
        check("(the watermark the old rule would have set is block 9980)",
              node.tip - s.repay_reorg_margin() == 9_980)
        node.calls.clear()
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("an early UTXO match makes the take repaid without walking a "
              "block", got == "checked" and rec["status"] == "repaid"
              and not [c for c in node.calls if c[0] == "getblock"],
              f"{got} {json.dumps(rec)[:200]}")
        check("and leaves its watermark exactly as it was",
              rec.get("repay_scan") == before, str(rec.get("repay_scan")))
        got = s.check_btc_repayment(tid)
        check("however many passes see the same match",
              s.book.btc_take(tid).get("repay_scan") == before,
              str(s.book.btc_take(tid).get("repay_scan")))
        # The reorg: blocks from 9985 up are replaced, and the payment in
        # block 9990 with them. Block 9980 is untouched.
        node.salt[9_985] = 1
        del node.utxos[("a4" * 32, 0)]
        node.calls.clear()
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        walked = sorted(c[1] for c in node.calls if c[0] == "getblock")
        check("after a reorg removes the payment the scanner walks back to "
              "the take's start", walked and walked[0] <= 9_640
              and min(h for h in walked if h >= 9_500) <= 9_640,
              str(walked[:3]))
        check("and finds the historical claim in block 9640, never reading "
              "the take as unrepaid", got == "checked"
              and rec["status"] == "claimed"
              and rec.get("claim_txid") == "c4" * 32
              and rec.get("secret_t") == p.t.hex()
              and not rec.get("repay_reorged"),
              f"{got} {json.dumps(rec)[:240]}")

        # A claim the walk finds stops the walk at that block: the blocks
        # below it were not examined, so the watermark does not cover them.
        q = Party()
        tid2 = seat(s, q, "t2", repay_start_height=9_500,
                    repay_scan=dict(before))
        node.blocks[9_900] = [claim_tx("c5" * 32, "r5" * 32, q.t)]
        got = s.check_btc_repayment(tid2)
        rec = s.book.btc_take(tid2)
        check("a claim found part-way down a walk leaves the watermark as it "
              "was", got == "checked" and rec["status"] == "claimed"
              and rec.get("repay_scan") == before,
              f"{got} {rec.get('repay_scan')}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("\n== a search that starts above the node's tip is not an "
          "absence ==")
    p = Party()
    loan = p.loan()
    node = ChainSeq(tip=10_000)
    try:
        BC.repayment_on_chain(node, loan, since_height=10_010, scan_depth=2000)
        check("tip 10000, start 10010: RepaymentScanIncomplete, not None",
              False, "returned")
    except BC.RepaymentScanIncomplete as e:
        check("tip 10000, start 10010: RepaymentScanIncomplete, not None",
              "10010" in str(e) and "10000" in str(e), str(e))
    try:
        BC.repayment_on_chain(node, loan, since_height=10_001, scan_depth=2000)
        check("a start just above the tip with no watermark is incomplete "
              "too", False, "returned")
    except BC.RepaymentScanIncomplete:
        check("a start just above the tip with no watermark is incomplete "
              "too", True)
    check("a validated watermark AT the tip leaves nothing to walk: complete",
          BC.repayment_on_chain(node, loan, since_height=10_001,
                                scan_depth=2000,
                                covered=(10_000, node.getblockhash(10_000)))
          is None)
    for label, cov in (("a watermark whose hash is not the tip's",
                        (10_000, "ff" * 32)),
                       ("a watermark above the tip", (10_009, "ff" * 32))):
        try:
            BC.repayment_on_chain(node, loan, since_height=int(cov[0]) + 1,
                                  scan_depth=2000, covered=cov)
            check(f"{label} does not make it complete", False, "returned")
        except BC.RepaymentScanIncomplete:
            check(f"{label} does not make it complete", True)
    node.utxos[("a6" * 32, 0)] = (repay_out(loan), 9_999)
    got = BC.repayment_on_chain(node, loan, since_height=10_010)
    check("a repayment the node does see is still reported",
          got and got["state"] == "repaid", str(got))

    work = tempfile.mkdtemp(prefix="pignus-lagging-")
    try:
        node = ChainSeq(tip=10_000)
        s = scan_service(pignusd, work, node)
        tid = seat(s, p, "t1", repay_start_height=10_010)
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("pignusd on a lagging node fails the check, stamping nothing",
              got == "failed" and rec.get("repay_checked_at") is None
              and not rec.get("repay_scan"), f"{got} {json.dumps(rec)[:200]}")
        cov = {"from": 9_000, "through": 10_000,
               "hash": node.getblockhash(10_000)}
        tid2 = seat(s, Party(), "t2", repay_start_height=9_000,
                    repay_scan=dict(cov))
        got = s.check_btc_repayment(tid2)
        check("but a take whose watermark is the tip itself is checked",
              got == "checked"
              and s.book.btc_take(tid2).get("repay_scan") == cov, got)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
    o.node = ChainSeq(tip=10_000)
    got = ""
    try:
        o._repayment_absent_on_chain(
            BC.loan_to_dict(loan), take=None, take_auth=p.take_auth,
            offer_lots=p.lots, prevault_txid=p.prevault[0],
            prevault_vout=p.prevault[1], repay_from=10_010)
        got = "clear"
    except SystemExit as e:
        got = str(e)
    check("the oracle on a lagging node refuses the seizure",
          "searched in full" in got, got[:200])

    print("\n== a watermark's hash is the block the walk read ==")
    work = tempfile.mkdtemp(prefix="pignus-walkhash-")
    try:
        p = Party()
        node = ChainSeq(tip=10_000)
        s = scan_service(pignusd, work, node, cap=1_000)
        tid = seat(s, p, "t1", repay_start_height=9_900)
        margin = s.repay_reorg_margin()
        through = node.tip - margin
        chain_a = node.getblockhash(through)

        def reorg_at_end(h):
            # The walk reads downward; its last block is its first height.
            # The chain changes the moment that block is read: everything
            # the walk examined is of chain A, and a hash asked for after it
            # would be chain B's.
            if h == 9_900:
                node.salt[9_950] = 3
        node.on_getblock = reorg_at_end
        got = s.check_btc_repayment(tid)
        node.on_getblock = None
        cov = s.book.btc_take(tid).get("repay_scan") or {}
        check("a reorg right after the walk does not pair chain A's blocks "
              "with chain B's hash",
              got == "checked" and cov.get("through") == through
              and cov.get("hash") == chain_a
              and cov.get("hash") != node.getblockhash(through),
              f"{got} {cov}")
        node.calls.clear()
        s.check_btc_repayment(tid)
        walked = sorted(c[1] for c in node.calls if c[0] == "getblock")
        check("so the next pass sees the watermark is not this chain's and "
              "walks from the start", walked and walked[0] == 9_900,
              str(walked[:3]))

        q = Party()
        tid2 = seat(s, q, "t2", repay_start_height=9_900)
        before = dict(s.book.btc_take(tid2).get("repay_scan") or {})

        def reorg_mid_walk(h):
            if h == 9_960:
                node.salt[9_940] = node.salt.get(9_940, 0) + 1
        node.on_getblock = reorg_mid_walk
        got = s.check_btc_repayment(tid2)
        node.on_getblock = None
        rec = s.book.btc_take(tid2)
        check("a reorg part-way through a walk fails the check: the blocks "
              "walked are not one chain", got == "failed"
              and rec.get("repay_checked_at") is None
              and (rec.get("repay_scan") or {}) == before,
              f"{got} {rec.get('repay_scan')}")
        try:
            node.on_getblock = reorg_mid_walk
            BC.find_claim_in_blocks(node, q.payment_hash, 9_900, node.tip)
            check("find_claim_in_blocks refuses a walk across two chains",
                  False, "returned")
        except BC.RepaymentScanIncomplete as e:
            check("find_claim_in_blocks refuses a walk across two chains",
                  "changed" in str(e), str(e))
        finally:
            node.on_getblock = None

        # The watermark is checked, then the chain below the walk changes
        # before the walk reaches it: every block walked is of the new chain,
        # but the lowest of them does not sit on the watermark's block.
        r = Party()
        good = {"from": 9_900, "through": 9_950,
                "hash": node.getblockhash(9_950)}
        tid3 = seat(s, r, "t3", repay_start_height=9_900,
                    repay_scan=dict(good))

        def reorg_under(*_a):
            node.salt[9_950] = node.salt.get(9_950, 0) + 1
        node.on_scan = reorg_under
        got = s.check_btc_repayment(tid3)
        rec = s.book.btc_take(tid3)
        check("a walk that does not start on the watermark's block fails, "
              "the watermark kept", got == "failed"
              and rec.get("repay_scan") == good,
              f"{got} {rec.get('repay_scan')}")
        o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
        o.node = ChainSeq(tip=10_000)
        good = {"from": 9_000, "through": 9_950,
                "hash": o.node.getblockhash(9_950)}
        o.node.on_scan = lambda: o.node.salt.__setitem__(9_950, 9)
        try:
            o._repayment_absent_on_chain(
                BC.loan_to_dict(r.loan()),
                take={"repay_start_height": 9_000, "repay_scan": good},
                take_auth=r.take_auth, offer_lots=r.lots,
                prevault_txid=r.prevault[0], prevault_vout=r.prevault[1])
            got = "clear"
        except SystemExit as e:
            got = str(e)
        check("and the oracle refuses one too", "searched in full" in got,
              got[:200])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def prune_secret_cases():
    print("\n== a claimed take is not pruned before its secret is "
          "recorded ==")
    work = tempfile.mkdtemp(prefix="pignus-prune-")
    try:
        book = Book(os.path.join(work, "book.json"))
        old = int(time.time()) - 90 * 24 * 3600
        for tid, extra in (("no-secret", {}),
                           ("blank-secret", {"secret_t": ""}),
                           ("has-secret", {"secret_t": "ab" * 32}),
                           ("refunded", {"status": "refunded"})):
            rec = {"take_id": tid, "btc_offer_id": "none", "status": "claimed",
                   "payment_hash": "cd" * 32, "created": old, "updated": old,
                   "rev": 1}
            rec.update(extra)
            book.btc_takes[tid] = rec
        dropped = book.prune(30 * 24 * 3600)["btc_takes"]
        check("a claimed take still without its secret is kept, however old",
              "no-secret" in book.btc_takes
              and "blank-secret" in book.btc_takes, str(dropped))
        check("and one with its secret recorded, like any finished take, goes",
              "has-secret" not in book.btc_takes
              and "refunded" not in book.btc_takes, str(dropped))
        book.btc_takes["no-secret"]["secret_t"] = "ef" * 32
        dropped = book.prune(30 * 24 * 3600)["btc_takes"]
        check("once its secret is persisted it is pruned like the rest",
              dropped == ["no-secret"], str(dropped))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def late_mempool_cases(pignusd):
    print("\n== a repayment physically in the mempool is not gone, past the "
          "deadline or not ==")
    work = tempfile.mkdtemp(prefix="pignus-latemem-")
    try:
        p = Party()
        loan = p.loan()
        deadline = int(loan.repay_deadline)
        node = ChainSeq(tip=deadline - 5)
        s = scan_service(pignusd, work, node)
        tid = seat(s, p, "t1", repay_start_height=deadline - 10)
        node.utxos[("a7" * 32, 0)] = (repay_out(loan), node.tip)
        got = s.check_btc_repayment(tid)
        check("repaid in time", got == "checked"
              and s.book.btc_take(tid)["status"] == "repaid", got)
        # Past the deadline, a reorg puts the repayment back in the mempool.
        node.tip = deadline + 3
        node.salt[deadline - 5] = 1
        node.utxos[("a7" * 32, 0)] = (repay_out(loan), None)
        node.mempool["a7" * 32] = {"txid": "a7" * 32, "vin": [],
                                   "vout": [dict(repay_out(loan), n=0)]}
        check("(past the deadline the search does not count it against a "
              "seizure)", BC.repayment_on_chain(
                  node, loan, repay_txid="a7" * 32,
                  since_height=deadline - 10) is None)
        check("(but it is physically there)",
              (BC.repayment_in_mempool(node, loan) or {}).get("txid")
              == "a7" * 32)
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("a repaid take whose repayment is back in the mempool past the "
              "deadline stays repaid", got == "checked"
              and rec["status"] == "repaid"
              and rec.get("repay_txid") == "a7" * 32
              and not rec.get("repay_reorged"), json.dumps(rec)[:240])
        node.mempool.clear()
        del node.utxos[("a7" * 32, 0)]
        got = s.check_btc_repayment(tid)
        rec = s.book.btc_take(tid)
        check("once it has left the mempool too, the take goes back to live",
              got == "checked" and rec["status"] == "live"
              and (rec.get("repay_reorged") or {}).get("txid") == "a7" * 32,
              json.dumps(rec)[:240])

        q = Party()
        tid2 = seat(s, q, "t2", repay_start_height=deadline - 10,
                    repay_txid="a8" * 32, repay_vout=0,
                    repaid_txid="a8" * 32)
        node.mempool["a8" * 32] = {"txid": "a8" * 32, "vin": [],
                                   "vout": [dict(repay_out(q.loan()), n=0)]}
        node.utxos[("a8" * 32, 0)] = (repay_out(q.loan()), None)
        got = s.check_btc_repayment(tid2)
        check("a live take's late hint still in the mempool is kept",
              got == "checked"
              and s.book.btc_take(tid2).get("repay_txid") == "a8" * 32, got)
        node.mempool.clear()
        del node.utxos[("a8" * 32, 0)]
        got = s.check_btc_repayment(tid2)
        check("and cleared once it has left",
              got == "checked" and not s.book.btc_take(tid2).get("repay_txid"),
              got)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ----------------------------------------- one funding check of a take at once

def funding_serial_cases(pignusd):
    print("\n== funding checks of one take take turns, and read one answer ==")
    work = tempfile.mkdtemp(prefix="pignus-fserial-")
    try:
        book = Book(os.path.join(work, "book.json"))
        p = Party()
        book.put_btc_offer({"btc_offer_id": p.oid, "loan": dict(p.offer),
                            "market": p.market, "lots": 4, "status": "open"})
        ln = p.loan()
        coin = {"value": ln.prevault_value() / 1e8,
                "scriptPubKey": {"hex": ln.prevault_spk().hex()},
                "confirmations": 0}
        t0 = 1_800_000_000
        book.btc_takes["s"] = {
            "take_id": "s", "btc_offer_id": p.oid, "status": "signed",
            "created": t0 - 100, "signed_at": t0 - 100, "rev": 1,
            "loan": BC.loan_to_dict(ln), "borrower_x": p.borrower_x,
            "prevault_txid": "5a" * 32, "prevault_vout": 0, "btc_funded": True}

        class Gated:
            """gettxout answers "no such output" to the first caller, held
            until released, and the coin to everyone after."""

            def __init__(self):
                self.calls = 0
                self.inside = 0
                self.most_inside = 0
                self.entered = threading.Event()
                self.release = threading.Event()
                self.lock = threading.Lock()

            def gettxout(self, txid, vout, mempool=True):
                with self.lock:
                    self.calls += 1
                    n = self.calls
                    self.inside += 1
                    self.most_inside = max(self.most_inside, self.inside)
                try:
                    if n == 1:
                        self.entered.set()
                        self.release.wait(5)
                        return None
                    return dict(coin)
                finally:
                    with self.lock:
                        self.inside -= 1

        s = pignusd.Service.__new__(pignusd.Service)
        s.book = book
        s._lock = threading.Lock()
        s._btc_funding_checked = {}
        s._btc_funding_misses = {}
        s._btc_funding_locks = {}
        s.btc_node = Gated()
        first = threading.Thread(target=lambda: s.check_btc_take_funded(
            book.btc_take("s"), force=True, now=t0))
        first.start()
        s.btc_node.entered.wait(5)
        second = threading.Thread(target=lambda: s.check_btc_take_funded(
            book.btc_take("s"), force=True, now=t0 + 1))
        second.start()
        time.sleep(0.3)
        check("a second check of the same take waits for the first rather "
              "than asking the node beside it", s.btc_node.calls == 1)
        s.btc_node.release.set()
        first.join(5)
        second.join(5)
        check("never two lookups of one take at once",
              s.btc_node.most_inside == 1 and s.btc_node.calls == 2,
              f"inside={s.btc_node.most_inside} calls={s.btc_node.calls}")
        check("and the later observation (the coin) is what stands: no miss "
              "left counted against it", "s" not in s._btc_funding_misses
              and book.btc_take("s")["btc_funded"] is True,
              str(s._btc_funding_misses))

        class Counting:
            def __init__(self):
                self.calls = 0

            def gettxout(self, txid, vout, mempool=True):
                self.calls += 1
                return dict(coin)

        s.btc_node = Counting()
        s.check_btc_take_funded(book.btc_take("s"), force=True, now=t0 + 10)
        check("a funded pre-vault is judged from ONE gettxout answer",
              s.btc_node.calls == 1, str(s.btc_node.calls))
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------ one client's unfunded takes

def client_cap_cases(pignusd):
    print("\n== one client's unfunded takes: counted under the insert's lock, "
          "and kept across a restart ==")
    work = tempfile.mkdtemp(prefix="pignus-cap-")
    try:
        path = os.path.join(work, "book.json")
        book = Book(path)
        p = Party(lots=50)
        book.put_btc_offer({"btc_offer_id": p.oid, "loan": dict(p.offer),
                            "market": p.market, "lots": 50, "status": "open"})
        tag = book.client_tag("198.51.100.7")
        other = book.client_tag("198.51.100.8")
        import hashlib
        check("a client is recorded by a keyed hash, not its address or a "
              "plain hash of it", tag and "198.51.100.7" not in tag
              and tag != hashlib.sha256(b"198.51.100.7").hexdigest()[:32]
              and tag != other)
        results = []

        def one(i):
            try:
                book.put_btc_take({"btc_offer_id": p.oid, "status": "requested",
                                   "prevault_txid": "%064x" % (0x1000 + i),
                                   "prevault_vout": 0},
                                  lots_of=p.oid, client_tag=tag, client_cap=4)
                results.append("ok")
            except Exception as e:                      # noqa: BLE001
                results.append(type(e).__name__)
        threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        check("twelve takes arriving at once from one client: exactly the "
              "cap of four is admitted", results.count("ok") == 4
              and results.count("ClientCapReached") == 8, str(results))
        book2 = Book(path)
        check("a restarted book still counts them",
              len(book2.client_unfunded_takes(book2.client_tag("198.51.100.7"))) == 4
              and book2.client_tag("198.51.100.7") == tag)
        try:
            book2.put_btc_take({"btc_offer_id": p.oid, "status": "requested",
                                "prevault_txid": "%064x" % 0x2000,
                                "prevault_vout": 0},
                               lots_of=p.oid, client_tag=tag, client_cap=4)
            check("and refuses the fifth after the restart", False)
        except Exception as e:                          # noqa: BLE001
            check("and refuses the fifth after the restart",
                  type(e).__name__ == "ClientCapReached", repr(e))
        book2.put_btc_take({"btc_offer_id": p.oid, "status": "requested",
                            "prevault_txid": "%064x" % 0x2001,
                            "prevault_vout": 0},
                           lots_of=p.oid, client_tag=other, client_cap=4)
        check("another client is not charged for them",
              len(book2.client_unfunded_takes(other)) == 1)
        tid = book2.client_unfunded_takes(tag)[0]
        book2.update_btc_take(tid, status="signed", btc_funded=True)
        check("a take whose funding appeared stops counting",
              len(book2.client_unfunded_takes(tag)) == 3)
        served = pignusd.served_loan(book2.btc_take(tid))
        check("and the client tag is never served", "client_tag" not in served
              and "client_tag" not in pignusd.served_loan(
                  dict(book2.btc_take(tid), loan=None)))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _take_body(offer_loan, oid, n):
    bsec = A.new_secret()
    bx = A.xonly_pubkey(bsec).hex()
    hw = BC.sha256(os.urandom(32)).hex()
    ptx = "%064x" % (0xabc000 + n)
    ln0 = BC.loan_from_dict(dict(offer_loan, borrower_x=bx, h_w=hw,
                                 borrower_prog="dd" * 20, borrower_ver=0))
    return {"btc_offer_id": oid, "borrower_x": bx,
            "borrower_seq_spk": "0014" + "dd" * 20,
            "borrower_prog": "dd" * 20, "borrower_ver": 0, "h_w": hw,
            "w_seq": 0, "prevault_txid": ptx, "prevault_vout": 0,
            "prevault_value": str(ln0.prevault_value()),
            "reclaim_dest": "0014" + "44" * 20, "reclaim_fee": 3000,
            "take_auth": R.sign_take(bsec, btc_offer_id=oid, borrower_x=bx,
                                     h_w=hw, borrower_prog="dd" * 20,
                                     borrower_ver=0, prevault_txid=ptx,
                                     prevault_vout=0)}


def _http_from(method, url, body, client):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "X-Forwarded-For": client})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def client_cap_http_cases():
    print("\n== the per-client cap over HTTP, across a daemon restart ==")
    work = tempfile.mkdtemp(prefix="pignus-caphttp-")
    proc = None
    try:
        book_path = os.path.join(work, "book.json")
        json.dump({"btc_offers": {}, "btc_takes": {}}, open(book_path, "w"))
        proc, base = _start_pignusd(work, book_path, tag="cap1")
        q = Party(lots=20)
        code, off = _http("POST", base + "/v1/btc/offers", {
            "loan": q.offer, "lots": q.lots, "market": q.market,
            "offer_sig": q.offer_sig})
        oid = off.get("btc_offer_id")
        codes = [_http_from("POST", base + "/v1/btc/take",
                            _take_body(off["loan"], oid, i), "203.0.113.9")[0]
                 for i in range(4)]
        check("one client opens four unfunded takes", codes == [200] * 4,
              str(codes))
        code, body = _http_from("POST", base + "/v1/btc/take",
                                _take_body(off["loan"], oid, 10), "203.0.113.9")
        check("and is refused a fifth", code == 429, f"{code} {body}")
        _stop(proc)
        proc, base = _start_pignusd(work, book_path, tag="cap2")
        code, body = _http_from("POST", base + "/v1/btc/take",
                                _take_body(off["loan"], oid, 11), "203.0.113.9")
        check("and still refused after the daemon restarts", code == 429,
              f"{code} {body}")
        code, tk = _http_from("POST", base + "/v1/btc/take",
                              _take_body(off["loan"], oid, 12), "203.0.113.10")
        check("while another client is not", code == 200
              and "client_tag" not in tk, f"{code} {json.dumps(tk)[:160]}")
        _, listing = _http("GET", base + "/v1/btc/takes")
        check("no listing serves who opened a take",
              all("client_tag" not in t for t in listing.get("takes", [])))
    finally:
        if proc is not None:
            _stop(proc)
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------- the lender's responder

def responder_cases(cli):
    print("\n== the responder never frees a signed lot on a node that did not "
          "answer ==")
    p = Party()
    loan = p.loan()
    coin = {"value": loan.prevault_value() / 1e8,
            "scriptPubKey": {"hex": loan.prevault_spk().hex()},
            "confirmations": 1}

    class Btc:
        def __init__(self, answer=None, fail=None):
            self.answer, self.fail = answer, fail

        def gettxout(self, txid, vout, mempool=True):
            if self.fail is not None:
                raise self.fail
            return self.answer

    st, why = BC.collateral_state(Btc(fail=ConnectionRefusedError("down")),
                                  loan, "aa" * 32, 0, min_conf=0)
    check("collateral_state: a node that cannot be asked is unknown (None)",
          st is None and "could not read" in why, why)
    check("a node that answers 'no such output' is absent (False)",
          BC.collateral_state(Btc(None), loan, "aa" * 32, 0, min_conf=0)[0] is False)
    check("and the loan's own coin is committed (True)",
          BC.collateral_state(Btc(coin), loan, "aa" * 32, 0, min_conf=0)[0] is True)
    check("collateral_committed still only proceeds on yes",
          BC.collateral_committed(Btc(fail=RuntimeError("x")), loan, "aa" * 32,
                                  0)[0] is False)
    have = {"prevault_txid": "aa" * 32, "prevault_vout": 0,
            "loan": BC.loan_to_dict(loan), "vault_txid": "bb" * 32}
    check("responder_funding_seen: RPC failure is None, not False",
          cli.responder_funding_seen(Btc(fail=TimeoutError("t")), have, loan) is None)
    check("no such output is False",
          cli.responder_funding_seen(Btc(None), have, loan) is False)
    check("the coin is True",
          cli.responder_funding_seen(Btc(coin), have, loan) is True)
    check("no node to ask is None",
          cli.responder_funding_seen(None, have, loan) is None)

    now = 1_800_000_000
    signed = dict(have, signed_at=now - 2000)       # past the unfunded window
    for st_, label in (("expired", "a relay's `expired`"),
                       ("signed", "a signed take past its unfunded window")):
        tk = {"status": st_, "signed_at": now - 2000}
        held = cli.signed_lease_active(signed, tk, now, 0, lambda: None)
        check(f"{label}, with this key's node unable to answer: the lot "
              f"stays held", held is True)
        freed = cli.signed_lease_active(signed, tk, now, 0, lambda: False)
        check(f"{label}, with this key's node saying the funding is not "
              f"there: the lot is freed", freed is False)
        kept = cli.signed_lease_active(signed, tk, now, 0, lambda: True)
        check(f"{label}, with the collateral on this key's node: held",
              kept is True)
    old = dict(have, signed_at=now - 7 * 3600)
    check("a lease past its whole signed window ends whatever the node says",
          cli.signed_lease_active(old, {"status": "signed"}, now, 0,
                                  lambda: None) is False)

    print("\n== the lender's diagnostics count a repaid take as money in "
          "flight ==")
    lsec = A.new_secret()
    lx = A.xonly_pubkey(lsec).hex()
    offer = offer_terms(lx)
    good_id = R.offer_id(offer, "BTC/USDX", 1)
    served = {"offers": [{"btc_offer_id": good_id, "loan": offer,
                          "market": "BTC/USDX", "lots": 1, "status": "withdrawn",
                          "offer_sig": "00" * 64}]}
    for status in ("repaid", "disbursed", "live", "claimed"):
        takes = {"takes": [{"take_id": "t", "btc_offer_id": good_id,
                            "status": status,
                            "loan": {"borrower_prog": "dd" * 20}}]}
        saved = cli.book_get
        cli.book_get = lambda book, path: (served if "offers" in path else takes)
        try:
            out = cli._disowned_offers(type("A", (), {"book": "http://b"})(), lx)
        finally:
            cli.book_get = saved
        check(f"a withdrawn offer with a {status} take under it is still "
              f"checked", good_id in out["bad_sig"], str(out))
    check("the lifecycle sets are the book's own, named once",
          cli.PRINCIPAL_OUT == frozenset(("disbursed", "live", "repaid", "claimed"))
          and "repaid" in cli.TAKE_ACTIVE)


# ------------------------------------------------ an RPC-less book, for real

def rpcless_book_cases(oracle_mod):
    print("\n== an oracle with no rpc refuses on an RPC-less book's word ==")
    work = tempfile.mkdtemp(prefix="pignus-rpcless-")
    proc = None
    try:
        p = Party()
        book_path = os.path.join(work, "book.json")
        _seed_book(book_path, [p])
        proc, base = _start_pignusd(work, book_path, tag="rpcless")
        o = oracle_mod.Oracle.__new__(oracle_mod.Oracle)
        o.book = base
        o.node = None
        o.xonly = bytes.fromhex(p.offer["oracle_x"])
        o.BOOK_SCAN_WAIT, o.BOOK_SCAN_POLL = 1.0, 0.05
        try:
            o._take_is_live(BC.loan_to_dict(p.loan()))
            check("a live take on a book with no Sequentia node is refused "
                  "without the oracle's own rpc", False, "accepted")
        except SystemExit as e:
            check("a live take on a book with no Sequentia node is refused "
                  "without the oracle's own rpc",
                  "does not watch Sequentia" in str(e), str(e)[:200])
        o.node = object()
        got = o._take_is_live(BC.loan_to_dict(p.loan()))
        check("and judged on its status when the oracle checks Sequentia "
              "itself", isinstance(got, dict) and got.get("take_id") == "take0000")
    finally:
        if proc is not None:
            _stop(proc)
        shutil.rmtree(work, ignore_errors=True)


def repaid_report_secret_case():
    print("\n== a borrower's repayment report records a buried claim's secret ==")
    work = tempfile.mkdtemp(prefix="pignus-repaidsecret-")
    proc = srv = None
    p = Party()
    state = {"tip": 100_000, "blocks": {}}

    def rpc(m, params):
        if m == "getblockcount":
            return state["tip"]
        if m == "getdescriptorinfo":
            return {"descriptor": params[0]}
        if m == "scantxoutset":
            return {"success": True, "height": state["tip"], "unspents": []}
        if m in ("getrawmempool", "listunspent"):
            return []
        if m == "gettxout":
            return None
        if m == "getblockhash":
            return "%064x" % int(params[0])
        if m == "getblock":
            h = int(params[0], 16)
            b = {"hash": params[0], "height": h,
                 "tx": list(state["blocks"].get(h, []))}
            if h > 0:
                b["previousblockhash"] = "%064x" % (h - 1)
            return b
        raise RuntimeError(f"method {m} not served here")

    try:
        srv, url = _rpc_server(rpc)
        book_path = os.path.join(work, "book.json")
        _seed_book(book_path, [p])
        proc, base = _start_pignusd(work, book_path, rpc_url=url, tag="rs")
        for _ in range(80):
            _, body = _http("GET", base + "/v1/btc/takes")
            if (body.get("repayment_scan") or {}).get("finished_at"):
                break
            time.sleep(0.1)
        repay_txid = "ab" * 32
        state["tip"] += 1
        state["blocks"][state["tip"]] = [claim_tx("cd" * 32, repay_txid, p.t)]
        code, body = _http("POST", base + "/v1/btc/repaid", {
            "take_id": "take0000", "txid": repay_txid, "vout": 0,
            "auth": R.sign_report(p.bsec, R.REPAID_TAG, "take0000",
                                  txid=repay_txid, vout=0)})
        _, tk = _http("GET", base + "/v1/btc/take/take0000")
        check("a report of a repayment whose claim is buried records the "
              "claim and the secret it published",
              code == 200 and tk.get("status") == "claimed"
              and tk.get("claim_txid") == "cd" * 32
              and tk.get("secret_t") == p.t.hex(),
              f"{code} {body} {json.dumps(tk)[:240]}")
        check("and the listing it is served in carries its own record's "
              "freshness, never another take's",
              "repay_checked_at" in next(
                  t for t in _http("GET", base + "/v1/btc/takes")[1]["takes"]
                  if t["take_id"] == "take0000"))
    finally:
        if proc is not None:
            _stop(proc)
        if srv is not None:
            srv.shutdown()
        shutil.rmtree(work, ignore_errors=True)


def moving_tip_and_missing_parent_cases():
    print("\n== a moving tip during UTXO scan or a missing previousblockhash fails closed ==")
    p = Party()
    loan = p.loan()

    # 1. A non-genesis block without previousblockhash must raise, not pass.
    node_noparent = ChainSeq(tip=10_000)
    orig_getblock = node_noparent.getblock

    def _drop_parent(bh, verbosity=2):
        b = dict(orig_getblock(bh, verbosity))
        if b.get("height", 0) == 9_999:
            b.pop("previousblockhash", None)
        return b

    node_noparent.getblock = _drop_parent
    raised = False
    try:
        BC.repayment_on_chain(node_noparent, loan, since_height=9_995,
                              scan_depth=20)
    except BC.RepaymentScanIncomplete:
        raised = True
    check("a non-genesis block missing previousblockhash raises "
          "RepaymentScanIncomplete", raised)

    # 2. A claim confirming in tip+1 while scantxoutset runs is caught, not missed.
    node_move = ChainSeq(tip=10_000)
    orig_scan = node_move.scantxoutset

    def _advance_on_scan(action, scanobjects):
        node_move.tip = 10_001
        node_move.blocks[10_001] = [claim_tx("ee" * 32, "11" * 32, p.t)]
        res = dict(orig_scan(action, scanobjects))
        res["height"] = 10_001
        res["bestblock"] = node_move.getblockhash(10_001)
        return res

    node_move.scantxoutset = _advance_on_scan
    got = BC.repayment_on_chain(node_move, loan, since_height=9_995,
                                scan_depth=20)
    check("a claim confirming in block tip+1 during scantxoutset is found "
          "by the block walk",
          got is not None and got.get("state") == "claimed"
          and got.get("height") == 10_001
          and got.get("secret_t") == p.t.hex(),
          str(got))

    # 3. A scantxoutset bestblock mismatch against the walked chain raises.
    node_reorg = ChainSeq(tip=10_000)
    orig_scan2 = node_reorg.scantxoutset

    def _stale_bestblock(action, scanobjects):
        res = dict(orig_scan2(action, scanobjects))
        res["height"] = 10_000
        res["bestblock"] = "ff" * 32
        return res

    node_reorg.scantxoutset = _stale_bestblock
    raised_best = False
    try:
        BC.repayment_on_chain(node_reorg, loan, since_height=9_995,
                              scan_depth=20)
    except BC.RepaymentScanIncomplete:
        raised_best = True
    check("a scantxoutset bestblock differing from the walked block raises "
          "RepaymentScanIncomplete", raised_best)


def main():
    oracle_mod = load("pignus_oracle_guards", os.path.join(BIN, "pignus-oracle"))
    pignusd = load("pignusd_guards", os.path.join(BIN, "pignusd"))
    cli = load("pignus_cli_guards", os.path.join(BIN, "pignus-cli"))
    payout_cases(oracle_mod)
    match_cases(oracle_mod)
    funding_cases(pignusd)
    funding_serial_cases(pignusd)
    scan_unit_cases(pignusd)
    incomplete_scan_cases(pignusd)
    snapshot_cases(pignusd)
    coverage_cases(pignusd, oracle_mod)
    reorg_cases(pignusd)
    watermark_cases(pignusd, oracle_mod)
    moving_tip_and_missing_parent_cases()
    prune_secret_cases()
    late_mempool_cases(pignusd)
    client_cap_cases(pignusd)
    responder_cases(cli)
    offline_book_cases()
    rpcless_book_cases(oracle_mod)
    client_cap_http_cases()
    repaid_report_secret_case()
    scanner_cases()
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
