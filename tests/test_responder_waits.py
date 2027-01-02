#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""A lender's responder: what ends each wait it records.

`btc-responder-status` calls a person when a take has waited on one reason for
hours, so a wait must go when what it waited for has happened.

  1. `publish:*` is the wait AFTER a repayment: the lender has claimed it, and
     hands the secret over once that claim is buried. Publishing ends the wait.
     While the claim is not buried, or the book does not take the secret, the
     wait stays and the secret is still owed: it never expires, because the
     collateral is in the vault and the secret is what releases it.
  2. `anchor:*` is the same wait before the loan starts, and starting ends it.
  3. A step ends its own wait and no other.
  4. A state file that already holds a finished wait is repaired when the
     responder starts, and no other wait is touched. A step counts as finished
     only on a well-formed record of it.
  5. A funding that never confirms is not paid, and its wait ends when the
     principal's refund height passes.
  6. A refund that was sent and not recorded is recovered from the spend of the
     principal, and only when that spend used the refund leaf. The borrower's
     claim is not a refund: the loan goes on to start, and `anchor:shallow`
     keeps its age. A spend through neither leaf is not recorded as either.
  7. A principal that was sent and not recorded is recovered only at its own
     outpoint, which is on disk before the broadcast. A reported claim counts
     when the input carrying the loan's secret spends that outpoint. A take in
     flight from before the outpoint was recorded is matched on the output
     itself: its address, asset and amount. A recorded outpoint that is not a
     valid one leaves its take in flight and the rest of the pass running, and
     the record goes when the attempt it describes is over.

