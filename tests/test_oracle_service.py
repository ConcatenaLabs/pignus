#!/usr/bin/env python3
# Copyright (c) 2026 The Sequentia developers
# Distributed under the MIT software license.
"""The oracle as a running service: what it signs, and what it will not sign.

Everything here is the quiet kind of wrong. A missing `precisions` entry signs a
price wrong by a power of ten and the signature over it is perfectly good, so no
downstream check catches it. A symbol the feed spells differently is not a bad
price, it is no price at all -- but only if the oracle says so rather than
signing whatever it found. A key file that became group-readable is the whole of
the oracle's authority sitting in the open. A seizure co-signature moves native
bitcoin on Bitcoin, where there is no covenant to disagree, so the refusals
around it ARE the protocol.

The feed is a local HTTP server, so a round's numbers are known exactly and the
prices below can be asserted rather than sampled.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
BIN = os.path.join(ROOT, "bin")
sys.path.insert(0, ROOT)

import ports                                                # noqa: E402  (tests/)
from pignus import oracle as O            # noqa: E402
from pignus.terms import feed_id          # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.join(HERE, "..")
PASS = FAIL = 0

# What the fake price feed serves. GOLD and USDX are objects with a `price`
# field; tBTC is a bare number, and the market is written BTC/USDX -- the
# market name is what the feed id commits to, so the spelling difference has to
# be bridged by an alias rather than by renaming the market.
# `_meta.updated` is what `feed_max_age` checks. A feed that omits it cannot be
# checked at all -- it could be frozen at a week-old price and look current --
# and the oracle refuses to sign against one while that limit is configured. So
# this fixture publishes it, which is also what a real feed should do.
FEED = {"tBTC": 60000, "GOLD": {"price": 3000}, "USDX": {"price": 1},
        "_meta": {"updated": 0}}


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


class Feed(BaseHTTPRequestHandler):
    """Serves the whole snapshot at /prices and one symbol at /price/<sym>."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.rstrip("/") == "/prices":
            # Stamped as this request is answered, the way a live feed does.
            body = json.dumps({**FEED,
                               "_meta": {"updated": int(time.time())}}).encode()
        elif self.path.startswith("/price/"):
            sym = self.path[len("/price/"):]
            row = FEED.get(sym)
            if row is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps(row if isinstance(row, dict)
                              else {"price": row}).encode()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def free_port():
    return ports.free_port()


def get(url, want_status=200):
    """Fetch and decode, returning (status, body). An error status is a normal
    answer here, not an exception: half of what is asserted is a 404 or a 503."""
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw or "{}")
        except json.JSONDecodeError:
            return e.code, {"raw": raw}


