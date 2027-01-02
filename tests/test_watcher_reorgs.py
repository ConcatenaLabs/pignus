#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""The watcher against the reorgs that were once its blind spots.

Each scenario here was first a failure: a fake chain built to the shape of a
real Bitcoin-driven reorg, and a watcher that answered it wrongly. The fake node
keeps an actual UTXO set derived from its blocks, so `gettxout` answers the way
a node would after the chain under it has changed -- which is the whole of what
the watcher has to notice.

The first principle every one of these serves: Sequentia reorgs when Bitcoin
reorgs, so a Sequentia confirmation count is never safety, and a close that the
watcher stopped checking at two blocks was a close it would have reported as
settled for ever with the collateral unspent.

  tests/test_watcher_reorgs.py
"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))
from pignus.watcher import VaultWatcher, State, Offer        # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def H(s):
    return hashlib.sha256(s.encode()).hexdigest()


class Terms:
    debt_asset = "asset"

    def build(self):
        return None, {}

    def to_json(self):
        return "{}"


class FakeNode:
    """A chain of blocks: each block is {"hash", "tx": [verbose tx]}."""

    def __init__(self):
        self.blocks = []            # index = height
        self.mempool = {}           # txid -> verbose tx
        self.fail_hash_at = set()   # heights whose getblockhash raises
        self.after_getblockcount = None
        self.calls = []

    # chain building
    def add_block(self, txs=(), tag=""):
        h = len(self.blocks)
        self.blocks.append({"hash": H(f"{tag}blk{h}"), "height": h,
                            "tx": list(txs)})
        return h

    def reorg(self, from_height, new_txs_per_block, tag="alt"):
        del self.blocks[from_height:]
        for txs in new_txs_per_block:
            self.add_block(txs, tag)

    # RPC surface
    def getblockcount(self):
        self.calls.append("getblockcount")
        n = len(self.blocks) - 1
        if self.after_getblockcount:
            cb, self.after_getblockcount = self.after_getblockcount, None
            cb()
        return n

    def getblockhash(self, h):
        self.calls.append(("getblockhash", h))
        if h in self.fail_hash_at:
            raise RuntimeError("timeout")
        if h < 0 or h >= len(self.blocks):
            raise RuntimeError("Block height out of range")
        return self.blocks[h]["hash"]

    def getblock(self, hsh, verbosity=1):
        self.calls.append(("getblock", hsh[:6]))
        for b in self.blocks:
            if b["hash"] == hsh:
                return b
        raise RuntimeError("Block not found")

    def _utxo(self, include_mempool):
        spent, created = set(), {}
        for b in self.blocks:
            for tx in b["tx"]:
                for vin in tx["vin"]:
                    spent.add((vin["txid"], vin["vout"]))
                for i, o in enumerate(tx["vout"]):
                    created[(tx["txid"], i)] = (o, b["height"])
        if include_mempool:
            for tx in self.mempool.values():
                for vin in tx["vin"]:
                    spent.add((vin["txid"], vin["vout"]))
                for i, o in enumerate(tx["vout"]):
                    created[(tx["txid"], i)] = (o, 0)
        return spent, created

    def gettxout(self, txid, vout, include_mempool=True):
        self.calls.append(("gettxout", txid[:6], vout))
        spent, created = self._utxo(include_mempool)
        if (txid, vout) in spent or (txid, vout) not in created:
            return None
        o, h = created[(txid, vout)]
        tip = len(self.blocks) - 1
        conf = 0 if h == 0 else tip - h + 1
        return dict(o, confirmations=conf)

    def getrawmempool(self):
        return list(self.mempool)

    def getrawtransaction(self, txid, verbose=True):
        return self.mempool[txid]


def tx(txid, spends, outs=None, witness=("aa",)):
    return {"txid": txid,
            "vin": [{"txid": t, "vout": v, "txinwitness": list(witness)}
                    for t, v in spends],
            "vout": outs if outs is not None else
            [{"value": "1.0", "asset": "asset",
              "scriptPubKey": {"hex": "51"}}]}


def chain(n):
    node = FakeNode()
    for _ in range(n + 1):
        node.add_block()
    return node




