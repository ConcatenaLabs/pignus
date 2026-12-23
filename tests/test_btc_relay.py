#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""The cross-chain relay, end to end, with no chain at all.

Origination is pure message-passing and adaptor crypto until the moment money
moves, so all of it can be proven against pignusd alone -- which is the point of
proving it here: these are the checks that decide whether a lender's own
responder can be made to pay out a stranger's offer.

  PASS   a lender publishes an offer signed by the key it names
  REJECT an offer that is unsigned, or signed by somebody else
  REJECT a take whose reclaim sighash is not the loan's
  REJECT a take whose advance signature does not move that collateral
  REJECT a second take of the same funding outpoint
  REJECT a take beyond the lots the offer put on the table
  PASS   the honest take, and the release the lender returns for it
  REJECT a release reply that is not signed by the lender
  REJECT a report of a payment that is not signed by the lender
  REJECT a published secret that does not open this loan's repayment
  PASS   a borrower finds their own takes again by their key alone
  PASS   the lender withdraws their offer; nobody else can
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

from pignus import adaptor as A                    # noqa: E402
from pignus import btc_collateral as B             # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(HERE, "..", "bin")
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1; print(f"  ok    {name}")
    else:
        FAIL += 1; print(f"  FAIL  {name} {detail}")


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode())


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def free_port():
    import ports
    return ports.free_port()