def get_text(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read().decode()


def run_oracle(cfg_path, *extra):
    return subprocess.run(
        [sys.executable, os.path.join(REPO, "bin", "pignus-oracle"),
         "--config", cfg_path, *extra], capture_output=True, text=True)


def test_log_rotation():
    """The log's files, its digest chain, and finding a price in an old one.

    An attestation that justified a liquidation is exactly the one old enough
    to have been rotated away, so the rotation and the reads that cross it are
    the parts an auditor depends on -- and nothing here had ever tested them.
    """
    print("\nthe attestation log across a rotation")
    work = tempfile.mkdtemp(prefix="pignus-log-")
    try:
        path = os.path.join(work, "attestations.log")
        # Small enough that a handful of lines rotates it several times.
        log = O.AttestationLog(path, max_bytes=400, keep=4)
        seed = log.digest()
        made = []
        for i in range(40):
            att = O.Attestation(
                market="GOLD/USDX", feed_id=feed_id("GOLD/USDX").hex(),
                timestamp=1_800_000_000 + i, price=300_000 + i,
                price_scale=100_000, signature="ab" * 32)
            log.append(att)
            made.append(att)
        rows = log.files()
        check("the log rotated into several files", len(rows) > 1,
              f"{len(rows)} file(s)")
        check("exactly one of them is the current file",
              sum(1 for r in rows if r["current"]) == 1)
        check("the digest moved as the log was written",
              log.digest() != seed)

        # Every closed file's recorded digest is the sha256 of its own bytes,
        # which is what makes the chain checkable by a downloader.
        ok = True
        for r in rows:
            if r["current"]:
                continue
            f = os.path.join(work, r["file"])
            try:
                with open(f + ".sha256") as fh:
                    said = fh.read().strip()
            except OSError:
                ok = False
                break
            if len(said) != 64:
                ok = False
        check("every closed file carries a 64-hex digest beside it", ok)

        # The oldest attestation is long out of the in-memory ring.
        old = made[0]
        got = log.at("GOLD/USDX", old.timestamp)
        check("an attestation rotated out of the current file is still findable",
              got is not None and got.price == old.price,
              "not found" if got is None else str(got.price))
        check("...and the signed bytes come back unchanged",
              got is not None and got.message() == old.message())

        # And `latest` answers from the files when the ring cannot.
        fresh = O.AttestationLog(path, max_bytes=400, keep=4)
        fresh._by_market.clear()
        fresh._all.clear()
        newest = fresh.latest("GOLD/USDX")
        check("latest() falls through to the files rather than saying 'never'",
              newest is not None and newest.timestamp == made[-1].timestamp,
              "None" if newest is None else str(newest.timestamp))
        check("a market nobody ever signed is still None",
              fresh.latest("NOSUCH/USDX") is None)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_a_seizure_is_findable_however_old():
    """A 404 from /v1/seizure/{sighash} means "this oracle never co-signed it".

    That answer is the whole of this tier's accountability: a Bitcoin seizure
    is the lender and the oracle signing together with no covenant anywhere, so
    the published record is the only thing a third party can check afterwards.
    Reading the log's last 256 KB is right for a LISTING and wrong for a
    lookup: a seizure older than that tail would be denied, and how fast the
    log grows is not the oracle's to control -- a requester's own loan object
    is part of every line.
    """
    print("a seizure is findable however old the log has grown")
    import importlib.machinery                            # noqa: PLC0415
    import importlib.util                                 # noqa: PLC0415
    import shutil                                         # noqa: PLC0415
    import tempfile                                       # noqa: PLC0415

    spec = importlib.util.spec_from_loader(
        "pignus_oracle_log", importlib.machinery.SourceFileLoader(
            "pignus_oracle_log", os.path.join(BIN, "pignus-oracle")))
    om = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(om)

    work = tempfile.mkdtemp()
    try:
        log = om.SeizureLog(os.path.join(work, "seizures.log"))
        first = "aa" * 32
        log.append({"sighash": first, "market": "GOLD/USDX", "price": 1})
        # Past the tail window, with lines of the size a real record reaches.
        while os.path.getsize(log.path) < om.SeizureLog.MAX_READ * 3:
            log.append({"sighash": os.urandom(32).hex(),
                        "market": "GOLD/USDX", "loan": {"pad": "y" * 200}})
        check("the listing is bounded, so it does not grow without limit",
              not any(r.get("sighash") == first for r in log.all()))
        check("but the lookup still finds it, which is what a 404 has to mean",
              (log.get(first) or {}).get("sighash") == first)
        check("and a sighash nobody signed is still not found",
              log.get("bb" * 32) is None)
        check("the lookup is case-insensitive, as the covenant's ids are",
              (log.get(first.upper()) or {}).get("sighash") == first)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_frozen_feed():
    """A feed that stops moving stops being signed.

    A price server whose upstream died keeps answering 200 with last week's
    numbers, and an oracle that re-signs them with fresh timestamps makes every
    health figure, every liquidation decision and every check downstream read
    green on prices nobody observed. The test feed is flat by construction,
    which is exactly the shape of that failure.
    """
    print("\na feed that has stopped moving is not signed")
    # Its own feed and its own directory: main() has torn its own down by now.
    work = tempfile.mkdtemp(prefix="pignus-oracle-flat-")
    try:
        fport = free_port()
        feed = ThreadingHTTPServer(("127.0.0.1", fport), Feed)
        threading.Thread(target=feed.serve_forever, daemon=True).start()
        feed_url = f"http://127.0.0.1:{fport}"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        cfg = {"keyfile": os.path.join(work, "flat.key"),
               "logfile": os.path.join(work, "flat.log"),
               "listen": f"127.0.0.1:{port}", "interval": 1, "price_scale": 100_000,
               "markets": ["GOLD/USDX"], "precisions": {"GOLD": 8, "USDX": 2},
               "flat_rounds": 3,
               "source": {"type": "http_bulk", "url": feed_url + "/prices",
                          "timeout": 5, "max_age": 300}}
        path = os.path.join(work, "flat.json")
        with open(path, "w") as f:
            json.dump(cfg, f)
        log = open(os.path.join(work, "flat.oracle.log"), "w")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "bin", "pignus-oracle"),
             "--config", path], stdout=log, stderr=subprocess.STDOUT)
        try:
            first = None
            for _ in range(80):
                try:
                    st, body = get(base + "/healthz", want_status=None)
                    if body.get("ok"):
                        first = body
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            check("the first rounds sign: three identical prices are not yet a "
                  "frozen feed", first is not None)
            frozen = None
            for _ in range(60):
                time.sleep(0.5)
                try:
                    st, body = get(base + "/healthz", want_status=None)
                except Exception:
                    continue
                if not body.get("ok") and "stopped moving" in json.dumps(body):
                    frozen = (st, body)
                    break
            check("after flat_rounds identical rounds the feed is called frozen and "
                  "signing stops", frozen is not None, json.dumps(body)[:200])
            check("...and /healthz says so with a 503, so a check that reads only "
                  "the status sees it", frozen is not None and frozen[0] == 503,
                  str(frozen and frozen[0]))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
            feed.shutdown()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_documented_configs_start():
    """Every example config in this repository must actually start the oracle.

    The nearest documentation to a binary is its own docstring, and an operator
    installing a second oracle copies that block and edits the paths. The one
    in `pignus-oracle` named four markets and gave precisions for two of the
    five assets in them, so the unit died at start with "precisions missing for
    OILX, SEQ, SILVR" -- under systemd, a service that fails immediately with
    no page and no attestations. A config that is printed as an example is a
    config somebody will run.
    """
    print("the configs this repository prints as examples")
    import re                                             # noqa: PLC0415
    import glob                                           # noqa: PLC0415
    import importlib.machinery                            # noqa: PLC0415
    import importlib.util                                 # noqa: PLC0415

    def assets_of(cfg):
        return sorted({a for m in cfg.get("markets", []) for a in m.split("/")})

    src = open(os.path.join(BIN, "pignus-oracle")).read()
    m = re.search(r"\{\n      \"keyfile\".*?\n    \}", src, re.S)
    check("the binary's own docstring carries an example config", bool(m))
    if m:
        cfg = json.loads(m.group(0))
        missing = [a for a in assets_of(cfg) if a not in cfg.get("precisions", {})]
        check("and every asset its markets name has a precision",
              not missing, f"missing {missing}")

    # A source setting that goes nowhere is a setting an operator believes is
    # protecting them. `max_age` on an `http` source did exactly nothing.
    spec = importlib.util.spec_from_loader(
        "pignus_oracle_mod", importlib.machinery.SourceFileLoader(
            "pignus_oracle_mod", os.path.join(BIN, "pignus-oracle")))
    om = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(om)

    def accepted(src):
        try:
            om.build_source({"source": src})
            return True
        except SystemExit:
            return False

    check("an http source may cache, and says so by accepting max_age",
          accepted({"type": "http", "url": "https://x", "max_age": 60}))
    check("a setting no source understands is refused, not ignored",
          not accepted({"type": "http", "url": "https://x", "nonsense": 1}))
    check("and an underscore key is a comment, which is welcome",
          accepted({"type": "http", "url": "https://x", "_why": "because"}))
    # A plain-http feed on another machine is a feed a path in between can
    # rewrite, and the oracle would sign the rewrite.
    check("a plain-http feed on another machine is refused at start",
          not accepted({"type": "http_bulk", "url": "http://feeds.example/prices"}))
    check("...unless the operator says insecure on purpose",
          accepted({"type": "http_bulk", "url": "http://feeds.example/prices", "insecure": True}))
    check("and loopback is fine over plain http",
          accepted({"type": "http_bulk", "url": "http://127.0.0.1:8088/prices"}))
    # The jump guard: a price that moves further than max_jump in one step is
    # held until it has stayed there for jump_rounds rounds.
    import tempfile                                       # noqa: PLC0415
    d = tempfile.mkdtemp()
    try:
        jcfg = {"keyfile": os.path.join(d, "k"), "logfile": os.path.join(d, "l"),
                "markets": ["GOLD/USDX"], "precisions": {"GOLD": 8, "USDX": 8},
                "source": {"type": "static", "prices": {"GOLD": 3000, "USDX": 1}},
                "jump_rounds": 2}
        jo = om.Oracle(jcfg, create_key=True)
        jo.tick()
        first = jo.latest["GOLD/USDX"].price
        jo.source.prices["GOLD"] = 30000.0
        jo.tick()
        check("a tenfold price is not signed on the round it appears",
              "GOLD/USDX" in jo.errors and jo.latest["GOLD/USDX"].price == first,
              str(jo.errors))
        # A real feed ticks: the second round after the jump comes back a few
        # atoms off, and the guard counts it as the price STAYING jumped.
        jo.source.prices["GOLD"] = 30000.5
        jo.tick()
        check("...but is once it has held for jump_rounds rounds, ticking or not",
              "GOLD/USDX" not in jo.errors
              and abs(jo.latest["GOLD/USDX"].price - first * 10) <= first * 10 * 0.01,
              str(jo.errors))
        jo.source.prices["GOLD"] = 30000.0 * 1.2
        jo.tick()
        check("a move within max_jump is signed at once",
              "GOLD/USDX" not in jo.errors and jo.latest["GOLD/USDX"].price == first * 12)
        # Observation time: a feed that stops answering leaves the last
        # attestation standing rather than re-signing it with a fresh stamp.
        class Held(om.O.StaticPriceSource):
            seen = 1000.0
            def observed_at(self):
                return self.seen
        hcfg = dict(jcfg, keyfile=os.path.join(d, "k2"), logfile=os.path.join(d, "l2"))
        ho = om.Oracle(hcfg, create_key=True)
        ho.source = Held({"GOLD": 3000, "USDX": 1})
        ho.tick(); n1 = len(ho.log.all("GOLD/USDX")) if hasattr(ho.log, "all") else None
        ts1 = ho.latest["GOLD/USDX"].timestamp
        ho.tick()
        check("an attestation is stamped with the observation, not the signing",
              ts1 == 1000 and ho.latest["GOLD/USDX"].timestamp == 1000)
        check("and nothing new observed signs nothing new",
              "GOLD/USDX" not in ho.errors and ho.latest["GOLD/USDX"].timestamp == 1000)
        ho.source.seen = 2000.0
        ho.tick()
        check("a new observation is a new attestation", ho.latest["GOLD/USDX"].timestamp == 2000)
        # ...and a feed that is answering, unchanged, is not a feed that stopped:
        # health judges by when the market was last SEEN, not last signed.
        _ok, hz = om.Handler._health(None, ho)
        check("a market seen this round with nothing new to sign is not stale",
              "GOLD/USDX" not in hz["stale"], str(hz))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    check("every documented source key is one its source understands",
          all(accepted(json.loads(open(p2).read()).get("source", {}))
              for p2 in glob.glob(os.path.join(ROOT, "deploy", "oracle*.json"))))

    for path in sorted(glob.glob(os.path.join(ROOT, "deploy", "oracle*.json"))):
        cfg = json.loads(open(path).read())
        missing = [a for a in assets_of(cfg) if a not in cfg.get("precisions", {})]
        check(f"{os.path.basename(path)} gives a precision for every asset",
              not missing, f"missing {missing}")
        # A feed_max_age the price source cannot answer makes the oracle refuse
        # to sign anything, which is a key no loan can ever be liquidated under.
        check(f"{os.path.basename(path)} asks its feed for no check it cannot "
              f"answer",
              not (cfg.get("source", {}).get("type") == "http_bulk"
                   and float(cfg.get("source", {}).get("feed_max_age", 0)) > 0
                   and "_meta" not in json.dumps(cfg)),
              json.dumps(cfg.get("source", {}))[:160])