def offer_on(w, node, value):
    o = Offer(offer_id="O", terms=Terms(), txid="OFF", vout=0, principal=1,
              collateral=1, expiry=0, value=value, confirmations=10)
    o.spk = "51"
    o.leaves = {"take": "TAKE", "refund": "REFUND"}
    w.offers["O"] = o
    w._by_offer[("OFF", 0)] = "O"
    return o


def test_close_reorged_below_the_restart_tip():
    print("a close two blocks deep at restart, undone by a reorg the rewind "
          "cannot see")
    node = chain(97)
    node.add_block([tx("FUND", [("X", 0)])])                 # 98
    node.add_block([tx("CLOSE", [("FUND", 0)])])             # 99
    node.add_block()                                         # 100
    w = VaultWatcher(node, min_depth=2)
    w.track("L", Terms(), "FUND", 0, state="REPAID", confirmations=2,
            spent_by="CLOSE", spent_height=99, funding_height=98,
            funding_block=node.blocks[98]["hash"])
    w.poll()
    v = w.vaults["L"]
    check("after the restart the book's word is kept", v.state is State.REPAID)
    node.reorg(99, [[], [], []])                             # close not re-mined
    check("the fake chain really has the coin back",
          node.gettxout("FUND", 0) is not None)
    for _ in range(3):
        w.poll()
        node.add_block()
    check("the watcher notices the collateral is unspent again",
          v.state is State.LIVE, v.state.value)
    check("and forgets the close that is no longer in the chain",
          v.spent_height == 0 and not v.spent_by, f"{v.spent_height} {v.spent_by!r}")


def test_rpc_failure_during_the_descent():
    print("an unanswered getblockhash during the rewind undoes nothing")
    node = chain(50)
    w = VaultWatcher(node, min_depth=2)
    w.track("L", Terms(), "FUND", 0)
    node.add_block([tx("FUND", [("X", 0)])])                 # 51
    w.poll()
    node.add_block([tx("CLOSE", [("FUND", 0)])])             # 52
    node.add_block()                                         # 53
    w.poll()
    v = w.vaults["L"]
    check("the close is recorded at 52", v.spent_height == 52)
    node.reorg(53, [[]])                                     # only the tip
    node.fail_hash_at = {52}
    changed = w.poll()
    check("a hiccup at 52 is not read as 52 being replaced",
          v.spent_height == 52 and v.spent_by == "CLOSE" and not changed,
          f"{v.state.value} {v.spent_height} {v.spent_by!r}")
    node.fail_hash_at = set()
    w.poll()
    check("and the next poll settles the real one-block reorg with the close intact",
          v.spent_height == 52)


def test_full_take_seen_in_the_mempool_then_dropped():
    print("an offer taken in full in the mempool, whose take is then dropped")
    node = chain(90)
    node.add_block([tx("OFF", [("X", 0)])])
    for _ in range(9):
        node.add_block()
    w = VaultWatcher(node, min_depth=2)
    o = offer_on(w, node, 100000000)
    w.poll()
    node.mempool["TAKE1"] = tx("TAKE1", [("OFF", 0)],
                               outs=[{"value": "1.0", "asset": "asset",
                                      "scriptPubKey": {"hex": "60"}}],
                               witness=("aa", "PROG", "TAKE", "cb"))
    w.poll()
    check("the mempool take is applied, provisionally",
          o.status == "taken" and w.drain_events()[-1]["kind"] == "taken")
    del node.mempool["TAKE1"]
    for _ in range(3):
        node.add_block()
        w.poll()
    check("once it is gone the offer is back on the shelf",
          o.status == "open", o.status)
    check("and the book is told", "open" in [e["kind"] for e in w.drain_events()])


def test_funding_block_recorded_across_a_mid_poll_block():
    print("a block arriving mid-poll does not make the funding's parent the "
          "funding block")
    node = chain(99)
    node.add_block([tx("FUND", [("X", 0)])])                 # 100
    w = VaultWatcher(node, min_depth=2)
    w.track("L", Terms(), "FUND", 0)
    node.after_getblockcount = lambda: node.add_block()      # 101, mid-poll
    w.poll()
    v = w.vaults["L"]
    check("the recorded block is the one holding the funding",
          v.funding_block == node.blocks[100]["hash"],
          f"height {v.funding_height}")
    w.poll()
    node.reorg(100, [[], [], []])
    for _ in range(3):
        w.poll()
        node.add_block()
    check("so a reorg of that block reads as a GHOST, not an unnameable exit",
          v.state is State.GHOST, v.state.value)


