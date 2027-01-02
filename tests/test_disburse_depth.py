#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""How deep the collateral must be before a principal is paid, by loan size.

A principal stays payable once it is sent, so a borrower who reorganizes
Bitcoin deeper than the pre-vault and double-spends it keeps the collateral and
opens the principal too. The depth a lender waits for therefore has a floor
that grows with the loan, and nothing a caller passes may go under it.

  1. The curve: every threshold, one satoshi either side of it, and that it
     never falls as the amount rises.
  2. The gate every paying path asks: refused one confirmation short, allowed
     at the floor, and a caller's own number raises it but never lowers it.
  3. `btc-disburse`: a --disburse-conf under the floor is refused before either
     chain is asked anything, --force or not, and nothing is paid short of it.
  4. `btc-respond`: its `disburse_conf` covers every loan at once, so it is a
     minimum, and a loan that needs more waits for its own floor.

Offline: both nodes and the book are stand-ins.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, ROOT)

from pignus import adaptor as A                  # noqa: E402
from pignus import btc_collateral as BC          # noqa: E402
from pignus import btc_relay as R                # noqa: E402

COIN = 100_000_000
# Written out rather than read from the table under test.
CURVE = (
    (0, 2), (1, 2), (20_000, 2), (100_000, 2),
    (9_999_999, 2), (10_000_000, 3), (10_000_001, 3),
    (50_000_000, 3),
    (99_999_999, 3), (100_000_000, 6), (100_000_001, 6),
    (500_000_000, 6),
    (999_999_999, 6), (1_000_000_000, 12), (1_000_000_001, 12),
    (5_000_000_000, 12),
    (9_999_999_999, 12), (10_000_000_000, 24), (10_000_000_001, 24),
    (21_000_000 * COIN, 24),
)
# One loan inside each tier and one exactly on each threshold.
SIZES = ((20_000, 2), (COIN // 10, 3), (COIN // 2, 3), (COIN, 6),
         (10 * COIN, 12), (100 * COIN, 24))
PREVAULT = ("aa" * 32, 0)
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def load_cli():
    loader = importlib.machinery.SourceFileLoader(
        "pignus_cli_depth", os.path.join(ROOT, "bin", "pignus-cli"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Party:
    """A signed offer of `btc_amount` satoshis, and the loan taken from it."""

    def __init__(self, btc_amount):
        self.lsec, self.bsec = A.new_secret(), A.new_secret()
        self.lender_x = A.xonly_pubkey(self.lsec).hex()
        self.t = os.urandom(32)
        self.offer = dict(
            btc_amount=btc_amount, lender_x=self.lender_x, oracle_x="22" * 32,
            recover_after=104_600, debt_asset="11" * 32, debt=10_500_000_000,
            principal=10_000_000_000, repay_deadline=143_200,
            abort_after=100_300, upgrade_fee=10_000, d_refund=100_720,
            lender_prog="cc" * 20, lender_ver=0, market="BTC/USDX",
            strike=42_000 * 100_000, price_scale=100_000)
        self.loan = BC.loan_from_dict(dict(
            self.offer, borrower_x=A.xonly_pubkey(self.bsec).hex(),
            h_w=BC.sha256(os.urandom(32)).hex(), borrower_prog="dd" * 20,
            borrower_ver=0, payment_hash=BC.sha256(self.t).hex()))
        self.presig = BC.presign_upgrade(self.loan, *PREVAULT, self.bsec).hex()


class Btc:
    """A Bitcoin node holding one loan's pre-vault at a given depth."""

    def __init__(self, loan, confirmations):
        self.coin = {"value": loan.prevault_value() / 1e8,
                     "scriptPubKey": {"hex": loan.prevault_spk().hex()},
                     "confirmations": confirmations}
        self.calls = 0

    def gettxout(self, txid, vout, mempool=True):
        self.calls += 1
        return self.coin if (txid, vout) == PREVAULT else None

    def getblockcount(self):
        self.calls += 1
        return 100_000

    def estimatesmartfee(self, *a):
        return {"feerate": 0.00002}


class Seq:
    """A Sequentia node on which no principal has been paid."""

    def __init__(self):
        self.calls = 0

    def getblockcount(self):
        self.calls += 1
        return 100_000

    def getwalletinfo(self):
        return {}

    def getdescriptorinfo(self, d):
        return {"descriptor": d}

    def scantxoutset(self, action, descs):
        self.calls += 1
        return {"success": True, "height": 100_000, "unspents": []}


def curve_cases():
    print("\n== the floor, by satoshis of collateral ==")
    for amount, want in CURVE:
        got = BC.disburse_depth_floor(amount)
        check(f"{amount} satoshis: {want}", got == want, f"got {got}")
    check("an amount carried as a string, as a ticket does, reads the same",
          BC.disburse_depth_floor(str(COIN)) == 6)
    tiers = BC.DISBURSE_DEPTH_TIERS
    starts = [s for s, _ in tiers]
    depths = [d for _, d in tiers]
    check("the thresholds and the depths both rise, from zero satoshis",
          starts[0] == 0 and starts == sorted(set(starts))
          and depths == sorted(set(depths)), str(tiers))
    check("and no loan, however small, goes under the two-block floor",
          min(depths) == BC.MIN_ANCHOR_DEPTH == 2)
    try:
        BC.disburse_depth_floor(-1)
        check("a negative amount is refused", False)
    except ValueError:
        check("a negative amount is refused", True)


def gate_cases():
    print("\n== the gate every paying path asks ==")
    for amount, floor in SIZES:
        loan = Party(amount).loan

        def ask(conf, **kw):
            return BC.collateral_disbursable(Btc(loan, conf), loan, *PREVAULT,
                                             **kw)
        ok, why = ask(floor - 1)
        check(f"{amount} satoshis at {floor - 1}: refused, naming the "
              f"{floor} it waits for",
              ok is False and f"{floor - 1} of the {floor} " in why, why)
        check("  and refused unconfirmed", ask(0)[0] is False)
        check(f"  allowed at {floor} and above",
              ask(floor)[0] is True and ask(floor + 1)[0] is True)
        check("  a smaller number from the caller lowers nothing",
              not any(ask(floor - 1, min_conf=m)[0]
                      for m in (None, 0, 1, floor - 1)))
        check("  a larger one is honoured",
              ask(floor, min_conf=floor + 1)[0] is False
              and ask(floor + 1, min_conf=floor + 1)[0] is True)
        check("  funding_confirmed answers the same",
              BC.funding_confirmed(Btc(loan, floor - 1), loan, *PREVAULT,
                                   min_conf=1) is False
              and BC.funding_confirmed(Btc(loan, floor), loan,
                                       *PREVAULT) is True)
    big, small = Party(COIN).loan, Party(20_000).loan
    ok, why = BC.collateral_disbursable(Btc(small, 100), big, *PREVAULT)
    check("depth never stands in for the right coin", ok is False
          and "does not pay this loan" in why, why)


def run(cli, *argv):
    """The CLI as a person runs it: (exit code, stderr)."""
    err, saved = io.StringIO(), sys.argv
    sys.argv = ["pignus-cli", *argv]
    try:
        with contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main()
    except SystemExit as e:
        rc = e.code
    finally:
        sys.argv = saved
    return rc, err.getvalue()


@contextlib.contextmanager
def stubbed(cli, btc, seq, book=None):
    """The CLI with both nodes replaced and payments recorded, not sent."""
    paid = []

    def pay(node, loan, **kw):
        paid.append(loan.btc_amount)
        return "ef" * 32, 0

    saved = (cli.btc_node_from, cli.node_from, cli.book_get, cli.book_post,
             BC.pay_disbursement)
    cli.btc_node_from = lambda args: btc
    cli.node_from = lambda args: seq
    cli.book_get = lambda base, path: book["offers" if "offers" in path
                                           else "takes"]
    cli.book_post = lambda base, path, body: (200, {})
    BC.pay_disbursement = pay
    try:
        yield paid
    finally:
        (cli.btc_node_from, cli.node_from, cli.book_get, cli.book_post,
         BC.pay_disbursement) = saved


def disburse_cases(cli, work):
    print("\n== btc-disburse ==")
    path = os.path.join(work, "loan.json")

    def disburse(p, conf, *flags):
        with open(path, "w") as f:
            json.dump(dict(BC.loan_to_dict(p.loan), _stage="funded",
                           prevault_txid=PREVAULT[0], prevault_vout=PREVAULT[1],
                           upgrade_presig=p.presig), f)
        btc, seq = Btc(p.loan, conf), Seq()
        with stubbed(cli, btc, seq) as paid:
            rc, said = run(cli, "btc-disburse", path, *flags)
        return rc, said, paid, btc.calls + seq.calls

    for amount, floor in SIZES:
        p = Party(amount)
        low = str(floor - 1)
        for extra in ((), ("--force",)):
            rc, said, paid, calls = disburse(p, 1000, "--disburse-conf", low,
                                             *extra)
            check(f"{amount} satoshis: --disburse-conf {low} "
                  f"{' '.join(extra)} is refused, naming the floor of {floor}",
                  rc == 2 and not paid and f"is {floor}." in said
                  and "--disburse-conf" in said, f"{rc} {paid} {said}")
            check("  before either chain is asked anything", calls == 0,
                  str(calls))
        rc, said, paid, _ = disburse(p, floor - 1)
        check(f"  nothing is paid at {floor - 1}",
              rc == 2 and not paid and "not disbursing" in said,
              f"{rc} {paid} {said}")
        rc, said, paid, _ = disburse(p, floor - 1, "--force")
        check("  nor with --force", rc == 2 and not paid, f"{rc} {paid} {said}")
        rc, said, paid, _ = disburse(p, floor)
        check(f"  paid once at {floor}, with no flag",
              rc == 0 and paid == [amount], f"{rc} {paid} {said}")
        rc, said, paid, _ = disburse(p, floor, "--disburse-conf", str(floor))
        check("  and with the floor itself as the flag",
              rc == 0 and paid == [amount], f"{rc} {paid} {said}")
        rc, said, paid, _ = disburse(p, floor, "--disburse-conf",
                                     str(floor + 1))
        check("  a deeper flag waits for the deeper number",
              rc == 2 and not paid and f"of the {floor + 1} " in said,
              f"{rc} {paid} {said}")
    for bad in ("0", "-1"):
        rc, said, paid, _ = disburse(Party(20_000), 1000,
                                     f"--disburse-conf={bad}")
        check(f"the smallest loan refuses {bad} too", rc == 2 and not paid,
              f"{rc} {paid} {said}")


def respond_cases(cli, work):
    print("\n== btc-respond ==")
    key = os.path.join(work, "lender.key")

    def respond(p, conf, asked):
        with open(key, "w") as f:
            f.write(p.lsec.hex())
        os.chmod(key, 0o600)
        oid = R.offer_id(p.offer, p.offer["market"], 1)
        state = os.path.join(work, "state.json")
        with open(state, "w") as f:
            json.dump({"t1": {
                "t": p.t.hex(), "btc_offer_id": oid,
                "prevault_txid": PREVAULT[0], "prevault_vout": PREVAULT[1],
                "upgrade_presig": p.presig,
                "vault_txid": BC.upgrade_tx(p.loan, *PREVAULT).txid(),
                "loan": BC.loan_to_dict(p.loan)}}, f)
        cfg = os.path.join(work, "responder.json")
        with open(cfg, "w") as f:
            json.dump({"lender_key": key, "state": state,
                       **({} if asked is None else {"disburse_conf": asked}),
                       "rpc": {"user": "u", "password": "p"},
                       "btc_rpc": {"user": "u", "password": "p"}}, f)
        book = {
            "offers": {"offers": [{
                "btc_offer_id": oid, "loan": p.offer, "lots": 1,
                "market": p.offer["market"], "status": "open",
                "offer_sig": R.sign_offer(p.lsec, p.offer,
                                          p.offer["market"], 1)}]},
            "takes": {"takes": [{
                "take_id": "t1", "btc_offer_id": oid, "status": "signed",
                "prevault_txid": PREVAULT[0], "prevault_vout": PREVAULT[1],
                "upgrade_presig": p.presig,
                "loan": BC.loan_to_dict(p.loan)}]}}
        with stubbed(cli, Btc(p.loan, conf), Seq(), book) as paid:
            rc, said = run(cli, "btc-respond", "--config", cfg)
        with open(state) as f:
            return rc, said, paid, json.load(f)["t1"]

    for amount, floor in SIZES:
        p = Party(amount)
        # The shipped configuration says 2, whatever the offers are worth.
        rc, said, paid, rec = respond(p, floor - 1, 2)
        check(f"{amount} satoshis, disburse_conf 2: not paid at {floor - 1}, "
              f"and the wait on record names {floor}",
              rc == 0 and not paid
              and f"{floor - 1} of the {floor} " in str(rec.get("waiting")),
              f"{rc} {paid} {said} {rec.get('waiting')}")
        rc, said, paid, rec = respond(p, floor, 2)
        check(f"  paid once at {floor}", rc == 0 and paid == [amount]
              and rec.get("disbursement_txid") == "ef" * 32,
              f"{rc} {paid} {said}")
        rc, said, paid, rec = respond(p, floor, None)
        check("  and the same with nothing configured",
              rc == 0 and paid == [amount], f"{rc} {paid} {said}")
        rc, said, paid, rec = respond(p, floor, floor + 1)
        check(f"  a configured {floor + 1} is waited for",
              rc == 0 and not paid
              and f"of the {floor + 1} " in str(rec.get("waiting")),
              f"{rc} {paid} {said} {rec.get('waiting')}")
    rc, said, paid, _ = respond_refused(cli, work)
    check("a configured 1 is under every floor and stops the responder",
          rc == 2 and not paid and "floor is 2" in said, f"{rc} {said}")


def respond_refused(cli, work):
    cfg = os.path.join(work, "low.json")
    with open(cfg, "w") as f:
        json.dump({"lender_key": os.path.join(work, "lender.key"),
                   "disburse_conf": 1}, f)
    with stubbed(cli, None, None) as paid:
        rc, said = run(cli, "btc-respond", "--config", cfg)
    return rc, said, paid, None


def main():
    cli = load_cli()
    work = tempfile.mkdtemp(prefix="pignus-depth-")
    try:
        curve_cases()
        gate_cases()
        disburse_cases(cli, work)
        respond_cases(cli, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