def main():
    import tempfile
    from pignus import btc_relay as R
    root = tempfile.mkdtemp(prefix="btc-relay-")
    port = free_port()
    cfg = os.path.join(root, "pignusd.json")
    json.dump({"listen": f"127.0.0.1:{port}",
               "book": os.path.join(root, "book.json"),
               "oracle": "", "registry": "", "markets": [], "poll": 3600},
              open(cfg, "w"))
    proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                             "--config", cfg], stdout=subprocess.DEVNULL,
                            stderr=open(os.path.join(root, "d.log"), "w"))
    base = f"http://127.0.0.1:{port}"
    lsec = A.new_secret()
    lender_x = A.xonly_pubkey(lsec).hex()
    stranger = A.new_secret()
    borrower = A.new_secret()
    borrower_x = A.xonly_pubkey(borrower).hex()

    loan = {"btc_amount": 100000, "lender_x": lender_x,
            "oracle_x": A.xonly_pubkey(A.new_secret()).hex(),
            "recover_after": 204600, "debt_asset": "11" * 32,
            "debt": 5000000000, "principal": 4800000000,
            "repay_deadline": 143200, "abort_after": 200300,
            "upgrade_fee": 10000, "d_refund": 100720,
            "lender_prog": "cc" * 20, "lender_ver": 0,
            "market": "BTC/USDX", "strike": 4200000000, "price_scale": 100000}
    try:
        for _ in range(60):
            try:
                get(base + "/healthz"); break
            except Exception:
                time.sleep(0.25)

        print("\n== only the lender can publish their own offer ==")
        code, r = post(base + "/v1/btc/offers", {"loan": loan, "lots": 2,
                                                 "market": "BTC/USDX"})
        check("an unsigned offer is refused", code == 403, str(r)[:120])
        code, r = post(base + "/v1/btc/offers", {
            "loan": loan, "lots": 2, "market": "BTC/USDX",
            "offer_sig": R.sign_offer(stranger, loan, "BTC/USDX", 2)})
        check("an offer signed by somebody else is refused", code == 403)
        no_strike = dict(loan, strike=0)
        check("an offer that names no strike is refused -- a seizure nobody "
              "can judge afterwards is not one to advertise",
              post(base + "/v1/btc/offers", {
                  "loan": no_strike, "lots": 2, "market": "BTC/USDX",
                  "offer_sig": R.sign_offer(lsec, no_strike, "BTC/USDX",
                                            2)})[0] == 400)
        own_oracle = dict(loan, oracle_x=lender_x)
        check("and one whose lender is its own oracle",
              post(base + "/v1/btc/offers", {
                  "loan": own_oracle, "lots": 2, "market": "BTC/USDX",
                  "offer_sig": R.sign_offer(lsec, own_oracle, "BTC/USDX",
                                            2)})[0] == 400)
        cheap = dict(loan, upgrade_fee=100)
        check("and one whose upgrade could never confirm",
              post(base + "/v1/btc/offers", {
                  "loan": cheap, "lots": 2, "market": "BTC/USDX",
                  "offer_sig": R.sign_offer(lsec, cheap, "BTC/USDX",
                                            2)})[0] == 400)
        code, offer = post(base + "/v1/btc/offers", {
            "loan": loan, "lots": 2, "market": "BTC/USDX", "note": "demo",
            "offer_sig": R.sign_offer(lsec, loan, "BTC/USDX", 2)})
        check("the lender's own offer is published", code == 200, str(offer)[:160])
        check("its id is the hash of what it says",
              offer["btc_offer_id"] == R.offer_id(loan, "BTC/USDX", 2))
        check("and republishing it does not double the book",
              post(base + "/v1/btc/offers", {
                  "loan": loan, "lots": 2, "market": "BTC/USDX", "note": "demo",
                  "offer_sig": R.sign_offer(lsec, loan, "BTC/USDX", 2)})[1]
              ["btc_offer_id"] == offer["btc_offer_id"]
              and len(get(base + "/v1/btc/offers")["offers"]) == 1)

        print("\n== a take is rebuilt from the offer, not believed ==")
        w = os.urandom(32)
        full = dict(loan, borrower_x=borrower_x, h_w=B.sha256(w).hex(),
                    borrower_prog="dd" * 20, borrower_ver=0)
        ln0 = B.loan_from_dict(full)
        ptxid, pvout = "cc" * 32, 1
        dest = "0014" + "44" * 20

        def take_body(**over):
            b = {"btc_offer_id": offer["btc_offer_id"], "borrower_x": borrower_x,
                 "borrower_seq_spk": "0014" + "dd" * 20,
                 "borrower_prog": "dd" * 20, "borrower_ver": 0,
                 "h_w": full["h_w"], "w_seq": 0,
                 "prevault_txid": ptxid, "prevault_vout": pvout,
                 "prevault_value": str(ln0.prevault_value()),
                 "reclaim_dest": dest, "reclaim_fee": 3000}
            b.update(over)
            # The borrower's acceptance, over what the body actually says, so
            # an altered body carries a signature that does not match it.
            if "take_auth" not in over:
                try:
                    b["take_auth"] = R.sign_take(
                        borrower, btc_offer_id=b["btc_offer_id"],
                        borrower_x=b["borrower_x"], h_w=b["h_w"],
                        borrower_prog=b["borrower_prog"],
                        borrower_ver=b["borrower_ver"],
                        prevault_txid=b["prevault_txid"],
                        prevault_vout=b["prevault_vout"])
                except ValueError:
                    b["take_auth"] = ""
            return b

        check("a take without the borrower's acceptance is refused",
              post(base + "/v1/btc/take", take_body(take_auth=""))[0] == 400)
        check("...and one whose acceptance was made by somebody else",
              post(base + "/v1/btc/take", take_body(
                  take_auth=R.sign_take(
                      A.new_secret(), btc_offer_id=offer["btc_offer_id"],
                      borrower_x=borrower_x, h_w=full["h_w"],
                      borrower_prog="dd" * 20, borrower_ver=0,
                      prevault_txid=ptxid, prevault_vout=pvout)))[0] == 400)

        check("a take that misstates what the funding holds is refused",
              post(base + "/v1/btc/take",
                   take_body(prevault_value="1"))[0] == 400)
        check("a take with a malformed payout program is refused",
              post(base + "/v1/btc/take",
                   take_body(borrower_prog="dd" * 32))[0] == 400)
        check("a take naming something that is not an output script is refused",
              post(base + "/v1/btc/take", take_body(reclaim_dest="zz"))[0] == 400)

        code, take = post(base + "/v1/btc/take", take_body())
        check("the honest request is accepted", code == 200 and
              take["status"] == "requested", str(take)[:200])
        check("and the addresses that do not need the lender's secret are known",
              take["disbursement_spk"] == ln0.disbursement_spk().hex())
        check("a second request against the same funding outpoint is refused",
              post(base + "/v1/btc/take", take_body())[0] == 400)

        print("\n== the lender draws this loan's secret ==")
        t = A.new_secret()
        phash, point = B.sha256(t).hex(), A.point(t).hex()
        check("a hash from a stranger is refused",
              post(base + "/v1/btc/hash", {
                  "take_id": take["take_id"], "payment_hash": phash,
                  "adaptor_point": point,
                  "auth": R.sign_report(stranger, R.HASH_TAG, take["take_id"],
                                        payment_hash=phash,
                                        adaptor_point=point)})[0] == 403)
        code, _ = post(base + "/v1/btc/hash", {
            "take_id": take["take_id"], "payment_hash": phash,
            "adaptor_point": point,
            "auth": R.sign_report(lsec, R.HASH_TAG, take["take_id"],
                                  payment_hash=phash, adaptor_point=point)})
        check("the lender's own hash is stored", code == 200)
        reserved = get(base + f"/v1/btc/take/{take['take_id']}")
        ln = B.loan_from_dict({**full, "payment_hash": phash,
                               "adaptor_point": point})
        vault_txid = B.upgrade_tx(ln, ptxid, pvout).txid()
        check("and the vault it implies is derived and served",
              reserved["vault_txid"] == vault_txid
              and reserved["repayment_spk"] == ln.repayment_spk().hex())

        print("\n== the borrower signs the move into that vault ==")
        check("a signature that is not the borrower's is refused",
              post(base + "/v1/btc/presig", {
                  "take_id": take["take_id"],
                  "upgrade_presig": B.presign_upgrade(ln, ptxid, pvout,
                                                      stranger).hex()})[0] == 400)
        code, _ = post(base + "/v1/btc/presig", {
            "take_id": take["take_id"],
            "upgrade_presig": B.presign_upgrade(ln, ptxid, pvout, borrower).hex()})
        check("the borrower's own advance signature is accepted", code == 200)
        check("and the take is ready for a release",
              get(base + f"/v1/btc/take/{take['take_id']}")["status"] == "pending")

        print("\n== a release is believed only from the lender ==")
        asig = A.sign(lsec, bytes.fromhex(
            B.sighash_for(ln, B.reclaim_tx(ln, vault_txid, 0,
                                           bytes.fromhex(dest), 3000),
                          "reclaim").hex()))
        def adaptor_body(**over):
            b = {"take_id": take["take_id"], "adaptor_point": point,
                 "payment_hash": phash, "adaptor_sig": asig.hex()}
            b.update(over)
            return b

        check("a release with no signature from the lender is refused",
              post(base + "/v1/btc/adaptor", adaptor_body())[0] == 403)
        check("a release signed by a stranger is refused",
              post(base + "/v1/btc/adaptor", adaptor_body(
                  auth=R.sign_report(stranger, R.ADAPTOR_TAG, take["take_id"],
                                     adaptor_point=point, payment_hash=phash,
                                     adaptor_sig=asig.hex())))[0] == 403)
        bad = "aa" * 64
        check("a release that does not verify is refused even from the lender",
              post(base + "/v1/btc/adaptor", adaptor_body(
                  adaptor_sig=bad,
                  auth=R.sign_report(lsec, R.ADAPTOR_TAG, take["take_id"],
                                     adaptor_point=point, payment_hash=phash,
                                     adaptor_sig=bad)))[0] == 400)
        code, _ = post(base + "/v1/btc/adaptor", adaptor_body(
            auth=R.sign_report(lsec, R.ADAPTOR_TAG, take["take_id"],
                               adaptor_point=point, payment_hash=phash,
                               adaptor_sig=asig.hex())))
        check("the lender's own release is stored", code == 200)
        signed = get(base + f"/v1/btc/take/{take['take_id']}")
        check("the take is now signed", signed["status"] == "signed")
        check("the borrower's release verifies, so funding is safe",
              B.check_release(ln, B.reclaim_tx(ln, vault_txid, 0,
                                               bytes.fromhex(dest), 3000),
                              bytes.fromhex(signed["adaptor_sig"])))
        check("and the reply the borrower acts on is signed by the lender",
              R.verify_report(lender_x, R.HASH_TAG, take["take_id"],
                              signed["hash_auth"], payment_hash=phash,
                              adaptor_point=point))

        print("\n== every loan gets its OWN secret ==")
        w2 = os.urandom(32)
        p2 = "dd" * 32
        full2 = dict(loan, borrower_x=borrower_x, h_w=B.sha256(w2).hex(),
                     borrower_prog="dd" * 20, borrower_ver=0)
        ln2_0 = B.loan_from_dict(full2)
        check("a take reusing another's origination commitment is refused",
              post(base + "/v1/btc/take", take_body(
                  prevault_txid=p2, prevault_vout=0))[0] == 400)
        code, take2 = post(base + "/v1/btc/take", take_body(
            h_w=full2["h_w"], prevault_txid=p2, prevault_vout=0,
            prevault_value=str(ln2_0.prevault_value())))
        check("a second borrower takes the offer's second lot", code == 200,
              str(take2)[:160])
        t2 = A.new_secret()
        phash2, point2 = B.sha256(t2).hex(), A.point(t2).hex()
        post(base + "/v1/btc/hash", {
            "take_id": take2["take_id"], "payment_hash": phash2,
            "adaptor_point": point2,
            "auth": R.sign_report(lsec, R.HASH_TAG, take2["take_id"],
                                  payment_hash=phash2, adaptor_point=point2)})
        s2 = get(base + f"/v1/btc/take/{take2['take_id']}")
        check("the two loans commit to different secrets",
              s2["payment_hash"] != signed["payment_hash"])
        check("so one borrower's repayment cannot free another's collateral",
              s2["vault_txid"] != signed["vault_txid"])

        print("\n== the offer runs out ==")
        p3 = "ee" * 32
        full3 = dict(loan, borrower_x=borrower_x,
                     h_w=B.sha256(os.urandom(32)).hex(),
                     borrower_prog="dd" * 20, borrower_ver=0)
        ln3 = B.loan_from_dict(full3)
        code, r = post(base + "/v1/btc/take", take_body(
            h_w=full3["h_w"], prevault_txid=p3, prevault_vout=0,
            prevault_value=str(ln3.prevault_value())))
        check("a third take of a two-lot offer is refused", code == 409,
              str(r)[:140])

        print("\n== reports are believed only from the lender ==")
        fields = {"txid": "ab" * 32, "vout": 0}
        check("an unsigned disbursement report is refused",
              post(base + "/v1/btc/disbursed",
                   {"take_id": take["take_id"],
                    "disbursement_txid": fields["txid"]})[0] == 403)
        code, _ = post(base + "/v1/btc/disbursed", {
            "take_id": take["take_id"], "disbursement_txid": fields["txid"],
            "disbursement_vout": 0,
            "auth": R.sign_report(lsec, R.DISBURSED_TAG, take["take_id"],
                                  **fields)})
        check("the lender's own report is recorded", code == 200)
        wrong_t = A.new_secret().hex()
        check("a secret that does not open this repayment is refused",
              post(base + "/v1/btc/claimed", {
                  "take_id": take["take_id"], "claim_txid": "cd" * 32,
                  "secret_t": wrong_t,
                  "auth": R.sign_report(lsec, R.CLAIMED_TAG, take["take_id"],
                                        txid="cd" * 32, secret=wrong_t),
              })[0] in (400, 403))
        code, _ = post(base + "/v1/btc/claimed", {
            "take_id": take["take_id"], "claim_txid": "cd" * 32,
            "secret_t": t.hex(),
            "auth": R.sign_report(lsec, R.CLAIMED_TAG, take["take_id"],
                                  txid="cd" * 32, secret=t.hex())})
        check("and the real secret is published for the borrower", code == 200)

        print("\n== a borrower finds their own loans again ==")
        mine = get(base + "/v1/btc/takes?borrower_x=" + borrower_x)["takes"]
        check("both takes come back from the key alone", len(mine) == 2)
        check("and somebody else's key returns none",
              get(base + "/v1/btc/takes?borrower_x=" + "ab" * 32)["takes"] == [])

        # An operator retiring an oracle key has to see BOTH tiers.
        # `/v1/loans?oracle_x=` answers for the issued-asset one only, so a
        # rotation checked against that alone reads "nothing depends on this
        # key" while live cross-chain loans still name it -- and on this tier
        # the oracle's signature IS the liquidation, so retiring it takes that
        # loan's seizure away from the lender for good.
        ox = loan["oracle_x"]
        by_oracle = get(base + "/v1/btc/takes?oracle_x=" + ox)["takes"]
        check("every take naming an oracle comes back from that key alone",
              len(by_oracle) == len(mine), f"{len(by_oracle)} vs {len(mine)}")
        check("and a key no loan names returns none",
              get(base + "/v1/btc/takes?oracle_x=" + "cd" * 32)["takes"] == [])
        check("the filter is case-insensitive, as the covenant's comparison is",
              len(get(base + "/v1/btc/takes?oracle_x=" + ox.upper())["takes"])
              == len(by_oracle))

        print("\n== and the lender can take the offer down ==")
        oid = offer["btc_offer_id"]
        check("a stranger cannot withdraw it",
              post(base + f"/v1/btc/offers/{oid}/withdraw",
                   {"sig": R.sign_report(stranger, R.WITHDRAW_TAG, oid)})[0] == 403)
        code, _ = post(base + f"/v1/btc/offers/{oid}/withdraw",
                       {"sig": R.sign_report(lsec, R.WITHDRAW_TAG, oid)})
        check("the lender can", code == 200)
        check("and it stops being offered",
              get(base + "/v1/btc/offers")["offers"] == [])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if FAIL:
            print(open(os.path.join(root, "d.log")).read()[-3000:])

    test_unfunded_quota_and_single_lot_responder(loan)

    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


