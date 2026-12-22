# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""A liquidator's round over version 2 loans.

Each round reads the book's live version 2 loans and, for each, believes the
book for nothing: the vault's coin is fetched from this node and compared with
the script its terms and state derive; the price is the oracle's own format-2
record, checked against the key, the pair and the precision the vault pins;
its beacon is a coin of the oracle's beacon asset this node shows unspent at
the script the record names, spent through the recreate leaf of the epoch the
oracle's own beacon log derives. Then the rule decides (`vault2.liquidation_plan`:
only an unhealthy vault, only as far as its target, the seizure the bonus
allows), `seqc` runs the program against the finished transaction, and the
wallet signs only its own inputs.

The transaction's lock time is the attestation's time, so it can be mined only
once the chain's median time has passed that time. The median time runs about
six blocks behind the tip, and an oracle signs more often than that, so its
newest record is usually too young: the round takes the oracle's newest record
the median time has passed, newer than the vault's last, under a beacon this
node still shows live, from the records the book keeps of each oracle.

A loan of several oracles settles on a record: one price at one time that at
least its threshold of its oracles signed alike. The liquidator reads each
oracle's recent records from the book, verifies every one here against that
oracle's key, the pair and the precision, and takes the newest record enough
of them share that is newer than the vault's last and older than the chain's
median time, with a live beacon coin for each signer.
"""

import json
import sys
import time
import urllib.error
import urllib.request

from . import vault2 as V2
from .sequentia_oracle import attestation as AF


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode())


def _note(warned, who, reason):
    if warned.get(who) != reason:
        warned[who] = reason
        print(f"  v2 {who[:12]}: {reason}", file=sys.stderr)


def beacon_coin(node, book, oracle_x, beacon_asset, program):
    """(Coin, recreate witness) of a live coin at the beacon `program` of the
    oracle `oracle_x`, holding its beacon asset."""
    v = _get(f"{book.rstrip('/')}/v2/beacon?oracle={oracle_x}")
    if str(v.get("key")) != oracle_x:
        raise V2.V2Error("the book's beacon is another oracle's")
    # The epoch's nonce, from the book; what makes it believable is that the
    # oracle's key and that nonce derive exactly the record's beacon script,
    # checked below, and that this node shows the coin there.
    nonce = None
    for e in v.get("epochs") or []:
        if e["program"] == program:
            nonce = e["nonce"]
    if nonce is None:
        raise V2.V2Error("the record's beacon is in no epoch of the oracle's log")
    spk, wit = V2.recreate_witness(oracle_x, nonce)
    if bytes(spk).hex() != "5120" + program:
        raise V2.V2Error("the beacon log's nonce does not derive the record's beacon")
    for c in v.get("coins") or []:
        if c["program"] != program:
            continue
        coin = V2.coin_at(node, c["txid"], int(c["vout"]))
        if coin and coin.asset == beacon_asset and coin.spk == "5120" + program:
            return coin, wit
    raise V2.V2Error("no live coin of the beacon this record names, on this node")


def single_record(node, book, terms, state, mtp, max_age=None):
    """(record, beacon) for a single-oracle vault: the oracle's newest record
    of the vault's pair and precision that is newer than the vault's last and
    older than the chain's median time, with a live coin of the beacon it
    names; or (None, reason). A book that keeps no history (no
    `/v2/records`) gives its newest record only."""
    try:
        found = records(book, terms, terms.oracle_x)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        url = f"{book.rstrip('/')}/v2/attestation/{terms.market.replace('/', '_')}?oracle={terms.oracle_x}"
        found = [a for a in [_verified(_get(url), terms, terms.oracle_x)] if a]
    if not found:
        return None, "no record of its oracle on the book"
    newest = max(a.time for a in found)
    if newest <= state[1]:
        return None, "no attestation newer than the vault's last"
    usable = sorted((a for a in found if state[1] < a.time < mtp), key=lambda a: a.time, reverse=True)
    if not usable:
        return None, (f"its oracle's newest record ({newest}) is not yet past the chain's median time "
                      f"{mtp}, and none older is newer than the vault's last; next round")
    why = None
    for a in usable:
        if max_age is not None and time.time() - a.time > max_age:
            why = f"the newest record past the median time is {int(time.time() - a.time)} s old"
            break
        att = {"price": a.price, "time": a.time, "beacon": a.beacon.hex(), "signature": a.signature.hex()}
        try:
            return att, beacon_coin(node, book, terms.oracle_x, terms.beacon_asset, att["beacon"])
        except (V2.V2Error, OSError, KeyError) as e:
            why = f"record {a.time}: {e}"
    return None, why


def records(book, terms, key):
    """One oracle's recent records of this vault's market, each verified here
    as that oracle's attestation of the vault's pair at its precision."""
    url = f"{book.rstrip('/')}/v2/records/{terms.market.replace('/', '_')}?oracle={key}"
    return [a for a in (_verified(d, terms, key) for d in _get(url).get("records") or []) if a]


def _verified(d, terms, key):
    """The record `d` as an attestation, when it is `key`'s signature over the
    vault's pair at its precision; otherwise None."""
    try:
        a = AF.AttestationV2.from_dict(d)
    except (ValueError, KeyError):
        return None
    if (a.verify(bytes.fromhex(key)) and a.base.hex() == V2._internal(terms.collateral_asset)
            and a.quote.hex() == V2._internal(terms.debt_asset) and a.precision == terms.precision):
        return a
    return None


