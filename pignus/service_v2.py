# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""The version 2 half of pignusd: offers and loans of `pignus/vault2.py`.

It shares the daemon's node, book and oracles, and adds nothing the chain
cannot check: an offer is listed only at a coin that pays the offer's script,
a loan is registered only at a coin that is the vault its terms and state
derive, and every view recomputes the vault's script from the terms and the
state the watcher read off the chain.

    GET  /v2/offers           open version 2 offers   (?status=, ?market=)
    GET  /v2/offers/{id}      one offer, with its line of coins
    POST /v2/offers           list a funded offer: {offer, txid, vout}
    GET  /v2/loans            version 2 loans          (?state=, ?market=)
    GET  /v2/loans/{id}       one loan, with its health at the oracle's price
    POST /v2/loans            register a loan's borrower payout script:
                              {terms, txid, vout, debt, last_time}
    GET  /v2/beacon           an oracle's beacon log, checked, and its live
                              coins on this book's node  (?oracle=<key>)
    GET  /v2/bonds            each quoted oracle's bond: its declared terms and
                              the coins this book's node counts at its scripts
    GET  /v2/records/{market} an oracle's last verified format-2 records of a
                              market, newest first, each with its beacon's state
                              (?oracle=<key>)

A loan of several oracles (`templates/pignus_vault_threshold`) is priced by a
record: one price at one time that at least its threshold of its oracles
signed alike, each under a beacon that is live on this book's node. Each
oracle signs its own message (its key and its beacon are in it), so the book
matches them by pair, precision, price and time.
"""

import json
import time
import urllib.request

from . import vault2 as V2
from .book import OfferExists, Unlocated
from .watcher2 import V2Watcher, _place, Chain
from .sequentia_oracle import attestation as AF


def _canon(market):
    return "/".join(p.strip().upper() for p in str(market).split("/"))


def _where_coin(node, coin):
    """Where a coin just read from the UTXO set is: from its depth, or -- when
    a block arrived or was undone between the two questions -- by the slower
    searches, which always answer. The answer can be ("gone",): the coin was
    there a moment ago and its transaction is now in no block and not in the
    mempool. That is not a place, and `_located` refuses it."""
    chain = Chain(node)
    return (chain.place_of_coin(coin.txid, coin.vout)
            or chain.where({"txid": coin.txid, "vout": coin.vout}))


def _located(node, coin):
    """`_where_coin`, refusing a coin it cannot place. A registration
    records where its coin is, and the watcher reads an offer whose coin
    is somewhere as open; one recorded at a place nobody saw would be an
    open offer, or a loan, the chain does not show exists. Only a block or
    the mempool counts."""
    w = _where_coin(node, coin)
    if not w or w[0] not in ("block", "mempool"):
        raise Unlocated("this node cannot place that coin's transaction in a "
                        "block or in its mempool right now (it may have been "
                        "reorganised away or replaced); nothing is recorded. "
                        "Try again once it is mined or relayed")
    return w


class V2Service:
    def __init__(self, svc):
        self.svc = svc
        self.watcher = V2Watcher(svc.node, svc.book) if svc.node is not None else None
        self.last_events = []
        self.error = None
        self._beacon_cache = {}

    # ------------------------------------------------------------- the poll

    def refresh(self):
        if self.watcher is None:
            return
        try:
            self.last_events = self.watcher.poll()
            self.error = None
        except Exception as e:                      # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            raise

    # ---------------------------------------------------------------- price

    def _ours(self, terms, rec, key):
        a = rec.att
        return (a.key.hex() == key and a.base.hex() == V2._internal(terms.collateral_asset)
                and a.quote.hex() == V2._internal(terms.debt_asset) and a.precision == terms.precision)

    def record_for(self, terms, after=None, before=None):
        """For a threshold vault: the newest record (price, time) that at
        least THRESHOLD of its oracles signed alike, each beacon live on this
        book's node, newer than `after` and older than `before` when given;
        with its three slots in the vault's key order. None when there is
        none. Advice: the liquidator checks every signature and beacon again,
        and the program last."""
        s = self.svc
        market = _canon(terms.market)
        by = {}
        for key in terms.oracle_keys():
            url = s._url_of_key(key)
            for rec in s.att_v2_history.get(s._att_key(key, market), []):
                if not self._ours(terms, rec, key):
                    continue
                a = rec.att
                if (after is not None and a.time <= after) or (before is not None and a.time >= before):
                    continue
                if not url or s.beacon_state(url, a.beacon) != "live":
                    continue
                by.setdefault((a.time, a.price), {})[key] = a
        for (t, price), signed in sorted(by.items(), reverse=True):
            if len(signed) >= terms.threshold:
                chosen = [k for k in terms.oracles if k in signed][:terms.threshold]
                slots = [({"signature": signed[k].signature.hex(), "beacon": signed[k].beacon.hex()}
                          if k in chosen else None) for k in terms.oracles]
                return {"price": price, "time": t, "slots": slots, "signers": chosen,
                        "signed_by": sorted(signed)}
        return None

    def bonds_for(self, terms):
        return {k: self.svc.oracle_bonds.get(k) for k in terms.oracle_keys()}

    def attestation_for(self, terms):
        """The newest format-2 record from the vault's own oracle, of the
        vault's own pair at the vault's own precision, or None. What the book
        quotes is advice; a liquidator checks it again, and the program checks
        it last."""
        s = self.svc
        if terms.is_threshold:
            return self.record_for(terms)
        rec = s.att_v2_by_oracle.get(s._att_key(terms.oracle_x, _canon(terms.market)))
        if rec is None:
            return None
        a = rec.att
        if (a.key.hex() != terms.oracle_x or a.base.hex() != V2._internal(terms.collateral_asset)
                or a.quote.hex() != V2._internal(terms.debt_asset) or a.precision != terms.precision):
            return None
        url = s._url_of_key(terms.oracle_x)
        return {"price": a.price, "time": a.time, "beacon": a.beacon.hex(), "signature": a.signature.hex(),
                "beacon_state": s.beacon_state(url, a.beacon) if url else "unknown"}

    # ---------------------------------------------------------------- views

    def offer_view(self, rec):
        offer = V2.V2Offer.from_json(rec["offer"])
        out = {k: v for k, v in rec.items() if k != "offer"}
        out["offer"] = json.loads(rec["offer"])
        t = offer.terms
        out["template"] = {"hash": t.offer_template(), "name": V2.KNOWN_TEMPLATES[t.offer_template()]}
        out["vault_template"] = {"hash": t.vault_template(), "name": V2.KNOWN_TEMPLATES[t.vault_template()]}
        out["oracles"] = t.oracle_label()
        out["bonds"] = self.bonds_for(t)
        out["spk_recomputed"] = offer.script_pubkey()
        out["lots_left"] = (rec.get("coin") or {}).get("amount", 0) // offer.lot if rec.get("status") == "open" else 0
        att = self.attestation_for(t)
        out["warnings"] = offer.sanity_check(price=att["price"] if att else None)
        return out

    def loan_view(self, rec):
        terms = V2.V2Terms.from_json(rec["terms"])
        out = {k: v for k, v in rec.items() if k != "terms"}
        out["terms"] = json.loads(rec["terms"])
        out["template"] = {"hash": terms.vault_template(), "name": V2.KNOWN_TEMPLATES[terms.vault_template()]}
        out["kind"] = "v2"
        out["oracles"] = terms.oracle_label()
        out["bonds"] = self.bonds_for(terms)
        if rec.get("state") in ("LIVE", "UNCONFIRMED"):
            cur = rec["line"][-1]
            spk = V2.vault_spk(terms, cur["debt"], cur["last_time"])
            out["spk_recomputed"] = spk
            out["spk_matches"] = spk == cur["spk"]
            att = self.attestation_for(terms)
            out["attestation"] = att
            if att:
                price = att["price"]
                out["ratio_bp"] = V2.ratio_bp(terms, cur["amount"], cur["debt"], price)
                out["healthy"] = V2.healthy(terms, cur["amount"], cur["debt"], price)
                plan = V2.liquidation_plan(terms, cur["amount"], cur["debt"], price)
                out["liquidatable"] = bool(plan) and att["time"] > cur["last_time"] \
                    and (terms.is_threshold or att["beacon_state"] == "live")
                out["liquidation"] = plan
            mtp = self.svc.median_time() if hasattr(self.svc, "median_time") else None
            out["matured"] = bool(mtp and mtp > terms.maturity)
            out["recoverable"] = bool(mtp and mtp > terms.recover_after)
        return out

    def beacon_view(self, oracle_x):
        """An oracle's beacon log, checked here against its key, and its
        coins, each checked on this book's node: what a liquidator needs to
        spend a beacon coin through its recreate leaf."""
        s = self.svc
        url = s._url_of_key(oracle_x) if oracle_x else s.oracle_url
        if not url:
            return 404, {"error": "no oracle of that key is quoted here"}
        key = s.oracle_key_by_url.get(url)
        cached = self._beacon_cache.get(url)
        current = (s.oracle_beacons.get(url) or {}).get("program")
        if cached and time.time() - cached[0] < 10 and \
                (not current or any(str(e.get("program")) == current for e in cached[1])):
            log = cached[1]
        else:
            with urllib.request.urlopen(f"{url}/v2/beacon/log", timeout=8) as r:
                log = json.loads(r.read().decode()).get("log") or []
            self._beacon_cache[url] = (time.time(), log)
        try:
            epochs = AF.beacon_epochs(bytes.fromhex(key), log)
        except ValueError as e:
            return 502, {"error": f"the oracle's beacon log does not check: {e}"}
        view = s.oracle_beacons.get(url) or {}
        asset = s._beacon_asset(url)
        coins = []
        for c in (view.get("coins") or [])[:16]:
            o = s.node.gettxout(str(c["txid"]), int(c["vout"]), True) if s.node else None
            if o and str(o.get("asset") or "").lower() == asset and \
                    str((o.get("scriptPubKey") or {}).get("hex") or "") == "5120" + str(c["program"]):
                coins.append({"txid": c["txid"], "vout": int(c["vout"]), "program": c["program"],
                              "amount": c.get("atoms", 1), "confirmations": int(o.get("confirmations") or 0)})
        return 200, {"key": key, "asset": asset,
                     "epochs": [{"epoch": e["epoch"], "nonce": e["nonce"].hex(), "program": e["program"].hex()}
                                for e in epochs],
                     "coins": coins}

    # --------------------------------------------------------------- routes

    def get(self, path, q):
        b = self.svc.book
        if path == "/v2/offers":
            st = q.get("status", ["open"])[0]
            rows = b.list_v2("offers", st, q.get("market", [None])[0])
            mtp = self.svc.median_time() if hasattr(self.svc, "median_time") else None
            return 200, {"offers": [self.offer_view(r) for r in rows], "median_time": mtp}
        if path.startswith("/v2/offers/"):
            rec = b.get_v2("offers", path.rsplit("/", 1)[1])
            return (404, {"error": "no such offer"}) if rec is None else (200, self.offer_view(rec))
        if path == "/v2/loans":
            rows = b.list_v2("loans", q.get("state", [None])[0], q.get("market", [None])[0])
            return 200, {"loans": [self.loan_view(r) for r in rows]}
        if path.startswith("/v2/loans/"):
            rec = b.get_v2("loans", path.rsplit("/", 1)[1])
            return (404, {"error": "no such loan"}) if rec is None else (200, self.loan_view(rec))
        if path == "/v2/beacon":
            return self.beacon_view((q.get("oracle", [""])[0] or "").lower())
        if path == "/v2/bonds":
            return 200, {"bonds": self.svc.oracle_bonds, "errors": self.svc.bond_errors}
        if path.startswith("/v2/records/"):
            s = self.svc
            market = _canon(path[len("/v2/records/"):].replace("_", "/"))
            key = (q.get("oracle", [""])[0] or "").lower()
            url = s._url_of_key(key)
            if not url:
                return 404, {"error": "no oracle of that key is quoted here"}
            recs = list(reversed(s.att_v2_history.get(s._att_key(key, market), [])))
            return 200, {"records": [dict(r.to_dict(), beacon_state=s.beacon_state(url, r.att.beacon))
                                     for r in recs]}
        return None

    def post(self, path, body):
        s = self.svc
        if path == "/v2/offers":
            offer = V2.V2Offer.from_json(body["offer"])
            att = self.attestation_for(offer.terms)
            bad = offer.sanity_check(price=att["price"] if att else None)
            if bad:
                return 400, {"error": "the offer's terms are refused: " + "; ".join(bad)}
            strangers = [k for k in offer.terms.oracle_keys() if k not in s.oracle_keys]
            if strangers:
                return 400, {"error": "the offer names an oracle this book does not quote: " + ", ".join(
                    k[:16] + "…" for k in strangers)}
            if body.get("check"):
                # The checks above, and the one registration makes that does
                # not need the coin: what a lender runs BEFORE funding, so
                # terms this book would refuse to list -- one lot already
                # under LIQ_BP at the attested price, say, or an offer whose
                # id is already listed open -- are found out while the
                # principal is still in their wallet rather than locked in an
                # offer nobody can see until EXPIRY.
                oid = offer.offer_id()
                old = s.book.get_v2("offers", oid)
                if old is not None and old.get("status") == "open":
                    c = old.get("coin") or {}
                    return 409, {"error": "this offer is already listed open at "
                                          f"{c.get('txid')}:{c.get('vout')}; a second "
                                          "funding of the same terms would not be "
                                          "listed. Change a term (the expiry, the "
                                          "lot) to fund another",
                                 "offer_id": oid}
                return 200, {"ok": True, "offer_id": oid,
                             "price": att["price"] if att else None}
            coin = V2.coin_at(s.node, body["txid"], int(body["vout"]))
            if coin is None:
                return 400, {"error": "no unspent coin at that outpoint"}
            if coin.spk != offer.script_pubkey():
                return 400, {"error": "that coin does not pay this offer's script: the terms and the "
                                      "coin disagree"}
            if coin.asset != offer.terms.debt_asset or coin.amount < offer.lot:
                return 400, {"error": "that coin holds less than one lot of the debt asset"}
            try:
                w = _located(s.node, coin)
                rec = s.book.put_offer_v2(offer, coin, _place(w))
            except Unlocated as e:
                return 503, {"error": str(e)}
            except OfferExists as e:
                return 409, {"error": str(e)}
            return 200, self.offer_view(rec)
        if path == "/v2/loans":
            terms = V2.V2Terms.from_json(body["terms"])
            if not terms.borrower_spk:
                return 400, {"error": "a registration names the borrower's payout script"}
            bad = terms.sanity_check()
            if bad:
                return 400, {"error": "the loan's terms are refused: " + "; ".join(bad)}
            if s.oracle_keys or s.oracle_urls:
                strangers = [k for k in terms.oracle_keys() if k not in s.oracle_keys]
                if strangers:
                    return 400, {"error": "the loan names an oracle this book does not quote: " + ", ".join(
                        k[:16] + "…" for k in strangers)}
            debt, last = int(body["debt"]), int(body["last_time"])
            if not 0 < debt < 1 << 64:
                return 400, {"error": "a loan's debt must be a positive 64-bit integer"}
            if not 0 <= last < 1 << 32:
                return 400, {"error": "last_time must be a 32-bit timestamp"}
            coin = V2.coin_at(s.node, body["txid"], int(body["vout"]))
            if coin is None:
                return 400, {"error": "no unspent coin at that outpoint"}
            if coin.amount <= 0:
                return 400, {"error": "that coin holds no collateral"}
            if coin.spk != V2.vault_spk(terms, debt, last) or coin.asset != terms.collateral_asset:
                return 400, {"error": "that coin is not the vault these terms and this state derive"}
            if s.book.v2_loan_for_coin(terms, coin.txid, coin.vout) is None:
                att = self.attestation_for(terms)
                if att and V2.seized_value_atoms(terms, coin.amount, att["price"]) < debt:
                    return 400, {"error": "that vault's collateral does not cover its debt at the current price"}
            try:
                w = _located(s.node, coin)
                o = {"terms": terms.with_borrower("", terms.borrower_hash),
                     "borrower_hash": terms.borrower_hash,
                     "txid": coin.txid, "vout": coin.vout, "amount": coin.amount, "asset": coin.asset,
                     "spk": coin.spk, "debt": debt, "last_time": last, "where": _place(w),
                     "offer_id": body.get("offer_id")}
                rec = s.book.open_v2_loan(o, terms.borrower_spk)
            except Unlocated as e:
                return 503, {"error": str(e)}
            return 200, self.loan_view(rec)
        return None