def test_replaced_take_is_followed():
    print("a mempool take replaced by another txid that is then mined")
    node = chain(90)
    node.add_block([tx("OFF", [("X", 0)])])
    for _ in range(9):
        node.add_block()
    w = VaultWatcher(node, min_depth=2)
    o = offer_on(w, node, 200000000)
    w.poll()
    outs = [{"value": "1.0", "asset": "asset", "scriptPubKey": {"hex": "60"}},
            {"value": "1.0", "asset": "asset", "scriptPubKey": {"hex": "51"}}]
    node.mempool["TAKE1"] = tx("TAKE1", [("OFF", 0)], outs=outs,
                               witness=("aa", "PROG", "TAKE", "cb"))
    w.poll()
    w.drain_events()
    del node.mempool["TAKE1"]
    node.add_block([tx("TAKE2", [("OFF", 0)], outs=outs,
                       witness=("aa", "PROG", "TAKE", "cb"))])
    w.poll()
    check("the offer follows the take that was mined",
          o.status == "open" and (o.txid, o.vout) == ("TAKE2", 1),
          f"{o.status} {o.txid}:{o.vout}")
    check("and is not called a ghost with its remainder on chain",
          "ghost" not in [e["kind"] for e in w.drain_events()])


def unburied_offer():
    """An offer whose funding is in the tip block, seen there by one poll."""
    node = chain(90)
    node.add_block([tx("OFF", [("X", 0)])])                  # 91
    w = VaultWatcher(node, min_depth=2)
    o = offer_on(w, node, 100000000)
    o.confirmations = 0
    w.poll()
    return node, w, o


def full_take():
    return tx("TAKE1", [("OFF", 0)],
              outs=[{"value": "1.0", "asset": "asset",
                     "scriptPubKey": {"hex": "60"}}],
              witness=("aa", "PROG", "TAKE", "cb"))


def test_unburied_offer_taken_mid_poll():
    print("an unburied offer taken in a block that arrives mid-poll")
    node, w, o = unburied_offer()
    check("the offer is seen at one confirmation",
          o.status == "open" and o.confirmations == 1,
          f"{o.status} {o.confirmations}")
    # The poll reads the tip, then the block lands: the coin is gone from
    # gettxout, and its take is above every block this poll scans or walks.
    node.after_getblockcount = lambda: node.add_block([full_take()])
    w.poll()
    check("the poll that cannot see the take leaves the offer alone",
          o.status == "open", o.status)
    w.poll()
    check("and the next one reads it",
          o.status == "taken"
          and [e["kind"] for e in w.drain_events()] == ["taken"], o.status)


def test_ghost_mined_again_and_taken_between_polls():
    print("a ghost whose funding is mined again and taken between two polls")
    node, w, o = unburied_offer()
    node.reorg(91, [[], []])
    w.poll()
    check("the reorged funding is a ghost", o.status == "ghost", o.status)
    w.drain_events()
    node.add_block([tx("OFF", [("X", 0)])])
    node.add_block([full_take()])
    w.poll()
    check("the take in a block marks it taken", o.status == "taken", o.status)
    check("and the book hears it was open before it was taken",
          [e["kind"] for e in w.drain_events()] == ["open", "taken"])


def test_delisted_offer_taken():
    print("a delisted offer, re-tracked after a restart, is taken in a block")
    node, w, o = unburied_offer()
    o.status = "delisted"
    node.add_block([full_take()])
    for _ in range(3):
        w.poll()
    check("it is taken, not a ghost", o.status == "taken", o.status)
    check("and the event that registers the loan is sent once",
          [e["kind"] for e in w.drain_events()] == ["taken"])


def partial_take(txid="TAKE1", prev=("OFF", 0)):
    """A take that leaves a remainder at output 1."""
    return tx(txid, [prev],
              outs=[{"value": "1.0", "asset": "asset",
                     "scriptPubKey": {"hex": "60"}},
                    {"value": "1.0", "asset": "asset",
                     "scriptPubKey": {"hex": "51"}}],
              witness=("aa", "PROG", "TAKE", "cb"))


def kinds(w):
    return [e["kind"] for e in w.drain_events()]