def threshold_record(node, book, terms, state, mtp, max_age=None):
    """(record, beacons) for a threshold vault: the newest price record at
    least THRESHOLD of its oracles signed alike, newer than the vault's last
    and older than the chain's median time, and a live beacon coin for each
    signer; or (None, reason)."""
    by = {}
    for key in terms.oracle_keys():
        for a in records(book, terms, key):
            if state[1] < a.time < mtp:
                by.setdefault((a.time, a.price), {})[key] = a
    if not by:
        return None, "no record of its oracles newer than the vault's last and past the chain's median time"
    stale_why = None
    for (t, price), signed in sorted(by.items(), reverse=True):
        if len(signed) < terms.threshold:
            continue
        if max_age is not None and time.time() - t > max_age:
            stale_why = f"the newest shared record past the median time is {int(time.time() - t)} s old"
            break
        slots, beacons = [None, None, None], []
        for i, key in enumerate(terms.oracles):
            if key not in signed or len(beacons) == terms.threshold:
                continue
            a = signed[key]
            try:
                bc = beacon_coin(node, book, key, terms.beacon_asset_of(key), a.beacon.hex())
            except (V2.V2Error, OSError, KeyError) as e:
                print(f"  v2 oracle {key[:12]}: {e}", file=sys.stderr)
                continue
            slots[i] = {"signature": a.signature.hex(), "beacon": a.beacon.hex()}
            beacons.append(bc)
        if len(beacons) == terms.threshold:
            return {"price": price, "time": t, "slots": slots}, beacons
    return None, (stale_why or f"no record that {terms.threshold} of its oracles signed alike, with live beacons")


