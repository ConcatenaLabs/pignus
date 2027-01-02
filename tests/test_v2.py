#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""Version 2 loans, offline: no node, no seqc.

  * the vendored sequentia-contracts files are the ones PIN.json names, each
    program's source is the one its descriptor's source_sha256 hashes, and the
    mirror reproduces every golden address and rule vector;
  * web/v2_vectors.json is exactly what tests/gen_v2_web_vectors.py writes, so
    the browser pins itself to the vendored templates and nothing else;
  * the liquidation plan is the rule's: the most the target allows, the most
    the bonus allows, and a close when no part leaves the vault healthy;
  * the terms a builder refuses;
  * reading a vault's next state off a spending transaction (`vault2.follow`)
    for every path the program allows, and a take's borrower off the offer's
    witness, accepted only when the vault it derives is the take's output;
  * the five points, refusing an unknown template and a script not created;
  * terms of several oracles: the threshold templates and their vectors, the
    take's borrower bit, the padding of two oracles, every refusal;
  * the oracle bond the book shows: its scripts, a declaration refused for
    another key, script, template or a notice in blocks, coins counted.
"""

import copy
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from pignus import vault2 as V2                     # noqa: E402
from pignus import watcher2 as W2                   # noqa: E402
from pignus.sequentia_oracle import attestation as AF   # noqa: E402

PASS = FAIL = 0
VENDOR = os.path.join(ROOT, "pignus", "sequentia_contracts")


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def terms(**kw):
    d = dict(collateral_asset="aa" * 32, debt_asset="bb" * 32,
             oracle_x="79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
             beacon_asset="cc" * 32, precision=8, liq_bp=12500, target_bp=15000, bonus_bp=10500,
             maturity=1_800_000_000, recover_after=1_802_592_000, lender_spk="0014" + "11" * 20,
             borrower_spk="5120" + "22" * 32, market="GOLD/USDX")
    d.update(kw)
    return V2.V2Terms(**d)


def vout(n, spk, asset, atoms):
    return {"n": n, "value": atoms / 1e8, "asset": asset, "scriptPubKey": {"hex": spk}}


def main():
    # -- the vendored files --------------------------------------------------
    pin = json.load(open(os.path.join(VENDOR, "PIN.json")))
    bad = [p for p, f in pin["files"].items()
           if hashlib.sha256(open(os.path.join(VENDOR, p), "rb").read()).hexdigest() != f["sha256"]]
    check("every vendored file is the one PIN.json names", not bad, bad)
    check("the vault and offer templates load, each source the one its descriptor hashes",
          V2.VAULT_TEMPLATE == V2.VAULT_DESC["template_hash"] and V2.OFFER_TEMPLATE in V2.KNOWN_TEMPLATES)
    for name in ("pignus_vault", "pignus_offer"):
        desc = V2.VAULT_DESC if name == "pignus_vault" else V2.OFFER_DESC
        vec = json.load(open(os.path.join(VENDOR, "templates", name, "vectors.json")))
        wrong = [a["name"] for a in vec["addresses"]
                 if V2.SA.derive(desc, a["params"], a["slots"])["script_pubkey"] != a["script_pubkey"]]
        check(f"the mirror reproduces {name}'s {len(vec['addresses'])} address vectors", not wrong, wrong)
    rules = json.load(open(os.path.join(VENDOR, "templates", "pignus_vault", "rules.json")))
    wrong = []
    for e in rules["liquidation"]:
        try:
            got = V2.SA.pignus_vault_liquidation(int(e["collateral"]), int(e["debt"]), e["last_time"], e["time"],
                                                 int(e["price"]), e["precision"], e["liq_bp"], e["target_bp"],
                                                 e["bonus_bp"], int(e["paid"]), int(e["kept"]), e["matured"])
            ok = "result" in e and str(got["repaid"]) == e["result"]["repaid"] \
                and str(got["seized"]) == e["result"]["seized"]
        except ValueError as err:
            ok = e.get("refused") == str(err)
        if not ok:
            wrong.append(e["name"])
    check(f"and the {len(rules['liquidation'])} liquidation rule vectors", not wrong, wrong)
    gen = subprocess.run([sys.executable, os.path.join(HERE, "gen_v2_web_vectors.py")], capture_output=True,
                         text=True, check=True).stdout
    check("web/v2_vectors.json is exactly what gen_v2_web_vectors.py writes",
          gen == open(os.path.join(ROOT, "web", "v2_vectors.json")).read())

    # -- the plan ------------------------------------------------------------
    t = terms()
    c, d, p = 350 * 10 ** 8, 160 * 10 ** 8, 55_000_000
    plan = V2.liquidation_plan(t, c, d, p)
    want = next(e for e in rules["liquidation"] if e["name"] == "partial, to the target")["result"]
    check("the plan at 0.55 is the rule vector's: repay to the target, seize the bonus",
          plan and str(plan["repaid"]) == want["repaid"] and str(plan["seized"]) == want["seized"]
          and not plan["closes"], json.dumps(plan))
    check("no plan for a healthy vault", V2.liquidation_plan(t, c, d, 60_000_000) is None)
    uw = V2.liquidation_plan(t, 100 * 10 ** 8, 100 * 10 ** 8, 50_000_000)
    check("under water the plan closes the vault, paying the whole debt",
          uw and uw["closes"] and uw["repaid"] == 100 * 10 ** 8 and uw["kept"] == 0, json.dumps(uw))
    called = V2.liquidation_plan(t, c, d, 80_000_000, matured=True)
    check("a matured vault is called whatever its health, the surplus returned",
          called and called["closes"] and called["kept"] == c - V2.SA.pignus_vault_max_seizure(d, 80_000_000, 8, 10500))
    for pl, price, m in ((plan, p, False), (uw, 50_000_000, False), (called, 80_000_000, True)):
        cc, dd = (c, d) if pl is not uw else (100 * 10 ** 8, 100 * 10 ** 8)
        V2.check_liquidation(t, cc, (dd, 10), 11, price, pl["repaid"], pl["kept"], m)
    check("every plan passes the rule's own check", True)

    # -- terms a builder refuses ---------------------------------------------
    check("sane terms pass", not t.sanity_check(), t.sanity_check())
    for kw, why in ((dict(bonus_bp=12600), "BONUS_BP"), (dict(target_bp=12000), "BONUS_BP"),
                    (dict(precision=19), "precision"), (dict(maturity=1000), "Unix times"),
                    (dict(recover_after=1_700_000_000), "after MATURITY"), (dict(debt_asset="aa" * 32), "different")):
        got = terms(**kw).sanity_check()
        check(f"refused: {kw}", any(why in x for x in got), got)
    try:
        terms(borrower_hash="00" * 32)
        check("a borrower script that does not hash to the borrower named is refused", False)
    except V2.V2Error:
        check("a borrower script that does not hash to the borrower named is refused", True)

    # -- following a vault ---------------------------------------------------
    debt, last = 1_600_000, 1_790_000_100
    coin = V2.Coin("aa" * 32, 0, 1_100_000, t.collateral_asset, V2.vault_spk(t, debt, last))
    leaf = AF.beacon_recreate_leaf().hex()

    def tx(outs, lock=0, beacon=False):
        vin = [{"txid": coin.txid, "vout": 0, "txinwitness": ["00", "11", "22", "33"]},
               {"txid": "bb" * 32, "vout": 1, "txinwitness": ([leaf, "c4" + "00" * 64] if beacon
                                                             else ["30" * 70, "02" * 33])}]
        return {"txid": "dd" * 32, "locktime": lock, "vin": vin,
                "vout": [vout(i, *o) for i, o in enumerate(outs)]}
    D, C, L, B = t.debt_asset, t.collateral_asset, t.lender_spk, t.borrower_spk
    cases = [
        ("top-up: the same script, more collateral",
         tx([(coin.spk, C, 1_200_000)]), ("top_up", (debt, last), 0)),
        ("partial repay: the debt less the payment, the same LAST_TIME",
         tx([(V2.vault_spk(t, debt - 500, last), C, 1_100_000), (L, D, 500)]),
         ("repay", (debt - 500, last), 0)),
        ("partial liquidation: the debt less the payment, LAST_TIME the lock time",
         tx([(V2.vault_spk(t, debt - 700, 1_790_000_500), C, 1_000_000), (L, D, 700), ("5120" + "ee" * 32, "ff" * 32, 1)],
            lock=1_790_000_500, beacon=True), ("liquidate", (debt - 700, 1_790_000_500), 0)),
        ("full repay: closes as REPAID",
         tx([(B, C, 1_100_000), (L, D, debt)]), ("repaid", None, None)),
        ("liquidation that closes: a beacon spent, closes as LIQUIDATED",
         tx([(B, C, 300_000), (L, D, debt)], lock=1_790_000_600, beacon=True), ("liquidated", None, None)),
        ("recovery: the collateral to the lender",
         tx([(L, C, 1_100_000)], lock=t.recover_after), ("recovered", None, None)),
        ("a spend none of the readings fits",
         tx([(V2.vault_spk(t, debt - 1, last + 7), C, 1_100_000), (L, D, 3)]), ("spent_unknown", None, None)),
    ]
    for name, x, want in cases:
        got = V2.follow(t, (debt, last), coin, x, 0)
        check(name, got == want, f"{got} != {want}")

    # -- a take's borrower, off the offer's witness ----------------------------
    offer = V2.V2Offer(t.with_borrower(), 2_000_000, 2_100_000, 1_000_000, 1_795_000_000)
    bh = V2.script_hash(B)
    lock = 1_790_000_000
    bits = "0" * W2.BORROWER_BIT + bin(int(bh, 16))[2:].zfill(256) + "0" * 63
    wit = int(bits, 2).to_bytes(len(bits) // 8, "big").hex()
    vspk = V2.vault_spk(offer.terms.with_borrower(hash_hex=bh), offer.debt, lock)
    take = {"txid": "ee" * 32, "locktime": lock,
            "vin": [{"txid": "ab" * 32, "vout": 0, "txinwitness": [wit, "00", "00", "00"]}],
            "vout": [vout(0, vspk, C, 1_000_000)]}
    check("a take's borrower is read off the offer's witness and checked against the vault",
          W2.borrower_from_take(offer, take, 0) == bh)
    take2 = copy.deepcopy(take)
    take2["vout"][0]["scriptPubKey"]["hex"] = V2.vault_spk(offer.terms.with_borrower(hash_hex=bh), offer.debt, lock + 1)
    check("and refused when the vault is not the one that borrower and lock time derive",
          W2.borrower_from_take(offer, take2, 0) is None)

    # -- the five points -------------------------------------------------------
    class FakeTx:
        def __init__(self, spks):
            self.vout = [type("O", (), {"scriptPubKey": bytes.fromhex(s)})() for s in spks]
    nxt = (debt - 500, last)
    sp = V2.Spend(FakeTx([V2.vault_spk(t, *nxt), L]), [coin], 0, run={"executed": True, "cost_milli": 751000,
                                                                    "program_bytes": 1347},
                  summary={"path": "repay", "template": V2.VAULT_TEMPLATE, "terms": t, "state": (debt, last),
                           "next": nxt, "fee": (10, D)})
    a = V2.approval(sp, {D: -510})
    check("the five points hold for a repay that creates its successor", V2.approval_ok(a), json.dumps(a)[:300])
    check("point 5: no contract key", "no contract key" in a["5_key"])
    sp.summary = dict(sp.summary, template="00" * 32)
    check("an unknown template is refused", not V2.approval_ok(V2.approval(sp, {})))
    sp.summary["template"] = V2.VAULT_TEMPLATE
    sp.tx = FakeTx([L])
    check("a successor missing from the transaction is refused", not V2.approval_ok(V2.approval(sp, {})))
    sp.tx, sp.run = FakeTx([V2.vault_spk(t, *nxt), L]), {"executed": False}
    check("a program that did not run is refused", not V2.approval_ok(V2.approval(sp, {})))

    watcher_cases(t)
    place_of_coin_cases(t)
    service_sanity_cases(t)
    offer_fund_precheck_cases()

    threshold_cases()
    bond_cases()
    address_prefix_cases()
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


A_KEY = "04e735a2a3b97c355b36aaedc221c8e467bacc976684ca694ad130f7630de6ec"
B_KEY = "8dc0e04a85e7859124a4212777053e6c7d0c99d5a11f31811abd2e27ef8107f7"
C_KEY = "f9308a019258c31049344f85f89d5229b531c845836f99b08601f113bce036f9"


def address_prefix_cases():
    class Chain:
        def __init__(self, chain):
            self.chain = chain

        def getblockchaininfo(self):
            return {"chain": self.chain}
    spk = "5120" + "11" * 32
    for chain, prefix in (("sequentia", "bc1p"), ("test", "tb1p"), ("elementsregtest", "ert1p"), ("liquidv1", "ex1p")):
        a = V2.address(Chain(chain), spk)
        check(f"an address on chain {chain} starts {prefix}", a.startswith(prefix), a)


def threshold_terms(**kw):
    d = dict(collateral_asset="aa" * 32, debt_asset="bb" * 32, oracle_x="", beacon_asset="", precision=8,
             liq_bp=12500, target_bp=15000, bonus_bp=10500, maturity=1_800_000_000, recover_after=1_802_592_000,
             lender_spk="0014" + "11" * 20, borrower_spk="5120" + "22" * 32, market="GOLD/USDX",
             oracles=[A_KEY, B_KEY, C_KEY], beacon_assets=["c1" * 32, "c2" * 32, "c3" * 32], threshold=2)
    d.update(kw)
    return V2.V2Terms(**d)


def threshold_cases():
    """Terms of several oracles: the templates they choose, the vectors, the
    take's borrower bit, and what they refuse."""
    t = threshold_terms()
    check("a threshold loan uses the threshold templates, and says 2-of-3",
          t.is_threshold and t.vault_template() == V2.VAULT_T_TEMPLATE
          and t.offer_template() == V2.OFFER_T_TEMPLATE and t.oracle_label() == "2-of-3")
    for name in ("pignus_vault_threshold", "pignus_offer_threshold"):
        v = json.load(open(os.path.join(VENDOR, "templates", name, "vectors.json")))
        desc = V2.VAULT_T_DESC if "vault" in name else V2.OFFER_T_DESC
        ok = all(V2.SA.derive(desc, a["params"], a["slots"])["script_pubkey"] == a["script_pubkey"]
                 for a in v["addresses"])
        check(f"the mirror reproduces {name}'s {len(v['addresses'])} address vectors", ok)
    # The terms' parameters are the template's: one vector rebuilt from terms.
    v = json.load(open(os.path.join(VENDOR, "templates", "pignus_vault_threshold", "vectors.json")))["addresses"][0]
    p = v["params"]
    disp = lambda h: bytes.fromhex(h)[::-1].hex()     # noqa: E731
    keys = [p["ORACLE_%d" % i] for i in (1, 2, 3)]
    tv = V2.V2Terms(disp(p["COLL"]), disp(p["DEBT_ASSET"]), "", "", int(p["PRECISION"], 16), int(p["LIQ_BP"], 16),
                    int(p["TARGET_BP"], 16), int(p["BONUS_BP"], 16), int(p["MATURITY"], 16),
                    int(p["RECOVER_AFTER"], 16), "00", borrower_hash=p["BORROWER"],
                    oracles=keys, beacon_assets=[disp(p["BEACON_ASSET_%d" % i]) for i in (1, 2, 3)],
                    threshold=int(p["THRESHOLD"], 16))
    got = dict(tv.params(), LENDER=p["LENDER"])
    check("V2Terms of several oracles give exactly the template's parameters", got == p,
          json.dumps({k: (got.get(k), p.get(k)) for k in p if got.get(k) != p.get(k)}))
    two = threshold_terms(oracles=[A_KEY, B_KEY], beacon_assets=["c1" * 32, "c2" * 32])
    check("two oracles fill the third slot with the key nobody holds and a zero beacon asset",
          two.oracles[2] == V2.NO_ORACLE and two.beacon_assets[2] == "00" * 32 and two.oracle_label() == "2-of-2"
          and two.oracle_keys() == [A_KEY, B_KEY])
    for why, kw in (("a key named twice", {"oracles": [A_KEY, A_KEY, C_KEY]}),
                    ("a threshold of 0", {"threshold": 0}),
                    ("a threshold above the oracles named", {"threshold": 4}),
                    ("a threshold of 3 over two oracles", {"oracles": [A_KEY, B_KEY],
                                                           "beacon_assets": ["c1" * 32, "c2" * 32], "threshold": 3}),
                    ("a beacon asset short", {"beacon_assets": ["c1" * 32, "c2" * 32]}),
                    ("one oracle named both ways", {"oracle_x": A_KEY}),
                    ("four oracles", {"oracles": [A_KEY, B_KEY, C_KEY, A_KEY[:-2] + "00"],
                                      "beacon_assets": ["c1" * 32] * 4})):
        try:
            threshold_terms(**kw)
            refused = False
        except V2.V2Error:
            refused = True
        check(f"threshold terms refused: {why}", refused)
    o = V2.V2Offer(t.with_borrower(), 2 * 10 ** 14, 21 * 10 ** 13, 3 * 10 ** 11, 1_795_000_000)
    single = V2.V2Offer(terms().with_borrower(), 2 * 10 ** 14, 21 * 10 ** 13, 3 * 10 ** 11, 1_795_000_000)
    check("a take's borrower sits at bit 2,705 of a threshold offer's witness and 1,673 of a single one's",
          W2.borrower_bit(o) == 2705 and W2.borrower_bit(single) == W2.BORROWER_BIT == 1673)
    a = V2.approval(type("S", (), {"summary": {"template": V2.VAULT_T_TEMPLATE, "terms": t, "path": "repay",
                                                "state": (1, 2)},
                                   "tx": type("T", (), {"vout": []})(), "prev": [V2.Coin("00" * 32, 0, 1, "aa" * 32, "51")],
                                   "covenant": 0, "run": {"executed": True}})(), {})
    roles = dict(a["4_shown"]["terms"])
    check("the five points show the oracle set: 2-of-3, each key and its beacon asset",
          a["1_template"]["known"] and roles.get("oracles", "").startswith("2-of-3")
          and roles.get("oracle 3 key") == C_KEY and "oracle 1 beacon asset" in roles, json.dumps(roles)[:300])
    path = V2.liquidate_threshold_path(5, 7, [("aa" * 64, "bb" * 32, 1), None, ("cc" * 64, "dd" * 32, 2)], False)
    check("the liquidation witness: price, time, three slots, the maturity flag",
          path == "Right(Left((5, 7, [Some((0x%s, 0x%s, 1)), None, Some((0x%s, 0x%s, 2))], false)))"
          % ("aa" * 64, "bb" * 32, "cc" * 64, "dd" * 32), path)


