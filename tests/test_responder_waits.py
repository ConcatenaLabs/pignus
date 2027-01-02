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
  3. A state file that already holds such a wait is repaired when the
     responder starts, and no other wait is touched.
  4. A funding that never confirms is not paid, and its wait ends when the
     principal's refund height passes.

Offline: both nodes and the book are stand-ins.
"""

import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time

import test_disburse_depth as D
from test_disburse_depth import BC, R, check

TIP = 100_000
DISBURSED, REPAID = "d0" * 32, "e1" * 32
PRINCIPAL_CLAIM, CLAIM = "c0" * 32, "c1" * 32
W = os.urandom(32)


class Seq(D.Seq):
    """A node without an index whose block `depth` deep holds the borrower's
    claim of the principal and the lender's claim of the repayment."""

    def __init__(self, t, depth=1, tip=TIP):
        super().__init__()
        self.tip, self.at = tip, tip - depth + 1
        self.txs = [self.spend(PRINCIPAL_CLAIM, DISBURSED, W),
                    self.spend(CLAIM, REPAID, t)]

    @staticmethod
    def spend(txid, of, secret):
        return {"txid": txid, "vin": [{"txid": of, "vout": 0,
                                       "txinwitness": [secret.hex()]}]}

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

    def respond(self, depth=1, tip=TIP, code=200, funding=50):
        """One pass: (the record after it, the secrets it handed over)."""
        secrets = []

        def post(base, path, body):
            if body.get("secret_t"):
                secrets.append(body["secret_t"])
                return code, {} if code == 200 else {"error": "no"}
            return 200, {}

        with D.stubbed(self.cli, Btc(self.p.loan, funding),
                       Seq(self.p.t, depth, tip), self.book) as paid:
            self.cli.book_post = post
            rc, said = D.run(self.cli, "btc-respond", "--config", self.cfg)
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


def main():
    cli = D.load_cli()
    work = tempfile.mkdtemp(prefix="pignus-waits-")
    try:
        publish_cases(cli, work)
        upgrade_cases(cli, work)
        repair_cases(cli, work)
        funding_cases(cli, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"\n{D.PASS} checks passed, {D.FAIL} failed")
    return 1 if D.FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