def liquidation_economics(node, terms, plan, price, min_profit=0, fee_asset=None, fee_amount=None):
    """Evaluate whether a planned version 2 liquidation clears `min_profit`.

    Returns `(ok, fee_asset, fee_atoms, fee_in_debt, profit, reason)`.
    Fails closed whenever the fee cannot be priced in debt-asset atoms or
    `seized_value < repaid + fee_in_debt + min_profit`.
    """
    from . import fees as F
    min_p = 0 if min_profit is None else int(min_profit)
    repaid = int(plan["repaid"])
    seized = int(plan["seized"])
    p = int(price)
    if p <= 0 or not 0 <= terms.precision <= V2.MAX_PRECISION:
        return False, None, None, None, None, "invalid attestation price or precision"
    seized_val = V2.seized_value_atoms(terms, seized, p)
    fa = (fee_asset or terms.debt_asset).lower()
    try:
        if fee_amount is not None:
            if not fee_asset:
                return False, fa, None, None, None, "--fee-amount needs --fee-asset"
            fee_atoms = int(fee_amount)
            if fee_atoms <= 0:
                return False, fa, None, None, None, "--fee-amount must be at least 1 atom"
        else:
            fee_atoms = V2.fee_for(node, fa, "liquidate")
        if fa == terms.debt_asset:
            fee_in_debt = fee_atoms
        else:
            tbl = F.fee_table(node)
            rates = tbl.get("rates") or {}
            debt_rate = rates.get(terms.debt_asset)
            fa_rate = rates.get(fa)
            if not debt_rate or not fa_rate:
                return (False, fa, fee_atoms, None, None,
                        f"the node publishes no fee rate to restate {fee_atoms} atoms of "
                        f"{fa[:8]}… into the debt asset {terms.debt_asset[:8]}…")
            by_atoms = -(-fee_atoms * int(fa_rate) // int(debt_rate))
            by_vsize = (F.fee_atoms(debt_rate, V2.VSIZE["liquidate"],
                                    tbl.get("feerate_rfa_per_kvb", F.DEFAULT_FEERATE_RFA_PER_KVB))
                        if fee_amount is None else 0)
            fee_in_debt = max(by_atoms, by_vsize)
    except Exception as e:                              # noqa: BLE001
        return False, fa, None, None, None, f"the fee for this exit cannot be priced: {e}"
    if fee_in_debt is None or fee_in_debt <= 0:
        return False, fa, fee_atoms, fee_in_debt, None, "the fee for this exit could not be priced"
    profit = seized_val - repaid - fee_in_debt
    if seized_val < repaid + fee_in_debt + min_p:
        return (False, fa, fee_atoms, fee_in_debt, profit,
                f"unprofitable: seizing {seized} worth {seized_val} pays {repaid} plus a "
                f"{fee_in_debt}-atom fee (profit {profit} is under --min-profit {min_p})")
    return True, fa, fee_atoms, fee_in_debt, profit, ""


def round_v2(node, book, taker_spk, change_spk, warned, dry_run=False, call_due=False, max_age=None,
             approve=None, min_profit=0, fee_asset=None, fee_amount=None):
    """One pass over the book's live version 2 loans. Returns the txids it
    broadcast."""
    try:
        loans = _get(f"{book.rstrip('/')}/v2/loans?state=LIVE")["loans"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    sent = []
    mtp = node.getblockchaininfo()["mediantime"]
    for rec in loans:
        lid = rec["loan_id"]
        try:
            terms = V2.V2Terms.from_json(rec["terms"])
            cur = rec["line"][-1]
            state = (int(cur["debt"]), int(cur["last_time"]))
            coin = V2.coin_at(node, cur["txid"], int(cur["vout"]))
            if coin is None:
                _note(warned, lid, "its coin is spent; the book will follow")
                continue
            if coin.spk != V2.vault_spk(terms, *state):
                _note(warned, lid, "the coin is not the vault its terms and state derive")
                continue
            if terms.is_threshold:
                sent += _threshold_one(node, book, lid, terms, state, coin, mtp, taker_spk, change_spk,
                                       warned, dry_run, call_due, approve, max_age=max_age,
                                       min_profit=min_profit, fee_asset=fee_asset, fee_amount=fee_amount)
                continue
            att, beacon = single_record(node, book, terms, state, mtp, max_age)
            if att is None:
                _note(warned, lid, beacon)
                continue
            matured = bool(call_due and mtp > terms.maturity)
            plan = V2.liquidation_plan(terms, coin.amount, state[0], att["price"], matured=matured)
            if plan is None:
                _note(warned, lid, f"healthy at {att['price']} "
                                   f"({V2.ratio_bp(terms, coin.amount, state[0], att['price'])} bp)")
                continue
            if plan["closes"] and plan["kept"] and not terms.borrower_spk:
                _note(warned, lid, "a close returns a surplus to the borrower, whose payout script "
                                   "the book does not know (only its hash); waiting for its registration")
                continue
            ok, fa, fa_atoms, fee_cost, profit, why = liquidation_economics(
                node, terms, plan, att["price"], min_profit=min_profit,
                fee_asset=fee_asset, fee_amount=fee_amount)
            if not ok:
                _note(warned, lid, why)
                continue
            if dry_run:
                _note(warned, lid, f"would repay {plan['repaid']} and seize {plan['seized']} "
                                   f"(fee {fee_cost}, profit {profit})")
                continue
            s = V2.compose_liquidation(node, terms, state, coin, att, beacon, plan, taker_spk.hex(),
                                       change_spk.hex(), matured=matured, fee_asset=fa,
                                       fee_amount=fa_atoms if fee_amount is not None else None)
            a = V2.approval(s, V2.wallet_changes(node, s))
            if not V2.approval_ok(a) or (approve and not approve(a)):
                _note(warned, lid, "refused at approval: " + json.dumps(a)[:300])
                continue
            txid = node.sendrawtransaction(s.sign(node))
            sent.append(txid)
            warned.pop(lid, None)
            print(f"  v2 {lid[:12]}: liquidated, repaid {plan['repaid']}, seized {plan['seized']}: {txid}",
                  file=sys.stderr)
        except (V2.V2Error, ValueError, KeyError, OSError) as e:
            _note(warned, lid, f"{type(e).__name__}: {e}")
    return sent


def _threshold_one(node, book, lid, terms, state, coin, mtp, taker_spk, change_spk, warned, dry_run,
                   call_due, approve, max_age=None, min_profit=0, fee_asset=None, fee_amount=None):
    rec, beacons = threshold_record(node, book, terms, state, mtp, max_age=max_age)
    if rec is None:
        _note(warned, lid, f"{terms.oracle_label()}: {beacons}")
        return []
    matured = bool(call_due and mtp > terms.maturity)
    plan = V2.liquidation_plan(terms, coin.amount, state[0], rec["price"], matured=matured)
    if plan is None:
        _note(warned, lid, f"healthy at {rec['price']} "
                           f"({V2.ratio_bp(terms, coin.amount, state[0], rec['price'])} bp)")
        return []
    if plan["closes"] and plan["kept"] and not terms.borrower_spk:
        _note(warned, lid, "a close returns a surplus to the borrower, whose payout script the book "
                           "does not know (only its hash); waiting for its registration")
        return []
    ok, fa, fa_atoms, fee_cost, profit, why = liquidation_economics(
        node, terms, plan, rec["price"], min_profit=min_profit,
        fee_asset=fee_asset, fee_amount=fee_amount)
    if not ok:
        _note(warned, lid, why)
        return []
    if dry_run:
        _note(warned, lid, f"would repay {plan['repaid']} and seize {plan['seized']} "
                           f"(fee {fee_cost}, profit {profit})")
        return []
    s = V2.compose_liquidation_threshold(node, terms, state, coin, rec, beacons, plan, taker_spk.hex(),
                                         change_spk.hex(), matured=matured, fee_asset=fa,
                                         fee_amount=fa_atoms if fee_amount is not None else None)
    a = V2.approval(s, V2.wallet_changes(node, s))
    if not V2.approval_ok(a) or (approve and not approve(a)):
        _note(warned, lid, "refused at approval: " + json.dumps(a)[:300])
        return []
    txid = node.sendrawtransaction(s.sign(node))
    warned.pop(lid, None)
    print(f"  v2 {lid[:12]}: liquidated by {terms.oracle_label()} "
          f"({', '.join(k[:8] for k in s.summary['signers'])}), repaid {plan['repaid']}, "
          f"seized {plan['seized']}: {txid}", file=sys.stderr)
    return [txid]