def service_checks(work):
    """The running service, in `work`. Returns 1 if it never came up."""
    fport, oport = free_port(), free_port()
    feed = ThreadingHTTPServer(("127.0.0.1", fport), Feed)
    threading.Thread(target=feed.serve_forever, daemon=True).start()
    feed_url = f"http://127.0.0.1:{fport}"
    base = f"http://127.0.0.1:{oport}"
    keyfile = os.path.join(work, "oracle.key")
    logfile = os.path.join(work, "attestations.log")
    proc = log = None

    cfg = {
        "keyfile": keyfile,
        "logfile": logfile,
        "listen": f"127.0.0.1:{oport}",
        "interval": 1,
        "price_scale": 100_000,
        # These drills move the feed's prices by whatever the check needs;
        # the jump guard has its own check above and is off here.
        "max_jump": 0,
        # SILVR is priced by nothing the feed serves. It must fail on its own
        # without taking the round down: an oracle that stops signing every
        # market because one feed hiccuped is an oracle whose outage reaches
        # the RECOVER backstop.
        "markets": ["BTC/USDX", "GOLD/USDX", "SILVR/USDX"],
        "symbols": {"BTC": "tBTC"},
        "precisions": {"BTC": 8, "GOLD": 8, "SILVR": 8, "USDX": 2},
        "previous_keys": ["11" * 32],
        "source": {"type": "http_bulk", "url": feed_url + "/prices",
                   "timeout": 5, "max_age": 300, "feed_max_age": 300},
        # This feed never moves by design, and this oracle runs for the whole
        # test; the frozen-feed guard is what test_frozen_feed is about.
        "flat_rounds": 0,
    }
    cfg_path = os.path.join(work, "oracle.json")
    with open(cfg_path, "w") as f:
        json.dump(cfg, f)

    try:
        print("a config that names some precisions and not others is refused")
        partial = dict(cfg, precisions={"GOLD": 8},
                       keyfile=os.path.join(work, "unused.key"),
                       logfile=os.path.join(work, "unused.log"))
        p2 = os.path.join(work, "partial.json")
        with open(p2, "w") as f:
            json.dump(partial, f)
        r = run_oracle(p2, "--once")
        check("it exits non-zero", r.returncode != 0, r.stderr[-200:])
        check("and names every asset it was not told about",
              "precisions missing for" in r.stderr
              and "BTC" in r.stderr and "USDX" in r.stderr, r.stderr[-200:])
        check("and nothing was signed against the assumption",
              not os.path.exists(partial["logfile"]))

        print("--print-pubkey on a missing key answers with a refusal, "
              "never a new key")
        r = run_oracle(cfg_path, "--print-pubkey")
        check("it exits non-zero", r.returncode != 0, r.stderr[-200:])
        check("and says the key is missing rather than making one",
              "no oracle key at" in r.stderr, r.stderr[-200:])
        check("and no key file was written", not os.path.exists(keyfile))

        log = open(os.path.join(work, "oracle.log"), "w")
        proc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "bin", "pignus-oracle"),
             "--config", cfg_path], stdout=log, stderr=subprocess.STDOUT)
        ox = None
        for _ in range(80):
            try:
                _, body = get(base + "/v1/pubkey")
                ox = body["oracle_x"]
                break
            except Exception:
                time.sleep(0.25)
        if ox is None:
            with open(os.path.join(work, "oracle.log")) as f:
                print(f.read()[-2000:], file=sys.stderr)
            print("the oracle never came up", file=sys.stderr)
            return 1

        print("an aliased symbol and an unequal precision are priced exactly")
        # Wait for a round that has priced both of the markets it can price.
        for _ in range(80):
            _, m = get(base + "/v1/attestation/BTC_USDX")
            _, g = get(base + "/v1/attestation/GOLD_USDX")
            if m.get("price") and g.get("price"):
                break
            time.sleep(0.25)
        # 60,000 USD of tBTC against a 2-decimal USDX: one BTC atom buys
        # 60000 * 10**(2-8) = 0.06 USDX atoms, times the 1e5 scale.
        check("BTC/USDX is signed through the tBTC alias at 6,000",
              m.get("price") == 6000, json.dumps(m)[:160])
        check("GOLD/USDX carries the 8/2 decimal difference, not 8/8",
              g.get("price") == 300, json.dumps(g)[:160])
        check("the attestation verifies against the served key",
              O.verify(ox, O.Attestation.from_dict(g), 100_000))
        check("and the server says how old what it is serving is",
              "age" in g and "stale" in g, json.dumps(g)[:160])

        # And a feed that publishes no `_meta.updated` at all: the limit
        # cannot be checked, and an unanswerable question is not a yes.
        import pignus.oracle as _O                      # noqa: PLC0415
        src = _O.BulkHttpPriceSource(f"http://127.0.0.1:{fport}/prices",
                                     timeout=5, max_age=300, feed_max_age=300)
        src._fetched = time.time()
        src._prices = {"GOLD": 3000.0}
        src._updated = 0.0                              # the feed said nothing
        try:
            src.reference_price("GOLD")
            check("a feed that cannot say when it moved is refused", False,
                  "it was accepted")
        except ValueError as e:
            check("a feed that cannot say when it moved is refused",
                  "_meta.updated" in str(e), str(e)[:120])
        src.feed_max_age = 0
        src.refresh()                       # the real feed, so a price is there
        src._updated = 0.0                  # ...still saying nothing about age
        try:
            src.reference_price("GOLD")
            check("...and signing without the check is a deliberate 0", True)
        except (ValueError, KeyError) as e:
            check("...and signing without the check is a deliberate 0", False,
                  str(e)[:120])

        print("a market the feed cannot price fails alone, and says why")
        code, body = get(base + "/v1/attestation/SILVR_USDX")
        check("its attestation is a 404", code == 404, str(code))
        check("with the feed's own words in `detail`",
              "not in" in (body.get("detail") or ""), json.dumps(body)[:200])
        code, health = get(base + "/healthz")
        check("and /healthz refuses to call that healthy",
              code == 503 and not health["ok"], json.dumps(health)[:200])
        check("naming the market, not just a count",
              "SILVR/USDX" in health.get("errors", {}), json.dumps(health)[:200])
        check("while the markets it CAN price are still served",
              get(base + "/v1/attestation/GOLD_USDX")[0] == 200)

        print("an unknown market is refused before any disk is touched")
        code, body = get(base + "/v1/attestation/NOPE_USDX")
        check("404", code == 404, str(code))
        check("and the answer lists what this oracle does sign",
              "GOLD/USDX" in body.get("markets", []), json.dumps(body)[:200])

        print("/v1/markets publishes the precisions the book must check")
        _, mk = get(base + "/v1/markets")
        rows = {r["market"]: r for r in mk["markets"]}
        check("every configured market appears", len(rows) == 3, str(list(rows)))
        check("with the decimals this oracle signed at",
              rows["GOLD/USDX"]["collateral_precision"] == 8
              and rows["GOLD/USDX"]["debt_precision"] == 2,
              json.dumps(rows["GOLD/USDX"])[:200])
        check("and the failing market carries its error",
              rows["SILVR/USDX"]["error"], json.dumps(rows["SILVR/USDX"])[:200])

        print("the log answers the auditor's questions")
        _, lg = get(base + "/v1/log?market=GOLD/USDX&n=2")
        atts = lg["attestations"]
        check("market filters", atts and all(a["market"] == "GOLD/USDX"
                                             for a in atts), json.dumps(lg)[:200])
        check("and n caps", len(atts) <= 2, str(len(atts)))
        code, bad = get(base + "/v1/log?n=notanumber")
        check("a non-numeric n is a 400, not a traceback", code == 400,
              str(code))
        ts = atts[-1]["timestamp"]
        code, exact = get(f"{base}/v1/attestation/GOLD_USDX/at/{ts}")
        check("the exact attestation behind a spend comes back by timestamp",
              code == 200 and exact["timestamp"] == ts
              and exact["signature"] == atts[-1]["signature"],
              json.dumps(exact)[:200])
        check("and it verifies on its own",
              O.verify(ox, O.Attestation.from_dict(exact), 100_000))
        code, miss = get(f"{base}/v1/attestation/GOLD_USDX/at/1")
        check("a timestamp nothing was signed at is a 404, with the reason",
              code == 404 and "to the second" in (miss.get("detail") or ""),
              json.dumps(miss)[:200])

        print("the digest chain pins the log, and the raw log is downloadable")
        _, d1 = get(base + "/v1/digest")
        status, raw = get_text(base + "/v1/log/raw")
        lines = [x for x in raw.splitlines() if x.strip()]
        check("the raw log is ndjson, one attestation a line",
              status == 200 and lines
              and all(json.loads(x).get("signature") for x in lines),
              str(len(lines)))
        import hashlib
        check("and the digest is the hash of exactly those bytes",
              d1["digest"] == hashlib.sha256(raw.encode()).hexdigest(),
              d1["digest"][:24])
        time.sleep(2.5)
        _, d2 = get(base + "/v1/digest")
        check("further attestations move it", d2["digest"] != d1["digest"])
        code, gone = get(base + "/v1/log/raw?file=../oracle.json")
        check("and a log file outside the log's own directory is a 404",
              code == 404, str(code))

        print("a rotation names the key it used to sign with")
        _, pk = get(base + "/v1/pubkey")
        check("previous_keys is published, so a borrower can tell a rotation "
              "from a stranger", pk.get("previous") == ["11" * 32],
              json.dumps(pk)[:200])
        check("and the live key is not among them",
              pk["oracle_x"] not in pk["previous"])

        print("a seizure is co-signed only against this oracle's own price")
        from pignus import btc_collateral as BC             # noqa: PLC0415
        mine = run_oracle(cfg_path, "--print-pubkey").stdout.strip()
        seize_base = dict(
            btc_amount=100000, lender_x="bb" * 32, borrower_x="cc" * 32,
            debt_asset="dd" * 32, debt=1000, repay_deadline=200000,
            recover_after=900000, market="GOLD/USDX", strike=400,
            price_scale=100000, lender_prog="ee" * 20, lender_ver=0,
            payment_hash="ff" * 32, oracle_x=mine)
        n_req = [0]

        def request(**over):
            """A seizure request for a loan on this oracle, with `over`
            changed. Every field is written by `seize_request`, including the
            sighash rebuilt from these very terms, so a refusal is for the
            property changed and nothing else. No lender-signed offer and no
            book or node: the checks below pass --allow-unpinned-strike and
            --allow-unlisted, which is what an operator co-signing a loan
            arranged by hand is claiming."""
            loan = BC.loan_from_dict({**seize_base, **over})
            req = BC.seize_request(loan, "aa" * 32, 0,
                                   b"\x00\x14" + b"\xee" * 20, 1000)
            n_req[0] += 1
            rp = os.path.join(work, f"seize-{n_req[0]}.json")
            json.dump(req, open(rp, "w"))
            return rp, req

        def seize(rp, *extra):
            return run_oracle(cfg_path, "--sign-seize", "--request", rp,
                              "--allow-unpinned-strike", "--allow-unlisted",
                              *extra)

        # A bare sighash is 32 bytes somebody else computed. This key also
        # signs format-2 price attestations, whose signed message is a 32-byte
        # digest too, so a key that signs a hash it was handed can be made to
        # sign a price it never observed. Refused, with or without the flags
        # that once let an operator vouch for it.
        sighash = "ab" * 32
        r = run_oracle(cfg_path, "--sign-seize", "--market", "GOLD/USDX",
                       "--strike", "400", "--sighash", sighash)
        check("a bare sighash with no request is refused",
              r.returncode != 0 and "takes --request" in r.stderr,
              r.stderr[-240:])
        rp, _ = request()
        r = run_oracle(cfg_path, "--sign-seize", "--request", rp,
                       "--allow-unpinned-strike", "--sighash", sighash)
        check("and so is a sighash given beside a request",
              r.returncode != 0 and "takes --request" in r.stderr,
              r.stderr[-240:])
        r = run_oracle(cfg_path, "--sign-seize", "--allow-unpinned-strike")
        check("and a seizure with no request at all",
              r.returncode != 0 and "takes --request" in r.stderr,
              r.stderr[-240:])
        # GOLD/USDX signs at 300 with these precisions, so a strike of 200 is
        # above the price and a strike of 400 is not.
        r = seize(request(strike=200)[0])
        check("a price at or above the strike is refused",
              r.returncode != 0 and "not justified" in r.stderr, r.stderr[-200:])
        r = seize(request(market="NOPE/USDX")[0])
        check("a market this oracle does not sign is refused",
              r.returncode != 0 and "does not sign" in r.stderr, r.stderr[-200:])
        r = seize(rp, "--strike", "500")
        check("a --strike the request's loan does not carry is refused",
              r.returncode != 0 and "The loan decides" in r.stderr,
              r.stderr[-200:])
        r = seize(rp, "--max-age", "-1")
        check("and so is one justified by a price older than --max-age",
              r.returncode != 0 and "signed" in r.stderr, r.stderr[-200:])
        r = run_oracle(cfg_path, "--sign-seize", "--request", rp)
        check("a request with no lender-signed offer needs the operator's "
              "--allow-unpinned-strike", r.returncode != 0, r.stderr[-200:])
        r = run_oracle(cfg_path, "--sign-seize", "--request", rp,
                       "--allow-unpinned-strike")
        check("vouching for the strike does not waive checking for a "
              "repayment: with neither rpc nor book it is still refused",
              r.returncode != 0 and "neither `rpc` nor `book`" in r.stderr,
              r.stderr[-240:])
        rp, req = request()
        r = seize(rp)
        check("a genuine seizure is co-signed", r.returncode == 0,
              r.stderr[-300:])
        rec = json.loads(r.stdout)
        sighash = req["sighash"]
        check("the co-signature is over the sighash rebuilt from the loan",
              rec["sighash"] == sighash
              and rec["sighash"] == BC.seize_sighash(
                  BC.loan_from_dict(seize_base), "aa" * 32, 0,
                  b"\x00\x14" + b"\xee" * 20, 1000).hex())

        # A loan naming SOMEBODY ELSE's oracle. The Bitcoin script asks for the
        # key the loan baked in, so this signature would authorise nothing --
        # while the published record said this oracle had approved a seizure it
        # has no part in.
        for who, key, refused_for_key in (("this oracle", mine, False),
                                          ("another oracle", "11" * 32, True)):
            loan = BC.loan_from_dict({**seize_base, "oracle_x": key})
            # A real request: `seize_request` writes every field, including the
            # sighash rebuilt from these very terms, so nothing is refused for
            # a reason of its own and the key is what decides.
            req = BC.seize_request(loan, "aa" * 32, 0, b"\x00\x14" + b"\xee" * 20,
                                   1000)
            rp = os.path.join(work, f"seize-{who.replace(' ', '-')}.json")
            json.dump(req, open(rp, "w"))
            r = run_oracle(cfg_path, "--sign-seize", "--request", rp,
                           "--allow-unpinned-strike", "--allow-unlisted")
            named = "this oracle's key is" in r.stderr
            if refused_for_key:
                check("a request naming another oracle's key is refused",
                      r.returncode != 0 and named, r.stderr[-240:])
            else:
                check("and one naming this oracle's own key is not",
                      not named, r.stderr[-240:])
        # A loan written at ANOTHER scale. The same real price is a different
        # number at each, so the strike below reads as far above the price and
        # the seizure would look justified. It is not: the two numbers are not
        # comparable at all, and nothing downstream could catch it -- the scale
        # is in no Bitcoin script, and no covenant runs in a Tier B seizure.
        r = seize(request(strike=400000, price_scale=100000000)[0])
        check("a loan written at another price scale is refused",
              r.returncode != 0 and "price scale" in r.stderr,
              r.stderr[-200:])
        check("and it verifies under this oracle's key",
              __import__("pignus.adaptor", fromlist=["adaptor"]).verify(
                  bytes.fromhex(ox), bytes.fromhex(sighash),
                  bytes.fromhex(rec["signature"])))
        check("the attestation that justified it travels with it",
              rec["attestation"]["price"] == 300
              and rec["attestation"]["market"] == "GOLD/USDX",
              json.dumps(rec["attestation"])[:200])
        check("and the price it was justified by is under the strike",
              rec["attestation"]["price"] < rec["strike"])
        _, sz = get(base + "/v1/seizures")
        check("the running oracle publishes it for anyone to check",
              any(s["sighash"] == sighash for s in sz["seizures"]),
              json.dumps(sz)[:200])
        code, one = get(base + "/v1/seizure/" + sighash)
        check("one at a time, by sighash", code == 200
              and one["signature"] == rec["signature"])
        code, none = get(base + "/v1/seizure/" + "cd" * 32)
        check("and a sighash it never co-signed is a 404", code == 404,
              str(code))

        print("a key file that became readable by others stops the oracle")
        proc.terminate()
        proc.wait(timeout=20)
        proc = None
        os.chmod(keyfile, 0o644)
        r = run_oracle(cfg_path, "--print-pubkey")
        check("it exits non-zero", r.returncode != 0, r.stderr[-200:])
        check("and says the key is readable by other users",
              "readable by other users" in r.stderr, r.stderr[-200:])
        os.chmod(keyfile, 0o600)
        r = run_oracle(cfg_path, "--print-pubkey")
        check("and 0600 is accepted again, with the same key",
              r.returncode == 0 and r.stdout.strip() == ox, r.stdout[:80])
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=20)
        if log is not None:
            log.close()
        feed.shutdown()