def test_unfunded_quota_and_single_lot_responder(base_loan):
    """Unfunded take quota across pending and signed states, unfunded signed TTL
    expiry, expired reservation refusal on /v1/btc/presig, and single-lot
    double-release prevention in `pignus-cli btc-respond`."""
    import shutil
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pignus import btc_relay as R

    print("\n== unfunded take quota, unfunded signed expiry, and single-lot responder guard ==")
    root = tempfile.mkdtemp(prefix="btc-relay-guards-")
    btc_utxos = {}
    btc_tip = [200_000]
    seq_tip = [100_000]

    class StubBtc(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
            m, p = req["method"], req.get("params") or []
            res, err = None, None
            if m == "getblockcount":
                res = btc_tip[0]
            elif m == "gettxout":
                res = btc_utxos.get((p[0], int(p[1])))
            elif m == "estimatesmartfee":
                res = {"feerate": 0.0002}
            elif m == "getmempoolinfo":
                res = {"mempoolminfee": 0.00001}
            else:
                err = {"code": -32601, "message": m}
            raw = json.dumps({"result": res, "error": err, "id": req.get("id")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class StubSeq(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
            m, p = req["method"], req.get("params") or []
            res, err = None, None
            if m == "getblockcount":
                res = seq_tip[0]
            elif m == "getwalletinfo":
                res = {"walletname": "pignus"}
            elif m == "getbalance":
                res = {"11" * 32: 1_000_000}
            elif m == "dumpassetlabels":
                res = {"usdx": "11" * 32}
            elif m in ("getrawmempool", "listunspent"):
                res = []
            elif m == "gettxout":
                res = None
            elif m == "getdescriptorinfo":
                res = {"descriptor": p[0]}
            elif m == "scantxoutset":
                res = {"height": seq_tip[0], "unspents": []}
            elif m == "getblockhash":
                res = "%064x" % int(p[0])
            elif m == "getblock":
                res = {"hash": p[0], "height": seq_tip[0], "tx": []}
            elif m == "getfeeexchangerates":
                res = {"usdx": 100_000_000}
            elif m == "getnetworkinfo":
                res = {"relayfee": 0.000001}
            else:
                err = {"code": -32601, "message": m}
            raw = json.dumps({"result": res, "error": err, "id": req.get("id")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    port, bport, sport = free_port(), free_port(), free_port()
    bsrv = ThreadingHTTPServer(("127.0.0.1", bport), StubBtc)
    ssrv = ThreadingHTTPServer(("127.0.0.1", sport), StubSeq)
    threading.Thread(target=bsrv.serve_forever, daemon=True).start()
    threading.Thread(target=ssrv.serve_forever, daemon=True).start()

    book_path = os.path.join(root, "book.json")
    cfg = os.path.join(root, "pignusd.json")
    json.dump({"listen": f"127.0.0.1:{port}", "book": book_path,
               "oracle": "", "registry": "", "markets": [], "poll": 3600,
               "trusted_proxies": ["127.0.0.1"],
               "btc_rpc": {"url": f"http://127.0.0.1:{bport}"}},
              open(cfg, "w"))
    proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                             "--config", cfg], stdout=subprocess.DEVNULL,
                            stderr=open(os.path.join(root, "d.log"), "w"))
    base = f"http://127.0.0.1:{port}"

    def post_ip(url, body, ip=None):
        hdrs = {"Content-Type": "application/json"}
        if ip:
            hdrs["X-Forwarded-For"] = ip
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    try:
        for _ in range(60):
            try:
                get(base + "/healthz"); break
            except Exception:
                time.sleep(0.25)

        lsec = A.new_secret()
        lender_x = A.xonly_pubkey(lsec).hex()
        loan = dict(base_loan, lender_x=lender_x)
        code, offer10 = post(base + "/v1/btc/offers", {
            "loan": loan, "lots": 10, "market": "BTC/USDX",
            "offer_sig": R.sign_offer(lsec, loan, "BTC/USDX", 10)})
        check("10-lot offer published for quota check", code == 200)

        dest = "0014" + "44" * 20
        signed_takes = []

        def make_take(oid, idx, ip=None):
            bsec = A.new_secret()
            bx = A.xonly_pubkey(bsec).hex()
            w = os.urandom(32)
            hw = B.sha256(w).hex()
            ptx = "%064x" % (0x9000 + idx)
            ln0 = B.loan_from_dict(dict(loan, borrower_x=bx, h_w=hw,
                                        borrower_prog="dd" * 20, borrower_ver=0))
            body = {
                "btc_offer_id": oid, "borrower_x": bx,
                "borrower_seq_spk": "0014" + "dd" * 20,
                "borrower_prog": "dd" * 20, "borrower_ver": 0,
                "h_w": hw, "w_seq": 0, "prevault_txid": ptx, "prevault_vout": 0,
                "prevault_value": str(ln0.prevault_value()),
                "reclaim_dest": dest, "reclaim_fee": 3000,
                "take_auth": R.sign_take(
                    bsec, btc_offer_id=oid, borrower_x=bx, h_w=hw,
                    borrower_prog="dd" * 20, borrower_ver=0,
                    prevault_txid=ptx, prevault_vout=0)}
            return bsec, ln0, ptx, post_ip(base + "/v1/btc/take", body, ip=ip)

        # Open 4 takes from one client IP and advance ALL 4 to `signed` without
        # broadcasting any Bitcoin funding.
        attacker_ip = "198.51.100.42"
        for i in range(4):
            bsec, ln0, ptx, (c_tk, tk) = make_take(offer10["btc_offer_id"], i,
                                                   ip=attacker_ip)
            t_sec = A.new_secret()
            ph, pt = B.sha256(t_sec).hex(), A.point(t_sec).hex()
            post(base + "/v1/btc/hash", {
                "take_id": tk["take_id"], "payment_hash": ph, "adaptor_point": pt,
                "auth": R.sign_report(lsec, R.HASH_TAG, tk["take_id"],
                                      payment_hash=ph, adaptor_point=pt)})
            ln = B.loan_from_dict(dict(B.loan_to_dict(ln0), payment_hash=ph,
                                       adaptor_point=pt))
            post(base + "/v1/btc/presig", {
                "take_id": tk["take_id"],
                "upgrade_presig": B.presign_upgrade(ln, ptx, 0, bsec).hex()})
            vtxid = B.upgrade_tx(ln, ptx, 0).txid()
            asig = A.sign(lsec, B.sighash_for(
                ln, B.reclaim_tx(ln, vtxid, 0, bytes.fromhex(dest), 3000),
                "reclaim")).hex()
            post(base + "/v1/btc/adaptor", {
                "take_id": tk["take_id"], "adaptor_point": pt,
                "payment_hash": ph, "adaptor_sig": asig,
                "auth": R.sign_report(lsec, R.ADAPTOR_TAG, tk["take_id"],
                                      adaptor_point=pt, payment_hash=ph,
                                      adaptor_sig=asig)})
            signed_takes.append((tk["take_id"], ln, ptx))

        check("all 4 takes reached signed without Bitcoin funding",
              all(get(base + f"/v1/btc/take/{tid}")["status"] == "signed"
                  for tid, _, _ in signed_takes))
        _, _, _, (c5, r5) = make_take(offer10["btc_offer_id"], 50, ip=attacker_ip)
        check("a 5th unfunded take from the same client IP is refused with 429 "
              "even after the first 4 moved to signed",
              c5 == 429 and "waiting for their Bitcoin funding" in r5.get("error", ""),
              f"{c5} {r5}")
        _, _, _, (c_other, _) = make_take(offer10["btc_offer_id"], 51,
                                          ip="198.51.100.99")
        check("another client IP is unaffected and can still take an open lot",
              c_other == 200)

        # Once one of the client's signed takes appears on Bitcoin, `btc_funded`
        # flips true and frees a quota slot for that client.
        tid0, ln_0, ptx0 = signed_takes[0]
        btc_utxos[(ptx0, 0)] = {
            "value": ln_0.prevault_value() / 1e8,
            "scriptPubKey": {"hex": ln_0.prevault_spk().hex()},
            "confirmations": 0}
        _, _, _, (c6, _) = make_take(offer10["btc_offer_id"], 52, ip=attacker_ip)
        check("funding a signed pre-vault on Bitcoin marks btc_funded and frees "
              "the client's quota",
              c6 == 200 and get(base + f"/v1/btc/take/{tid0}").get("btc_funded") is True)

        # Single-lot double-release check against `pignus-cli btc-respond`:
        # When two takes of a 1-lot offer are both `pending`, `sign_pass` signs
        # ONLY the first and refuses the second immediately and on later polls.
        lkey = os.path.join(root, "lender.key")
        with open(lkey, "w") as f:
            f.write(lsec.hex() + "\n")
        os.chmod(lkey, 0o600)
        code, offer1 = post(base + "/v1/btc/offers", {
            "loan": loan, "lots": 1, "market": "BTC/USDX",
            "offer_sig": R.sign_offer(lsec, loan, "BTC/USDX", 1)})
        check("1-lot offer published for responder double-release check",
              code == 200)
        oid1 = offer1["btc_offer_id"]

        bA, lnA0, ptxA, (cA, tkA) = make_take(oid1, 101)
        check("first take of 1-lot offer accepted", cA == 200)
        # Age takeA past the 300s reservation lease on disk (by restarting pignusd
        # around a timestamp edit) to prove two things:
        #   1) an expired `reserved` take is refused on POST /v1/btc/presig (409),
        #   2) if two takes ever reach `pending` on a 1-lot offer, `btc-respond`
        #      signs a release for ONLY ONE of them.
        tA_sec = A.new_secret()
        phA, ptA = B.sha256(tA_sec).hex(), A.point(tA_sec).hex()
        post(base + "/v1/btc/hash", {
            "take_id": tkA["take_id"], "payment_hash": phA, "adaptor_point": ptA,
            "auth": R.sign_report(lsec, R.HASH_TAG, tkA["take_id"],
                                  payment_hash=phA, adaptor_point=ptA)})
        lnA = B.loan_from_dict(dict(B.loan_to_dict(lnA0), payment_hash=phA,
                                    adaptor_point=ptA))

        proc.terminate(); proc.wait(timeout=10)
        bk_raw = json.load(open(book_path))
        bk_raw["btc_takes"][tkA["take_id"]]["created"] -= 400
        json.dump(bk_raw, open(book_path, "w"))
        proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                                 "--config", cfg], stdout=subprocess.DEVNULL,
                                stderr=open(os.path.join(root, "d.log"), "a"))
        for _ in range(60):
            try:
                get(base + "/healthz"); break
            except Exception:
                time.sleep(0.25)

        c_exp, r_exp = post(base + "/v1/btc/presig", {
            "take_id": tkA["take_id"],
            "upgrade_presig": B.presign_upgrade(lnA, ptxA, 0, bA).hex()})
        check("POST /v1/btc/presig refuses an expired reservation with 409",
              c_exp == 409 and "expired" in r_exp.get("error", ""),
              f"{c_exp} {r_exp}")

        # Now place two fresh `pending` takes on `oid1` and run `btc-respond`.
        b1, ln1_0, ptx1, (c1, tk1) = make_take(oid1, 201)
        check("fresh take on 1-lot offer succeeds after expired reservation freed the lot",
              c1 == 200)

        def run_responder():
            return subprocess.run(
                [sys.executable, os.path.join(BIN, "pignus-cli"),
                 "btc-respond", "--lender-key", lkey, "--book", base,
                 "--rpc", f"http://127.0.0.1:{sport}",
                 "--rpc-user", "u", "--rpc-password", "p",
                 "--btc-rpc", f"http://127.0.0.1:{bport}",
                 "--btc-rpc-user", "u", "--btc-rpc-password", "p"],
                capture_output=True, text=True)

        run_responder()   # reserves tk1 and writes its secret to lender.key.state.json
        rev1 = get(base + f"/v1/btc/take/{tk1['take_id']}")
        ln1 = B.loan_from_dict(dict(B.loan_to_dict(ln1_0),
                                    payment_hash=rev1["payment_hash"],
                                    adaptor_point=rev1["adaptor_point"]))
        c_p1, _ = post(base + "/v1/btc/presig", {
            "take_id": tk1["take_id"],
            "upgrade_presig": B.presign_upgrade(ln1, ptx1, 0, b1).hex()})
        check("first take moves to pending", c_p1 == 200)

        # Seed a second `pending` take on the SAME 1-lot offer (simulating a
        # hostile or out-of-sync relay presenting two pending takes at once)
        # with a valid secret in the responder's state file so `sign_pass`
        # reaches its lot cap check on both takes in the same pass.
        b2, ln2_0, ptx2 = A.new_secret(), None, "%064x" % 0x9202
        bx2 = A.xonly_pubkey(b2).hex()
        hw2 = B.sha256(os.urandom(32)).hex()
        t2_sec = A.new_secret()
        ph2, pt2 = B.sha256(t2_sec).hex(), A.point(t2_sec).hex()
        ln2 = B.loan_from_dict(dict(loan, borrower_x=bx2, h_w=hw2,
                                    borrower_prog="dd" * 20, borrower_ver=0,
                                    payment_hash=ph2, adaptor_point=pt2))
        presig2 = B.presign_upgrade(ln2, ptx2, 0, b2).hex()
        proc.terminate(); proc.wait(timeout=10)
        bk_raw = json.load(open(book_path))
        now_i = int(time.time())
        bk_raw["btc_takes"]["secondtake0001"] = {
            "take_id": "secondtake0001", "btc_offer_id": oid1,
            "loan": B.loan_to_dict(ln2), "borrower_x": bx2,
            "prevault_txid": ptx2, "prevault_vout": 0,
            "prevault_value": str(ln2.prevault_value()),
            "prevault_spk": ln2.prevault_spk().hex(),
            "reclaim_dest": dest, "reclaim_fee": 3000,
            "take_auth": R.sign_take(
                b2, btc_offer_id=oid1, borrower_x=bx2, h_w=hw2,
                borrower_prog="dd" * 20, borrower_ver=0,
                prevault_txid=ptx2, prevault_vout=0),
            "payment_hash": ph2, "adaptor_point": pt2,
            "upgrade_presig": presig2, "status": "pending",
            "created": now_i - 5, "updated": now_i - 5}
        json.dump(bk_raw, open(book_path, "w"))
        st_path = lkey + ".state.json"
        st_raw = json.load(open(st_path))
        st_raw["secondtake0001"] = {"t": t2_sec.hex(), "payment_hash": ph2,
                                    "btc_offer_id": oid1}
        json.dump(st_raw, open(st_path, "w"))
        proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                                 "--config", cfg], stdout=subprocess.DEVNULL,
                                stderr=open(os.path.join(root, "d.log"), "a"))
        for _ in range(60):
            try:
                get(base + "/healthz"); break
            except Exception:
                time.sleep(0.25)

        r_pass1 = run_responder()
        r_pass2 = run_responder()
        st_after = json.load(open(st_path))
        signed_count = sum(1 for tid in (tk1["take_id"], "secondtake0001")
                           if st_after.get(tid, {}).get("vault_txid"))
        check("btc-respond signs a release for ONLY ONE take of a 1-lot offer "
              "both within one pass and across consecutive passes",
              signed_count == 1
              and ("has already funded all 1 of its lots; not signing"
                   in r_pass1.stderr + r_pass2.stderr),
              f"signed_count={signed_count}\n{r_pass1.stderr}\n{r_pass2.stderr}")

        # The relay calls the signed take `expired` -- its own node missed the
        # pre-vault -- while the collateral is on THIS key's node. The lot is
        # still this key's: signing the other take as well would be two
        # releases against one lot. Only this key's own node frees it.
        loans = {tk1["take_id"]: (ln1, ptx1), "secondtake0001": (ln2, ptx2)}
        signed_tid = next(t for t in loans if st_after.get(t, {}).get("vault_txid"))
        other_tid = next(t for t in loans if t != signed_tid)
        s_ln, s_ptx = loans[signed_tid]
        btc_utxos[(s_ptx, 0)] = {
            "value": s_ln.prevault_value() / 1e8,
            "scriptPubKey": {"hex": s_ln.prevault_spk().hex()},
            "confirmations": 1}
        proc.terminate(); proc.wait(timeout=10)
        bk_raw = json.load(open(book_path))
        bk_raw["btc_takes"][signed_tid]["status"] = "expired"
        json.dump(bk_raw, open(book_path, "w"))
        proc = subprocess.Popen([sys.executable, os.path.join(BIN, "pignusd"),
                                 "--config", cfg], stdout=subprocess.DEVNULL,
                                stderr=open(os.path.join(root, "d.log"), "a"))
        for _ in range(60):
            try:
                get(base + "/healthz"); break
            except Exception:
                time.sleep(0.25)
        r_exp = run_responder()
        st_exp = json.load(open(st_path))
        # A refusal is printed once per reason and kept in the state file,
        # which is where it is read back from.
        check("a relay calling a signed take `expired` does not free its lot "
              "while this key's own node sees the collateral",
              not st_exp.get(other_tid, {}).get("vault_txid")
              and "has already funded all 1 of its lots; not signing"
              in str(st_exp.get(other_tid, {}).get("waiting") or ""),
              f"{st_exp.get(other_tid)}\n{r_exp.stderr[-600:]}")
        del btc_utxos[(s_ptx, 0)]
        r_gone = run_responder()
        st_gone = json.load(open(st_path))
        check("and frees it once this key's own node agrees the funding never "
              "came", bool(st_gone.get(other_tid, {}).get("vault_txid")),
              r_gone.stderr[-600:])
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        bsrv.shutdown()
        ssrv.shutdown()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
