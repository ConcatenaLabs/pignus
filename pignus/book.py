# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""The loan book: discovery, and nothing else.

A book that could alter a loan would be a party to it. This one cannot, and the
reason is not restraint -- it is that the terms are inside the vault address. A
borrower rebuilds that address from the terms before signing, so a book which
misdescribes an offer produces an address the borrower does not recognise, and
the borrower walks away. The book is therefore free to be a plain JSON file with
an HTTP interface in front of it.

What it holds:

  * OFFERS   a lender advertising FUNDED terms: the principal is already locked
             in an offer covenant and anyone can take it unilaterally. The offer
             carries its outpoint, so a borrower can check it exists and is
             unspent without asking the book. (There is no "signed" offer that
             needs the lender online -- a funded lender can go offline, which is
             the whole point, so a signed one would be strictly worse.)
  * LOANS    vaults the book knows about, with whatever the watcher last saw.
             Advisory: the chain is the record, this is an index of it.

Everything is stored as one JSON document, written to a temporary file beside
the old one, flushed to disk and renamed over it, so an interrupted write
leaves either the whole previous book or the whole new one. A lending book for
a testnet does not need a database. A file that does not parse stops the daemon
instead of being replaced: an empty book lists no offers and no loans, which
reads exactly like a quiet market, so silently starting one would publish a
lie and destroy the record in the same breath.
"""

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager

from .terms import LoanTerms
from .offers import offer_vault_address
from .watcher import CLOSED

# The states a vault is closed in, by name. Taken from the watcher rather than
# written out again: a loan the book calls finished and the watcher calls open
# would be dropped from the index while the chain still had something to say
# about it.
CLOSED_STATES = frozenset(s.value for s in CLOSED)
# An offer in one of these is spent, cancelled or unfindable: its coin cannot
# be taken again, whatever happens next.
DEAD_OFFERS = frozenset(("taken", "withdrawn", "gone", "ghost", "expired"))
# Take statuses that hold no lot of a lender's offer: the loan they were for
# ended without the principal ever going out, or was undone.
LOT_FREE = frozenset(("aborted", "refunded", "expired"))
# The steps of the handshake before the lender has signed anything: the ask,
# the hash the lender draws for it, and the borrower's advance signature. A
# borrower can walk away from any of them, so each expires.
UNSIGNED = frozenset(("requested", "reserved", "pending"))
# A cross-chain take nothing further can happen to: one that ran to an end, and
# one that never got past the ask -- a borrower who requests a loan and walks
# away leaves a record no step of the handshake will ever touch again. Every
# status in between is money in flight (a signature given, collateral funded, a
# principal paid) and is kept whatever its age. A `claimed` take is finished
# only once its `secret_t` is recorded: until then the borrower has not been
# handed what releases their collateral, and the repayment scanner is still
# looking for it, so pruning keeps it (see `_awaiting_secret`).
FINISHED_TAKES = frozenset(("claimed", "refunded", "aborted", "expired",
                            "requested", "reserved"))
# Takes whose principal has gone out: the loan is running or being settled,
# and a repayment of it may be on Sequentia. The book's repayment scanner
# watches these, and a lender's tools count them as money in flight.
PRINCIPAL_OUT = frozenset(("disbursed", "live", "repaid", "claimed"))
# Every status a take passes through before it can be over. A status outside
# this set is one nothing further happens to.
TAKE_ACTIVE = frozenset(("requested", "reserved", "pending", "signed",
                         "disbursed", "live", "repaid"))


def _awaiting_secret(rec):
    """A claimed take whose claim's secret is not recorded yet: the lender
    has the repayment, the borrower not yet the secret that releases their
    collateral. Not finished, whatever its status says."""
    return (rec.get("status") == "claimed"
            and not str(rec.get("secret_t") or "").strip())


def _unfunded(rec):
    """A take holding a lot with no coin behind it yet: a step of the
    handshake, or a signed take whose Bitcoin funding has not appeared."""
    st = rec.get("status") or "requested"
    return st in UNSIGNED or (st == "signed" and not rec.get("btc_funded"))


class TakeMoved(ValueError):
    """A report would move a take's status backwards, which is what a replayed
    one looks like: the signature is valid for ever and the relay serves it to
    anybody who asks for the take."""


class OfferExists(ValueError):
    """That coin is already listed, and the request did not prove it owns the
    listing."""


class ClientCapReached(ValueError):
    """The client asking already holds as many unfunded takes as one client
    may."""


class Unlocated(ValueError):
    """A coin whose transaction the node can place neither in a block nor in
    the mempool. It cannot open anything: a listing made from it would be an
    open offer, or a loan, that the chain does not show exists."""


def _bump(rec, now=None):
    """Stamp a take as changed: when, and one more revision. The revision is
    what a reader that decided on a copy compares to know the take has not
    moved since."""
    rec["updated"] = int(time.time() if now is None else now)
    rec["rev"] = int(rec.get("rev") or 0) + 1


def _status_write(rec, fields):
    """Apply `fields` to a take, remembering where a repayment moved it from,
    so that a repayment a reorg undoes can be put back exactly."""
    want = fields.get("status")
    cur = rec.get("status") or "requested"
    if want == "repaid" and cur != "repaid":
        rec["repaid_from"] = cur
    rec.update(fields)


def _holds_lot(rec, now, take_ttl=1800, signed_ttl=6 * 3600,
               unfunded_signed_ttl=900):
    """Whether a take is still holding one lot of its offer's principal.

    A take that ended without the principal going out holds nothing, and nor
    does a handshake the borrower walked away from: asking for a loan is free
    and anonymous, so an offer that stayed shut because somebody once asked
    about it could be closed by anyone, for nothing. A SIGNED take holds its
    lot only briefly until its pre-vault collateral actually appears on
    Bitcoin, and for the full confirmation window once it has. Everything past
    that point is money in flight and holds its lot until the record is done.
    """
    status = rec.get("status", "pending")
    if status in LOT_FREE:
        return False
    age = int(now) - int(rec.get("created", now))
    if status in UNSIGNED:
        return not (take_ttl and age > take_ttl)
    if status == "signed":
        signed_age = int(now) - int(rec.get("signed_at") or rec.get("created", now))
        ttl = signed_ttl if rec.get("btc_funded") else unfunded_signed_ttl
        return not (ttl and signed_age > ttl)
    return True


def _last_touched(rec):
    """When a record last changed, or 0 when it does not say.

    Every writer here stamps `updated` on a change and `created` on the first
    write. A record carrying neither is not datable, and something undatable is
    not something to delete: it reads as 1970 and would be pruned on sight.
    """
    return int(rec.get("updated") or rec.get("created") or 0)


def new_manage_token():
    """A manage token a command line can carry. `token_urlsafe` draws from an
    alphabet that includes "-", and one in sixty-four tokens began with it --
    which `pignus-cli offer-delist --token <tok>` then read as an option and
    refused with "expected one argument", for a token the book had issued."""
    while True:
        token = secrets.token_urlsafe(24)
        if not token.startswith("-"):
            return token


class Book:
    def __init__(self, path):
        self.path = str(path)
        self.meta = {}
        self._lock = threading.Lock()
        # Bumped by every save, batched or not. A render of the book is a
        # function of this number and of what the poll last learned, and
        # the daemon caches renders by both rather than redoing thousands of
        # records for every tab that asks.
        self.generation = 0
        # Deferred writing is per THREAD: the poll thread batches a whole
        # reconciliation into one write, while an HTTP handler's write still
        # lands before it answers the client.
        self._batch = threading.local()
        self.offers = {}
        self.loans = {}
        self.btc_offers = {}     # cross-chain BTC-collateral offers (lender T+h)
        self.btc_takes = {}      # a borrower's take + the lender's adaptor reply
        # Every 32-byte commitment this book has ever seen, against the take
        # that claimed it. Kept apart from the takes because a take is pruned
        # and a secret is not: reusing one is how two loans come to share a
        # settlement, and either borrower then releases the other's collateral.
        self.btc_commitments = {}
        # Version 2 offers and loans (pignus/vault2.py): kept apart from the
        # version 1 ones, which they share nothing with but the book.
        self.offers_v2 = {}
        self.loans_v2 = {}
        self._load()
        self._sweep_temps()

    # ----------------------------------------------------------- persistence

    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except FileNotFoundError:
            return                      # a fresh book, deliberately empty
        except json.JSONDecodeError as e:
            raise SystemExit(
                f"book {self.path} is not valid JSON ({e}); refusing to start "
                "rather than overwrite it with an empty book. Restore it from "
                "a backup, or move it aside to start empty on purpose.")
        # What the book knows about ITSELF: the last height it reconciled to,
        # so a restart can tell how long it was away. Absent in a book written
        # before it was kept, and that is an ordinary book.
        self.meta = dict(d.get("meta") or {}) if isinstance(d, dict) else {}
        if not isinstance(d, dict) or not all(
                isinstance(d.get(k, {}), dict)
                for k in ("offers", "loans", "btc_offers", "btc_takes",
                          "btc_commitments", "offers_v2", "loans_v2")):
            raise SystemExit(
                f"book {self.path} does not have the shape of a loan book (a "
                "JSON object with offers, loans, btc_offers and btc_takes "
                "objects); refusing to start rather than overwrite it.")
        self.offers = d.get("offers", {})
        self.loans = d.get("loans", {})
        self.btc_offers = d.get("btc_offers", {})
        self.btc_takes = d.get("btc_takes", {})
        self.btc_commitments = d.get("btc_commitments", {})
        self.offers_v2 = d.get("offers_v2", {})
        self.loans_v2 = d.get("loans_v2", {})
        # A book written before this ledger existed still has its takes; read
        # the commitments back out of them so an upgrade does not free every
        # commitment in flight.
        for tid, t in self.btc_takes.items():
            for h in (str((t.get("loan") or {}).get("h_w", "")).lower(),
                      str(t.get("payment_hash", "")).lower()):
                if h:
                    self.btc_commitments.setdefault(h, tid)

    def _sweep_temps(self, older_than=3600):
        """Drop temporary files a killed process left behind. Only old ones: a
        fresh one may belong to a write that is still in flight."""
        dirn = os.path.dirname(os.path.abspath(self.path)) or "."
        cutoff = time.time() - older_than
        try:
            names = os.listdir(dirn)
        except OSError:
            return
        for name in names:
            if not name.startswith(".book-"):
                continue
            p = os.path.join(dirn, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.unlink(p)
            except OSError:
                pass

    @contextmanager
    def batch(self):
        """Group a run of updates into ONE write. The watcher touches every live
        loan and every open offer on each new block; without this, a book of N
        records costs N full rewrites per poll, all under the lock the HTTP
        handlers take too."""
        depth = getattr(self._batch, "depth", 0)
        self._batch.depth = depth + 1
        try:
            yield self
        finally:
            self._batch.depth -= 1
            if self._batch.depth == 0 and getattr(self._batch, "dirty", False):
                self._batch.dirty = False
                with self._lock:
                    self._write()

    def _save(self):
        self.generation += 1
        if getattr(self._batch, "depth", 0):
            self._batch.dirty = True
            return
        self._write()

    def _write(self):
        """Write via a temporary file and rename, so a crash mid-write leaves
        the previous book intact rather than a truncated one.

        The data is fsynced before the rename and the directory after it. The
        rename alone is atomic against a process dying, not against a power cut:
        without the flushes the rename can reach the disk before the bytes it
        renames, and the book comes back empty.
        """
        d = {"meta": self.meta, "offers": self.offers, "loans": self.loans,
             "btc_offers": self.btc_offers, "btc_takes": self.btc_takes,
             "btc_commitments": self.btc_commitments,
             "offers_v2": self.offers_v2, "loans_v2": self.loans_v2,
             "updated": int(time.time())}
        dirn = os.path.dirname(os.path.abspath(self.path)) or "."
        fd, tmp = tempfile.mkstemp(dir=dirn, prefix=".book-")
        try:
            with os.fdopen(fd, "w") as f:
                # Compact. Indenting and sorting a full book costs five times
                # the dump -- a quarter of a second under the lock every read
                # takes, once a poll and once per write -- and nobody reads a
                # ten-megabyte file by eye; `python3 -m json.tool` does.
                json.dump(d, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except Exception:
            os.unlink(tmp)
            raise
        try:
            dfd = os.open(dirn, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            # The book is written; only the durability of the rename is at
            # stake, and a filesystem that will not sync a directory is not a
            # reason to refuse the update.
            pass

    # ---------------------------------------------------------------- offers

    def put_offer(self, offer: dict) -> dict:
        """Record an offer. The terms are validated by CONSTRUCTING them, which
        is the only validation worth doing: a terms document that cannot build a
        vault address is not an offer, whatever else it looks like.

        The id is DERIVED here, from the terms and the coin they rest in, and is
        never read from the request. An id the publisher chooses is an id anyone
        can choose, and publishing under someone else's id would replace their
        record, manage token and all -- which is the one thing the manage token
        exists to prevent. The stored record is built field by field for the
        same reason: `status`, `created` and anything else the body invents are
        not part of an offer, and a book that keeps them serves them back as if
        they were.
        """
        terms = LoanTerms.from_json(offer["terms"])
        # Only FUNDED offers exist: the principal is locked in an offer covenant
        # a borrower takes unilaterally. A "signed" offer -- one a lender must be
        # online to co-sign -- was in an earlier model and is strictly worse
        # (the covenant's whole point is that a funded lender can go offline), so
        # it is refused rather than left as a half-feature.
        if offer.get("kind", "funded") != "funded":
            raise ValueError(
                "only funded offers exist: the principal must already be locked "
                "in an offer covenant a borrower can take unilaterally")
        outpoint = str(offer.get("outpoint") or "").strip()
        if not outpoint:
            raise ValueError(
                "a funded offer must name the outpoint its principal rests in, "
                "or a borrower cannot check it is real without asking us")
        offer_id = hashlib.sha256(
            f"{terms.loan_id()}:{outpoint}".encode()).hexdigest()[:32]
        # A manage token lets whoever published an offer withdraw the LISTING
        # (not the coin -- the coin is the truth and untouched) without a flood
        # of anonymous deletes. The token is returned once, in the clear, to the
        # publisher; the book keeps only its hash, so a leak of the book file
        # does not hand anyone the ability to cancel someone else's listing.
        supplied = offer.get("manage_token")
        # A NEW listing always gets a token this book drew: a publisher-chosen
        # one is a publisher-chosen strength. A supplied token only ever
        # proves a republish of a record that already exists, below.
        token = new_manage_token()
        warnings = list(offer.get("warnings") or [])
        warnings += list(terms.sanity_check())
        rec = {
            "offer_id": offer_id,
            "terms": terms.to_json(),
            "kind": "funded",
            "outpoint": outpoint,
            # The address a loan drawn from this offer will actually live at,
            # which is the SINGLE-LEAF vault: an offer's own script rebuilds
            # exactly that address and refuses anything else. Publishing the
            # four-leaf one -- what these terms compile to when a loan is
            # originated directly -- named a coin no take from this offer would
            # ever create, so a borrower checking the offer against the chain
            # was checking against the wrong address.
            "vault_address": offer_vault_address(terms).hex(),
            "market": terms.market,
            "principal": str(offer.get("principal") or terms.principal),
            "collateral": str(offer.get("collateral")
                              or terms.collateral_amount),
            "expiry_locktime": int(offer.get("expiry_locktime")
                                   or terms.maturity),
            "funded_value": str(offer.get("funded_value") or 0),
            "confirmations": int(offer.get("confirmations") or 0),
            "warnings": warnings,
            "created": int(time.time()),
            "status": "open",
            "manage_hash": hashlib.sha256(token.encode()).hexdigest(),
        }
        with self._lock:
            old = self.offers.get(offer_id)
            # A DELISTED record is off the board and owned by nobody: its
            # publisher gave the listing up, and the coin is the truth, so
            # whoever lists the coin again lists it, with a fresh token. It is
            # exactly what happened when a delist deleted the record, and the
            # only difference now is that the terms survived in between.
            if old is not None and old.get("status") == "delisted":
                old = None
            if old is not None:
                if not self.manage_token_ok(offer_id, supplied):
                    raise OfferExists(
                        "that outpoint is already listed on these terms; "
                        "cancel the listing with its manage token before "
                        "publishing it again")
                # A republish by the publisher: the same coin, so the same
                # listing. Its token and its age survive.
                rec["manage_hash"] = old.get("manage_hash") or rec["manage_hash"]
                rec["created"] = int(old.get("created") or rec["created"])
                rec["taken"] = old.get("taken", 0)
            self.offers[offer_id] = rec
            self._save()
        out = dict(rec)
        out.pop("manage_hash", None)            # never leaves the book
        out["manage_token"] = token             # once, to the publisher only
        return out

    def manage_token_ok(self, offer_id, token) -> bool:
        rec = self.offers.get(offer_id)
        if not rec or not token:
            return False
        want = rec.get("manage_hash", "")
        return bool(want) and hmac.compare_digest(
            want, hashlib.sha256(str(token).encode()).hexdigest())

    def update_offer(self, offer_id, **fields):
        with self._lock:
            rec = self.offers.get(offer_id)
            if rec is None:
                return None
            rec.update(fields)
            rec["updated"] = int(time.time())
            self._save()
            return rec

    def delist_offer(self, offer_id) -> bool:
        """Take a listing off the board without forgetting it.

        The record is the only copy of the terms that can ever spend the coin:
        the offer address is their hash, nothing on chain carries them, and a
        page that published the listing forgot its own copy the moment the
        listing landed. Deleting the record was therefore deleting the lender's
        principal -- withdrawn at expiry through a REFUND leaf that needs the
        terms to build, from a row that no longer existed to offer the button.
        A delisted offer is hidden from every listing, still served by its id,
        and still watched, so the withdraw works exactly as it does for one
        that expired on the board. Publishing the same coin again reopens it.
        """
        with self._lock:
            rec = self.offers.get(offer_id)
            if rec is None:
                return False
            if rec.get("status", "open") == "open":
                rec["status"] = "delisted"
                rec["updated"] = int(time.time())
                self._save()
            return True

    def list_offers(self, market=None, kind=None, status="open"):
        """Open offers by default, as COPIES. `status="all"` includes taken,
        withdrawn and vanished ones, which are history rather than something
        to take."""
        with self._lock:
            out = [dict(o) for o in self.offers.values()]
        if status and status != "all":
            out = [o for o in out if o.get("status", "open") == status]
        if market:
            out = [o for o in out
                   if json.loads(o["terms"])["market"].upper() == market.upper()]
        if kind:
            out = [o for o in out if o.get("kind") == kind]
        return sorted(out, key=lambda o: o.get("created", 0), reverse=True)

    # ----------------------------------------------------------------- loans

    @staticmethod
    def loan_key(terms, txid, vout):
        """A loan is a VAULT COIN, not a terms document: the same borrower
        taking the same offer twice opens two loans at one address, and an
        index keyed on the terms alone would quietly show one of them."""
        return hashlib.sha256(
            f"{terms.loan_id()}:{txid}:{int(vout)}".encode()).hexdigest()

    def put_loan(self, terms_json, txid, vout, state="UNCONFIRMED", **extra):
        terms = LoanTerms.from_json(terms_json)
        key = self.loan_key(terms, txid, vout)
        with self._lock:
            rec = self.loans.get(key) or {
                "loan_id": key, "terms_id": terms.loan_id(),
                # CANONICAL, not verbatim. `from_json` accepts spellings the
                # page's BigInt does not -- "1_000", other digit scripts --
                # and a stored string the page cannot parse took the whole
                # loans panel down for every visitor.
                "terms": terms.to_json(), "txid": txid, "vout": int(vout),
                "state": state, "market": terms.market,
                "created": int(time.time())}
            rec.update(extra)
            rec["updated"] = int(time.time())
            self.loans[key] = rec
            self._save()
        return rec

    def update_loan(self, loan_id, **fields):
        with self._lock:
            rec = self.loans.get(loan_id)
            if rec is None:
                return None
            rec.update(fields)
            rec["updated"] = int(time.time())
            self._save()
            return rec

    def open_loans(self, closed_names):
        """How many loans are not in a closed state, counted UNDER THE LOCK.

        Iterating `self.loans` directly races the poll thread, which rebuilds
        entries as it reconciles: a dict that changes size mid-iteration raises
        RuntimeError, and the caller here is the admission check on
        `POST /v1/loans` -- so a book at its busiest would answer a lender
        registering a loan with a 500 instead of a yes or a no.
        """
        with self._lock:
            rows = list(self.loans.values())
        return sum(1 for r in rows if r.get("state") not in closed_names)

    def list_loans(self, state=None, market=None):
        with self._lock:
            out = list(self.loans.values())
        if state:
            out = [x for x in out if x.get("state") == state]
        if market:
            out = [x for x in out if x.get("market", "").upper() == market.upper()]
        return sorted(out, key=lambda x: x.get("updated", 0), reverse=True)

    # ------------------------------------------------------------ version 2
    #
    # A version 2 offer or loan is a LINE of coins: the coin that funded or
    # opened it, then each successor a spend made, each step with the
    # transaction behind it and where that transaction is. The watcher
    # (pignus/watcher2.py) moves along it and back; these methods only keep it.

    def v2_items(self, kind):
        """[(id, copy)] of `offers` or `loans`, copied under the lock so the
        caller can change them freely and put them back with put_v2."""
        import copy
        table = self.offers_v2 if kind == "offers" else self.loans_v2
        with self._lock:
            return [(k, copy.deepcopy(v)) for k, v in table.items()]

    def put_v2(self, kind, key, rec):
        table = self.offers_v2 if kind == "offers" else self.loans_v2
        with self._lock:
            table[key] = rec
            self._save()

    def get_v2(self, kind, key):
        import copy
        table = self.offers_v2 if kind == "offers" else self.loans_v2
        with self._lock:
            rec = table.get(key)
            return copy.deepcopy(rec) if rec is not None else None

    def list_v2(self, kind, state=None, market=None):
        import copy
        table = self.offers_v2 if kind == "offers" else self.loans_v2
        with self._lock:
            out = [copy.deepcopy(v) for v in table.values()]
        key = "status" if kind == "offers" else "state"
        if state and state != "all":
            out = [r for r in out if r.get(key) == state]
        if market:
            out = [r for r in out if str(r.get("market", "")).upper() == market.upper()]
        return sorted(out, key=lambda r: r.get("created", 0), reverse=True)

    def put_offer_v2(self, offer, coin, where):
        """A funded version 2 offer, at the coin that funds it. The id is the
        offer's own (its script); the record starts its line at that coin."""
        if (where or {}).get("in") not in ("block", "mempool"):
            raise Unlocated("the node places that coin's transaction neither in "
                            "a block nor in the mempool; try again once it does")
        oid = offer.offer_id()
        opening = {"txid": coin.txid, "vout": int(coin.vout), "amount": int(coin.amount),
                   "spk": coin.spk, "event": "fund", "where": dict(where)}
        rec = {"offer_id": oid, "offer": offer.to_json(), "market": offer.terms.market,
               "spk": offer.script_pubkey(), "status": "open", "taken": 0,
               "opening": dict(opening),
               "coin": {"txid": coin.txid, "vout": coin.vout, "amount": coin.amount, "confirmed":
                        where.get("in") == "block"},
               "line": [opening],
               "created": int(time.time())}
        with self._lock:
            old = self.offers_v2.get(oid)
            if old is not None and any(st["txid"] == coin.txid and st.get("vout") == coin.vout
                                       for st in old.get("line", [])):
                return old
            if old is not None and old.get("status") == "open":
                raise OfferExists("this offer is already listed at another coin; it rests at "
                                  f"{old['coin']['txid']}:{old['coin']['vout']}")
            self.offers_v2[oid] = rec
            self._save()
        return rec

    def v2_loan_for_coin(self, terms, txid, vout):
        """An already-tracked version 2 loan carrying `txid:vout`, if any."""
        from . import vault2 as V2
        key = V2.loan_key(V2.V2Terms.from_json(dict(terms.__dict__, borrower_spk="")),
                          txid, vout)
        with self._lock:
            rec = self.loans_v2.get(key)
            if rec is not None:
                return dict(rec)
            for r in self.loans_v2.values():
                if any(st.get("txid") == txid and int(st.get("vout", -1)) == int(vout)
                       for st in r.get("line", [])) and \
                        V2.V2Terms.from_json(r["terms"]).borrower_hash == terms.borrower_hash:
                    return dict(r)
        return None

    def open_v2_loan(self, o, borrower_spk=""):
        """A loan opened at a vault coin: from a take the watcher read off the
        chain, or registered by its borrower, who alone can name the payout
        script a close pays (the chain shows only its hash)."""
        from . import vault2 as V2
        if (o.get("where") or {}).get("in") not in ("block", "mempool"):
            raise Unlocated("the node places that vault coin's transaction "
                            "neither in a block nor in the mempool; try again "
                            "once it does")
        terms = o["terms"].with_borrower(borrower_spk, o.get("borrower_hash", ""))
        key = V2.loan_key(V2.V2Terms.from_json(dict(terms.__dict__, borrower_spk="")),
                          o["txid"], o["vout"])
        step = {"txid": o["txid"], "vout": int(o["vout"]), "amount": int(o["amount"]), "asset": o["asset"],
                "spk": o["spk"], "debt": int(o["debt"]), "last_time": int(o["last_time"]),
                "event": "open", "where": o["where"]}
        with self._lock:
            rec = self.loans_v2.get(key)
            if rec is None:
                # A loan registered at a later coin of a line the watcher
                # already follows is that loan, not another.
                for r in self.loans_v2.values():
                    if any(st.get("txid") == step["txid"] and st.get("vout") == step["vout"]
                           for st in r.get("line", [])) and \
                            V2.V2Terms.from_json(r["terms"]).borrower_hash == terms.borrower_hash:
                        rec = r
                        break
            if rec is not None:
                if borrower_spk and not V2.V2Terms.from_json(rec["terms"]).borrower_spk:
                    rec["terms"] = terms.to_json()
                    self._save()
                return dict(rec)
            if rec is None:
                rec = {"loan_id": key, "terms": terms.to_json(), "market": terms.market,
                       "offer_id": o.get("offer_id"), "state": "UNCONFIRMED", "opening": dict(step),
                       "line": [step], "debt": step["debt"], "last_time": step["last_time"],
                       "collateral": step["amount"], "txid": step["txid"], "vout": step["vout"],
                       "created": int(time.time())}
                self.loans_v2[key] = rec
            self._save()
            return dict(rec)

    # ------------------------------------------------------- BTC collateral

    def put_btc_offer(self, rec):
        """Record a lender's cross-chain offer.

        The id is derived from the offer's own terms by the caller, so
        republishing the same offer is idempotent rather than a second listing
        of the same money, and a republish never resets what has been taken.
        """
        rec["btc_offer_id"] = rec.get("btc_offer_id") or secrets.token_hex(12)
        rec["created"] = rec.get("created") or int(time.time())
        rec["status"] = rec.get("status") or "open"
        rec["lots"] = int(rec.get("lots") or 1)
        with self._lock:
            old = self.btc_offers.get(rec["btc_offer_id"])
            if old is not None:
                rec["created"] = int(old.get("created") or rec["created"])
                rec["lots_taken"] = int(old.get("lots_taken") or 0)
                if old.get("status") == "withdrawn":
                    rec["status"] = "withdrawn"
            rec.setdefault("lots_taken", 0)
            self.btc_offers[rec["btc_offer_id"]] = rec
            self._save()
        return rec

    def update_btc_offer(self, btc_offer_id, **fields):
        with self._lock:
            rec = self.btc_offers.get(btc_offer_id)
            if rec is None:
                return None
            rec.update(fields)
            rec["updated"] = int(time.time())
            self._save()
            return rec

    def btc_offer_lots_left(self, btc_offer_id, take_ttl=1800,
                            signed_ttl=6 * 3600, unfunded_signed_ttl=900):
        """How many loans of this offer are still on the table.

        A take the lender never signed expires, because a borrower who walks
        away after asking must not hold a lender's offer shut for ever; one
        that WAS signed keeps its lot much longer once funded on Bitcoin.
        `_holds_lot` is where that is decided.

        `lots_taken` counts the takes this book no longer keeps: forgetting an
        old record must not hand a lender's principal back out a second time,
        so a pruned take's lot is credited to the offer as it goes.
        """
        with self._lock:
            return self._lots_left(btc_offer_id, take_ttl, signed_ttl,
                                   unfunded_signed_ttl)

    def btc_lots_left_all(self, take_ttl=1800, signed_ttl=6 * 3600,
                          unfunded_signed_ttl=900):
        """`btc_offer_lots_left` for every offer at once: one pass over the
        takes, not one per offer. The listing every open tab polls asked per
        offer, and takes are only ever pruned a month after they finish, so
        that was offers times takes under the lock on every poll."""
        now = int(time.time())
        with self._lock:
            held = {}
            for t in self.btc_takes.values():
                if _holds_lot(t, now, take_ttl, signed_ttl, unfunded_signed_ttl):
                    oid = t.get("btc_offer_id")
                    held[oid] = held.get(oid, 0) + 1
            return {oid: max(0, int(rec.get("lots") or 1)
                             - int(rec.get("lots_taken") or 0)
                             - held.get(oid, 0))
                    for oid, rec in self.btc_offers.items()}

    def _lots_left(self, btc_offer_id, take_ttl=1800, signed_ttl=6 * 3600,
                   unfunded_signed_ttl=900, except_take=None):
        """`btc_offer_lots_left` without the lock, for callers that hold it.

        The scan and the write that follows it have to be one step. Two takes
        arriving together on a threaded server could otherwise both read the
        last lot as free, and a lender who offered one loan would owe two.
        """
        rec = self.btc_offers.get(btc_offer_id)
        if rec is None:
            return 0
        now = int(time.time())
        held = sum(1 for tid, t in self.btc_takes.items()
                   if tid != except_take
                   and t.get("btc_offer_id") == btc_offer_id
                   and _holds_lot(t, now, take_ttl, signed_ttl,
                                  unfunded_signed_ttl))
        return max(0, int(rec.get("lots") or 1)
                   - int(rec.get("lots_taken") or 0) - held)

    def list_btc_offers(self, status="open"):
        """The offers, as COPIES.

        The stored records themselves used to come back, so a caller that
        added a computed field -- `lots_left`, say -- wrote it into the book,
        and the next save persisted a number true only for the instant it was
        computed. A view is a view.
        """
        with self._lock:
            out = [dict(o) for o in self.btc_offers.values()]
        if status and status != "all":
            out = [o for o in out if o.get("status", "open") == status]
        return sorted(out, key=lambda o: o.get("created", 0), reverse=True)

    def btc_take_by_funding(self, txid, vout):
        """The take that already named this outpoint, if any. One coin funds one
        loan: letting two takes name it would have a lender sign two releases
        for collateral that can only settle one."""
        with self._lock:
            return self._take_by_funding(txid, vout)

    def _take_by_funding(self, txid, vout):
        for t in self.btc_takes.values():
            if (t.get("prevault_txid") == txid
                    and int(t.get("prevault_vout", -1)) == int(vout)):
                return t
        return None

    def loan(self, loan_id):
        """One loan, as a COPY taken under the lock.

        `dict(rec)` outside it is not safe either: copying a dict another
        thread is writing raises "dictionary changed size during iteration",
        and a routine page load then answers 500.
        """
        with self._lock:
            rec = self.loans.get(loan_id)
            return dict(rec) if rec is not None else None

    def offer(self, offer_id):
        """One offer, as a copy, for the same reason."""
        with self._lock:
            rec = self.offers.get(offer_id)
            return dict(rec) if rec is not None else None

    def btc_take(self, take_id):
        """One take, as a COPY. Handing out the stored record lets a caller
        serialise a dict another thread is writing to, which raises mid-answer
        on a threaded server."""
        with self._lock:
            rec = self.btc_takes.get(take_id)
            return dict(rec) if rec is not None else None

    def btc_offer(self, offer_id):
        """One cross-chain offer, as a copy, for the same reason."""
        with self._lock:
            rec = self.btc_offers.get(offer_id)
            return dict(rec) if rec is not None else None

    def btc_hash_in_use(self, digest, except_take=None):
        """Is this 32-byte commitment already spoken for by another loan?

        Kept as its own ledger rather than scanned out of the takes, because a
        take is eventually forgotten and a secret is not: a commitment that
        became reusable when its record aged out is a commitment two loans can
        share, and either borrower's settlement then releases the other's
        collateral. The ledger holds one hex string per loan and is never
        pruned, which is the point of it.
        """
        digest = str(digest or "").lower()
        if not digest:
            return None
        with self._lock:
            who = self.btc_commitments.get(digest)
        return None if (who is None or who == except_take) else who

    def claim_btc_hash(self, digest, take_id):
        """Record a commitment as this take's. Returns False if another loan
        has it."""
        digest = str(digest or "").lower()
        if not digest:
            return False
        with self._lock:
            who = self.btc_commitments.get(digest)
            if who is not None and who != take_id:
                return False
            self.btc_commitments[digest] = take_id
            self._save()
            return True

    def client_tag(self, key):
        """What a take records about the client that opened it: a keyed hash
        of its address under a secret this book drew for itself, so the count
        of a client's unfunded takes survives a restart without the book file
        carrying anybody's address -- or a hash of one that could be reversed
        by trying every address there is."""
        if key is None:
            return None
        with self._lock:
            salt = self.meta.get("client_salt")
            if not salt:
                salt = self.meta["client_salt"] = secrets.token_hex(16)
                self._save()
        return hmac.new(bytes.fromhex(salt), str(key).encode(),
                        hashlib.sha256).hexdigest()[:32]

    def _client_unfunded(self, tag, now, take_ttl, signed_ttl,
                         unfunded_signed_ttl, except_take=None):
        return [t["take_id"] for t in self.btc_takes.values()
                if t.get("client_tag") == tag and t.get("take_id") != except_take
                and _unfunded(t)
                and _holds_lot(t, now, take_ttl, signed_ttl,
                               unfunded_signed_ttl)]

    def client_unfunded_takes(self, tag, take_ttl=1800, signed_ttl=6 * 3600,
                              unfunded_signed_ttl=900, now=None):
        """The ids of the takes `tag`'s client holds that still hold a lot
        with no Bitcoin funding behind them, counted from the book itself."""
        if tag is None:
            return []
        now = int(time.time() if now is None else now)
        with self._lock:
            return self._client_unfunded(tag, now, take_ttl, signed_ttl,
                                         unfunded_signed_ttl)

    def put_btc_take(self, rec, lots_of=None, take_ttl=1800,
                     signed_ttl=6 * 3600, unfunded_signed_ttl=900,
                     client_tag=None, client_cap=None):
        """Record a new take, optionally claiming one lot of an offer.

        `lots_of` makes the last-lot check and the insert ONE step. Read
        separately they are a race two borrowers can win at once, and the
        thing they would win is a second loan from a lender who offered one.
        `client_cap` does the same for the client opening it (`client_tag`,
        from `client_tag()`): its unfunded takes are counted and this one
        recorded under one lock, and the tag is kept on the take, so neither a
        burst of requests nor a restart lets one client past the cap.
        Raises ValueError when no lot is left, or when the commitment or the
        funding outpoint is another loan's, and ClientCapReached when the
        client already holds `client_cap` unfunded takes.
        """
        rec["take_id"] = rec.get("take_id") or secrets.token_hex(12)
        rec["created"] = rec.get("created") or int(time.time())
        rec["status"] = rec.get("status") or "pending"
        rec["rev"] = 1
        h_w = str((rec.get("loan") or {}).get("h_w", "")).lower()
        with self._lock:
            if client_tag is not None and client_cap is not None:
                held = self._client_unfunded(
                    client_tag, int(time.time()), take_ttl, signed_ttl,
                    unfunded_signed_ttl, except_take=rec["take_id"])
                if len(held) >= int(client_cap):
                    raise ClientCapReached(
                        f"you already have {len(held)} cross-chain takes "
                        "waiting for their Bitcoin funding to appear; "
                        "broadcast those or wait for them to expire before "
                        "opening more")
            if client_tag is not None:
                rec["client_tag"] = client_tag
            if lots_of is not None and self._lots_left(
                    lots_of, take_ttl, signed_ttl, unfunded_signed_ttl) < 1:
                raise ValueError("every lot of that offer is taken")
            txid = rec.get("prevault_txid")
            if txid:
                clash = self._take_by_funding(txid,
                                              rec.get("prevault_vout", 0))
                if clash is not None:
                    raise ValueError(
                        f"that outpoint already funds take {clash['take_id']}; "
                        "one coin funds one loan")
            if h_w:
                who = self.btc_commitments.get(h_w)
                if who is not None and who != rec["take_id"]:
                    raise ValueError(
                        f"that origination commitment is already in use by "
                        f"take {who}. Draw a fresh one: two loans sharing a "
                        "secret are one loan either party can settle twice")
                self.btc_commitments[h_w] = rec["take_id"]
            self.btc_takes[rec["take_id"]] = rec
            self._save()
        return rec

    def accept_btc_presig(self, take_id, upgrade_presig, take_ttl=1800,
                          signed_ttl=6 * 3600, unfunded_signed_ttl=900,
                          now=None):
        """Record a borrower's advance signature on a `reserved` take, under
        one lock, refusing an expired reservation or an offer with no free lot
        left for this take."""
        now = int(time.time() if now is None else now)
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None:
                return None
            status = rec.get("status") or "requested"
            if status == "pending":
                if rec.get("upgrade_presig") != upgrade_presig:
                    raise TakeMoved("this take already holds a different advance signature")
            elif status != "reserved":
                raise TakeMoved(f"take {take_id} is {status!r}, not awaiting an advance signature")
            age = now - int(rec.get("created", now))
            if take_ttl and age > take_ttl:
                if status in UNSIGNED:
                    rec["status"] = "expired"
                    _bump(rec, now)
                    self._save()
                raise TakeMoved("this take's reservation has expired; open a fresh take")
            oid = rec.get("btc_offer_id")
            offer = self.btc_offers.get(oid) if oid else None
            if offer is not None:
                if offer.get("status", "open") != "open":
                    raise TakeMoved("that offer is closed")
                if self._lots_left(oid, take_ttl, signed_ttl,
                                   unfunded_signed_ttl, except_take=take_id) < 1:
                    raise TakeMoved("every lot of that offer is already taken")
            rec["upgrade_presig"] = upgrade_presig
            rec["status"] = "pending"
            rec["presig_at"] = now
            _bump(rec, now)
            self._save()
            return dict(rec)

    def accept_btc_adaptor(self, take_id, take_ttl=1800, signed_ttl=6 * 3600,
                           unfunded_signed_ttl=900, now=None, **fields):
        """Record the lender's release signature atomically, verifying that a
        pending take has not lost its lot to another borrower while idle."""
        now = int(time.time() if now is None else now)
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None:
                return None
            cur = rec.get("status") or "requested"
            if cur in self.TAKE_TERMINAL:
                raise TakeMoved(f"this take is {cur}, which is where it ends; it cannot become signed")
            if cur == "pending":
                oid = rec.get("btc_offer_id")
                offer = self.btc_offers.get(oid) if oid else None
                if offer is not None:
                    if offer.get("status", "open") != "open":
                        raise TakeMoved("that offer is closed")
                    if self._lots_left(oid, take_ttl, signed_ttl,
                                       unfunded_signed_ttl, except_take=take_id) < 1:
                        raise TakeMoved("every lot of that offer is already taken")
            a, b = self._rank(cur), self._rank("signed")
            if a is not None and b is not None and b < a:
                fields = {k: v for k, v in fields.items() if k != "status"}
            else:
                fields["status"] = "signed"
                rec.setdefault("signed_at", now)
            rec.update(fields)
            _bump(rec, now)
            self._save()
            return dict(rec)

    # A take's status only ever moves FORWARD. Every report that sets one is a
    # signature over `{take_id, fields}` with no nonce and no expiry, so it is
    # valid for ever -- and the relay serves those signatures to anybody who
    # asks for the take. Without a ratchet, anyone could copy a lender's own
    # `hash_auth` off `/v1/btc/takes` and post it back: the signature verifies,
    # the hash is unchanged so the duplicate guard passes, and a LIVE take is
    # rewritten to `reserved`. `_holds_lot` reads `reserved` as one of the
    # steps before a lender has committed, so an offer whose only lot is
    # already lent would advertise that lot as free, and a second borrower
    # would take a loan the responder has no offer left to fund.
    #
    # Ranking them costs nothing on the happy path, where every report is the
    # first of its kind to arrive.
    TAKE_ORDER = ("requested", "reserved", "pending", "signed", "disbursed",
                  "live", "repaid", "claimed")
    # These end a take from wherever it was: a borrower walking away, a
    # principal taken back, a pre-vault aborted. Reachable from any rank, and
    # nothing moves afterwards.
    TAKE_TERMINAL = frozenset(("refunded", "aborted", "expired"))

    def forward_only(self, take_id, fields):
        """The same fields, with a BACKWARDS status dropped.

        A report carries a fact and a step. The fact is always worth writing --
        a `disbursed` report re-sent after the loan went live still records
        where the principal went, and a lender whose first attempt the relay
        refused has no other way to get it in. The step is only worth taking
        when it moves forward, which is what stops a copied report rewriting a
        live loan back to one whose lot the offer counts as free.

        So: keep everything, and drop the status when it would go back.
        """
        want = fields.get("status")
        if want is None:
            return fields
        with self._lock:
            rec = self.btc_takes.get(take_id)
            now = (rec or {}).get("status") or "requested"
        # Moving TO a terminal status is an ordinary forward step, so it goes
        # through and `update_btc_take` decides. Moving AWAY from one never
        # can -- and that is exactly the case where dropping only the status
        # matters most. A take that ended as `refunded` still has facts worth
        # writing: the outpoint a principal went to, and the lender's signature
        # over it, which is the only thing a borrower can check that report
        # against. Passing the status through here made the whole write fail
        # with a 409, so the fact was lost and the lender's responder, which
        # records a report only on a 200, re-sent it on every pass for ever.
        if now in self.TAKE_TERMINAL and want != now:
            return {k: v for k, v in fields.items() if k != "status"}
        if want in self.TAKE_TERMINAL:
            return fields                   # the ratchet in update_btc_take decides
        a, b = self._rank(now), self._rank(want)
        if a is not None and b is not None and b < a:
            return {k: v for k, v in fields.items() if k != "status"}
        return fields

    def _rank(self, status):
        try:
            return self.TAKE_ORDER.index(status)
        except ValueError:
            return None                 # terminal, or a name from the future

    def update_btc_take(self, take_id, **fields):
        """Write fields onto a take. A status may only go forward.

        Returns the record, or None when there is no such take. Raises
        ValueError when the status offered is one this take has already passed
        -- which is what a replayed report looks like.
        """
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None:
                return None
            want = fields.get("status")
            if want is not None:
                now = rec.get("status") or "requested"
                if now in self.TAKE_TERMINAL and want != now:
                    raise TakeMoved(
                        f"this take is {now}, which is where it ends; it "
                        f"cannot become {want}")
                if want not in self.TAKE_TERMINAL:
                    a, b = self._rank(now), self._rank(want)
                    # STRICTLY backwards. A step may be reported twice with
                    # more in it than the first time, and one of them is the
                    # step everything depends on: `claim_pass` reports
                    # `claimed` the moment the claim is broadcast, with an
                    # empty secret, and `publish_pass` reports `claimed` again
                    # once it is buried, WITH the secret that releases the
                    # borrower's collateral. Refusing the second as a replay
                    # strands that collateral -- which is the exact failure the
                    # ratchet was added alongside a fix for.
                    #
                    # Re-reporting the same step is therefore allowed, and it
                    # is safe: every handler verifies the reporter's signature
                    # over the fields, and the fields themselves are guarded
                    # where it matters (a secret is checked against the loan's
                    # own hash, and never overwritten with an empty one).
                    if a is not None and b is not None and b < a:
                        raise TakeMoved(
                            f"this take is already {now}; a report that would "
                            f"move it back to {want} is one that has already "
                            f"been applied")
            _status_write(rec, fields)
            _bump(rec)
            self._save()
            return rec

    def update_btc_take_if(self, take_id, status, **fields):
        """Write `fields` onto a take only while it is still at `status`.

        For the writes a WATCHER makes from what it read a moment ago: the
        take may have moved on since -- a lender reporting the principal
        paid, a loan going live -- and a write decided on the older status
        must not land on the newer one. Returns the record, or None when the
        take is gone or has moved.
        """
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None or (rec.get("status") or "requested") != status:
                return None
            rec.update(fields)
            _bump(rec)
            self._save()
            return dict(rec)

    def expire_unfunded_signed(self, take_id, ttl, now=None):
        """Expire a `signed` take whose Bitcoin funding never appeared, in one
        step under the lock: only while it is still `signed`, still not seen
        funded, and more than `ttl` seconds past its signing. `expired` is
        terminal and reachable from any status, so a check made outside the
        lock could end a take that had gone live in the meantime. Returns
        True when it expired the take."""
        now = int(time.time() if now is None else now)
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None or rec.get("status") != "signed" \
                    or rec.get("btc_funded"):
                return False
            signed_age = now - int(rec.get("signed_at")
                                   or rec.get("created", now))
            if not ttl or signed_age <= int(ttl):
                return False
            rec["status"] = "expired"
            rec["expired_at"] = now
            _bump(rec, now)
            self._save()
            return True

    def apply_repay_scan(self, take_id, rev, fields=None, checked_at=None,
                         coverage=None, reorg=False):
        """Record what a repayment scan found -- ONLY while the take is still
        exactly the one the scan looked at.

        The scanner reads a take, asks the node about it, and decides. While it
        asks, a borrower's signed report may have recorded a repayment, or a
        lender's a claim; a decision made on the older copy ("nothing found,
        clear the hint") written over that would erase it. So every write here
        is compare-and-set on the take's revision `rev`, which every other
        write bumps: a take that moved is left alone, and returns None, for the
        next pass to look at as it now is.

        `checked_at` is stamped beside the fields, in the same record and the
        same write, so a reader is never handed one take's state with another
        state's freshness. `coverage` is the scan watermark (see pignusd's
        repayment scanner); like `checked_at` it is bookkeeping and does not
        bump the revision.

        A status here only moves forward, except with `reorg`: a take marked
        `repaid` whose repayment the chain no longer has -- not unspent, not
        claimed, not in the mempool -- goes back to the status it was repaid
        from, and its repayment fields are cleared. That is the one backward
        step there is, and only the scanner, having looked, takes it.
        """
        with self._lock:
            rec = self.btc_takes.get(take_id)
            if rec is None or int(rec.get("rev") or 0) != int(rev):
                return None
            fields = dict(fields or {})
            if reorg:
                if (rec.get("status") or "") != "repaid":
                    return None
                back = rec.get("repaid_from") or "live"
                if back not in ("disbursed", "live"):
                    back = "live"
                rec["repay_reorged"] = {
                    "txid": rec.get("repay_txid") or rec.get("repaid_txid"),
                    "vout": int(rec.get("repay_vout") or 0),
                    "at": int(time.time())}
                fields.update(status=back, repay_txid="", repay_vout=0,
                              repaid_txid="")
                rec.pop("repaid_from", None)
                rec.update(fields)
                _bump(rec)
            elif fields:
                want = fields.get("status")
                cur = rec.get("status") or "requested"
                if want is not None:
                    a, b = self._rank(cur), self._rank(want)
                    if cur in self.TAKE_TERMINAL or (
                            a is not None and b is not None and b < a):
                        fields.pop("status")
                if any(rec.get(k) != v for k, v in fields.items()):
                    _status_write(rec, fields)
                    _bump(rec)
            if coverage is not None:
                rec["repay_scan"] = dict(coverage)
            if checked_at is not None:
                rec["repay_checked_at"] = checked_at
            self._save()
            return dict(rec)

    def list_btc_takes(self, offer_id=None, status=None):
        """The takes, as COPIES: a caller that annotates a view must not be
        annotating the book."""
        with self._lock:
            out = [dict(t) for t in self.btc_takes.values()]
        if offer_id:
            out = [t for t in out if t.get("btc_offer_id") == offer_id]
        if status:
            out = [t for t in out if t.get("status") == status]
        return sorted(out, key=lambda t: t.get("created", 0), reverse=True)

    # --------------------------------------------------------------- pruning

    def prune(self, max_age):
        """Forget records that have been finished for `max_age` seconds.

        The chain is the record and this file is an index of it, so nothing is
        lost here that cannot be read back off the chain. What an index costs
        is work on every read: each list is rendered end to end for every open
        page and every liquidator poll, and a record nothing can happen to any
        more pays that for ever.

        So only the finished go, and only long after the fact -- a borrower
        reading back how their loan ended does it in the days afterwards, not
        the months. An open offer, a live or unconfirmed vault, and a take with
        money in flight are kept at any age, and so is anything the book cannot
        date. A `claimed` take whose `secret_t` is not recorded yet is money in
        flight too -- the borrower's collateral waits on that secret -- and is
        kept until it is. `max_age` of zero or less prunes nothing.

        `btc_commitments` is NEVER pruned, deliberately: a take is forgotten and
        a secret is not, and a commitment that became reusable would be one two
        loans could share. It is one hex string per loan.

        Returns {"offers": [...], "loans": [...], "btc_takes": [...],
        "btc_offers": [...]}: the ids dropped, so a caller that was watching
        those records can stop.
        """
        out = {"offers": [], "loans": [], "btc_takes": [], "btc_offers": []}
        if int(max_age) <= 0:
            return out
        now = int(time.time())
        cutoff = now - int(max_age)
        with self._lock:
            for oid, rec in list(self.offers.items()):
                ts = _last_touched(rec)
                if rec.get("status", "open") in DEAD_OFFERS \
                        and ts and ts < cutoff:
                    del self.offers[oid]
                    out["offers"].append(oid)
            for lid, rec in list(self.loans.items()):
                ts = _last_touched(rec)
                if rec.get("state") in CLOSED_STATES and ts and ts < cutoff:
                    del self.loans[lid]
                    out["loans"].append(lid)
            for tid, rec in list(self.btc_takes.items()):
                ts = _last_touched(rec)
                if rec.get("status", "pending") not in FINISHED_TAKES \
                        or _awaiting_secret(rec) or not ts or ts >= cutoff:
                    continue
                # The lot goes with it. A take that is still holding one of a
                # lender's lots must keep holding it once the record is gone,
                # or pruning would re-advertise principal that was paid out.
                # A handshake nobody finished is holding nothing by now, and is
                # credited nothing.
                offer = self.btc_offers.get(rec.get("btc_offer_id"))
                if offer is not None and _holds_lot(rec, now):
                    offer["lots_taken"] = int(offer.get("lots_taken") or 0) + 1
                del self.btc_takes[tid]
                out["btc_takes"].append(tid)
            # Cross-chain offers, which nothing pruned at all. They are
            # published with a signature and no chain state, so they cost their
            # publisher nothing and this book keeps every one for ever --
            # re-serialised, sorted and fsynced on every write. Withdrawn ones
            # go the way the others do. A take of a pruned offer keeps its lot
            # accounting because the take goes first, above.
            for oid, rec in list(self.btc_offers.items()):
                ts = _last_touched(rec)
                if rec.get("status", "open") not in DEAD_OFFERS \
                        or not ts or ts >= cutoff:
                    continue
                if any(t.get("btc_offer_id") == oid
                       for t in self.btc_takes.values()):
                    continue            # a take still points at it
                del self.btc_offers[oid]
                out["btc_offers"].append(oid)
            if any(out.values()):
                self._save()
        return out

    def stamp_at_risk(self, price_for, now=None):
        """Record WHEN each live loan became liquidatable, and clear it when it
        stops being.

        `liquidatable` is computed on every read and was never remembered, so
        the platform could say a loan is liquidatable and never for how long.
        With no liquidator guaranteed to be running, "liquidatable for three
        hours and nobody has" is a different fact from "just crossed", for the
        lender who has to decide whether to act themselves and for anybody
        watching the book. Stamped only on the transition, so the clock is
        the crossing's and not the poll's.
        """
        now = int(now or time.time())
        with self._lock:
            records = [(k, dict(v)) for k, v in self.loans.items()]
        # ONE write for the sweep. A price crossing a strike moves every loan
        # on that market at once, and each `update_loan` outside a batch is a
        # full rewrite of the book with an fsync, under the lock every read
        # takes: thousands of loans meant minutes of stalled reads and
        # gigabytes written for one oracle round.
        with self.batch():
            for loan_id, rec in records:
                if rec.get("state") != "LIVE":
                    if rec.get("liquidatable_since"):
                        self.update_loan(loan_id, liquidatable_since=None)
                    continue
                try:
                    t = LoanTerms.from_json(rec["terms"])
                except (ValueError, TypeError):
                    continue
                price = price_for(t)
                if price is None:
                    continue            # no price is no verdict, either way
                liq = t.is_liquidatable(price)
                was = rec.get("liquidatable_since")
                if liq and not was:
                    self.update_loan(loan_id, liquidatable_since=now)
                elif not liq and was:
                    self.update_loan(loan_id, liquidatable_since=None)

    def stats(self, prices=None, price_for=None):
        """A summary a page can render. Health figures need prices, and are
        simply omitted for markets with none rather than shown as zero -- a
        health of 0 reads as 'about to be liquidated', which would be a lie.

        `price_for(terms)` prices ONE loan by the keys baked into its own
        vault, which is what every other view here uses. A market-wide price
        from whichever oracle the book currently calls primary is a number a
        loan built on a rotated key, or on a threshold set, cannot be judged
        by: it says a loan is at risk when its own oracle says otherwise. The
        `prices` mapping is the fallback for a caller with nothing better.
        """
        prices = prices or {}
        by_state, at_risk, total_debt = {}, [], {}
        unreadable = 0
        with self._lock:
            records = list(self.loans.values())
        for rec in records:
            by_state[rec["state"]] = by_state.get(rec["state"], 0) + 1
            if rec["state"] != "LIVE":
                continue
            try:
                t = LoanTerms.from_json(rec["terms"])
            except (ValueError, TypeError):
                # One unreadable record must not take the whole summary down.
                # `/v1/loans` already skips them; this used to raise, so a
                # single bad record turned every stats read into a 500.
                unreadable += 1
                continue
            total_debt[t.debt_asset] = total_debt.get(t.debt_asset, 0) + t.debt
            price = price_for(t) if price_for else prices.get(t.market)
            if price is not None and t.health(price) < 1.15:
                at_risk.append({"loan_id": rec["loan_id"], "market": t.market,
                                "health": round(t.health(price), 4),
                                "liquidatable": t.is_liquidatable(price),
                                "liquidatable_since":
                                    rec.get("liquidatable_since")})
        # OPEN offers, the same count `/healthz` reports. Counting every offer
        # ever recorded made the two disagree for no reason a reader could see.
        # UNDER THE LOCK. Iterating `self.offers` while the poll thread
        # publishes, cancels or prunes one raises "dictionary changed size
        # during iteration" -- so `/v1/stats` answers 500 exactly when a book
        # is busiest, which is when somebody is most likely to be reading it.
        with self._lock:
            statuses = [o.get("status", "open") for o in self.offers.values()]
        open_offers = sum(1 for st in statuses if st == "open")
        return {"loans_by_state": by_state, "offers": open_offers,
                "offers_all": len(statuses),
                "unreadable": unreadable,
                # Decimal strings, like every other amount this book serves:
                # a total debt is exactly the figure that grows past what a
                # JSON number holds, and it is one a lender reads.
                "live_debt_by_asset": {a: str(v) for a, v in total_debt.items()},
                "at_risk": sorted(at_risk, key=lambda r: r["health"])}