def test_seize_refuses_repaid_loan():
    """An oracle must never co-sign a native-BTC seizure after the borrower has
    repaid on Sequentia -- whether the repayment sits unspent in the mempool or
    UTXO set, or has already been claimed by the lender revealing the payment
    preimage while the borrower waits for Bitcoin anchor confirmations."""
    work = tempfile.mkdtemp(prefix="pignus-oracle-repay-")
    try:
        seize_repaid_loan_checks(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def seize_repaid_loan_checks(work):
    import hashlib
    from pignus import adaptor as A
    from pignus import btc_collateral as BC
    from pignus import btc_relay as R

    print("\na seizure is refused once Sequentia shows the loan is repaid or claimed")
    fport, oport, bport, sport = free_port(), free_port(), free_port(), free_port()
    feed = ThreadingHTTPServer(("127.0.0.1", fport), Feed)
    threading.Thread(target=feed.serve_forever, daemon=True).start()

    seq_state = {
        "tip": 100_000,
        "mempool": {},     # txid -> tx dict
        "blocks": [],      # [{"hash", "height", "tx": [...]}]
    }

    def _all_seq_txs():
        for b in seq_state["blocks"]:
            for tx in b["tx"]:
                yield tx, b
        for tx in seq_state["mempool"].values():
            yield tx, None

    def _unspent_seq():
        spent = {(vin["txid"], int(vin["vout"]))
                 for tx, _ in _all_seq_txs() for vin in tx.get("vin", [])}
        out = {}
        for tx, b in _all_seq_txs():
            for o in tx.get("vout", []):
                key = (tx["txid"], int(o["n"]))
                if key not in spent:
                    out[key] = (o, b)
        return out

    class StubSeqNode(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
            m, p = req["method"], req.get("params") or []
            res, err = None, None
            if m == "getblockcount":
                res = seq_state["tip"]
            elif m == "gettxout":
                hit = _unspent_seq().get((p[0], int(p[1])))
                if hit is None:
                    res = None
                else:
                    o, b = hit
                    conf = 0 if b is None else (seq_state["tip"] - b["height"] + 1)
                    res = {"value": o["value"], "asset": o["asset"],
                           "scriptPubKey": o["scriptPubKey"],
                           "confirmations": conf}
            elif m == "getdescriptorinfo":
                res = {"descriptor": p[0]}
            elif m == "scantxoutset":
                descs = p[1] if len(p) > 1 else []
                want_spks = set()
                for d in descs:
                    if d.startswith("raw(") and ")" in d:
                        want_spks.add(d[4:d.index(")")].lower())
                unspents = []
                for (txid, vout), (o, b) in _unspent_seq().items():
                    if b is None:
                        continue
                    spk = o["scriptPubKey"]["hex"].lower()
                    if not want_spks or spk in want_spks:
                        unspents.append({
                            "txid": txid, "vout": vout, "scriptPubKey": spk,
                            "amount": o["value"], "asset": o["asset"],
                            "height": b["height"]})
                res = {"success": True, "height": seq_state["tip"],
                       "unspents": unspents}
            elif m == "getrawmempool":
                res = list(seq_state["mempool"])
            elif m == "getrawtransaction":
                tx = seq_state["mempool"].get(p[0])
                if tx is not None:
                    res = tx
                else:
                    err = {"code": -5, "message": "No such mempool transaction"}
            elif m == "getblockhash":
                h = int(p[0])
                hit = next((b for b in seq_state["blocks"] if b["height"] == h), None)
                res = hit["hash"] if hit else ("%064x" % h)
            elif m == "getblock":
                bh = p[0]
                hit = next((b for b in seq_state["blocks"] if b["hash"] == bh), None)
                if hit is not None:
                    res = dict(hit)
                    if res.get("height", 0) > 0 and "previousblockhash" not in res:
                        ph = res["height"] - 1
                        prev_hit = next((b for b in seq_state["blocks"] if b["height"] == ph), None)
                        res["previousblockhash"] = prev_hit["hash"] if prev_hit else ("%064x" % ph)
                else:
                    try:
                        h = int(bh, 16)
                    except ValueError:
                        h = 0
                    res = {"hash": bh, "height": h, "tx": []}
                    if h > 0:
                        prev_hit = next((b for b in seq_state["blocks"] if b["height"] == h - 1), None)
                        res["previousblockhash"] = prev_hit["hash"] if prev_hit else ("%064x" % (h - 1))
            else:
                err = {"code": -32601, "message": m}
            raw = json.dumps({"result": res, "error": err, "id": req.get("id")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    seq_srv = ThreadingHTTPServer(("127.0.0.1", sport), StubSeqNode)
    threading.Thread(target=seq_srv.serve_forever, daemon=True).start()
    seq_url = f"http://127.0.0.1:{sport}"
    book_url = f"http://127.0.0.1:{bport}"

    ocfg_path = os.path.join(work, "oracle.json")
    json.dump({
        "keyfile": os.path.join(work, "oracle.key"),
        "logfile": os.path.join(work, "att.log"),
        "listen": f"127.0.0.1:{oport}",
        "interval": 1, "price_scale": 100_000, "max_jump": 0, "flat_rounds": 0,
        "markets": ["GOLD/USDX"], "precisions": {"GOLD": 8, "USDX": 2},
        "source": {"type": "http_bulk", "url": f"http://127.0.0.1:{fport}/prices",
                   "timeout": 5, "max_age": 300, "feed_max_age": 300},
    }, open(ocfg_path, "w"))

    bcfg_path = os.path.join(work, "pignusd.json")
    json.dump({
        "listen": f"127.0.0.1:{bport}",
        "book": os.path.join(work, "book.json"),
        "oracle": "", "registry": "", "markets": [], "poll": 3600,
        "back_scan_cap": 20,
        "rpc": {"url": seq_url},
    }, open(bcfg_path, "w"))

    oproc = bproc = None
    olog = open(os.path.join(work, "oracle.log"), "w")
    blog = open(os.path.join(work, "pignusd.log"), "w")

    def post_book(path, body):
        req = urllib.request.Request(
            book_url + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    try:
        oproc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "bin", "pignus-oracle"),
             "--config", ocfg_path], stdout=olog, stderr=subprocess.STDOUT)
        bproc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "bin", "pignusd"),
             "--config", bcfg_path], stdout=blog, stderr=subprocess.STDOUT)
        ox = None
        for _ in range(80):
            try:
                _, pbody = get(f"http://127.0.0.1:{oport}/v1/pubkey")
                _, gbody = get(f"http://127.0.0.1:{oport}/v1/attestation/GOLD_USDX")
                st_b, _ = get(book_url + "/healthz")
                if pbody.get("oracle_x") and gbody.get("price") and st_b == 200:
                    ox = pbody["oracle_x"]
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if ox is None:
            check("oracle and relay started for repayment guard checks", False)
            return

        lsec = A.new_secret()
        bsec = A.new_secret()
        lender_x = A.xonly_pubkey(lsec).hex()
        borrower_x = A.xonly_pubkey(bsec).hex()
        w_sec = A.new_secret()
        h_w = hashlib.sha256(w_sec).hexdigest()
        t_sec = A.new_secret()
        phash, apoint = hashlib.sha256(t_sec).hexdigest(), A.point(t_sec).hex()
        debt_asset = "11" * 32
        debt_atoms = 10_500_000_000

        # GOLD/USDX is attested at 300, so strike=400 is underwater by price.
        offer_loan = {
            "btc_amount": 100_000, "lender_x": lender_x, "oracle_x": ox,
            "recover_after": 204_600, "debt_asset": debt_asset,
            "debt": debt_atoms, "principal": 10_000_000_000,
            "repay_deadline": 143_200, "abort_after": 200_300,
            "upgrade_fee": 10_000, "d_refund": 100_720,
            "lender_prog": "cc" * 20, "lender_ver": 0,
            "market": "GOLD/USDX", "strike": 400, "price_scale": 100_000}
        offer_sig = R.sign_offer(lsec, offer_loan, "GOLD/USDX", 2)
        c_off, off = post_book("/v1/btc/offers", {
            "loan": offer_loan, "lots": 2, "market": "GOLD/USDX",
            "offer_sig": offer_sig})
        check("offer published on relay", c_off == 200, str(off))
        oid = off["btc_offer_id"]

        ptxid, pvout = "77" * 32, 0
        dest = "0014" + "44" * 20
        take_auth = R.sign_take(
            bsec, btc_offer_id=oid, borrower_x=borrower_x, h_w=h_w,
            borrower_prog="dd" * 20, borrower_ver=0,
            prevault_txid=ptxid, prevault_vout=pvout)
        ln0 = BC.loan_from_dict(dict(offer_loan, borrower_x=borrower_x,
                                     h_w=h_w, borrower_prog="dd" * 20,
                                     borrower_ver=0))
        c_tk, tk = post_book("/v1/btc/take", {
            "btc_offer_id": oid, "borrower_x": borrower_x,
            "borrower_seq_spk": "0014" + "dd" * 20,
            "borrower_prog": "dd" * 20, "borrower_ver": 0,
            "h_w": h_w, "w_seq": 0,
            "prevault_txid": ptxid, "prevault_vout": pvout,
            "prevault_value": str(ln0.prevault_value()),
            "reclaim_dest": dest, "reclaim_fee": 3000,
            "take_auth": take_auth})
        check("take accepted on relay", c_tk == 200, str(tk))
        tid = tk["take_id"]
        post_book("/v1/btc/hash", {
            "take_id": tid, "payment_hash": phash, "adaptor_point": apoint,
            "auth": R.sign_report(lsec, R.HASH_TAG, tid,
                                  payment_hash=phash, adaptor_point=apoint)})
        ln = BC.loan_from_dict(dict(BC.loan_to_dict(ln0),
                                    payment_hash=phash, adaptor_point=apoint))
        vtxid = BC.upgrade_tx(ln, ptxid, pvout).txid()
        post_book("/v1/btc/presig", {
            "take_id": tid,
            "upgrade_presig": BC.presign_upgrade(ln, ptxid, pvout, bsec).hex()})
        asig = A.sign(lsec, BC.sighash_for(
            ln, BC.reclaim_tx(ln, vtxid, 0, bytes.fromhex(dest), 3000),
            "reclaim")).hex()
        post_book("/v1/btc/adaptor", {
            "take_id": tid, "adaptor_point": apoint, "payment_hash": phash,
            "adaptor_sig": asig,
            "auth": R.sign_report(lsec, R.ADAPTOR_TAG, tid,
                                  adaptor_point=apoint, payment_hash=phash,
                                  adaptor_sig=asig)})

        req = BC.seize_request(ln, vtxid, 0, b"\x00\x14" + b"\xee" * 20, 1000)
        req["offer_sig"], req["offer_lots"] = offer_sig, 2
        req["take_auth"] = take_auth
        req["prevault_txid"], req["prevault_vout"] = ptxid, pvout
        rp = os.path.join(work, "seize-pinned.json")
        json.dump(req, open(rp, "w"))

        # 1. Fail-closed when an offer-pinned seizure gives neither book nor rpc.
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp)
        check("an offer-pinned seizure with neither --book nor --rpc is refused",
              r.returncode != 0 and "neither `rpc` nor `book`" in r.stderr,
              r.stderr[-240:])

        # 2. Take is `signed` (not yet `live`) on the book -> refused.
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url)
        check("a take that is signed rather than live cannot be seized",
              r.returncode != 0 and "not live" in r.stderr, r.stderr[-240:])

        # Advance take to `live`.
        post_book("/v1/btc/upgraded", {
            "take_id": tid, "upgrade_txid": vtxid,
            "auth": R.sign_report(lsec, R.UPGRADED_TAG, tid, txid=vtxid)})

        # 3. Truly live and unpaid on both book and Sequentia RPC -> co-signed.
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url, "--rpc", seq_url)
        check("a live, unpaid loan passes both book and Sequentia RPC checks",
              r.returncode == 0, r.stderr[-240:])

        # 4. Negative controls: dust at repayment_spk or an expired REFUND spend
        # (no preimage in witness) must NOT block a legitimate seizure.
        repay_spk = ln.repayment_spk().hex()
        dust_tx = {"txid": "81" * 32, "vin": [],
                   "vout": [{"n": 0, "value": (debt_atoms - 1) / 1e8,
                             "asset": debt_asset,
                             "scriptPubKey": {"hex": repay_spk}}]}
        refunded_repay = {"txid": "82" * 32, "vin": [],
                          "vout": [{"n": 0, "value": debt_atoms / 1e8,
                                    "asset": debt_asset,
                                    "scriptPubKey": {"hex": repay_spk}}]}
        refund_spend = {"txid": "83" * 32,
                        "vin": [{"txid": "82" * 32, "vout": 0,
                                 "txinwitness": ["deadbeef", "c0" + "11" * 32]}],
                        "vout": [{"n": 0, "value": debt_atoms / 1e8,
                                  "asset": debt_asset,
                                  "scriptPubKey": {"hex": "0014" + "dd" * 20}}]}
        seq_state["tip"] += 1
        seq_state["blocks"].append({
            "hash": "%064x" % seq_state["tip"], "height": seq_state["tip"],
            "tx": [dust_tx, refunded_repay, refund_spend]})
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url, "--rpc", seq_url)
        check("wrong-amount dust and a refunded repayment without the preimage "
              "do not block a genuine seizure",
              r.returncode == 0, r.stderr[-240:])

        # 4b. The BORROWER publishes an offer of their own, under a lender key
        # of their own, whose `loan` carries this loan's payment hash and
        # commitment -- and takes it, leaving the take at `requested` for
        # ever. Matched on the borrower's key and a hash anyone can copy, that
        # take used to read as this loan's, and "not live" held off every
        # seizure of it.
        asec = A.new_secret()
        a_x = A.xonly_pubkey(asec).hex()
        bait = dict(offer_loan, lender_x=a_x, lender_prog="ab" * 20,
                    payment_hash=phash, h_w=h_w, borrower_x=borrower_x)
        bait_sig = R.sign_offer(asec, bait, "GOLD/USDX", 1)
        c_bo, bo = post_book("/v1/btc/offers", {
            "loan": bait, "lots": 1, "market": "GOLD/USDX",
            "offer_sig": bait_sig})
        check("the borrower's own offer is listed", c_bo == 200, str(bo))
        check("without the payment hash or commitment its signature does not "
              "cover", "payment_hash" not in bo.get("loan", {})
              and "h_w" not in bo.get("loan", {}), str(bo.get("loan"))[:200])
        h_w2 = hashlib.sha256(A.new_secret()).hexdigest()
        bptx = "79" * 32
        bln = BC.loan_from_dict(dict(bo["loan"], borrower_x=borrower_x, h_w=h_w2,
                                     borrower_prog="dd" * 20, borrower_ver=0))
        c_bt, bt = post_book("/v1/btc/take", {
            "btc_offer_id": bo["btc_offer_id"], "borrower_x": borrower_x,
            "borrower_seq_spk": "0014" + "dd" * 20,
            "borrower_prog": "dd" * 20, "borrower_ver": 0,
            "h_w": h_w2, "w_seq": 0, "prevault_txid": bptx, "prevault_vout": 0,
            "prevault_value": str(bln.prevault_value()),
            "reclaim_dest": dest, "reclaim_fee": 3000,
            "take_auth": R.sign_take(
                bsec, btc_offer_id=bo["btc_offer_id"], borrower_x=borrower_x,
                h_w=h_w2, borrower_prog="dd" * 20, borrower_ver=0,
                prevault_txid=bptx, prevault_vout=0)})
        check("and taken by the same borrower, parked at `requested`",
              c_bt == 200 and bt.get("status") == "requested", str(bt)[:200])
        c_bh, _ = post_book("/v1/btc/hash", {
            "take_id": bt["take_id"], "payment_hash": phash,
            "adaptor_point": apoint,
            "auth": R.sign_report(asec, R.HASH_TAG, bt["take_id"],
                                  payment_hash=phash, adaptor_point=apoint)})
        check("the real loan's hash cannot be reported onto it either",
              c_bh != 200, str(c_bh))
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url, "--rpc", seq_url)
        check("a borrower's spoofed take does not hold off the seizure of the "
              "real, live, unpaid loan", r.returncode == 0, r.stderr[-240:])

        # 5. Unreachable Sequentia RPC fails closed.
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--rpc", "http://127.0.0.1:1", "--allow-unlisted")
        check("an unreachable Sequentia --rpc fails closed",
              r.returncode != 0 and "could not be checked" in r.stderr,
              r.stderr[-240:])

        # 6. POST /v1/btc/repaid rejects a fabricated outpoint (400) and records
        # a genuine 0-conf repayment so `--book` alone blocks SEIZE.
        fake_txid = "84" * 32
        c_fake, r_fake = post_book("/v1/btc/repaid", {
            "take_id": tid, "txid": fake_txid, "vout": 0,
            "auth": R.sign_report(bsec, R.REPAID_TAG, tid,
                                  txid=fake_txid, vout=0)})
        check("POST /v1/btc/repaid rejects an outpoint not holding the repayment",
              c_fake == 400 and "repayment" in r_fake.get("error", ""),
              f"{c_fake} {r_fake}")

        repay_txid = "85" * 32
        repay_tx = {"txid": repay_txid, "vin": [],
                    "vout": [{"n": 0, "value": debt_atoms / 1e8,
                              "asset": debt_asset,
                              "scriptPubKey": {"hex": repay_spk}}]}
        seq_state["mempool"][repay_txid] = repay_tx

        # Direct `--rpc` blocks SEIZE on 0-conf mempool repayment even BEFORE
        # the borrower reports `/v1/btc/repaid`!
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--rpc", seq_url, "--allow-unlisted")
        check("direct Sequentia --rpc blocks SEIZE as soon as an unconfirmed "
              "repayment enters the mempool",
              r.returncode != 0 and repay_txid in r.stderr, r.stderr[-240:])

        c_rep, _ = post_book("/v1/btc/repaid", {
            "take_id": tid, "txid": repay_txid, "vout": 0,
            "auth": R.sign_report(bsec, R.REPAID_TAG, tid,
                                  txid=repay_txid, vout=0)})
        check("POST /v1/btc/repaid accepts a verified mempool repayment",
              c_rep == 200)
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url)
        check("the relay's recorded repayment blocks SEIZE via --book alone",
              r.returncode != 0 and "repayment" in r.stderr, r.stderr[-240:])

        # If an unconfirmed 0-conf repayment vanishes from the mempool (RBF
        # cancellation), the relay clears the unconfirmed hint so a borrower
        # cannot permanently block SEIZE without actually paying.
        seq_state["mempool"].pop(repay_txid, None)
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url, "--rpc", seq_url)
        check("a dropped 0-conf repayment clears and does not permanently brick SEIZE",
              r.returncode == 0, r.stderr[-240:])

        # Confirm the repayment in a Sequentia block (no borrower report needed).
        seq_state["tip"] += 1
        seq_state["blocks"].append({
            "hash": "%064x" % seq_state["tip"], "height": seq_state["tip"],
            "tx": [repay_tx]})
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--rpc", seq_url, "--allow-unlisted")
        check("direct Sequentia --rpc finds a confirmed unspent repayment via "
              "scantxoutset with no borrower report",
              r.returncode != 0 and repay_txid in r.stderr, r.stderr[-240:])

        # The borrower's payout is in no Bitcoin script, so a request can name
        # any program there with the sighash unchanged. With no lender-signed
        # offer (--allow-unpinned-strike), nothing upstream checked it: a
        # wrong one pointed the repayment check at an address nobody paid,
        # and an omitted one skipped the address checks entirely.
        def unpinned(**loan_over):
            q = dict(req, offer_sig="", loan=dict(req["loan"], **loan_over))
            q["sighash"] = BC.seize_sighash(
                BC.loan_from_dict(q["loan"]), vtxid, 0,
                b"\x00\x14" + b"\xee" * 20, 1000).hex()
            path = os.path.join(work, f"seize-unpinned-{len(loan_over)}-"
                                      f"{loan_over.get('borrower_prog', 'x')[:4]}.json")
            json.dump(q, open(path, "w"))
            return run_oracle(ocfg_path, "--sign-seize", "--request", path,
                              "--rpc", seq_url, "--allow-unlisted",
                              "--allow-unpinned-strike")

        r = unpinned()
        check("an unpinned request is still read at the address the borrower "
              "signed, and the repayment there refuses it",
              r.returncode != 0 and repay_txid in r.stderr, r.stderr[-240:])
        r = unpinned(borrower_prog="ab" * 20)
        check("a borrower_prog the lender substituted is refused, not checked "
              "at an address nobody paid",
              r.returncode != 0 and "cannot be derived" in r.stderr,
              r.stderr[-240:])
        r = unpinned(borrower_prog="")
        check("and an omitted one is refused rather than skipping the check",
              r.returncode != 0 and "cannot be derived" in r.stderr,
              r.stderr[-240:])
        q = dict(req, offer_sig="", take_auth="")
        path = os.path.join(work, "seize-unpinned-noauth.json")
        json.dump(q, open(path, "w"))
        r = run_oracle(ocfg_path, "--sign-seize", "--request", path,
                       "--rpc", seq_url, "--allow-unlisted",
                       "--allow-unpinned-strike")
        check("and so is one with no borrower acceptance to read it from",
              r.returncode != 0 and "cannot be derived" in r.stderr,
              r.stderr[-240:])

        # Now the lender claims the repayment on Sequentia (spending the UTXO
        # and revealing `t` in the witness) while omitting POST /v1/btc/claimed
        # during the 2-BTC-block MIN_ANCHOR_DEPTH wait!
        claim_txid = "86" * 32
        claim_tx = {
            "txid": claim_txid,
            "vin": [{"txid": repay_txid, "vout": 0,
                     "txinwitness": [t_sec.hex(), "20" * 32, "c0" + "33" * 32]}],
            "vout": [{"n": 0, "value": debt_atoms / 1e8, "asset": debt_asset,
                      "scriptPubKey": {"hex": "0014" + "cc" * 20}}]}
        seq_state["mempool"][claim_txid] = claim_tx
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--rpc", seq_url, "--allow-unlisted")
        check("direct Sequentia --rpc blocks SEIZE when the lender's CLAIM is "
              "in the mempool (even with no /v1/btc/claimed report)",
              r.returncode != 0 and "already claimed" in r.stderr
              and claim_txid in r.stderr, r.stderr[-240:])

        seq_state["mempool"].pop(claim_txid, None)
        seq_state["tip"] += 1
        seq_state["blocks"].append({
            "hash": "%064x" % seq_state["tip"], "height": seq_state["tip"],
            "tx": [claim_tx]})
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--rpc", seq_url, "--allow-unlisted")
        check("direct Sequentia --rpc blocks SEIZE after the lender's CLAIM "
              "confirms and spends the repayment UTXO during MIN_ANCHOR_DEPTH",
              r.returncode != 0 and "already claimed" in r.stderr
              and claim_txid in r.stderr, r.stderr[-240:])

        # And pignusd's own on-chain repayment watcher (`GET /v1/btc/takes?oracle_x=`)
        # detects the confirmed CLAIM with zero HTTP reports from either party,
        # blocking `--book`-only oracle seizure and serving `secret_t`!
        r = run_oracle(ocfg_path, "--sign-seize", "--request", rp,
                       "--book", book_url)
        _, tk_after = get(f"{book_url}/v1/btc/take/{tid}")
        check("pignusd syncs the on-chain CLAIM without lender/borrower HTTP "
              "reports, blocking --book SEIZE and publishing secret_t",
              r.returncode != 0 and "repayment" in r.stderr
              and tk_after.get("status") == "claimed"
              and tk_after.get("secret_t") == t_sec.hex(),
              f"{r.stderr[-200:]} | {tk_after}")

        # Finally, verify a 33-byte odd-length preimage `t33` (which satisfies
        # `OP_SHA256 <h> OP_EQUALVERIFY`) is also caught by `repayment_on_chain`.
        t33 = b"\x42" * 33
        ph33 = hashlib.sha256(t33).hexdigest()
        ln33 = BC.loan_from_dict(dict(BC.loan_to_dict(ln0),
                                      payment_hash=ph33,
                                      h_w=hashlib.sha256(b"\x99" * 32).hexdigest()))
        seq_state["tip"] += 1
        seq_state["blocks"].append({
            "hash": "%064x" % seq_state["tip"], "height": seq_state["tip"],
            "tx": [{"txid": "87" * 32,
                    "vin": [{"txid": "88" * 32, "vout": 0,
                             "txinwitness": [t33.hex(), "20" * 32]}],
                    "vout": []}]})
        from pignus.node import Node as _RpcNode
        found33 = BC.repayment_on_chain(_RpcNode(url=seq_url), ln33,
                                        scan_depth=10)
        check("an odd-length (33-byte) CLAIM preimage is also detected on chain",
              found33 is not None and found33["state"] == "claimed"
              and found33["secret_t"] == t33.hex(), str(found33))
    finally:
        for p in (oproc, bproc):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
        olog.close()
        blog.close()
        feed.shutdown()
        seq_srv.shutdown()


def main():
    # Every temp directory made here lands in this one, so anything left in it
    # at the end is a leak, and another run on the same machine is not.
    prev_tempdir = tempfile.tempdir
    root = tempfile.mkdtemp(prefix="pignus-oracle-")
    try:
        tempfile.tempdir = root
        work = tempfile.mkdtemp(prefix="pignus-oracle-")
        try:
            if service_checks(work):
                return 1
        finally:
            shutil.rmtree(work, ignore_errors=True)
        test_log_rotation()
        test_a_seizure_is_findable_however_old()
        test_documented_configs_start()
        test_seize_refuses_repaid_loan()
        test_frozen_feed()
    finally:
        tempfile.tempdir = prev_tempdir
        try:
            left = os.listdir(root)
            check("no test left a temp directory behind", not left, str(left))
        finally:
            shutil.rmtree(root, ignore_errors=True)
    print(f"\n{PASS} checks passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