def bond_cases():
    """The oracle bond the book shows: scripts recomputed, a forged
    declaration refused, coins counted, statuses in words."""
    from pignus import bonds as BD
    v = json.load(open(os.path.join(VENDOR, "templates", "oracle_bond", "vectors.json")))["addresses"]
    ok = True
    for e in v:
        p = e["params"]
        got = BD.scripts(p["ORACLE"], bytes.fromhex(p["BOND_ASSET"])[::-1].hex(), int(p["NOTICE"], 16))
        ok &= got[int(e["slots"]["STATE"], 16)] == e["script_pubkey"]
    check("the bond's scripts reproduce the template's vectors", ok and BD.SOURCE_OK)
    asset = "c5" * 32
    bonded, noticed = BD.scripts(A_KEY, asset, (1 << 22) | 5063)
    decl = {"kind": "bond", "key": A_KEY, "asset": asset, "notice": "%08x" % ((1 << 22) | 5063),
            "template": BD.TEMPLATE, "bonded": bonded, "noticed": noticed}
    check("a declaration is read with both scripts recomputed",
          BD.declared(A_KEY, [decl])[0]["bonded_script"] == bonded)
    for why, bad in (("another key's", dict(decl, key=B_KEY)),
                     ("a script that is not the terms'", dict(decl, bonded="5120" + "00" * 32)),
                     ("another template", dict(decl, template="00" * 32)),
                     ("a notice in blocks", dict(decl, notice="%08x" % 5063, bonded=None, noticed=None))):
        bad = {k: v for k, v in bad.items() if v is not None}
        try:
            BD.declared(A_KEY, [bad])
            refused = False
        except (BD.BondError, ValueError):
            refused = True
        check(f"a bond declaration refused: {why}", refused)

    class Node:
        def __init__(self, coins):
            self.coins = coins

        def scantxoutset(self, action, descs):
            return {"unspents": self.coins}

        def getblockchaininfo(self):
            return {"mediantime": 1_800_000_000}

        def getblockhash(self, h):
            return "%064x" % h

        def getblockheader(self, h):
            return {"mediantime": 1_799_000_000}
    coin = lambda spk, amt, a=asset: {"txid": "ab" * 32, "vout": 0, "scriptPubKey": spk,  # noqa: E731
                                      "amount": amt, "asset": a, "height": 10}
    s = BD.summary(Node([coin(bonded, "500")]), A_KEY, [decl])
    check("500 bonded: bonded", s["status"] == "bonded" and s["bonded_atoms"] == 500 * 10 ** 8, json.dumps(s)[:200])
    s = BD.summary(Node([coin(noticed, "300")]), A_KEY, [decl])
    c = s["bonds"][0]["coins"][0]
    check("300 in notice: leaving, withdrawable from its block's median time plus the notice, not yet",
          s["status"] == "notice given: leaving" and s["noticed_atoms"] == 300 * 10 ** 8
          and c["withdrawable_from"] == 1_799_000_000 + 5063 * 512 and c["withdrawable"] is False, json.dumps(c))
    s = BD.summary(Node([coin(bonded, "7", "dd" * 32)]), A_KEY, [decl])
    check("a coin of another asset at the bond's script is no bond", s["status"] == "declared, no coin")
    check("no declaration: no bond declared", BD.summary(Node([]), A_KEY, [])["status"] == "no bond declared")