def test_delisted_offer_is_never_reopened():
    for name, take in (("full", full_take()), ("partial", partial_take())):
        print(f"a delisted offer whose {name} mempool take is dropped")
        node, w, o = unburied_offer()
        o.status = "delisted"
        node.mempool["TAKE1"] = take
        w.poll()
        del node.mempool["TAKE1"]
        w.poll()
        check("it is delisted again, at the coin it had",
              (o.status, o.txid, o.vout) == ("delisted", "OFF", 0),
              f"{o.status} {o.txid}:{o.vout}")
        check("and no event reopens it", kinds(w) == ["taken", "delisted"])

    print("a delisted offer whose take is in a block that is reorged away")
    node, w, o = unburied_offer()
    o.status = "delisted"
    node.add_block([full_take()])
    w.poll()
    node.reorg(92, [[], []])
    w.poll()
    check("it is delisted again", o.status == "delisted", o.status)
    check("and no event reopens it", kinds(w) == ["taken", "delisted"])

    print("a delisted offer that was a ghost")
    for mined_with_take in (False, True):
        node, w, o = unburied_offer()
        o.status = "delisted"
        node.reorg(91, [[], []])
        w.poll()
        check("its reorged funding is a ghost", o.status == "ghost", o.status)
        check("which keeps nothing of the coin's old depth",
              (o.confirmations, o.last_seen_height, o.scanned_back_to)
              == (0, 0, 0))
        node.add_block([tx("OFF", [("X", 0)])])
        if mined_with_take:
            node.add_block([partial_take()])
        w.poll()
        check("it comes back delisted", o.status == "delisted", o.status)
        check("and no event reopens it",
              kinds(w) == ["ghost", "delisted"]
              + (["taken"] if mined_with_take else []))

    print("a delisted offer that was 'gone', rescanned")
    o.status = "gone"
    w.rescan_from(91)
    check("it is delisted, not open", o.status == "delisted", o.status)