Offline: both nodes and the book are stand-ins.
"""

import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time
import types

import test_disburse_depth as D
from test_disburse_depth import BC, R, check
from pignus.compat import load_covenant

TIP = 100_000
DISBURSED, REPAID = "d0" * 32, "e1" * 32
PRINCIPAL_CLAIM, CLAIM = "c0" * 32, "c1" * 32
REFUND = "c2" * 32
W = os.urandom(32)


class Seq(D.Seq):
    """A node without an index whose block `depth` deep holds the spend of the
    principal (the borrower's claim, unless `principal` says otherwise) and the
    lender's claim of the repayment."""

    def __init__(self, t, depth=1, tip=TIP, principal=None):
        super().__init__()
        self.tip, self.at = tip, tip - depth + 1
        txid, witness = principal or (PRINCIPAL_CLAIM, [W.hex()])
        self.txs = [self.spend(txid, DISBURSED, witness),
                    self.spend(CLAIM, REPAID, [t.hex()])]

    @staticmethod
    def spend(txid, of, witness):
        return {"txid": txid, "vin": [{"txid": of, "vout": 0,
                                       "txinwitness": witness}]}

    def getblockcount(self):
        return self.tip

    def getrawmempool(self):
        return []

    def gettxout(self, txid, vout, mempool=True):
        return None

    def getrawtransaction(self, txid, verbose=False):
        raise RuntimeError("no transaction index")

    def getblockhash(self, height):
        return f"{height:064x}"

    def getblock(self, blockhash, verbosity=1):
        height = int(blockhash, 16)
        txs = self.txs if height == self.at else []
        return {"height": height, "anchorhash": "ab" * 32,
                "tx": txs if verbosity == 2 else [t["txid"] for t in txs]}


class Btc(D.Btc):
    def getblockheader(self, blockhash, verbose=True):
        return {"confirmations": 50}

    def sendrawtransaction(self, raw):
        return "b0" * 32


class Responder:
    """One lender, one take, and the state file between passes."""

    def __init__(self, cli, work, **rec):
        self.cli, self.p = cli, D.Party(20_000)
        self.p.loan = dataclasses.replace(self.p.loan,
                                          h_w=BC.sha256(W).hex())
        self.p.presig = BC.presign_upgrade(
            self.p.loan, *D.PREVAULT, self.p.bsec).hex()
        p = self.p
        oid = R.offer_id(p.offer, p.offer["market"], 1)
        self.key = os.path.join(work, "lender.key")
        self.state = os.path.join(work, "state.json")
        self.cfg = os.path.join(work, "responder.json")
        with open(self.key, "w") as f:
            f.write(p.lsec.hex())
        os.chmod(self.key, 0o600)
        with open(self.cfg, "w") as f:
            json.dump({"lender_key": self.key, "state": self.state,
                       "rpc": {"user": "u", "password": "p"},
                       "btc_rpc": {"user": "u", "password": "p"}}, f)
        shared = {"btc_offer_id": oid, "prevault_txid": D.PREVAULT[0],
                  "prevault_vout": D.PREVAULT[1], "upgrade_presig": p.presig,
                  "loan": BC.loan_to_dict(p.loan)}
        self.write(dict(shared, t=p.t.hex(), signed_at=int(time.time()),
                        vault_txid=BC.upgrade_tx(
                            p.loan, *D.PREVAULT).txid(), **rec))
        self.book = {
            "offers": {"offers": [{
                "btc_offer_id": oid, "loan": p.offer, "lots": 1,
                "market": p.offer["market"], "status": "open",
                "offer_sig": R.sign_offer(p.lsec, p.offer,
                                          p.offer["market"], 1)}]},
            "takes": {"takes": [dict(shared, take_id="t1", status="signed")]}}

    def write(self, rec):
        with open(self.state, "w") as f:
            json.dump({"t1": rec}, f)

    def read(self):
        with open(self.state) as f:
            return json.load(f)["t1"]

    def respond(self, depth=1, tip=TIP, code=200, funding=50, principal=None,
                seq=None):
        """One pass: (the record after it, the secrets it handed over). What it
        said, and the refunds and disbursements it reported, are kept in
        `said`, `refunds` and `disbursed`."""
        secrets, self.refunds, self.disbursed = [], [], []

        def post(base, path, body):
            if path == "/v1/btc/refunded":
                self.refunds.append(body["refund_txid"])
            if path == "/v1/btc/disbursed":
                self.disbursed.append((body["disbursement_txid"],
                                       body["disbursement_vout"]))
            if body.get("secret_t"):
                secrets.append(body["secret_t"])
                return code, {} if code == 200 else {"error": "no"}
            return 200, {}

        with D.stubbed(self.cli, Btc(self.p.loan, funding),
                       seq or Seq(self.p.t, depth, tip, principal),
                       self.book) as paid:
            self.cli.book_post = post
            rc, said = D.run(self.cli, "btc-respond", "--config", self.cfg)
        self.said = said
        check("  (the pass ran clean)", rc == 0 and "pass failed" not in said
              and not paid, f"{rc} {paid} {said}")
        return self.read(), secrets

    def status(self, hours=205):
        """What the status command answers `hours` from now."""
        rec = self.read()
        if rec.get("waiting_since"):
            self.write(dict(rec, waiting_since=int(rec["waiting_since"])
                            - hours * 3600))
        out = D.run(self.cli, "btc-responder-status", "--state", self.state)
        self.write(rec)
        return out


LIVE = dict(disbursement_txid=DISBURSED, disbursement_vout=0,
            disbursed_reported=True, upgrade_txid="b0" * 32,
            upgraded_reported=True)
CLAIMED = dict(LIVE, claim_txid=CLAIM, claim_of_txid=REPAID, claim_of_vout=0)


def publish_cases(cli, work):
    print("\n== publish: the claim of the repayment, then the secret ==")
    r = Responder(cli, work, **CLAIMED)
    rec, secrets = r.respond(depth=5)
    check("a claim 5 deep: the secret is held, and the wait says so",
          rec.get("waiting") == "publish:shallow" and not secrets, str(rec))
    rc, said = r.status()
    check("  a claim that stays shallow for days still calls a person",
          rc == 4 and "publish:shallow (205.0h)" in said, f"{rc} {said}")
    rec, secrets = r.respond(depth=6, code=500)
    check("6 deep, and the book does not take it: still owed, still waiting",
          rec.get("waiting") == "publish:shallow" and len(secrets) == 1
          and not rec.get("secret_published"), str(rec))
    # Long past every deadline of the loan but the lender's own Bitcoin one.
    rec, secrets = r.respond(depth=6, tip=TIP + 50_000)
    check("the secret is published however late, never expired",
          secrets == [r.p.t.hex()] and rec.get("secret_published") is True,
          f"{secrets} {rec}")
    check("  and publishing it ends the wait and its clock",
          not rec.get("waiting") and "waiting_since" not in rec, str(rec))
    rc, said = r.status()
    check("  so days later the settled take calls nobody", rc == 0,
          f"{rc} {said}")


def upgrade_cases(cli, work):
    print("\n== anchor: the claim of the principal, then the start ==")
    r = Responder(cli, work, disbursement_txid=DISBURSED, disbursement_vout=0,
                  disbursed_reported=True)
    rec, _ = r.respond(depth=5)
    check("the borrower's claim 5 deep: not started, and the wait says so",
          rec.get("waiting") == "anchor:shallow"
          and not rec.get("upgrade_txid"), str(rec))
    rec, _ = r.respond(depth=6)
    check("6 deep: started, and the wait and its clock are gone",
          rec.get("upgrade_txid") and not rec.get("waiting")
          and "waiting_since" not in rec, str(rec))
    rc, said = r.status()
    check("  so a loan days into its term calls nobody", rc == 0,
          f"{rc} {said}")


def scope_cases(cli, work):
    print("\n== a step ends its own wait, and no other ==")
    old = int(time.time()) - 205 * 3600
    txid = "ab" * 32
    steps = {"disbursement_txid": txid, "upgrade_txid": txid,
             "claim_txid": txid, "secret_published": True,
             "principal_refunded": True}
    for waiting, owner in (
            ("lots", "disbursement_txid"),
            ("wallet: cannot fund it", "disbursement_txid"),
            ("anchor:shallow", "upgrade_txid"),
            ("claim-outpoint", "claim_txid"), ("margin", "claim_txid"),
            ("publish:shallow", "secret_published")):
        for step, value in steps.items():
            state = cli._ResponderState(None)
            state.data["t1"] = {"waiting": waiting, "waiting_since": old,
                                "last_error": "x", "last_error_at": old}
            rec = state.set("t1", **{step: value})
            left = (rec.get("waiting"), rec.get("waiting_since"))
            ends = step == owner
            check(f"{step} {'ends' if ends else 'keeps'} `{waiting}`, and "
                  f"clears the failure",
                  left == ((None, None) if ends else (waiting, old))
                  and rec["last_error"] is None
                  and "last_error_at" not in rec, str(rec))
    state.data["t1"] = {"waiting": "margin", "waiting_since": old,
                        "last_error": "x", "last_error_at": old}
    rec = state.set("t1", claim_txid=None)
    check("a claim a reorg undid is no step done: nothing is cleared",
          (rec["waiting"], rec["waiting_since"], rec["last_error"],
           rec["last_error_at"]) == ("margin", old, "x", old), str(rec))


def refund_cases(cli, work):
    print("\n== a refund sent and not recorded: which leaf spent it ==")
    old = int(time.time()) - 205 * 3600

    def start():
        """A responder that stopped between sending a refund and recording it,
        and the witnesses the two leaves of its principal are spent with."""
        r = Responder(cli, work, disbursement_txid=DISBURSED,
                      disbursement_vout=0, disbursed_reported=True,
                      waiting="anchor:shallow", waiting_since=old,
                      refunding={"txid": DISBURSED, "vout": 0})
        cov = load_covenant()
        tap, leaves = r.p.loan.disbursement_tree()
        claim = [i.hex() for i in
                 cov.hashlock_witness(tap, leaves, "claim", W)]
        refund = [bytes(leaves["refund"]).hex(),
                  cov.control_block(tap, "refund").hex()]
        return r, int(r.p.loan.d_refund) + 1, claim, refund

    def waits(rec):
        return (rec.get("waiting"), rec.get("waiting_since")) == (
            "anchor:shallow", old)

    r, tip, _claim, refund = start()
    rec, _ = r.respond(tip=tip, principal=(REFUND, refund))
    check("the lender's refund: recorded, and no longer in flight",
          rec.get("principal_refunded") == REFUND
          and rec.get("refunding") is None, str(rec))
    check("  and reported to the book", set(r.refunds) == {REFUND}
          and rec.get("refunded_reported") is True, f"{r.refunds} {rec}")
    check("  it ends no wait but its own: `anchor:shallow` and its age stay",
          waits(rec), str(rec))

    r, tip, claim, refund = start()
    rec, _ = r.respond(depth=5, tip=tip, principal=(PRINCIPAL_CLAIM, claim))
    check("the borrower's claim: no refund is in flight, and none is recorded",
          rec.get("refunding") is None and not rec.get("principal_refunded")
          and "refunded_reported" not in rec, str(rec))
    check("  none is reported, and the log says who took it", not r.refunds
          and f"the borrower claimed the principal before the refund landed: "
              f"{PRINCIPAL_CLAIM}" in r.said, f"{r.refunds} {r.said}")
    check("  `anchor:shallow` and its age stay while the claim is shallow",
          waits(rec) and not rec.get("upgrade_txid"), str(rec))
    rec, _ = r.respond(depth=6, tip=tip, principal=(PRINCIPAL_CLAIM, claim))
    check("  and once it is buried the loan starts",
          rec.get("upgrade_txid") and not rec.get("waiting")
          and not rec.get("principal_refunded") and not r.refunds, str(rec))

    r, tip, claim, refund = start()
    rec, _ = r.respond(tip=tip, principal=(REFUND, refund + ["50aa"]))
    check("the lender's refund with a Taproot annex: recorded and reported",
          rec.get("principal_refunded") == REFUND
          and rec.get("refunding") is None and set(r.refunds) == {REFUND},
          f"{r.refunds} {rec}")

    r, tip, claim, refund = start()
    rec, _ = r.respond(depth=5, tip=tip, principal=(PRINCIPAL_CLAIM, claim + ["50aa"]))
    check("the borrower's claim with a Taproot annex: clears refunding, keeps anchor wait",
          rec.get("refunding") is None and not rec.get("principal_refunded")
          and not r.refunds and waits(rec), f"{r.refunds} {rec}")

    _tap, other = r.p.loan.repayment_tree()
    for what, witness in (
            ("no witness", []),
            ("one item", refund[:1]),
            ("key-path with annex", [refund[0], "50aa"]),
            ("the refund leaf of another output",
             [bytes(other["refund"]).hex(), refund[1]]),
            ("the refund leaf where no leaf goes",
             [refund[0], "00", refund[1]]),
            ("a leaf that is not hex", ["zz", refund[1]]),
            ("a control block that is not hex", [refund[0], "zz"]),
            ("a control block that is None", [refund[0], None]),
            ("a control block that is empty", [refund[0], ""]),
            ("a short control block", [refund[0], "00" * 32]),
            ("a leaf with whitespace", [" " + refund[0], refund[1]]),
            ("an empty dict", {}),
            ("a dict keyed by -2", {-2: refund[0], -1: refund[1]}),
            ("None instead of a list", None),
            ("a string instead of a list", "not-a-list"),
            ("a tuple instead of a list", (refund[0], refund[1]))):
        r, tip, claim, refund = start()
        rec, _ = r.respond(tip=tip, principal=(REFUND, witness))
        check(f"{what}: no refund is recorded or reported",
              not rec.get("principal_refunded") and not r.refunds
              and "refunded_reported" not in rec, f"{r.refunds} {rec}")
        check("  it stays in flight, and the log and the record say why",
              rec.get("refunding") == {"txid": DISBURSED, "vout": 0}
              and "through neither the claim nor the refund" in r.said
              and REFUND in str(rec.get("last_error")) and waits(rec),
              f"{r.said} {rec}")
    # A repeated identical unrecognised witness does not log again or advance last_error_at.
    first_said = r.said.count("through neither the claim nor the refund")
    first_at = rec.get("last_error_at")
    rec2, _ = r.respond(tip=tip, principal=(REFUND, (refund[0], refund[1])))
    check("repeated unrecognised witness logs once and preserves last_error_at",
          first_said == 1
          and r.said.count("through neither the claim nor the refund") == 0
          and rec2.get("last_error_at") == first_at,
          f"{first_said}->{r.said.count('through neither the claim nor the refund')} "
          f"{first_at}->{rec2.get('last_error_at')}")
    rec, _ = r.respond(tip=tip, principal=(REFUND, refund))
    check("and the next pass that can read the refund still recovers it",
          rec.get("principal_refunded") == REFUND and not rec.get("last_error")
          and set(r.refunds) == {REFUND}, f"{r.refunds} {rec}")


def repair_cases(cli, work):
    print("\n== a state file that already holds a finished wait ==")
    old = int(time.time()) - 205 * 3600

    def start(waiting, **rec):
        r = Responder(cli, work, waiting=waiting, waiting_since=old, **rec)
        before = r.status(hours=0)[0]
        cli._ResponderState(r.state, exclusive=True)._lockf.close()
        rec = r.read()
        return before, rec.get("waiting"), rec.get("waiting_since"), \
            r.status(hours=0)[0]

    got = start("publish:shallow", **CLAIMED, secret_published=True)
    check("a published secret still waiting on `publish:shallow` is the "
          "reported alarm, and starting the responder ends it",
          got == (4, None, None, 0), str(got))
    got = start("anchor:shallow", **LIVE)
    check("so is a started loan still waiting on `anchor:shallow`",
          got == (4, None, None, 0), str(got))
    for waiting, rec, what in (
            ("publish:shallow", CLAIMED, "a secret not published yet"),
            ("anchor:shallow", {}, "a loan not started yet"),
            ("margin", dict(CLAIMED, secret_published=True),
             "another reason on a settled take")):
        got = start(waiting, **rec)
        check(f"{what} keeps its wait and its clock",
              got == (4, waiting, old, 4), str(got))
    for waiting, rec in (
            ("publish:shallow", dict(CLAIMED, secret_published="false")),
            ("publish:shallow", dict(CLAIMED, secret_published=1)),
            ("anchor:shallow", dict(LIVE, upgrade_txid=True)),
            ("anchor:shallow", dict(LIVE, upgrade_txid="invalid")),
            ("anchor:shallow", dict(LIVE, upgrade_txid="zz" * 32))):
        field = ("secret_published" if waiting.startswith("publish:")
                 else "upgrade_txid")
        got = start(waiting, **rec)
        check(f"{field} {rec[field]!r} is no record of the step: the wait and "
              f"its clock stay", got == (4, waiting, old, 4), str(got))


def funding_cases(cli, work):
    print("\n== a funding that never confirms ==")
    r = Responder(cli, work)
    rec, _ = r.respond(funding=0)
    check("unconfirmed: not paid, and the wait names the collateral, not "
          "`publish`", "0 of the 2 " in str(rec.get("waiting"))
          and not rec.get("disbursement_txid"), str(rec))
    over = int(r.p.loan.d_refund) + 1
    rec, _ = r.respond(funding=0, tip=over)
    check("past the principal's refund height: the wait is over, and nothing "
          "was paid", not rec.get("waiting") and "waiting_since" not in rec
          and not rec.get("disbursement_txid") and not rec.get("disbursing"),
          str(rec))
    check("  nobody is called", r.status()[0] == 0)
    check("  and the lot is the lender's to offer again",
          not cli.signed_lease_active(rec, r.book["takes"]["takes"][0],
                                      int(time.time()), over, lambda: True))


class Ledger(Seq):
    """A node that knows the transactions and the coins it is given: `known`
    by txid, `coins` by outpoint, and `unspents` for a scan by address. A
    payment sent to it is kept, and the answer is lost."""

    def __init__(self, t, known=(), coins=(), unspents=()):
        super().__init__(t)
        self.known = {tx["txid"]: tx for tx in known}
        self.coins, self.unspents = set(coins), list(unspents)
        self.on_send = None

    def getrawtransaction(self, txid, verbose=False):
        if txid not in self.known:
            raise RuntimeError("no such transaction")
        return self.known[txid]

    def gettxout(self, txid, vout, mempool=True):
        return {"confirmations": 0} if (txid, vout) in self.coins else None

    def scantxoutset(self, action, descs):
        return {"success": True, "height": self.tip, "unspents": self.unspents}

    def signrawtransactionwithwallet(self, raw):
        return {"hex": raw, "complete": True}

    def decoderawtransaction(self, raw):
        BC._seq_tf()
        from test_framework.messages import tx_from_hex
        tx = tx_from_hex(raw)
        return {"txid": tx.rehash(), "vout": [
            {"n": n, "scriptPubKey": {"hex": o.scriptPubKey.hex()}}
            for n, o in enumerate(tx.vout)]}

    def sendrawtransaction(self, raw):
        self.on_send(self.decoderawtransaction(raw))
        raise TimeoutError("the answer was lost")


def recovery_cases(cli, work):
    print("\n== a principal sent and not recorded: which output was paid ==")
    OTHER = "d7" * 32

    def start(legacy=False, vout=0):
        r = Responder(cli, work)
        spk = r.p.loan.disbursement_spk().hex()
        rec = dict(r.read(), disbursing=spk)
        if not legacy:
            rec["disbursing_outpoint"] = {"txid": DISBURSED, "vout": vout}
        r.write(rec)
        return r, spk

    def claim(r, *inputs):
        """The reported claim: [(txid, vout, witness), ...]."""
        r.book["takes"]["takes"][0]["principal_claim_txid"] = PRINCIPAL_CLAIM
        return {"txid": PRINCIPAL_CLAIM, "vin": [
            {"txid": t, "vout": v, "txinwitness": w} for t, v, w in inputs]}

    def paying(r, txid, spk, **kw):
        return {"txid": txid, "vout": [dict(
            {"n": 0, "scriptPubKey": {"hex": spk}, "asset": r.p.loan.debt_asset,
             "value": r.p.loan.principal / 1e8}, **kw)]}

    def recovered(r, rec, txid=DISBURSED, vout=0):
        return (rec.get("disbursement_txid"), rec.get("disbursement_vout")) \
            == (txid, vout) and not rec.get("disbursing") \
            and rec.get("disbursing_outpoint") is None \
            and rec.get("disbursed_reported") is True \
            and set(r.disbursed) == {(txid, vout)}

    def untouched(r, rec, before):
        return rec == before and not r.disbursed \
            and "will NOT be sent again" in r.said

    secret = [W.hex()]
    r, spk = start()
    tx = claim(r, (DISBURSED, 0, secret))
    rec, _ = r.respond(seq=Ledger(r.p.t, [tx]))
    check("a claim spending the recorded outpoint with the loan's secret: "
          "recorded and reported", recovered(r, rec), f"{rec} {r.said}")

    r, spk = start()
    tx = claim(r, (OTHER, 0, secret), (DISBURSED, 0, secret))
    rec, _ = r.respond(seq=Ledger(r.p.t, [tx]))
    check("  whichever input it is", recovered(r, rec), f"{rec} {r.said}")

    for what, inputs in (
            ("the secret on another transaction's output",
             [(OTHER, 0, secret)]),
            ("the secret on another output of the same transaction",
             [(DISBURSED, 1, secret)]),
            ("the outpoint spent without the secret", [(DISBURSED, 0, [])]),
            ("the outpoint on one input and the secret on another",
             [(DISBURSED, 0, []), (OTHER, 0, secret)])):
        r, spk = start()
        before = r.read()
        # The other output pays the same address, asset and amount: with an
        # outpoint on record, only that outpoint counts.
        node = Ledger(r.p.t, [claim(r, *inputs), paying(r, OTHER, spk)])
        rec, _ = r.respond(seq=node)
        check(f"{what}: not recorded or reported, and still in flight",
              untouched(r, rec, before), f"{rec} {r.disbursed} {r.said}")

    r, spk = start(vout=2)
    rec, _ = r.respond(seq=Ledger(r.p.t, coins=[(DISBURSED, 2)]))
    check("the recorded outpoint unspent: recovered with no claim reported",
          recovered(r, rec, vout=2), f"{rec} {r.said}")

    def unspent(r, txid):
        return {"txid": txid, "vout": 0, "height": TIP,
                "asset": r.p.loan.debt_asset,
                "amount": r.p.loan.principal / 1e8}

    r, spk = start()
    before = r.read()
    rec, _ = r.respond(seq=Ledger(r.p.t, unspents=[unspent(r, OTHER)]))
    check("another coin at the same address is not the recorded outpoint",
          untouched(r, rec, before), f"{rec} {r.said}")

    r, spk = start()
    before, node = r.read(), Ledger(r.p.t)
    node.gettxout = lambda *a: (_ for _ in ()).throw(TimeoutError("busy"))
    rec, _ = r.respond(seq=node)
    check("a node that cannot look the outpoint up: left alone",
          rec == before and not r.disbursed
          and "cannot check whether the disbursement went out" in r.said,
          f"{rec} {r.said}")

    for seen, what in ((True, "in the mempool only: a payment not mined yet"),
                       (False, "in the chain only: its claim not mined yet")):
        r, spk = start()
        node = Ledger(r.p.t)
        node.gettxout = lambda txid, vout, mempool=True: \
            {"confirmations": 0} if mempool is seen \
            and (txid, vout) == (DISBURSED, 0) else None
        rec, _ = r.respond(seq=node)
        check(f"the recorded outpoint unspent {what}", recovered(r, rec),
              f"{rec} {r.said}")

    print("\n== a recorded outpoint that is not a valid one ==")
    for bad in ({}, {"txid": "bad", "vout": 0}, {"txid": "zz" * 32, "vout": 0},
                {"txid": 7, "vout": 0}, {"vout": 0}, {"txid": DISBURSED},
                {"txid": DISBURSED, "vout": True},
                {"txid": DISBURSED, "vout": False},
                {"txid": DISBURSED, "vout": -1},
                {"txid": DISBURSED, "vout": "0"},
                {"txid": DISBURSED, "vout": 0.0},
                [], "", 0, False, f"{DISBURSED}:0"):
        r, spk = start()
        before = dict(r.read(), disbursing_outpoint=bad)
        later = dict(r.read(), disbursing_outpoint={"txid": OTHER, "vout": 3})
        with open(r.state, "w") as f:
            json.dump({"t1": before, "t2": later}, f)
        # All that would recover it by address, or from the claim, is there.
        tx = claim(r, (DISBURSED, 0, secret))
        takes = r.book["takes"]["takes"]
        takes.append(dict(takes[0], take_id="t2"))
        node = Ledger(r.p.t, [tx, paying(r, DISBURSED, spk)],
                      coins=[(DISBURSED, 0), (DISBURSED, 1), (OTHER, 3)],
                      unspents=[unspent(r, DISBURSED)])
        rec, _ = r.respond(seq=node)
        with open(r.state) as f:
            after = json.load(f)["t2"]
        check(f"{bad!r}: still in flight, and the log says why",
              rec == before and "take t1: cannot check whether the "
              "disbursement went out" in r.said
              and "not a valid outpoint" in r.said, f"{rec} {r.said}")
        check("  and a later take in the same pass is recovered",
              (after.get("disbursement_txid"), after.get("disbursement_vout"))
              == (OTHER, 3) and set(r.disbursed) == {(OTHER, 3)},
              f"{after} {r.disbursed} {r.said}")
        check("  nor does a reported claim stand in for it",
              cli._claimed_disbursement(node, r.p.loan, spk, bad,
                                        PRINCIPAL_CLAIM) is None)

    print("\n== the same, in flight from before the outpoint was recorded ==")
    r, spk = start(legacy=True)
    rec, _ = r.respond(seq=Ledger(r.p.t, unspents=[unspent(r, DISBURSED)]))
    check("found unspent at its address", recovered(r, rec), f"{rec} {r.said}")
    r, spk = start(legacy=True)
    node = Ledger(r.p.t, [claim(r, (DISBURSED, 0, secret)),
                          paying(r, DISBURSED, spk)])
    rec, _ = r.respond(seq=node)
    check("claimed: the spent output paid the principal to its address",
          recovered(r, rec), f"{rec} {r.said}")
    for what, kw in (
            ("another address", {"scriptPubKey": {"hex": "0014" + "ee" * 20}}),
            ("another asset", {"asset": "33" * 32}),
            ("an asset of None", {"asset": None}),
            ("no asset named", {"asset": ...}),
            ("another amount", {"value": 1.0}),
            ("another index", {"n": 1}),
            ("an output that cannot be read back", None)):
        r, spk = start(legacy=True)
        before = r.read()
        known = [claim(r, (DISBURSED, 0, secret))]
        if kw is not None:
            tx = paying(r, DISBURSED, spk, **kw)
            if kw.get("asset") is ...:
                del tx["vout"][0]["asset"]
            known.append(tx)
        rec, _ = r.respond(seq=Ledger(r.p.t, known))
        check(f"{what}: not recorded or reported, and still in flight",
              untouched(r, rec, before), f"{rec} {r.disbursed} {r.said}")

    print("\n== the outpoint is on disk before the broadcast ==")
    real = BC.pay_disbursement

    def send(r, node, pay=real):
        """A pass that really builds the payment, from one stand-in coin."""
        loan, saved = r.p.loan, BC._seq_explicit_many
        coin = types.SimpleNamespace(txid="a7" * 32, vout=0,
                                     asset=loan.debt_asset,
                                     amount=loan.principal + 5_000)
        with D.stubbed(cli, Btc(loan, 50), node, r.book):
            BC._seq_explicit_many = lambda n, need: [coin]
            BC.pay_disbursement = lambda n, ln, fee_asset=None, **kw: pay(
                n, ln, change_spk=bytes.fromhex("0014" + "ab" * 20), fee=1_000,
                fee_asset=loan.debt_asset, **kw)
            try:
                rc, said = D.run(cli, "btc-respond", "--config", r.cfg)
            finally:
                BC._seq_explicit_many = saved
        check("  (the pass ran clean)", rc == 0 and "pass failed" not in said,
              f"{rc} {said}")
        return r.read()

    for reached in (False, True):
        r = Responder(cli, work)
        # Left over from an attempt an operator cleared.
        r.write(dict(r.read(), disbursing=None,
                     disbursing_outpoint={"txid": OTHER, "vout": 9}))
        node, sent = Ledger(r.p.t), []

        def on_send(tx):
            sent.append((tx["txid"], r.read()))
            if reached:
                node.coins.add((tx["txid"], 0))
        node.on_send = on_send
        rec = send(r, node)
        txid, then = sent[0] if sent else (None, {})
        check("when the payment is sent, the record already names it",
              len(sent) == 1 and then.get("disbursing")
              and then.get("disbursing_outpoint") == {"txid": txid, "vout": 0},
              f"{sent}")
        if reached:
            check("  it reached the mempool: recovered in the same pass",
                  rec.get("disbursement_txid") == txid
                  and not rec.get("disbursing")
                  and rec.get("disbursing_outpoint") is None, str(rec))
            continue
        check("  it is nowhere to be seen: still in flight",
              rec.get("disbursing") and not rec.get("disbursement_txid"),
              str(rec))
        rec, _ = r.respond(seq=Ledger(r.p.t, [claim(r, (txid, 0, secret))]))
        check("  and a later pass recovers it from the claim that spends it",
              recovered(r, rec, txid), f"{rec} {r.said}")

    r = Responder(cli, work)
    node, sent = Ledger(r.p.t), []
    node.on_send = sent.append
    node.decoderawtransaction = lambda raw: {}
    rec = send(r, node)
    check("a payment whose outpoint cannot be recorded is not sent",
          not sent and not rec.get("disbursing")
          and str(rec.get("waiting")).startswith("wallet: "), str(rec))

    r = Responder(cli, work)
    loan, saved = r.p.loan, BC._seq_explicit_many
    node, sent, asked = Ledger(r.p.t), [], []
    node.sendrawtransaction = sent.append

    def unwritable(txid, vout):
        asked.append((txid, vout))
        raise OSError("disk full")
    BC._seq_explicit_many = lambda n, need: [types.SimpleNamespace(
        txid="a7" * 32, vout=0, asset=loan.debt_asset,
        amount=loan.principal + 5_000)]
    try:
        real(node, loan, change_spk=bytes.fromhex("0014" + "ab" * 20),
             fee=1_000, fee_asset=loan.debt_asset, on_signed=unwritable)
        raised = None
    except Exception as e:                              # noqa: BLE001
        raised = e
    finally:
        BC._seq_explicit_many = saved
    check("on_signed raising is NotBroadcast, and nothing is broadcast",
          type(raised) is BC.NotBroadcast and "disk full" in str(raised)
          and len(asked) == 1 and not sent, f"{raised!r} {asked} {sent}")

    print("\n== the recorded outpoint goes when its attempt is over ==")
    r = Responder(cli, work)
    node, during = Ledger(r.p.t), []

    def answered(raw):
        during.append(r.read().get("disbursing_outpoint"))
        return node.decoderawtransaction(raw)["txid"]
    node.sendrawtransaction = answered
    rec = send(r, node)
    check("sent and answered: recorded as paid, and cleared",
          during and during[0]
          and rec.get("disbursement_txid") == during[0]["txid"]
          and not rec.get("disbursing")
          and rec.get("disbursing_outpoint") is None, f"{during} {rec}")

    def not_sent(n, ln, on_signed=None, **kw):
        on_signed(DISBURSED, 0)
        during.append(r.read().get("disbursing_outpoint"))
        raise BC.NotBroadcast("the wallet went away")
    r, during = Responder(cli, work), []
    rec = send(r, Ledger(r.p.t), not_sent)
    check("not broadcast after it was recorded: cleared",
          during == [{"txid": DISBURSED, "vout": 0}]
          and "the wallet went away" in str(rec.get("waiting"))
          and not rec.get("disbursing")
          and rec.get("disbursing_outpoint") is None, f"{during} {rec}")
    for what, found in (("cleared by an operator", ()),
                        ("recorded by an operator",
                         ("--found", f"{OTHER}:1"))):
        r, spk = start()
        rc, said = D.run(cli, "btc-responder-clear", "--state", r.state,
                         "--take", "t1", "--force", *found)
        rec = r.read()
        check(f"{what}: cleared", rc == 0 and not rec.get("disbursing")
              and rec.get("disbursing_outpoint") is None
              and rec.get("disbursement_txid") == (OTHER if found else None),
              f"{rc} {said} {rec}")


def main():
    cli = D.load_cli()
    work = tempfile.mkdtemp(prefix="pignus-waits-")
    try:
        publish_cases(cli, work)
        upgrade_cases(cli, work)
        scope_cases(cli, work)
        refund_cases(cli, work)
        repair_cases(cli, work)
        funding_cases(cli, work)
        recovery_cases(cli, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"\n{D.PASS} checks passed, {D.FAIL} failed")
    return 1 if D.FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