class FakeNode:
    """Blocks, a mempool and the outputs between them; answers the calls the
    version 2 watcher makes, and only as a node WITHOUT a transaction index
    would: a mined transaction is found by reading its block."""

    def __init__(self):
        self.blocks = []            # [{"hash", "height", "tx": [...]}]
        self.mempool = {}
        self.n = 0

    def _all(self):
        for b in self.blocks:
            for tx in b["tx"]:
                yield tx, b
        for tx in self.mempool.values():
            yield tx, None

    def mine(self, txs):
        self.n += 1
        b = {"hash": "%064x" % (0xb10c << 200 | self.n), "height": len(self.blocks), "tx": list(txs)}
        for tx in txs:
            self.mempool.pop(tx["txid"], None)
        self.blocks.append(b)
        return b

    def getblockcount(self):
        return len(self.blocks) - 1

    def getblockhash(self, h):
        return self.blocks[h]["hash"]

    def getblock(self, bh, verbosity=2):
        return next(b for b in self.blocks if b["hash"] == bh)

    def getblockheader(self, bh):
        for b in self.blocks:
            if b["hash"] == bh:
                return {"height": b["height"], "confirmations": len(self.blocks) - b["height"]}
        return {"height": 0, "confirmations": -1}

    def getmempoolentry(self, txid):
        if txid not in self.mempool:
            raise RuntimeError("Transaction not in mempool")
        return {}

    def getrawmempool(self):
        return list(self.mempool)

    def getrawtransaction(self, txid, verbose=True, blockhash=None):
        if txid in self.mempool:
            return self.mempool[txid]
        raise RuntimeError("No such mempool transaction. Use -txindex")

    def gettxout(self, txid, vout, include_mempool=True):
        spent = {(i["txid"], i["vout"]) for tx, _ in self._all() for i in tx["vin"]}
        if (txid, vout) in spent:
            return None
        for tx, b in self._all():
            if tx["txid"] == txid and vout < len(tx["vout"]):
                o = tx["vout"][vout]
                out = {"value": o["value"], "asset": o["asset"], "scriptPubKey": o["scriptPubKey"],
                       "confirmations": 0 if b is None else len(self.blocks) - b["height"]}
                if not getattr(self, "no_bestblock", False):
                    out["bestblock"] = self.blocks[-1]["hash"]
                return out
        return None