def test_the_book_keeps_a_delisted_offer_delisted():
    print("the book's own record, when an offer is delisted while watched")
    import importlib.machinery                           # noqa: PLC0415
    import importlib.util                                # noqa: PLC0415
    import shutil                                        # noqa: PLC0415
    import tempfile                                      # noqa: PLC0415
    from pignus.book import Book                         # noqa: PLC0415
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..",
                        "bin", "pignusd")
    spec = importlib.util.spec_from_loader(
        "pignusd_reorgs", importlib.machinery.SourceFileLoader(
            "pignusd_reorgs", path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    work = tempfile.mkdtemp(prefix="pignus-delisted-")
    try:
        node, w, o = unburied_offer()
        s = mod.Service.__new__(mod.Service)
        s.book, s.watcher, s.node = Book(os.path.join(work, "b.json")), w, node
        s.event_errors, s.event_backlog = [], 0
        s.book.offers["O"] = {
            "offer_id": "O", "kind": "funded", "status": "open", "terms": "{}",
            "outpoint": "OFF:0", "funded_value": "100000000"}
        rec = s.book.offers["O"]
        s._reconcile(w)
        s.book.delist_offer("O")

        # The take itself needs real terms to register a loan; what matters
        # here is the record it leaves, so that is written as the daemon does.
        node.mempool["TAKE1"] = partial_take()
        w.poll()
        w.drain_events()
        rec.update(outpoint="TAKE1:1", funded_value="1")
        del node.mempool["TAKE1"]
        s._reconcile(w)
        check("a dropped take leaves it delisted", rec["status"] == "delisted",
              rec["status"])
        check("at the coin it had, with its value",
              (rec["outpoint"], rec["funded_value"]) == ("OFF:0", "100000000"),
              f"{rec['outpoint']} {rec['funded_value']}")

        node.reorg(91, [[], []])
        s._reconcile(w)
        check("a reorged funding is a ghost", rec["status"] == "ghost",
              rec["status"])
        check("that remembers it was delisted, for the next restart",
              rec.get("delisted") is True)
        node.add_block([tx("OFF", [("X", 0)])])
        s._reconcile(w)
        check("and it comes back delisted", rec["status"] == "delisted",
              rec["status"])
        check("with no event dropped", not s.event_errors, str(s.event_errors))

        rec["status"] = "open"                  # as publishing it again does
        s._reconcile(w)
        check("publishing it again is not undone by the watcher",
              rec["status"] == "open" and o.status == "open" and not o.delisted
              and rec["funded_value"] == "100000000",
              f"{rec['status']} {o.status} {rec['funded_value']}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_refresh_one_before_the_first_poll():
    print("refresh_one before the first poll, with the take mined mid-call")
    for why in ("the tip moved", "the node would not say"):
        node = chain(90)
        node.add_block([tx("OFF", [("X", 0)])])              # 91
        w = VaultWatcher(node, min_depth=2)
        o = offer_on(w, node, 100000000)
        o.confirmations = 0
        tip = node.getblockcount()
        node.add_block([full_take()])                        # 92
        count = node.getblockcount
        if why != "the tip moved":
            def silent():
                raise RuntimeError("timeout")
            node.getblockcount = silent
        w.refresh_one(tip, offer_id="O")
        node.getblockcount = count
        check(f"nothing is decided when {why}", o.status == "open", o.status)
        check("and an unanswered question is counted",
              w._unanswered == (0 if why == "the tip moved" else 1),
              str(w._unanswered))
        node.add_block()
        w.poll()
        check("the first poll reads the take, which is not a ghost",
              o.status == "taken" and kinds(w) == ["taken"], o.status)


def test_chain_shorter_than_when_the_offer_was_seen():
    print("an unburied offer on a chain that got shorter")
    for cap in (200, 1):
        node = chain(90)
        node.add_block([tx("OFF", [("X", 0)])])              # 91
        w = VaultWatcher(node, min_depth=2, back_scan_cap=cap)
        o = offer_on(w, node, 100000000)
        o.confirmations = 0
        w.poll()
        node.reorg(86, [[tx("OFF", [("X", 0)])], [full_take()], []])
        check("the tip is below where the offer was last seen",
              node.getblockcount() < o.last_seen_height)
        w.poll()
        for _ in range(5):                      # past the old height again
            node.add_block()
        w.poll()
        check(f"its take is found, {cap} blocks a poll, and it is no ghost",
              o.status == "taken" and kinds(w) == ["taken"], o.status)


def test_confirmed_mempool_take_is_not_undone():
    for mid_poll in (False, True):
        print("a partial take seen in the mempool, then mined"
              + (" mid-poll" if mid_poll else "")
              + ", then its remainder is spent")
        node, w, o = unburied_offer()
        node.mempool["TAKE1"] = partial_take()
        w.poll()
        check("the remainder of a mempool take has no height yet",
              (o.txid, o.last_seen_height, o.history[-1]["height"])
              == ("TAKE1", 0, 0))

        def mined():
            node.mempool.clear()
            node.add_block([partial_take()])                 # 92
        if mid_poll:
            node.after_getblockcount = mined
        else:
            mined()
        w.poll()
        check("once it is mined the move has the height of its block",
              o.history[-1]["height"] == 92, str(o.history[-1]["height"]))
        node.mempool["TAKE2"] = partial_take("TAKE2", ("TAKE1", 1))
        w.poll()
        check("the remainder's spend moves the offer on",
              (o.status, o.txid) == ("open", "TAKE2"), f"{o.status} {o.txid}")
        check("with each take told once, and nothing undone",
              [(e["kind"], e["txid"]) for e in w.drain_events()]
              == [("taken", "TAKE1"), ("taken", "TAKE2")])

    print("and a reorg of that block still puts the offer back")
    node, w, o = unburied_offer()
    node.mempool["TAKE1"] = partial_take()
    w.poll()
    node.mempool.clear()
    node.add_block([partial_take()])
    w.poll()
    node.reorg(92, [[], []])
    w.poll()
    check("at the coin the take had spent",
          (o.status, o.txid, o.vout) == ("open", "OFF", 0),
          f"{o.status} {o.txid}:{o.vout}")


def main():
    for fn in (test_close_reorged_below_the_restart_tip,
               test_rpc_failure_during_the_descent,
               test_full_take_seen_in_the_mempool_then_dropped,
               test_funding_block_recorded_across_a_mid_poll_block,
               test_replaced_take_is_followed,
               test_unburied_offer_taken_mid_poll,
               test_ghost_mined_again_and_taken_between_polls,
               test_delisted_offer_taken,
               test_delisted_offer_is_never_reopened,
               test_the_book_keeps_a_delisted_offer_delisted,
               test_refresh_one_before_the_first_poll,
               test_chain_shorter_than_when_the_offer_was_seen,
               test_confirmed_mempool_take_is_not_undone):
        fn()
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