def watcher_cases(t):
    import tempfile
    from pignus.book import Book
    debt, last = 1_600_000, 1_790_000_100
    node = FakeNode()
    node.mine([])
    op = {"txid": "0a" * 32, "locktime": last, "vin": [{"txid": "09" * 32, "vout": 0}],
          "vout": [vout(0, V2.vault_spk(t, debt, last), t.collateral_asset, 1_000_000)]}
    b1 = node.mine([op])
    top = {"txid": "0b" * 32, "locktime": 0, "vin": [{"txid": op["txid"], "vout": 0, "txinwitness": ["00"] * 4}],
           "vout": [vout(0, op["vout"][0]["scriptPubKey"]["hex"], t.collateral_asset, 1_200_000)]}
    rep = {"txid": "0c" * 32, "locktime": 0, "vin": [{"txid": top["txid"], "vout": 0, "txinwitness": ["00"] * 4}],
           "vout": [vout(0, V2.vault_spk(t, debt - 400, last), t.collateral_asset, 1_200_000),
                    vout(1, t.lender_spk, t.debt_asset, 400)]}
    node.mine([top, rep])                          # both steps in ONE block
    d = tempfile.mkdtemp(prefix="pignus-v2-watch-")
    try:
        book = Book(os.path.join(d, "book.json"))
        o = {"terms": t.with_borrower("", t.borrower_hash), "borrower_hash": t.borrower_hash,
             "txid": op["txid"], "vout": 0, "amount": 1_000_000, "asset": t.collateral_asset,
             "spk": op["vout"][0]["scriptPubKey"]["hex"], "debt": debt, "last_time": last,
             "where": {"in": "block", "height": b1["height"], "blockhash": b1["hash"]}}
        lid = book.open_v2_loan(o, t.borrower_spk)["loan_id"]
        w = W2.V2Watcher(node, book)
        w.poll()
        rec = book.get_v2("loans", lid)
        check("two steps mined in one block are both followed",
              [s["event"] for s in rec["line"]] == ["open", "top_up", "repay"] and rec["debt"] == debt - 400
              and rec["collateral"] == 1_200_000 and rec["state"] == "LIVE", json.dumps(rec["line"])[:300])
        node.blocks.pop()                          # a reorg drops that block, its transactions gone
        w.poll()
        rec = book.get_v2("loans", lid)
        check("a reorg that removes them undoes both, back to the opening coin",
              [s["event"] for s in rec["line"]] == ["open"] and rec["debt"] == debt and rec["state"] == "LIVE",
              json.dumps(rec["line"])[:300])
        b2 = node.mine([top])                      # the top-up alone, mined again
        w.poll()
        rec = book.get_v2("loans", lid)
        check("the top-up mined again in another block is followed from that block",
              [s["event"] for s in rec["line"]] == ["open", "top_up"]
              and rec["line"][-1]["where"]["blockhash"] == b2["hash"], json.dumps(rec["line"])[:300])
        node.blocks = node.blocks[:1]              # the opening's block gone too, and its tx with it
        w.poll()
        rec = book.get_v2("loans", lid)
        check("a loan whose opening is undone is GHOST", rec["state"] == "GHOST" and not rec["line"],
              json.dumps(rec)[:300])
        node.mempool[op["txid"]] = op              # the opening comes back, unconfirmed
        w.poll()
        rec = book.get_v2("loans", lid)
        check("and UNCONFIRMED when its opening returns to the mempool",
              rec["state"] == "UNCONFIRMED" and rec["line"][0]["where"]["in"] == "mempool", json.dumps(rec)[:300])
        node.mine([op])
        w.poll()
        rec = book.get_v2("loans", lid)
        check("and LIVE once it is mined", rec["state"] == "LIVE", rec["state"])

        # A loan registered from the mempool that confirms and sits deeper than
        # ten blocks before the next poll must transition to LIVE, never GHOST.
        op_deep = {"txid": "1a" * 32, "locktime": last, "vin": [{"txid": "19" * 32, "vout": 0}],
                   "vout": [vout(0, V2.vault_spk(t, debt, last), t.collateral_asset, 1_000_000)]}
        node.mempool[op_deep["txid"]] = op_deep
        lid_deep = book.open_v2_loan({
            "terms": t.with_borrower("", t.borrower_hash), "borrower_hash": t.borrower_hash,
            "txid": op_deep["txid"], "vout": 0, "amount": 1_000_000, "asset": t.collateral_asset,
            "spk": op_deep["vout"][0]["scriptPubKey"]["hex"], "debt": debt, "last_time": last,
            "where": {"in": "mempool", "height": None, "blockhash": None}}, t.borrower_spk)["loan_id"]
        b_deep = node.mine([op_deep])
        for _ in range(30):
            node.mine([])
        w.poll()
        rec_deep = book.get_v2("loans", lid_deep)
        check("a mempool-registered loan mined 30 blocks before a poll is LIVE, not GHOST",
              rec_deep["state"] == "LIVE"
              and rec_deep["line"][0]["where"] == {"height": b_deep["height"], "blockhash": b_deep["hash"],
                                                   "in": "block"}
              and rec_deep["opening"]["where"]["blockhash"] == b_deep["hash"],
              json.dumps(rec_deep)[:300])

        # A mempool-registered loan that confirms AND is partially repaid over a
        # 30-block gap (so its opening output is already spent on an indexless
        # node) is still located and followed forward to its LIVE successor.
        op_gap = {"txid": "2a" * 32, "locktime": last, "vin": [{"txid": "29" * 32, "vout": 0}],
                  "vout": [vout(0, V2.vault_spk(t, debt, last), t.collateral_asset, 1_000_000)]}
        rep_gap = {"txid": "2b" * 32, "locktime": 0,
                   "vin": [{"txid": op_gap["txid"], "vout": 0, "txinwitness": ["00"] * 4}],
                   "vout": [vout(0, V2.vault_spk(t, debt - 500, last), t.collateral_asset, 1_000_000),
                            vout(1, t.lender_spk, t.debt_asset, 500)]}
        node.mempool[op_gap["txid"]] = op_gap
        lid_gap = book.open_v2_loan({
            "terms": t.with_borrower("", t.borrower_hash), "borrower_hash": t.borrower_hash,
            "txid": op_gap["txid"], "vout": 0, "amount": 1_000_000, "asset": t.collateral_asset,
            "spk": op_gap["vout"][0]["scriptPubKey"]["hex"], "debt": debt, "last_time": last,
            "where": {"in": "mempool", "height": None, "blockhash": None}}, t.borrower_spk)["loan_id"]
        node.mine([op_gap])
        node.mine([rep_gap])
        for _ in range(30):
            node.mine([])
        w.poll()
        rec_gap = book.get_v2("loans", lid_gap)
        check("a mempool-registered loan confirmed and repaid across a 30-block poll gap stays LIVE",
              rec_gap["state"] == "LIVE" and rec_gap["debt"] == debt - 500
              and [s["event"] for s in rec_gap["line"]] == ["open", "repay"],
              json.dumps(rec_gap)[:300])

        # A mempool-registered offer carries `opening`, confirms across a
        # 30-block gap without ghosting, and still discovers takes afterwards.
        offer = V2.V2Offer(t.with_borrower(), 2_000_000, 2_100_000, 1_000_000, 1_795_000_000)
        ospk = offer.script_pubkey()
        off_tx = {"txid": "3a" * 32, "locktime": 0, "vin": [{"txid": "39" * 32, "vout": 0}],
                  "vout": [vout(0, ospk, t.debt_asset, 4_000_000)]}
        node.mempool[off_tx["txid"]] = off_tx
        off_rec = book.put_offer_v2(offer, V2.Coin(off_tx["txid"], 0, 4_000_000, t.debt_asset, ospk),
                                    {"in": "mempool", "height": None, "blockhash": None})
        oid = off_rec["offer_id"]
        check("put_offer_v2 records the offer's opening step",
              "opening" in off_rec and off_rec["opening"]["txid"] == off_tx["txid"])
        node.mine([off_tx])
        for _ in range(30):
            node.mine([])
        w.poll()
        got_off = book.get_v2("offers", oid)
        check("a mempool-registered offer mined 30 blocks before a poll stays open and confirmed",
              got_off["status"] == "open" and got_off["coin"]["confirmed"] is True,
              json.dumps(got_off)[:300])
        bh = V2.script_hash(t.borrower_spk)
        tlock = 1_790_000_200
        bits = "0" * W2.BORROWER_BIT + bin(int(bh, 16))[2:].zfill(256) + "0" * 63
        twit = int(bits, 2).to_bytes(len(bits) // 8, "big").hex()
        vspk = V2.vault_spk(offer.terms.with_borrower(hash_hex=bh), offer.debt, tlock)
        take_tx = {"txid": "3b" * 32, "locktime": tlock,
                   "vin": [{"txid": off_tx["txid"], "vout": 0, "txinwitness": [twit, "00", "00", "00"]}],
                   "vout": [vout(0, vspk, t.collateral_asset, 1_000_000),
                            vout(1, ospk, t.debt_asset, 2_000_000)]}
        node.mine([take_tx])
        w.poll()
        got_off = book.get_v2("offers", oid)
        check("and a take of that deep-confirmed offer opens a tracked LIVE loan",
              got_off["taken"] == 1 and got_off["status"] == "open"
              and any(r["txid"] == take_tx["txid"] and r["state"] == "LIVE"
                      for r in book.list_v2("loans")),
              json.dumps(got_off)[:300])

        # An offer temporarily evicted from the mempool (`ghost`) recovers when
        # its opening transaction confirms more than 30 blocks before the poll.
        offer2 = V2.V2Offer(t.with_borrower(), 2_000_000, 2_100_000, 1_000_000, 1_795_000_001)
        ospk2 = offer2.script_pubkey()
        off_tx2 = {"txid": "4a" * 32, "locktime": 0, "vin": [{"txid": "49" * 32, "vout": 0}],
                   "vout": [vout(0, ospk2, t.debt_asset, 2_000_000)]}
        node.mempool[off_tx2["txid"]] = off_tx2
        oid2 = book.put_offer_v2(offer2, V2.Coin(off_tx2["txid"], 0, 2_000_000, t.debt_asset, ospk2),
                                 {"in": "mempool", "height": None, "blockhash": None})["offer_id"]
        node.mempool.pop(off_tx2["txid"], None)
        w.poll()
        check("an offer evicted from the mempool becomes ghost",
              book.get_v2("offers", oid2)["status"] == "ghost")
        node.mine([off_tx2])
        for _ in range(30):
            node.mine([])
        w.poll()
        got_off2 = book.get_v2("offers", oid2)
        check("and recovers from ghost to open when mined 30 blocks before a poll",
              got_off2["status"] == "open" and got_off2["coin"]["confirmed"] is True,
              json.dumps(got_off2)[:300])

        # A mempool-registered offer whose funding and take are both mined
        # after the poll read the tip: neither is gone, only not read yet.
        offer3 = V2.V2Offer(t.with_borrower(), 2_000_000, 2_100_000, 1_000_000, 1_795_000_002)
        ospk3 = offer3.script_pubkey()
        off_tx3 = {"txid": "5a" * 32, "locktime": 0, "vin": [{"txid": "59" * 32, "vout": 0}],
                   "vout": [vout(0, ospk3, t.debt_asset, 2_000_000)]}
        vspk3 = V2.vault_spk(offer3.terms.with_borrower(hash_hex=bh), offer3.debt, tlock)
        take_tx3 = {"txid": "5b" * 32, "locktime": tlock,
                    "vin": [{"txid": off_tx3["txid"], "vout": 0, "txinwitness": [twit, "00", "00", "00"]}],
                    "vout": [vout(0, vspk3, t.collateral_asset, 1_000_000)]}
        node.mempool[off_tx3["txid"]] = off_tx3
        oid3 = book.put_offer_v2(offer3, V2.Coin(off_tx3["txid"], 0, 2_000_000, t.debt_asset, ospk3),
                                 {"in": "mempool", "height": None, "blockhash": None})["offer_id"]
        w.poll()
        read_tip = node.getblockcount

        def blocks_arrive():
            node.getblockcount = read_tip
            tip = read_tip()
            node.mine([off_tx3])
            node.mine([take_tx3])
            return tip
        node.getblockcount = blocks_arrive
        w.poll()
        check("an offer funded and taken in blocks that arrive mid-poll is not a ghost",
              book.get_v2("offers", oid3)["status"] == "open",
              json.dumps(book.get_v2("offers", oid3))[:300])
        w.poll()
        check("and the next poll reads it as taken",
              book.get_v2("offers", oid3)["status"] == "taken",
              json.dumps(book.get_v2("offers", oid3))[:300])

        # A rollback of several steps that cannot be finished, because a block
        # arrives or the node stops answering part way, changes nothing.
        offer4 = V2.V2Offer(t.with_borrower(), 2_000_000, 2_100_000, 1_000_000, 1_795_000_003)
        ospk4 = offer4.script_pubkey()
        vspk4 = V2.vault_spk(offer4.terms.with_borrower(hash_hex=bh), offer4.debt, tlock)
        off_tx4 = {"txid": "6a" * 32, "locktime": 0, "vin": [{"txid": "69" * 32, "vout": 0}],
                   "vout": [vout(0, ospk4, t.debt_asset, 6_000_000)]}

        def take4(txid, prev, n, left):
            return {"txid": txid, "locktime": tlock,
                    "vin": [{"txid": prev, "vout": n, "txinwitness": [twit, "00", "00", "00"]}],
                    "vout": [vout(0, vspk4, t.collateral_asset, 1_000_000), vout(1, ospk4, t.debt_asset, left)]}
        takes4 = [take4("6b" * 32, off_tx4["txid"], 0, 4_000_000), take4("6c" * 32, "6b" * 32, 1, 2_000_000)]
        fb = node.mine([off_tx4])
        oid4 = book.put_offer_v2(offer4, V2.Coin(off_tx4["txid"], 0, 6_000_000, t.debt_asset, ospk4),
                                 {"in": "block", "height": fb["height"], "blockhash": fb["hash"]})["offer_id"]
        for x in takes4:
            node.mempool[x["txid"]] = x
        w.poll()
        was = json.dumps(book.get_v2("offers", oid4), sort_keys=True)
        check("two takes of one offer are followed in the mempool",
              book.get_v2("offers", oid4)["taken"] == 2, was[:300])

        def interrupted(rec, reconcile, at_call, then):
            """Reconcile one record with the `at_call`th question about the
            tip (after the one that starts the poll) answered by `then`."""
            w.events = []
            ch = W2.Chain(node)
            calls = []

            def count():
                calls.append(1)
                if len(calls) == at_call:
                    then()
                return read_tip()
            node.getblockcount = count
            try:
                return reconcile(ch, rec), len(calls)
            finally:
                node.getblockcount = read_tip

        def silent():
            raise RuntimeError("timeout")
        for x in takes4:
            node.mempool.pop(x["txid"])
        for why, then in (("the node does not answer", silent), ("a block arrives", lambda: node.mine(takes4))):
            for at_call in (1, 2):
                if why == "a block arrives" and at_call == 1:
                    continue                        # mined once, at the second step
                rec4 = book.get_v2("offers", oid4)
                got, asked = interrupted(rec4, w.reconcile_offer, at_call, then)
                check(f"an offer's rollback is put back when {why} at step {at_call}",
                      got == [] and asked == at_call and w.events == []
                      and json.dumps(rec4, sort_keys=True) == was, json.dumps(rec4)[:300])
        w.poll()
        got_off4 = book.get_v2("offers", oid4)
        check("and the next poll finds both takes in their block",
              got_off4["taken"] == 2 and got_off4["status"] == "open" and got_off4["coin"]["confirmed"] is True
              and not any(e[0] == "undone" and e[1] == oid4 for e in w.events), json.dumps(got_off4)[:300])

        # The same for a loan: opened, topped up and repaid in part, all of it
        # in the mempool, and then all of it mined after the tip was read.
        op5 = {"txid": "7a" * 32, "locktime": last, "vin": [{"txid": "79" * 32, "vout": 0}],
               "vout": [vout(0, V2.vault_spk(t, debt, last), t.collateral_asset, 1_000_000)]}
        top5 = {"txid": "7b" * 32, "locktime": 0, "vin": [{"txid": op5["txid"], "vout": 0, "txinwitness": ["00"] * 4}],
                "vout": [vout(0, op5["vout"][0]["scriptPubKey"]["hex"], t.collateral_asset, 1_200_000)]}
        rep5 = {"txid": "7c" * 32, "locktime": 0, "vin": [{"txid": top5["txid"], "vout": 0, "txinwitness": ["00"] * 4}],
                "vout": [vout(0, V2.vault_spk(t, debt - 400, last), t.collateral_asset, 1_200_000),
                         vout(1, t.lender_spk, t.debt_asset, 400)]}
        node.mempool[op5["txid"]] = op5
        lid5 = book.open_v2_loan({
            "terms": t.with_borrower("", t.borrower_hash), "borrower_hash": t.borrower_hash,
            "txid": op5["txid"], "vout": 0, "amount": 1_000_000, "asset": t.collateral_asset,
            "spk": op5["vout"][0]["scriptPubKey"]["hex"], "debt": debt, "last_time": last,
            "where": {"in": "mempool", "height": None, "blockhash": None}}, t.borrower_spk)["loan_id"]
        node.mempool[top5["txid"]] = top5
        w.poll()
        was5 = json.dumps(book.get_v2("loans", lid5), sort_keys=True)
        check("a loan opened and topped up in the mempool is followed",
              [s["event"] for s in book.get_v2("loans", lid5)["line"]] == ["open", "top_up"], was5[:300])
        held = [node.mempool.pop(x["txid"]) for x in (op5, top5)]
        for why, at_call, then in (("the node does not answer", 2, silent),
                                   ("a block arrives", 2, lambda: node.mine(held + [rep5]))):
            rec5 = book.get_v2("loans", lid5)
            got, asked = interrupted(rec5, w.reconcile_loan, at_call, then)
            check(f"a loan's rollback is put back when {why}, not read as a ghost",
                  got is False and asked == at_call and w.events == []
                  and json.dumps(rec5, sort_keys=True) == was5, json.dumps(rec5)[:300])
        w.poll()
        got5 = book.get_v2("loans", lid5)
        check("and the next poll follows it to the coin it has now",
              got5["state"] == "LIVE" and got5["debt"] == debt - 400
              and [s["event"] for s in got5["line"]] == ["open", "top_up", "repay"]
              and not any(e[0] == "undone" and e[1] == lid5 for e in w.events), json.dumps(got5)[:300])
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


def place_of_coin_cases(t):
    """A coin's block, from the depth `gettxout` gives, counted from the block
    `gettxout` answered at -- not from the tip the poll started with."""
    node = FakeNode()
    node.mine([])
    tx = {"txid": "6a" * 32, "locktime": 0, "vin": [{"txid": "69" * 32, "vout": 0}],
          "vout": [vout(0, V2.vault_spk(t, 1_600_000, 1_790_000_100), t.collateral_asset, 1_000_000)]}
    b = node.mine([tx])
    for _ in range(3):
        node.mine([])
    chain = W2.Chain(node)              # the poll begins here...
    for _ in range(5):
        node.mine([])                   # ...and five blocks arrive during it
    want = ("block", b["height"], b["hash"])
    got = chain.place_of_coin(tx["txid"], 0)
    check("a coin's block is counted from gettxout's own bestblock, not the poll's stale tip",
          got == want, f"{got} != {want}")
    check("and so is the step `where` reads it into",
          chain.where({"txid": tx["txid"], "vout": 0}) == want)
    node.no_bestblock = True
    got = chain.place_of_coin(tx["txid"], 0)
    check("without a bestblock, the tip is asked for now rather than remembered",
          got == want, f"{got} != {want}")
    node.no_bestblock = False
    real = node.gettxout
    node.gettxout = lambda *a: dict(real(*a), confirmations=real(*a)["confirmations"] + 1)
    got = W2.Chain(node).place_of_coin(tx["txid"], 0)
    check("a depth that names a block not holding the transaction says nothing rather than "
          "something wrong", got is None, str(got))
    node.gettxout = real


def offer_fund_precheck_cases():
    """`v2-offer-fund` asks the book whether it would list the terms before it
    locks any principal in them, and funds nothing when the answer is no."""
    import argparse
    from pignus import cli_v2 as CV
    calls = {"book": [], "fund": 0}

    class Node:
        def getblockchaininfo(self):
            return {"mediantime": 1_790_000_000, "chain": "regtest"}

        def getaddressinfo(self, a):
            return {"scriptPubKey": "0014" + "11" * 20, "unconfidential": a}

        def getrawtransaction(self, txid, verbose=True):
            return {"vout": [{"n": 0, "scriptPubKey": {"hex": calls["spk"]}}]}

    def fake_book(base, path, body=None):
        calls["book"].append((path, body))
        if body is not None and body.get("check"):
            return calls["answer"](body)
        if path == "/v2/offers":
            return {"offer_id": "o"}
        raise AssertionError(path)

    def fake_fund(node, offer, lots, fee_asset=None):
        calls["fund"] += 1
        calls["spk"] = offer.script_pubkey()
        return "ef" * 32

    args = argparse.Namespace(
        book="http://book.invalid", debt_asset="bb" * 32, collateral_asset="aa" * 32,
        oracles=None, oracle_key=A_KEY, beacon_asset="cc" * 32, oracle_threshold=None,
        beacon_assets=None, precision=8, liq_bp=12500, target_bp=15000, bonus_bp=10500,
        lot=100 * 10 ** 8, debt=100 * 10 ** 8, collateral=150 * 10 ** 8, lots=1, term_days=30,
        recover_days=30, expiry_days=7, lender_address="addr", market="GOLD/USDX", yes=True)
    saved = (CV._book, V2.fund_offer)
    CV._book, V2.fund_offer = fake_book, fake_fund
    try:
        def refuse(body):
            raise V2.V2Error("the book says HTTP 400: the offer's terms are refused: one lot's "
                             "collateral is already below LIQ_BP at this price")
        calls["answer"] = refuse
        try:
            CV.cmd_offer_fund(args, Node())
            check("an offer the book would refuse to list is not funded", False, "it was")
        except V2.V2Error as e:
            check("an offer the book would refuse to list is not funded",
                  calls["fund"] == 0 and "not funded" in str(e) and "LIQ_BP" in str(e), str(e))
        check("the book was asked with the offer and no coin",
              calls["book"] and calls["book"][0][1].get("check") is True
              and "txid" not in calls["book"][0][1])
        # A book that says yes but quotes a price the terms are under: the
        # price is checked here as well, so a lagging book is not the last word.
        calls["answer"] = lambda body: {"ok": True, "price": 50_000_000}
        try:
            CV.cmd_offer_fund(args, Node())
            check("terms under LIQ_BP at the price the book quotes are not funded either", False)
        except V2.V2Error as e:
            check("terms under LIQ_BP at the price the book quotes are not funded either",
                  calls["fund"] == 0 and "below LIQ_BP" in str(e), str(e))
        calls["answer"] = lambda body: {"ok": True, "price": 100_000_000}
        import io
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            CV.cmd_offer_fund(args, Node())
        check("healthy terms the book confirms are funded and listed",
              calls["fund"] == 1 and calls["book"][-1][0] == "/v2/offers"
              and "txid" in calls["book"][-1][1])

        # The funding is broadcast and the book then refuses the listing (or is
        # down): the lender still leaves with everything needed to list or
        # refund the coin.
        def refuse_listing(base, path, body=None):
            calls["book"].append((path, body))
            if body is not None and body.get("check"):
                return {"ok": True, "price": 100_000_000}
            raise V2.V2Error("the book says HTTP 409: this offer is already listed")
        CV._book = refuse_listing
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                CV.cmd_offer_fund(args, Node())
            check("a listing refused after the funding is reported as a failure", False)
        except V2.V2Error as e:
            receipt = json.loads(out.getvalue().strip().splitlines()[-1])
            check("a listing refused after the funding is reported as a failure, naming the "
                  "funding", "FUNDED" in str(e) and "ef" * 32 in str(e), str(e))
            check("and leaves a receipt with the terms, the coin and the body that lists it",
                  receipt.get("registered") is False and receipt.get("txid") == "ef" * 32
                  and receipt.get("vout") == 0 and receipt["register"]["txid"] == "ef" * 32
                  and receipt["offer"] == receipt["register"]["offer"]
                  and "already listed" in receipt.get("error", ""), json.dumps(receipt)[:300])
    finally:
        CV._book, V2.fund_offer = saved


def service_sanity_cases(t):
    import tempfile
    from pignus.book import Book
    from pignus.service_v2 import V2Service

    check("V2Terms refuses a timestamp outside 32 bits",
          any("Unix times" in x for x in terms(maturity=1 << 32, recover_after=(1 << 32) + 3600).sanity_check()))
    healthy_offer = V2.V2Offer(t.with_borrower(), 100 * 10 ** 8, 105 * 10 ** 8, 150 * 10 ** 8, 1_795_000_000)
    check("V2Offer.sanity_check accepts a healthy offer at the current price",
          healthy_offer.sanity_check(price=100_000_000) == [])
    check("V2Offer.sanity_check refuses an offer whose vault opens unhealthy at the current price",
          any("below LIQ_BP" in x for x in healthy_offer.sanity_check(price=80_000_000)))
    check("V2Offer.sanity_check refuses an expiry after maturity and non-positive amounts",
          any("EXPIRY cannot come after MATURITY" in x
              for x in V2.V2Offer(t.with_borrower(), 100, 105, 150, t.maturity + 1).sanity_check())
          and any("lot is positive" in x
                  for x in V2.V2Offer(t.with_borrower(), 0, 105, 150, 1_795_000_000).sanity_check()))

    osec = bytes.fromhex("11" * 32)
    okey = AF.xonly_pubkey(osec).hex()
    ts = terms(oracle_x=okey, beacon_asset="00" * 32)
    node = FakeNode()
    node.mine([])
    d = tempfile.mkdtemp(prefix="pignus-v2-svc-")
    try:
        book = Book(os.path.join(d, "book.json"))

        class RecWrap:
            def __init__(self, att):
                self.att = att

            def to_dict(self):
                return self.att.to_dict()

        class StubDaemon:
            def __init__(self, price):
                self.node = node
                self.book = book
                self.oracle_keys = {okey}
                self.oracle_urls = ["http://127.0.0.1:9"]
                self.oracle_key_by_url = {"http://127.0.0.1:9": okey}
                self.oracle_bonds = {}
                self.bond_errors = {}
                self.oracle_beacons = {}
                self.att_v2_by_oracle = {}
                self.att_v2_history = {}
                self.set_price(price)

            def _att_key(self, key, market):
                return f"{key}:{market}"

            def _url_of_key(self, key):
                return "http://127.0.0.1:9" if key == okey else None

            def beacon_state(self, url, beacon):
                return "none" if beacon == AF.NO_BEACON else "live"

            def median_time(self):
                return 1_790_000_500

            def set_price(self, price):
                att = AF.AttestationV2(
                    bytes.fromhex(okey), AF.asset_from_display(ts.collateral_asset),
                    AF.asset_from_display(ts.debt_asset), price, ts.precision, 1_790_000_400
                ).sign(osec)
                rw = RecWrap(att)
                k = self._att_key(okey, "GOLD/USDX")
                self.att_v2_by_oracle[k] = rw
                self.att_v2_history[k] = [rw]

        daemon = StubDaemon(100_000_000)   # 1.00 USDX per GOLD atom
        svc = V2Service(daemon)

        # POST /v2/offers rejects an already-unhealthy offer and accepts a healthy one.
        bad_off = V2.V2Offer(ts.with_borrower(), 100 * 10 ** 8, 100 * 10 ** 8, 110 * 10 ** 8, 1_795_000_000)
        bad_tx = {"txid": "5a" * 32, "locktime": 0, "vin": [{"txid": "59" * 32, "vout": 0}],
                  "vout": [vout(0, bad_off.script_pubkey(), ts.debt_asset, 100 * 10 ** 8)]}
        node.mine([bad_tx])
        code, body = svc.post("/v2/offers", {"offer": bad_off.to_json(), "txid": bad_tx["txid"], "vout": 0})
        check("POST /v2/offers refuses an offer that opens unhealthy at the attested price",
              code == 400 and "below LIQ_BP" in body.get("error", ""), json.dumps(body))

        good_off = V2.V2Offer(ts.with_borrower(), 100 * 10 ** 8, 100 * 10 ** 8, 150 * 10 ** 8, 1_795_000_000)
        good_tx = {"txid": "5b" * 32, "locktime": 0, "vin": [{"txid": "58" * 32, "vout": 0}],
                   "vout": [vout(0, good_off.script_pubkey(), ts.debt_asset, 100 * 10 ** 8)]}
        node.mine([good_tx])
        code, body = svc.post("/v2/offers", {"offer": good_off.to_json(), "txid": good_tx["txid"], "vout": 0})
        check("POST /v2/offers accepts a healthy funded offer", code == 200, json.dumps(body)[:200])

        # The same checks, asked BEFORE funding: no coin, nothing stored.
        n_offers = len(book.list_v2("offers", "all", None))
        code, body = svc.post("/v2/offers", {"offer": bad_off.to_json(), "check": True})
        check("a check-only POST /v2/offers refuses terms already under LIQ_BP at the price",
              code == 400 and "below LIQ_BP" in body.get("error", ""), json.dumps(body))
        pre_off = V2.V2Offer(ts.with_borrower(), 100 * 10 ** 8, 100 * 10 ** 8, 150 * 10 ** 8, 1_795_000_002)
        code, body = svc.post("/v2/offers", {"offer": pre_off.to_json(), "check": True})
        check("and confirms healthy terms with the price it checked them at, needing no coin",
              code == 200 and body.get("ok") is True and body.get("price") == 100_000_000
              and body.get("offer_id") == pre_off.offer_id(), json.dumps(body))
        check("and stores nothing", len(book.list_v2("offers", "all", None)) == n_offers)
        code, body = svc.post("/v2/offers", {"offer": V2.V2Offer(
            terms(oracle_x=A_KEY).with_borrower(), 100 * 10 ** 8, 100 * 10 ** 8, 150 * 10 ** 8,
            1_795_000_000).to_json(), "check": True})
        check("a check-only POST refuses an oracle the book does not quote too",
              code == 400 and "does not quote" in body.get("error", ""), json.dumps(body))
        code, body = svc.post("/v2/offers", {"offer": good_off.to_json(), "check": True})
        check("a check-only POST refuses terms whose offer id is already listed open, "
              "which registration would refuse after the funding",
              code == 409 and body.get("offer_id") == good_off.offer_id()
              and "already listed open" in body.get("error", ""), json.dumps(body))
        dup_tx = {"txid": "6b" * 32, "locktime": 0, "vin": [{"txid": "6c" * 32, "vout": 0}],
                  "vout": [vout(0, good_off.script_pubkey(), ts.debt_asset, 100 * 10 ** 8)]}
        node.mine([dup_tx])
        code, body = svc.post("/v2/offers", {"offer": good_off.to_json(), "txid": dup_tx["txid"], "vout": 0})
        check("(registration itself refuses that second coin)", code == 409, json.dumps(body))

        # A coin whose transaction the node cannot place -- in no block, not in
        # the mempool -- opens nothing.
        from pignus import service_v2 as SV
        from pignus.book import Unlocated
        gone_off = V2.V2Offer(ts.with_borrower(), 100 * 10 ** 8, 100 * 10 ** 8, 150 * 10 ** 8, 1_795_000_003)
        gone_tx = {"txid": "6d" * 32, "locktime": 0, "vin": [{"txid": "6e" * 32, "vout": 0}],
                   "vout": [vout(0, gone_off.script_pubkey(), ts.debt_asset, 100 * 10 ** 8)]}
        node.mine([gone_tx])
        saved_where = SV._where_coin
        SV._where_coin = lambda node_, coin: ("gone",)
        try:
            n_offers = len(book.list_v2("offers", "all", None))
            code, body = svc.post("/v2/offers", {"offer": gone_off.to_json(), "txid": gone_tx["txid"],
                                                 "vout": 0})
            check("POST /v2/offers defers an offer whose coin the node cannot place",
                  code == 503 and "cannot place" in body.get("error", ""), json.dumps(body))
            check("and records nothing, so the watcher never reads it as open",
                  len(book.list_v2("offers", "all", None)) == n_offers
                  and book.get_v2("offers", gone_off.offer_id()) is None)
            last_g = 1_790_000_100
            g_tx = {"txid": "6f" * 32, "locktime": last_g, "vin": [{"txid": "70" * 32, "vout": 0}],
                    "vout": [vout(0, V2.vault_spk(ts, 100 * 10 ** 8, last_g), ts.collateral_asset,
                                  150 * 10 ** 8)]}
            node.mine([g_tx])
            n_loans = len(book.list_v2("loans", "all", None))
            code, body = svc.post("/v2/loans", {"terms": ts.to_json(), "txid": g_tx["txid"], "vout": 0,
                                                "debt": 100 * 10 ** 8, "last_time": last_g})
            check("POST /v2/loans defers a vault coin the node cannot place",
                  code == 503 and len(book.list_v2("loans", "all", None)) == n_loans, json.dumps(body))
        finally:
            SV._where_coin = saved_where
        code, body = svc.post("/v2/offers", {"offer": gone_off.to_json(), "txid": gone_tx["txid"], "vout": 0})
        check("and lists it once the node places it", code == 200 and body.get("status") == "open",
              json.dumps(body)[:200])
        for where in ({"in": "gone"}, {}, None):
            try:
                book.put_offer_v2(gone_off, V2.Coin("71" * 32, 0, 100 * 10 ** 8, ts.debt_asset,
                                                    gone_off.script_pubkey()), where)
                check(f"the book refuses an offer at place {where}", False)
            except Unlocated:
                check(f"the book refuses an offer at place {where}", True)

        # POST /v2/loans rejects invalid terms, unknown oracle keys, and untracked
        # underwater bait vaults (such as 1-atom collateral with a large debt).
        last = 1_790_000_100
        bad_t = ts
        object.__setattr__(bad_t, "bonus_bp", 13000)
        code, body = svc.post("/v2/loans", {"terms": bad_t.to_json(), "txid": "5c" * 32,
                                            "vout": 0, "debt": 1000, "last_time": last})
        object.__setattr__(bad_t, "bonus_bp", 10500)
        check("POST /v2/loans refuses terms failing sanity_check",
              code == 400 and "BONUS_BP" in body.get("error", ""), json.dumps(body))

        stranger_t = terms(oracle_x=A_KEY)
        code, body = svc.post("/v2/loans", {"terms": stranger_t.to_json(), "txid": "5c" * 32,
                                            "vout": 0, "debt": 1000, "last_time": last})
        check("POST /v2/loans refuses an oracle key the book does not quote",
              code == 400 and "does not quote" in body.get("error", ""), json.dumps(body))

        bait_debt = 500 * 10 ** 8
        bait_tx = {"txid": "5d" * 32, "locktime": last, "vin": [{"txid": "57" * 32, "vout": 0}],
                   "vout": [vout(0, V2.vault_spk(ts, bait_debt, last), ts.collateral_asset, 1)]}
        node.mine([bait_tx])
        code, body = svc.post("/v2/loans", {"terms": ts.to_json(), "txid": bait_tx["txid"],
                                            "vout": 0, "debt": bait_debt, "last_time": last})
        check("POST /v2/loans refuses an untracked 1-atom collateral bait vault",
              code == 400 and "does not cover its debt" in body.get("error", ""), json.dumps(body))

        ok_debt = 100 * 10 ** 8
        ok_tx = {"txid": "5e" * 32, "locktime": last, "vin": [{"txid": "56" * 32, "vout": 0}],
                 "vout": [vout(0, V2.vault_spk(ts, ok_debt, last), ts.collateral_asset, 150 * 10 ** 8)]}
        node.mine([ok_tx])
        code, body = svc.post("/v2/loans", {"terms": ts.to_json(), "txid": ok_tx["txid"],
                                            "vout": 0, "debt": ok_debt, "last_time": last})
        check("POST /v2/loans accepts a collateralized vault", code == 200, json.dumps(body)[:200])

        # An offer-born vault already discovered by the watcher without its
        # borrower_spk can still register its payout script even after the price
        # falls under water.
        born_tx = {"txid": "5f" * 32, "locktime": last, "vin": [{"txid": "55" * 32, "vout": 0}],
                   "vout": [vout(0, V2.vault_spk(ts, ok_debt, last), ts.collateral_asset, 120 * 10 ** 8)]}
        b_born = node.mine([born_tx])
        born = book.open_v2_loan({
            "terms": ts.with_borrower("", ts.borrower_hash), "borrower_hash": ts.borrower_hash,
            "txid": born_tx["txid"], "vout": 0, "amount": 120 * 10 ** 8, "asset": ts.collateral_asset,
            "spk": born_tx["vout"][0]["scriptPubKey"]["hex"], "debt": ok_debt, "last_time": last,
            "where": {"in": "block", "height": b_born["height"], "blockhash": b_born["hash"]}})
        daemon.set_price(50_000_000)   # price drops 50%: collateral worth 60 < 100 debt
        code, body = svc.post("/v2/loans", {"terms": ts.to_json(), "txid": born_tx["txid"],
                                            "vout": 0, "debt": ok_debt, "last_time": last})
        check("POST /v2/loans still lets an already-tracked loan register borrower_spk after a price drop",
              code == 200 and body["loan_id"] == born["loan_id"]
              and body["terms"]["borrower_spk"] == ts.borrower_spk,
              json.dumps(body)[:240])
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
