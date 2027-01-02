# Pignus

Non-custodial collateralised lending on Sequentia. Borrow one issued asset
against another -- or against native Bitcoin on the parent chain -- with the
loan's terms compiled into a covenant and enforced by the script interpreter
rather than by an operator. Restricted assets get weaker arrangements,
labelled as such.

Design and security analysis: [`docs/pignus-design.md`](docs/pignus-design.md).

## What it actually guarantees

A borrower locks collateral in one taproot UTXO with a NUMS internal key -- so
there is no key path -- whose only ways out are the four exits below.

| leaf | who | needs | does |
|---|---|---|---|
| `REPAY` | anyone | nothing at all | pay the lender the debt, return the whole collateral to the borrower |
| `LIQUIDATE` | anyone | an oracle attestation under the strike | pay the lender, keep the bonus, return the surplus |
| `DEFAULT` | anyone | an attestation, after maturity | the same seizure, at any price |
| `RECOVER` | anyone | a long timeout after maturity | sweep the whole collateral to the lender's pinned address: the oracle-liveness backstop |

No exit needs a signature. Every leaf reads what it enforces out of the
transaction and pays a destination baked into the address, which is what lets a
browser wallet drive all four -- a wallet can sign its own inputs, but not a
covenant leaf.

Every term -- both asset ids, the total repayment, both payout scriptPubKeys,
the oracle key, the price feed, the strike, the maturity, the bonus -- is a
constant inside those leaves, and the leaves are committed inside the taproot
output key. So the terms and the address are the same fact stated twice, and
that is what makes the one check below sufficient.

`REPAY` goes further: no oracle either, and no witness data at all. A solvent
borrower can always leave, whatever anyone else does.

### Vault version 2

Beside that vault, a loan can sit in a **version 2 vault**: one Simplicity
program, `templates/pignus_vault` of
[`sequentia-contracts`](https://github.com/ConcatenaLabs/sequentia-contracts),
with the loan's terms and its debt outstanding in a data leaf beside it and
the collateral read from the coin itself.

| path | who | needs | does |
|---|---|---|---|
| repay | anyone | a payment to the lender | reduces the debt in place, or closes the vault and returns the whole collateral |
| top-up | anyone | more collateral | the same vault, holding more |
| liquidate | anyone | the oracle's format-2 price over its live beacon, newer than the vault's last | only while under the threshold, only back to the target; the seizure is what the bonus allows at that price and the rest stays in the vault or goes to the borrower |
| call | anyone | the same, after maturity | at any health; the surplus is forced back |
| recover | anyone | a long timeout after maturity | the whole collateral to the lender |

Health is computed from the live collateral and the debt at 192 bits, so a
loan of any size works: there is no ceiling like the version 1 vault's
below. An old price cannot be replayed: a liquidation needs a beacon coin the
oracle has not rotated away, and an attestation newer than the last one the
vault used. A version 2 loan is taken from a version 2 offer, which opens
the vault on its terms; `docs/pignus-design.md`, section 10, has the whole of
it.

Pignus calls its collateral types tiers. **Tier A** is any unrestricted issued
asset in the covenant vault above, and is the design. Tiers B, C and D --
native Bitcoin, OpenAMP and OpenDAMP restricted assets -- are weaker on
purpose; each has its section below, and *What is trusted, and what is not*
says what each gives up. Section 8 of
[`docs/pignus-design.md`](docs/pignus-design.md) says why each is what it is.

## Getting it

```
git clone https://github.com/ConcatenaLabs/pignus
cd pignus
bin/pignus-cli --version
```

On the testnet:

- the page is `https://sequentiatestnet.com/lending/`. It signs nothing
  itself: the keys are in the wallet you connect there (the Sequentia web
  wallet, Ambra browser, Ambra mobile, or Sequentia Core through
  sequentia-connect; see *Using the page*);
- testnet assets come from `https://sequentiatestnet.com/faucet`;
- a source tarball of this repository is at
  `https://sequentiatestnet.com/download/`;
- problems go to `https://github.com/ConcatenaLabs/pignus/issues`.

Nothing to build and nothing to install: the commands are the scripts in
`bin/`, and Python 3.9 or later is all they need. Put `bin/` on your `PATH` if
you would rather write `pignus-cli` than `bin/pignus-cli` -- this document
writes the short form throughout.

Anything that derives an address also needs a Sequentia **source** checkout,
because that is where the proven covenant lives; `pignus-cli selftest` says so
plainly if it cannot find one. It looks beside this checkout at `../Sequentia`,
then at `~/Sequentia`, then at `vendor/sequentia`, and `SEQUENTIA_SRC` names
one anywhere. When `SEQUENTIA_SRC` is set it is the only place looked at: a
wrong path is reported, never silently replaced by one of the defaults.

```
git clone https://github.com/ConcatenaLabs/Sequentia ../Sequentia
bin/pignus-cli selftest
```

Commands that touch a chain need a node's RPC as well; the flags and the
`PIGNUS_RPC_*` variables are under *From the command line*. `show`, `quote`
and `address` need neither a node nor a wallet. `verify` needs a node to read
the funded output, unless `--spk` hands it the scriptPubKey, and never a
wallet.

## The one check

```
pignus-cli verify --terms loan.json --txid <funding> --vout 0
```

It rebuilds the vault address from the terms you agreed and compares it to the
output actually being funded, and it asserts the internal key is NUMS. A loan
whose debt is one atom different, or whose lender, oracle, market or strike has
been swapped, compiles to a different address and is refused.

`--txid` reads the output out of the utxo set with `gettxout`, so no transaction
index is needed. A vault that has already been spent is not in that set: check
one with `--blockhash <block>`, or with `--spk <hex>` if you have the
scriptPubKey directly. There are two vault layouts -- the four-leaf tree of a
directly originated loan and the single-leaf vault a funded offer creates -- and
the command accepts either and reports which one matched, or insists on one with
`--four-leaf` / `--single-leaf`.

Run this before signing anything, and again on the vault a take produced:
`offer-take` prints a record `--terms` reads, so the check is the same one
whether the loan came from a resting offer or was originated directly.
Everything Pignus claims reduces to it; a wallet or a book that skips it has
quietly reintroduced a trusted party.

## Using the page

**Connect a wallet** from the button at the top. The page offers the wallets
`wallet_connectors` names in `pignusd`'s config (all four by default), through
the same connector layer as SeqDEX (`web/shared/`, vendored from seqdex-web):
the Sequentia web wallet open in another tab of the same site, Ambra browser,
Ambra mobile paired by a code, and Sequentia Core on your own computer through
sequentia-connect. The page builds every transaction itself and the wallet
signs it through the provider protocol's `signPset`, after its own dialog shows
what you pay, what you receive and the fee. A wallet that keeps its coins in
its operator's tree (the web wallet in its default mode) is first asked to bring
what a transaction needs onto the chain (`prepareCoins`). A wallet that cannot
sign what the page builds is still shown connected, and every action says
which wallet to use instead. Without a wallet, everything can be read and the
page says how to connect one.

As a **lender**: open *Lend*, choose what to lend against what, set the amount
per loan, how many loans, the interest, the loan size as a share of the
collateral's value, the share at which a loan is liquidated, when loans are due
and how long the offer stays open, and press *Lend*. The money goes into an
offer covenant; borrowers take it while you are away, and what nobody borrowed
comes back with *Take it back* once the offer closes.

As a **borrower**: open *Borrow*, pick an offer and press *Borrow*. The page
shows what you get, what you put up, what you repay and when, and the price at
which the loan can be liquidated, before your wallet asks you to sign. *Loans*
lists yours first; *Open the loan* shows a loan's own page, with what happens
if it is not repaid or the price falls, how it ended once it has, and the terms
as the chain reads them behind a disclosure. Repay at any time until the vault
is spent -- before it is due, or after while nobody has called it in -- and the
collateral returns in the same transaction. For native Bitcoin, use the offers
*Against bitcoin*: the collateral waits in a pre-vault only you can take back,
from its abort height on, until you claim the principal.

A cross-chain loan is remembered in the browser and rebuilt from the book on
any device with the same wallet, and what the chain says is read directly:
that the collateral moved into the vault, that the lender claimed the
repayment, that the funding reached the chain at all. A report the lender's
responder never sent costs the borrower nothing. A take the lender never
answered, or whose funding was signed but never broadcast, has a button to
forget it; a funding this browser signed and did not send can be broadcast
later, after the release and both chains' deadlines are checked again.

A borrower's own risk is a price moving while their attention is elsewhere, so
the page says what needs a person, above everything else, for whichever seat
the wallet is in: a loan close to or under its strike (and for how long nobody
has liquidated it), one that has matured or whose oracle-free sweep has opened,
a maturity days away, a cross-chain repayment deadline coming up or a reclaim
fee the parent chain has outgrown; and for a lender, an expired offer with lots
untaken, a matured loan to call, a loan under its strike that nobody has taken.
Each carries the button, and says when the wallet could not pay for it. The
count goes in the browser tab's title, the one surface a background tab still
owns. Each tab has its own
link -- `#borrow`, `#lend`, `#loans`, `#more` after the page's address, and
`#loan/<loan id>` for a loan's page; `#repo` and `#v2` open *More*, and `#btc`
the offers against bitcoin -- so a runbook or a message can point at one, and a
reload lands where you were. *More* (shown when the wallet is in developer
mode, and from *More tools* at the foot of the page) holds version 2 loans, the
repurchase check and the check of a bitcoin loan ticket made by hand.

## Layout

```
pignus/compat.py         imports the PROVEN covenant and refuses a drifted one
pignus/terms.py          LoanTerms: the agreement, the address, and verify_funding()
pignus/oracle.py         attestation format, signing, verification, price quoting
pignus/beacon.py         an oracle's beacon on chain: live or not, funding, rotations
pignus/sequentia_oracle/ the attestation formats' reader and golden vectors,
                         vendored from sequentia-oracle (PIN.json)
pignus/vault.py          every transaction: fund/take/withdraw an offer, the four
                         exits, explicit-coin preparation for node wallets
pignus/fees.py           a fee in any asset, from the node's exchange rates
pignus/watcher.py        reconcile loans AND offers to the chain; name each exit;
                         discover loans from take witnesses; catch ghosts; give
                         a poll up on a node that stops answering
pignus/book.py           the loan book: discovery, nothing else
pignus/offers.py         funded resting offers (the node repo's pignus_offer.py)
pignus/btc_collateral.py native BTC collateral (Tier B): the pre-vault, the
                         vault, and both chains' legs of a cross-chain loan
pignus/btc_relay.py      what a relay may and may not be believed about: the
                         signatures on every offer and every lender's report
pignus/adaptor.py        BIP340 signing and verification, and the Schnorr
                         adaptor signatures the DLC settlement uses
pignus/dlc.py            DLC primitives for settling BTC collateral at maturity;
                         a library, used by nothing else here
pignus/btcscript.py      the Bitcoin script and taproot primitives Tier B needs
pignus/openamp.py        Tier C pledges at an OpenAMP policy server
pignus/repurchase.py     Tier D: the OpenDAMP repurchase, labelled as one, never a loan
pignus/vault2.py         version 2 loans, of one oracle or a threshold of three:
                         terms, addresses, the rule, every spend finished by
                         seqc, the next state read off a spend, and the five
                         points shown before signing
pignus/bonds.py          each oracle's bond: its published terms, its scripts
                         recomputed, its coins counted on the book's node
pignus/watcher2.py       follow version 2 offers and vaults from coin to coin,
                         a take's borrower off its witness, undo what a reorg
                         removed
pignus/service_v2.py     pignusd's /v2/offers, /v2/loans, /v2/beacon, /v2/bonds
                         and /v2/records
pignus/liquidator_v2.py  the liquidator's round over version 2 loans
pignus/cli_v2.py         pignus-cli's v2-* commands
pignus/sequentia_contracts/ the version 2 vault and offer templates, of one
                         oracle and of a threshold, the oracle bond template
                         and the address mirror, vendored from
                         sequentia-contracts (PIN.json)
pignus/node.py           a thin JSON-RPC client; many calls in one round trip
pignus/ratelimit.py      the token bucket both daemons ration unauthenticated
                         requests with, in one place rather than a copy each
bin/pignus-oracle        sign prices on a timer and publish them
bin/pignusd              the loan book, the watcher, the cross-chain relay, and
                         the page at /lending/
bin/pignus-cli           selftest, quote, propose, show, address, verify, status,
                         loans, offers, explain, check-attestation; with a node
                         wallet:
                         offer-fund, offer-publish, offer-take, offer-delist,
                         offer-withdraw,
                         loan-export, repay, liquidate, default, recover; v2-*
                         (version 2 loans); btc-* (Tier B, both chains);
                         pledge-* (Tier C); repo-* (repurchase)
bin/pignus-liquidator    one liquidator among however many people run one
bin/pignus-standing      keeps an offer open in every market, from a lending
                         wallet named for it, and renews it before it closes
web/                     the browser client pignusd serves: pignus.js, offer.js,
                         repurchase.js, pset.js, flows.js, wallet.js, alerts.js, app.js,
                         for Tier B btc.js, adaptor.js, btcborrow.js, and for
                         version 2 v2.js with the v2_vectors.json it pins to
deploy/                  systemd units (oracle, book, cross-chain responder,
                         standing offers),
                         example configs, DEPLOY.md
docs/pignus-design.md    the design and security analysis
docs/api.md              every HTTP endpoint the book and the oracle serve
```

There is one **proven** implementation of the covenant, in the node
repository's `test/functional/pignus_covenant.py`, proven against a node by
`feature_pignus_vault.py`. This package imports it rather than porting it: a
port that differs by a single byte derives a different address, and the failure
mode of a wrong vault address is collateral nobody can ever spend.
`pignus/vectors.json` exists for implementations that genuinely cannot import
Python. The browser is that second implementation -- `web/pignus.js` and
`web/offer.js` for the covenant, `web/repurchase.js` for the repurchase vault,
`web/btc.js` and `web/adaptor.js` for the parent chain -- each pinned byte for
byte to vectors the proven Python emits (`pignus/vectors.json`,
`web/btc_vectors.json`, `web/adaptor_vectors.json`), and the page refuses to run
if the loan pinning fails. `compat.verify_builder()` uses the vectors here as a
tripwire, refusing to derive addresses from a builder that has changed; it runs
the first time any process loads the covenant, so a drifted checkout is caught
before an address is derived from it rather than after.

The book follows the chain on its own. An offer's coin is watched; when it is
taken, the borrower's payout program is read out of the take witness, the new
vault is registered as a loan, and the offer moves to its remainder. A loan
taken by any wallet, through the page or not, turns up on the page, provided the
take is within the watcher's scan depth (`rescan_depth` blocks); after a longer
outage, start the daemon once with `--rescan-from <height>`.

## From the command line

Everything the page does, from a node wallet. Each command derives the address
it acts on from the terms and checks it against the coin before building
anything; the fee options below say how fees are priced and coins prepared.

`pignus-cli loans --book <url> --mine` and `pignus-cli offers --book <url>
--mine` list the loans and offers this wallet is party to, deciding "mine" the
way the page does: by matching each record's payout programs against the
wallet's coins and payout address. Both exit 4 when something of yours needs a
person, so either one in a cron job that mails you is a monitor. `pignus-cli
status --terms loan.json --book <url>` adds the book's price, health and
`liquidatable_since` to the reconciliation without anybody typing `--price`,
and `--watch` keeps going, printing a line whenever the state, liquidatable,
matured or recover_open changes.

```
pignus-cli offer-fund --market GOLD/USDX --principal 100 --lots 3 \
    --interest 3 --open-ltv 50 --liq-ltv 75 --term-days 30 --rpc-wallet me
pignus-cli offer-take --offer <id> --rpc-wallet me
pignus-cli repay | liquidate | default | recover --loan <id> --rpc-wallet me
pignus-cli offer-delist  --offer <id> --token <manage token>
pignus-cli offer-withdraw --offer <id> --rpc-wallet me
```

`offer-delist` and `offer-withdraw` are different acts. Delisting takes the
book's advertisement down so nobody new takes the terms, and touches no coin;
withdrawing brings the principal itself back, and only once the offer's expiry
has opened. A delisted offer's record stays in the book, hidden from the board,
because it is the only copy of the terms the refund is built from;
`offer-withdraw` finds it by id, and the page keeps it under "mine" with its
Withdraw button. Nothing returns on its own. The manage token printed when the
offer is listed (by `offer-fund`, or by `offer-publish`) is served once and
stored only as a hash, so a lender who loses it waits for the expiry.

`pignus-cli <command> --help` is the complete list of options for any command.
What shapes an offer is worth having here:

| flag | what it sets |
|---|---|
| `--principal` / `--lots` | lent per loan, and how many loans the one coin holds |
| `--interest` | percent over the whole term (default 3) |
| `--open-ltv` / `--liq-ltv` | the loan-to-value a loan opens at and the one it liquidates at (default 50 and 75) |
| `--term-days` / `--offer-days` | the term, and how long the offer stays open (default: the term) |
| `--bonus` | the liquidation bonus, percent (default 5) |
| `--borrower-ver` | the witness version borrowers are paid out at: 0 for a bech32 extension wallet (the default), 1 for taproot. It is part of the offer's address, so it cannot be changed afterwards |
| `--oracles` / `--oracle-threshold` | an m-of-n oracle set, below; the threshold defaults to all of them |
| `--memo` | a note kept in the terms |
| `--no-publish` | fund the offer without listing it on the book |

`--book` names the pignusd to read markets and offers from (default
`http://127.0.0.1:8741`, or `PIGNUS_BOOK`). The node wallet that signs is named
by `--rpc` (default `http://127.0.0.1:18776`, the RPC port of the binary's
default chain; `PIGNUS_RPC_URL`), `--rpc-wallet`, and either `--rpc-cookie` or
`--rpc-user`/`--rpc-password`. Every one of them also reads a `PIGNUS_RPC_*`
environment variable, which is where credentials belong: a command line is
readable by every process on the machine.

Every command that composes a covenant transaction takes the same three fee
options. `--fee-asset` and `--fee-amount` name the asset and the atoms; the
default is the asset already being spent, and failing that anything held with a
published rate. Nothing falls back to a privileged asset, because there is not
one. `--prep-fee-asset` names the asset for the preparing sends -- the ones that
give the wallet explicit coins, since a covenant cannot spend a blinded input
and a node wallet's change is blinded -- and defaults to `--fee-asset`. The
cross-chain `btc-*` commands take `--fee-asset` on its own, their Sequentia legs
being one plain payment each. `--dry-run` broadcasts nothing at all, preparing
sends included. Most commands then print the transaction hex. `offer-fund` and
`offer-take` print the terms instead, because the transaction they would build
needs explicit coins that only a real preparing send produces; `repo-fund`
prints the address and the amounts. In every case nothing left this machine.

`liquidate` and `default` take their price from the book, or from
`--attestation`, `--attestations` (for an m-of-n loan) or `--oracle`. It is
verified locally against the key the **vault** bakes in either way, and refused
if it was signed more than `--max-attestation-age` seconds ago -- 600 by
default, `--allow-stale` to build against an older one anyway. Tapscript can
tell that an attestation is newer than the loan but not that it is recent, so
recency is checked off chain by whoever builds the spend, or not at all.

`pignus-cli --version` prints the version and `--debug` re-raises with the
traceback instead of a one-line message. A command exits 0 when it is done, 1
for an error, 2 for REFUSED -- a check failed, and nothing was built or
broadcast -- 3 when the covenant builder could not be loaded or has drifted
from the golden vectors, and 4 when a check command ran and found a state that
is not safe to act on. Status 2 is the one worth scripting against: it is the
promise that nothing happened. Status 4 is what `loans --mine`, `offers
--mine`, `btc-responder-status`, `pledge-seize`, `repo-verify` and
`repo-settle --inspect` report; each section says which states earn it.

A loan does not need the book at all. `--loan <id>` is a convenience that looks
the terms up; with the terms file in hand, `pignus-cli repay --terms loan.json
--txid <vault txid> --rpc-wallet me` closes it against nothing but a node.
`pignus-cli loan-export` writes that file out of the book for keeping.

After a loan closes, `pignus-cli explain` reads the ending back off the chain:
which exit was taken, the attested price behind a seizure, checked against the
key the vault itself bakes in, and what the transaction actually paid each
party against what the terms say that price buys. With `--terms` and `--txid`
it does that against your own node and nothing else; with `--loan <id>` it
returns the book's verdict, and says so, since a book is the party that
computed it.

### Prices

A price is **debt-asset atoms per collateral-asset atom, scaled by
`price_scale`** (default `1e5`). Quoting per atom is what keeps the covenant
ignorant of either asset's decimals.

```
pignus-cli quote --market GOLD/USDX --collateral-ref 3000 --debt-ref 1
```

prints `300000000`: 3,000 USDX atoms per GOLD atom once the 1e5 scale is
divided out, i.e. 3,000 USDX per GOLD. Beside it comes `strike_at_liq_ltv`, the
strike a loan opened at `--open-ltv` (50% by default) would need for each of the
usual liquidation ratios -- the same arithmetic `offer-fund` does, so a lender
can see the number before committing to it.

### Size limit

The seizure forms `gross * price_scale` on chain, and `OP_ADD64` aborts on
64-bit overflow, so at 8 decimals and the default scale one loan caps at about
**878,000 units** of the debt asset. Lower `price_scale` to `1e4` or `1e3` for
~8.8M or ~88M, trading price precision for size. The builders assert the bound
at construction, so a loan that could not be liquidated cannot be created.
A version 2 loan has no such limit: its program compares products of three
64-bit numbers at 192 bits.

### Threshold oracles

An m-of-n loan bakes in several independent oracles and needs `threshold` of
them to agree before it can be liquidated:

```
pignus-cli offer-fund --market GOLD/USDX --principal 100 \
    --oracles book --oracle-threshold 2 --rpc-wallet me
```

`--oracles book` uses every oracle the book quotes against; the CLI, the
liquidator and the browser all assemble the threshold witness.

The threshold is a constant inside the vault's leaves, so it can never be
lowered afterwards, and that cuts both ways. A 1-of-n is WEAKER than a single
oracle, because any one of the keys can liquidate alone; the CLI refuses it and
the page never offers it. An n-of-n is the other end: while any single one of
those oracles is down, the loan cannot be liquidated at all until maturity -- the
lender's backstop still works, but the price-driven exit does not. Both the
CLI and the page say so at the moment the choice is made, which is the only
moment it can be changed.

### Running a liquidator

Liquidation is a permissionless race. Every racer must pay the lender in full
and return the borrower's surplus, so the borrower and the lender are
indifferent to who wins, and the bonus is what prices the race. Nothing about
running one is privileged, and nothing on the testnet runs one for you.

```
pignus-liquidator --book http://127.0.0.1:8741 --rpc http://127.0.0.1:18776 \
    --rpc-wallet liquidator --taker-address <addr> --dry-run --once
```

**Always start with `--dry-run --once`**: it reports what it would do and
touches nothing.

| flag | what it does |
|---|---|
| `--book` | a pignusd to read LIVE loans from, re-read every round, so a loan that appears while it runs is watched too |
| `--oracle URL` | an oracle to read prices from, repeatable; needed when there is no book, and worth adding for loans baked to a key the book does not quote |
| `--loans FILE` | a JSON list of `{"terms": …, "txid": …, "vout": 0, "single_leaf": bool}` instead of a book |
| `--taker-address` / `--taker-spk` | where seized collateral is paid |
| `--fee-asset` / `--fee-amount` | the fee asset and atoms; by default the debt asset being spent, else anything held with a published rate |
| `--min-profit ATOMS` | skip a seizure whose collateral, at the attested price, is worth less than this much more than the debt it pays AND the network fee it costs (default 0: never at a loss). The fee is priced with the same call the spend will use, so the two cannot drift. On a version 2 loan the transaction is composed at exactly the fee the decision was made at; when the wallet must first prepare explicit coins for it, the preparing transaction is built and funded first, and the fee it actually carries is priced into the decision before it is signed or broadcast (a preparation that would take the profit under the floor is never sent); and the finished transaction's own fee, repayment and seizure are checked against the floor -- with the preparing fee actually paid counted as a cost -- before it is signed |
| `--max-attestation-age S` | ignore a price signed longer ago (default 600); the covenant cannot check recency, so the spender must |
| `--allow-stale` | act on older prices anyway |
| `--call-due` | also call loans past maturity, through DEFAULT |
| `--interval` / `--once` | how often a round runs, or run one and stop |

`--book` or `--loans` is required, and `--oracle` as well whenever there is no
`--book`. The RPC flags take the same
`PIGNUS_RPC_*` environment defaults as `pignus-cli`, so credentials need not be
on the command line.

Every attestation is verified here against the key **that loan** names and at
the scale **that loan** computes with, not against whichever oracle served it: a
price signed by another key, or quoted at another scale, is a number about a
different loan.

The wallet must hold the **debt** asset -- a liquidator pays the lender in full
out of its own pocket and keeps collateral worth more -- plus enough of some
asset with a published exchange rate to pay the fee.

With `--book`, each round also reads the book's live version 2 loans
(`/v2/loans`). For each one it fetches the vault's coin from its own node and
recomputes its script from the terms and the state; checks the oracle's
format-2 record against the key, the pair and the precision the vault pins;
finds a coin of the record's beacon on its own node and rebuilds that
epoch's recreate leaf from the oracle's beacon log (`/v2/beacon`); and, when
the vault is under its threshold, repays what brings it back to its target
and keeps the seizure the bonus allows. The program is run against the final
transaction by `seqc` (see *Version 2 from the command line*), and the fee is
paid in the debt asset. A liquidation's lock time is the attestation's time,
so the chain's median time must have passed it. The median time runs about six
blocks behind the tip, and an oracle signs more often than that, so the
liquidator takes the oracle's newest record the median time has passed (newer
than the vault's last, under a beacon still live) from the records the book
keeps (`/v2/records`): a fall in price is acted on about six blocks after it is
signed. `--call-due` calls version 2 loans past maturity as well.

### Version 2 from the command line

Every version 2 spend is finished by `seqc`, the command line of
[`sequentia-contracts`](https://github.com/ConcatenaLabs/sequentia-contracts)
that compiles, satisfies, prunes and runs a program against the final
transaction. Build it there (`cargo build --release --bin seqc`) and set
`PIGNUS_SEQC` to `target/release/seqc`, or keep that checkout beside this one.

```
pignus-cli v2-offer-fund --market GOLD/USDX --collateral-asset GOLD --debt-asset USDX \
    --precision 8 --lot 200000000000000 --debt 210000000000000 --collateral 100000000000 \
    --lots 2 --book http://127.0.0.1:8741 --rpc-wallet lender --yes
pignus-cli v2-offers --book http://127.0.0.1:8741
pignus-cli v2-take --offer <id> --book http://127.0.0.1:8741 --rpc-wallet borrower
pignus-cli v2-topup --loan <id> --amount 10000000000 --book http://127.0.0.1:8741 --rpc-wallet me
pignus-cli v2-repay --loan <id> --amount 50000000000000 --book http://127.0.0.1:8741 --rpc-wallet me
pignus-cli v2-repay --loan <id> --all --book http://127.0.0.1:8741 --rpc-wallet me
pignus-cli v2-show --loan <id> --book http://127.0.0.1:8741
pignus-cli v2-recover --loan <id> ... ; pignus-cli v2-refund --offer <id> ...
```

A loan of several oracles is the same with `--oracles book --oracle-threshold 2`
on `v2-offer-fund` (or two or three keys in place of `book`, and
`--beacon-assets` when the book does not know them): the offer opens vaults of
sequentia-contracts' `templates/pignus_vault_threshold`, liquidated on a price
record at least that many of the oracles signed alike, each under its own
beacon. Every other command takes such a loan as it takes any other.

Before any spend is signed the command prints the five points: the template,
known here by its hash; every script the spend spends or creates, recomputed
here from the terms and the state; the program, run against the final
transaction; the path, the terms by role and the wallet's own balance
changes; and the key, which is none, because no path signs with a contract key
and the wallet signs only its own inputs. It signs only with `--yes` or a typed
`yes`, and refuses when a point does not hold. A fee is paid in the asset the
spend moves: the debt asset for a take, a repayment and a liquidation, the
collateral for a top-up and a recovery.

The book finds a version 2 loan by itself when an offer is taken: the
borrower's payout script hash is read out of the take's witness and accepted
only when the vault it derives is the take's output. A close pays the
borrower's whole script, which the chain does not show, so `v2-take`
registers it with the book; a borrower who took an offer another way passes
`--borrower-address` to `v2-repay --all`.

The page shows version 2 offers and loans on its *Vault v2* tab, each script
recomputed in the browser and each loan's health judged there, with the five
points and the command for each action. A take, a repayment and a top-up can
also be signed from the page: it composes the spend and the wallet
extension's contract engine funds it from the wallet, runs the program
against the final transaction, shows its own five points and signs. A loan of
several oracles is shown and signed the same way, 2-of-3 with the record its
oracles signed alike: the wallet's engine carries the threshold templates as
well as the single-oracle ones.

The same tab lists the oracles the book quotes with each one's bond (asset,
amount, and whether it is bonded, in notice or absent), and each offer and
loan shows its own oracles' bonds. A bond is slashed by two of its oracle's
attestations of one pair and time at two prices; it does not deter a single
consistent false price.

### Native BTC collateral (Tier B, cross-chain)

Borrow a Sequentia asset against real Bitcoin. The collateral sits on Bitcoin,
the debt on Sequentia, and **one hash appears in both chains' scripts**: the
Bitcoin vault's `RECLAIM` leaf demands the secret behind it alongside both
parties' signatures, and the Sequentia repayment can only be taken by publishing
that same secret. So repaying and reclaiming are one act, and the borrower can
check that for themselves rather than being asked to believe it -- the hash they
repay against is the hash their release is built on.

Origination is atomic, because otherwise it is a gift: the collateral waits in a
pre-vault the borrower can take back, the principal is paid into an output only
the borrower can open, and opening it publishes the secret that moves the
collateral into the vault. Neither side ever holds both, and the only party
exposed to a loss rather than a delay is a lender who goes offline in the middle
of it.

`pignus-cli btc-check` prints where a loan stands on both chains and whose move
it is next. When the collateral has left the vault it also names WHICH of the
three leaves spent it -- reclaim, seizure or the lender's timeout sweep -- read
out of the spend's own witness, because the three mean opposite things to a
borrower and only one of them is good news.

The page and the CLI are two routes, not one. A loan begun in the browser is
finished in the browser, because its secret lives in the wallet that began it; a loan
begun with `btc-offer-take` is finished with the `btc-*` commands and the
ticket file it wrote. Neither can pick up the other's loan.

A borrower does all of this in the browser at `/lending/`. From the command
line, it is a two-party handshake, one command per move, with a `ticket` JSON
passed between the parties (public state only, never a key or a secret):

```
pignus-cli btc-keygen --out lender.key            # each party once
pignus-cli btc-propose --lender-key lender.key --oracle-x <x> \
    --btc-amount 100000 --debt-asset <id> --debt 5250000000 \
    --principal 5000000000 --lender-prog <hex> --market BTC/USDX \
    --strike <debt atoms per collateral atom, scaled> \
    --recover-after <btc-height> --abort-after <btc-height> \
    --repay-deadline <seq-height> --d-refund <seq-height> --out loan.json
pignus-cli btc-prepare  loan.json --borrower-key borrower.key \
    --borrower-prog <hex> --btc-rpc ...   # fund the pre-vault, unbroadcast
pignus-cli btc-release  loan.json --lender-key lender.key   # draw the secret,
                                                            # publish its hash,
                                                            # sign the release
pignus-cli btc-originate loan.json --borrower-key borrower.key --btc-rpc ...
pignus-cli btc-disburse loan.json --rpc ...       # lender: pay the principal
pignus-cli btc-claim-principal loan.json --borrower-key borrower.key --rpc ...
pignus-cli btc-upgrade  loan.json --lender-key lender.key --btc-rpc ...
pignus-cli btc-repay    loan.json --rpc ...       # borrower: pay the hashlock
pignus-cli btc-claim    loan.json --lender-key lender.key --rpc ...   # reveals t
pignus-cli btc-reclaim  loan.json --borrower-key borrower.key --rpc ... --btc-rpc ...
```

The order matters and is not a matter of taste. The vault's address commits to
the lender's hash, so the borrower cannot sign the move into it until the lender
has drawn the secret; and the lender cannot start the loan until the borrower
has opened the principal, which is what publishes the secret `btc-upgrade`
needs. Every step before `btc-originate` commits nothing at all. `btc-check`
names the next move at each stage, so the sequence need not be memorised.

`btc-disburse` waits for the collateral to be buried in proportion to what is
lent against it. The principal stays payable once it is sent, so a borrower who
reorganizes Bitcoin deeper than the pre-vault and double-spends it keeps the
collateral and opens the principal too:

| collateral (`btc_amount`) | least Bitcoin confirmations |
|---|---|
| under 0.1 BTC | 2 |
| from 0.1 BTC | 3 |
| from 1 BTC | 6 |
| from 10 BTC | 12 |
| from 100 BTC | 24 |

An amount exactly on a threshold takes the deeper number. `--disburse-conf`
asks for more; a number under the floor is refused, and `--force` does not lift
it. Leave room for the wait when choosing the deadlines: 24 blocks is about four
hours, and no principal is paid within two hours of `d_refund`. Each loan is
measured alone, so a lender with several lots open to what may be one borrower
should ask for the depth their sum would need. The floors make the loss
expensive, not impossible: nothing in the principal's own output yet checks
that the collateral is still there when the borrower opens it.

`btc-claim-principal` tells the book where the principal was claimed; give
`btc-repay` a `--borrower-key` and it does the same for the repayment. Nothing
depends on it -- the
lender's responder reads both off the chain -- but it saves that scan and keeps
the borrower's own page from showing a loan as running after they have paid it.

`--borrower-prog` and `--borrower-ver` are the borrower's Sequentia payout
program -- where the principal is paid and where a repayment refunds to -- and
`--lender-prog` and `--lender-ver` the lender's; both are 20 bytes at witness
version 0 and 32 at version 1, and both are baked into addresses, so neither can
be changed afterwards. `pignus-cli payout-program --rpc-wallet <name>` prints a
fresh one from a node wallet in exactly this form. `--reclaim-address` is the
Bitcoin address the collateral comes back to, a fresh one from the wallet by
default.

The rest of an offer's terms come from the book it is published to.
`--oracle-x` is the first entry of `GET /v1/oracles` there, `--debt-asset` is
the asset id `GET /v1/markets` shows for the market, and `--strike` is what
`pignus-cli quote` computes for the liquidation price. The four deadlines are
block heights, judged against both chains' tips (`height` and `btc_height` in
`GET /v1/markets`) by the publish command, by the relay, and by every
responder, all with the same rules: `d_refund` at least two hours ahead;
`abort_after` at least a day after `d_refund`; `repay_deadline` at least a day
after `d_refund` plus the two-hour claim margin; `recover_after` at least a
day after `repay_deadline`, and past `abort_after`. Because the heights are
absolute, the offer leaves the board two hours before `d_refund`, and a take
made later has a shorter term than an earlier one.

**The Bitcoin fees are asked of the node, not assumed.** `--feerate` prices the
funding in sat/vB and, left unset, comes from `estimatesmartfee`; so does
`--upgrade-fee`, which is what the pre-vault holds on top of the collateral so
the move into the vault can pay for itself even if the borrower has gone by
then. A constant in either place would be a transaction that confirms when the
parent chain is quiet and sits in the mempool when it is not. `--btc-fee` is
the flat satoshi fee the transactions spending the vault carry.

A funding that does not confirm is not a delay here; it is a loan that never
starts. The funding is
broadcast after the borrower has already signed the move into the vault, so a
funding stuck in the mempool leaves their collateral committed with no way out
until `abort_after`. And the upgrade is signed in advance by both parties,
spends a covenant leaf and sets a final sequence, so it can be neither replaced
nor paid for by a child: **whatever an offer commits to is the only fee that
move will ever have.** An offer published when fees were low is an offer whose
loans cannot be started when they are high, which is why `btc-offer-take`
refuses one whose fee has fallen far behind the chain and says by how much --
and why the page refuses it too, at the same threshold, before a borrower has
committed any Bitcoin.

Fees can rise after the take, though, and then a lender is right not to pay a
principal into a loan whose start cannot confirm. That leaves a borrower with
collateral committed and nothing moving, so both sides are told: the lender's
`btc-responder-status` reports a take that has waited on one reason for hours
as needing attention, and the borrower's page reads the same two numbers -- the
offer's fee, and what this book says Bitcoin is charging -- and says the loan
may never start and that the collateral comes back at `abort_after`. Neither
depends on the other side saying anything.

Several of these commands refuse before they act -- terms whose deadlines leave
no margin, a claim too shallow to spend against, a timelock that has not opened
-- and take `--force` to proceed anyway. Read what the refusal said before using
it: those checks are most of what stands between an over-collateralised loan and
a stall that pays the other side.

The other endings: `btc-seize-sighash` / `btc-seize` (lender + oracle),
`btc-timeout` (lender, after the term), `btc-refund` (borrower, if the lender
never claims the repayment), `btc-abort` (borrower, if the principal never
came), `btc-refund-principal` (lender, if the borrower never claimed it). The
trust model, the exposure at each step and why liquidation needs the oracle to
co-sign on the Bitcoin side are in the design doc, section 7.

A seizure is the one move that needs a third party while a loan is live: there
is no covenant on the Bitcoin side, so the oracle's signature *is* the decision.
`btc-seize-sighash --out --book` writes a request carrying the loan, the
lender's signed offer, and the borrower's own acceptance of it; the oracle
operator co-signs it with `pignus-oracle
--sign-seize --request`, and both the signature and the attestation behind it
are published at the oracle's `/v1/seizures` -- so a seizure that was not
justified is visible to anyone afterwards, which is the whole of the
accountability this tier has. Two signatures pin the strike, because it is in
no Bitcoin script: the lender's signature over the offer, and the borrower's
acceptance of it (`take_auth`, fetched from the take), which ties the strike to
the offer id the borrower signed. The oracle refuses a request missing either.
`deploy/DEPLOY.md` has the procedure.

Because the decision is a signature rather than a script, it can happen at any
moment and nothing on Sequentia records it. The page therefore reads the
Bitcoin vault itself, as `btc-check` does, and a loan whose collateral has left
it stops offering Repay: repaying after a seizure pays the debt for collateral
that is already gone.

The borrower's only forward warning is the distance to the strike. The page
shows every live cross-chain loan's strike and its health -- the current price
over that strike, from the loan's own market -- and marks one whose health has
gone under 1.00 as seizable now. A loan whose market has no current price shows
no health at all rather than a zero, which would read as the opposite of what
it means.

#### Through the book

Passing a ticket by hand is fine for two people who already know each other. To
be found by strangers, a lender publishes an offer on a `pignusd` and keeps a
responder running against it:

```
pignus-cli btc-offer-publish --config responder.json --market BTC/USDX \
    --oracle-x <x> --strike <price> --btc-amount 100000 \
    --debt-asset <id> --debt 5250000000 --principal 5000000000 \
    --lender-prog <hex> --lots 3 \
    --recover-after <btc-height> --abort-after <btc-height> \
    --repay-deadline <seq-height> --d-refund <seq-height>
pignus-cli btc-respond --config responder.json --watch
```

The command judges the four heights against both chains' tips and prints how
much headroom each margin has, warning under two days: the parent chain does
not keep a steady pace, and an offer whose headroom runs out is expired by the
book, with the reason on its record. `deploy/DEPLOY.md` gives heights that
keep one on the board for days.

The responder signs releases, pays principals once the collateral is confirmed,
starts loans as borrowers claim them, and takes back what nobody claimed. Its
configuration file carries the node credentials and the path to the lender's
key, so nothing secret is on the command line, where every user on the machine
can read it. `deploy/responder.example.json` is the starting point and
`deploy/pignus-btc-responder.service` runs it. It also keeps a state file, which
is what stops a principal being paid twice after a crash: back it up with the
key.

| flag | what it does |
|---|---|
| `--config` | the JSON holding the key, both nodes' credentials and the state file; `deploy/responder.example.json` names every key |
| `--watch` / `--interval` | keep running, and how many seconds between passes (default 5) |
| `--disburse-conf` | Bitcoin confirmations required on the collateral before a principal is paid, as a minimum across every loan (default 2, and never less: the shortest depth that survives an ordinary one-block reorg). A loan whose size needs more waits for its own floor whatever this says; the table beside `btc-disburse` above lists them |
| `--claim-depth` | Sequentia confirmations required on a borrower's claim before their collateral is moved into the vault (default 6) -- and, whatever this says, the Bitcoin block that claim is anchored to must be two deep, so the effective wait is the longer of the two |
| `--scan-interval` | seconds between chain scans for a repayment whose borrower never said where it landed (default 300) |
| `--fee-asset` | what the Sequentia legs pay their fee in (default: the debt asset) |
| `--state` | where it records what it has already done (default: beside the key) |

The Sequentia wallet the config names must be loaded on the node -- put it in
the node's `wallet=` configuration so a restart reloads it -- and hold the debt
asset for every lot on offer plus an asset with a published fee rate. The
responder refuses to start when it cannot reach the wallet, and will not sign a
release the wallet could not pay.

A lot this key has signed a release for stays committed until this key's own
Bitcoin node says the pre-vault is not there. A relay that calls the take
`expired`, or a signed take past its unfunded window, frees the lot only on
that answer: a node that cannot be asked -- timed out, restarting, not
configured -- keeps the lot held until the take's six-hour signed window or
the principal's refund height ends it.

With `--sign-only` the responder signs releases and does nothing else, and
needs no wallet. It still needs read-only RPC to both nodes, because it signs
nothing it cannot check the deadlines of, and the deadlines are measured from
both chains' tips.

`pignus-cli btc-responder-status` prints what a lender's responder has done
and what each take is waiting on and for how long, read-only and safe against a
running one; it exits 4 when something needs attention. Most reasons clear
within a block or two. A take that has waited on one reason for longer than
`--waiting-hours` (default 6) is reported as needing attention, because a
borrower's collateral is committed behind it. Every wait and every recorded
failure carries the time it began. Five steps clear the failure recorded before
them and the wait for that step, if there is one: paying the principal, starting
the loan, claiming the repayment, publishing the secret, and taking back an
unclaimed principal. Smaller steps on the way, such as reserving a payment hash,
do not clear a failure, and a wait for a different step stays, with its age.
`btc-responder-clear` is the one recovery a
responder cannot make for itself: telling it that a send it recorded as
in-flight never went out. `btc-responder-clear --take <id>`, given node
credentials, checks the chain first and refuses without them unless
`--force`; when the payment IS on chain, `--found <txid:vout>` records it
instead. It takes the responder's own lock, so it cannot run against a live
one. The same command
with `--write-off "<why>"` records that this key can do nothing more about a
take, so it is reported as written off rather than as needing a person; a
take with a paid principal and no claim of its repayment needs `--force` as
well, since no pass will claim it once it is written off.

Give `btc-responder-status` a `--book` and it also checks that the offers that
book serves under this key still verify under it. One that does not is one
whose takes the responder skips, live loans included, so a borrower's
collateral is never released and nothing else would show it. `btc-offer-resign
--offer <id>` repairs that: the book takes a fresh signature over the terms it
already holds, and changes nothing else.

Every offer is signed by the key it names as the lender, and the relay verifies
that before storing it -- otherwise anyone could publish in a lender's name and
have that lender's own responder pay it out. The same goes the other way: every
report a responder makes about a take is signed, and a borrower's page checks it.

A borrower takes an offer from the page's BTC tab, or from the command line:

```
pignus-cli btc-offer-take --offer <id> --borrower-key borrower.key \
    --borrower-prog <hex> --out loan.json --btc-rpc ... --rpc ...
```

That is the whole borrower's half of the handshake in one command: it checks
the offer's own signature, refuses an offer whose oracle is the lender's key,
funds the pre-vault without broadcasting it, waits for the lender's hash, signs
the move into the vault that hash implies, waits for the release, verifies it
locally, and only then broadcasts. Every refusal along the way leaves the
Bitcoin untouched. `--wait` bounds how long it will sit waiting for a lender.
It writes the same ticket file the two-party commands use, so `btc-check` and
the rest work on the loan afterwards.

The relay itself is never trusted: it holds no key, moves nothing, and rebuilds
every address, outpoint and sighash from the offer's own terms rather than
believing what it is told. [`docs/api.md`](docs/api.md) documents each endpoint.

### Restricted assets (Tiers C and D)

Two asset models on Sequentia cannot use the covenant vault, and each gets a
different answer rather than a pretence. The loan book carries neither. Tier C
is command-line only; Tier D has a *Repurchase* tab on the page (its panel is
headed *Check a repurchase*) that
reads a terms document and its bond back, while everything that moves money is
a command.

**OpenAMP (Tier C)** collateral never moves. The issuer's policy server records
a **pledge** against part of the borrower's balance and refuses transfers that
would spend it, so `pledge-create`, `pledge-list`, `pledge-release` and
`pledge-seize` speak to that server rather than to a node. `pledge-sign` is what
lets a party authorise a release or a seizure on their own machine, so a
signature travels instead of a key: pass the result as `--lender-sig` or, for
the borrower's countersignature on an early seizure, `--holder-sig`. Every one
of these prints the sentence that says the collateral is issuer-permissioned,
because presenting it quietly beside a Tier A loan would be a lie. `--issuer`
names the `openampd` (default `http://127.0.0.1:8722`, or `PIGNUS_ISSUER`).
`--token` is the issuer operator's bearer token, and `PIGNUS_ISSUER_TOKEN` is
where it belongs: those four commands are run by whoever operates the policy
server, never by the borrower or the lender. Those two run `pledge-sign` and
hand the issuer the signature; the policy server's public `/v1/log` is their
read path, and it records every pledge, release and seizure. `pledge-sign
--key` is the key whose x-only public key the party registered with the
issuer for their account (an AID, in OpenAMP's terms); no other key verifies.
Both parties need an account holding the asset at that issuer, and the asset
must carry a clawback leaf; otherwise the issuer refuses.

The order of operations, since Pignus moves no money on this tier: the issuer
runs `pledge-create`; the lender sees it in `/v1/log` and pays the principal
by an ordinary transfer; the borrower repays by an ordinary transfer; the
lender runs `pledge-sign --action release --extra <repaid txid>` and the
issuer runs `pledge-release --lender-sig … --repaid-txid <the same>`. The
release is the lender's word alone; nothing checks the repayment. A seizure of
an asset whose issuer key is external is two phases, like a clawback: the
request, then the issuer signing the sighashes it is handed and completing
it; `pledge-seize` says which of the two it got, and exits 4 while the
collateral is still the issuer's to move.

**OpenDAMP (Tier D)** assets cannot be collateral at all, so what Pignus offers
is a **repurchase**: the borrower sells the asset outright and holds a claim to
buy it back, secured by a bond in a two-leaf covenant vault.

The **LENDER** funds that bond, with `repo-fund`, and it is the only thing
standing behind their promise to sell the asset back. `repo-propose` writes the
terms; `repo-settle` composes the buyback, which pays the bond to the lender in
the same transaction that returns the asset; and `repo-forfeit` pays the bond to
the BORROWER if the deadline passes with no settlement.

A holder's `C_U` is their address under the asset's policy, a P2TR, and the
32-byte program the commands take -- `repo-propose --borrower-cu`,
`repo-verify --lender-cu`, `repo-settle --inspect --lender-cu` -- is the last
32 bytes of the script `opendamp derive --snapshot <policy snapshot> --issuer-key <issuer update key>` prints
beside `C_U(<their key>)`.

**Settlement takes the lender's OpenDAMP key.** The buyback spends two
OpenDAMP Simplicity inputs -- the verifier and the lender's restricted output
-- and the lender signs both with `opendamp transfer-cosign`, the OpenDAMP
transfer tool's command for a transaction it did not build, against the
issuer's current policy snapshot (their `openampd` serves it at
`GET /v1/snapshots?asset=<id>`). A lender who cannot produce that signature
cannot return the asset, and if the settlement never comes, the bond is all
the holder is left with; sell only to a lender who can produce that
signature. `repo-propose` says so on every document it writes.

So a forfeit is not a remedy that makes the borrower whole: they keep the bond
and the lender keeps the asset, which is the arrangement they agreed and not a
restoration of it. The bond is `collateral_value - debt`, so it is worth what
the borrower would have gained by buying back, and nothing more. A borrower who
wants the ASSET back has one route, which is the lender settling.

**Origination is not atomic.** Leg one (the asset to the lender) and leg two
(the bond into the vault) are separate transactions, and between them one party
is exposed. Fund the BOND first: a bond funded against an asset that never
arrives is at least swept back by the borrower at `forfeit_after`, whereas an
asset transferred against a bond that never arrives has no remedy at all in the
covenant. `docs/pignus-design.md` §8.1 states the window in full.

`repo-verify` is the check that matters, and it reports a **state** rather than
an "ok": `not-funded`, `leg-one-only` (the lender has the asset and no bond
secures its return), `bond-only` (the bond is there and nobody has looked at the
half it secures), `funded-unburied`, `live`, `forfeitable`, or `settled`. A bond
alone is worth nothing, which is why the leg-one arguments are what move it past
`bond-only`, and why `--min-confirmations` decides when either half stops being
reorgable. Only `live`, `forfeitable` and `settled` exit 0; the rest exit 4, so
an unattended caller cannot read a half-checked repurchase as a good one.

```
pignus-cli repo-verify terms.json --txid <bond funding> \
    --leg-txid <the transfer to the lender> --lender-cu <hex>
```

Settling is one atomic transaction of four inputs and at most six outputs --
exactly what OpenDAMP allows, with no spare slot in either direction -- so it is
composed in two steps and signed in between:

```
pignus-cli repo-settle terms.json --txid <bond> --verifier <txid:vout> \
    --verifier-spk <hex> --cu-lender <txid:vout> --debt-utxo <txid:vout> \
    --skeleton settle.json
pignus-cli repo-settle terms.json --txid <bond> --inspect settle.json \
    --lender-cu <hex>                          # the lender, before signing
opendamp transfer-cosign --snapshot <policy snapshot> --issuer-key <issuer update key> \
    --transaction settle.json \
    --sender-privkey <the lender's OpenDAMP key> --out settle.signed.json
pignus-cli repo-settle terms.json --txid <bond> --attach settle.signed.json --broadcast
```

`--skeleton` writes a document: the transaction, with the borrower's own debt
coin already signed by the wallet that composed it, and the four outputs it
spends, which is what a signer that did not build it needs. Composed by a
wallet that does not hold that coin -- the lender's, say -- the document says
the coin is not signed, and the borrower signs its `tx` with
`signrawtransactionwithwallet` and puts the result back before anyone else
signs; the fee comes out of that coin either way, never out of the composing
wallet. `--inspect` is the
lender's look before signing, and it needs no node: it says what the document
pays whom, judged against the terms, and exits 4 if any output is not where
the terms say. That look is what the design rests on, because the borrower's
payment of the debt is the one output no covenant checks; the tool that signs
signs what it is handed. The lender then signs
the two OpenDAMP inputs with `opendamp transfer-cosign` from the
[opendamp](https://github.com/ConcatenaLabs/opendamp) repository (`cargo build
--release` there), which leaves every other witness as
it found it. `--attach` puts the covenant's `RETURN` witness on last, which is
the only order that works, and refuses a transaction on which any of the three
signatures is missing, naming the input and who signs it. `repo-settle`,
`repo-forfeit` and `repo-verify` all FIND the bond:
left without `--vout`, they take the unspent output of the funding
transaction that pays the address the terms compile to, so the lender's own
change at index 0 is never mistaken for a spent bond. Name `--vout` only to
tell a settled or forfeited bond from one that was never funded, which a scan
cannot. The borrower's debt-asset side must be a single coin and the fee
comes out of it, because there is no room for another input.

## Running the services


### The book and the page

`pignusd` serves the loan book, the chain watcher, the cross-chain relay and the
browser client, and on the testnet it is what `/lending/` is.
`pignusd --config pignusd.json` is the whole of running it.
`deploy/pignusd.example.json` is a starting configuration, and every key is
explained under *`pignusd` configuration* in `deploy/DEPLOY.md`, which also
covers running it and the oracle as systemd units behind Caddy, and how a
failure of any of them reaches a phone.
[`docs/api.md`](docs/api.md) documents every endpoint it serves.


`pignusd --config <file> --once` refreshes once and prints the markets, the
stats and the health, without serving, which is the way to check a
configuration before it is a unit. It refuses to start at all if the covenant
builder cannot be loaded or has drifted from the golden vectors, because every
vault address it would show is derived from that builder.

### The oracle

```
pignus-oracle --config oracle.json
```

```json
{
  "keyfile":       "/var/lib/pignus/oracle.key",
  "logfile":       "/var/lib/pignus/attestations.log",
  "listen":        "127.0.0.1:8740",
  "interval":      60,
  "price_scale":   100000,
  "markets":       ["GOLD/USDX", "SILVR/USDX", "OILX/USDX", "BTC/USDX"],
  "symbols":       {"BTC": "tBTC"},
  "precisions":    {"GOLD": 8, "SILVR": 8, "OILX": 8, "BTC": 8, "USDX": 8},
  "log_max_bytes": 256000000,
  "source":        {"type": "http_bulk", "url": "http://127.0.0.1:8088/prices",
                    "field": "price", "timeout": 8, "max_age": 300}
}
```

| key | what it is |
|---|---|
| `keyfile` / `logfile` | where the key is created, mode 0600, and where every attestation is appended |
| `markets` | the feeds this oracle signs, `COLLATERAL/DEBT` |
| `flat_rounds` | rounds every market may come back byte-identical before the feed is called frozen and signing stops (default 30; 0 turns it off; a `static` source is exempt) |
| `trusted_proxies` | the peers whose `X-Forwarded-For` this oracle believes when it keys its log rate limit, loopback by default; set it behind a reverse proxy, or the whole internet shares one bucket |
| `precisions` | each named asset's decimal count. **Give every one an entry**: a missing one is assumed to be 8, and where that is wrong the signed price is wrong by a power of ten, which no signature check downstream can catch. A config that names some and not others is refused at start |
| `symbols` | the ticker the feed knows an asset by, where it differs from the market's name |
| `price_scale` | what a price is multiplied by before signing (default `1e5`; see *Prices*) |
| `interval` | seconds between signing rounds |
| `listen` | `host:port` |
| `log_max_bytes` | rotate the attestation log past this size (0, the default, never rotates) |
| `previous_keys` | x-only keys this oracle used to sign with, published at `/v1/pubkey` so a borrower can tell a rotation from a stranger |
| `compromised_keys` | keys this operator declares compromised, published at `/v1/pubkey`; a book refuses attestations under them and flags the loans that bake them. Each must also be in `previous_keys` (a book honours a declaration only for the declarer's own keys), and an instance whose own key is listed refuses to start |
| `max_jump`, `jump_rounds` | a price that moves further than `max_jump` (a fraction of the last signed price, default 0.5) in one step is held, unsigned, until it has stayed there for `jump_rounds` consecutive rounds (default 3). A feed that switched units is a perfectly good signature over a number a thousandfold off; 0 turns the guard off |
| `book` | the book a cross-chain seizure is checked against before it is co-signed: the take must still be open there. Optional; `--allow-unlisted` co-signs without asking |
| `seizures` | where Tier B co-signatures are logged (default: `<logfile>.seizures`) |
| `source.type` | `static` (fixed prices, for drills), `http` (one request per market) or `http_bulk` (one snapshot per round, which is what keeps a round's prices consistent) |
| `source.prices` | with `static`, the fixed reference price per asset named in `markets` (`{"GOLD": 3000, "USDX": 1}`) |
| `source.url`, `.field` | where the prices are, and which field of each row holds one |
| `source.timeout`, `.max_age` | seconds to wait, and how long a fetched snapshot may be reused. Every attestation is stamped with the time the price was OBSERVED -- the feed's own `_meta.updated` when it publishes one, else the fetch -- so a snapshot re-used after the feed stopped answering ages honestly, and nothing new observed signs nothing new |
| `source.insecure` | allow a plain-`http` feed on another machine. Refused otherwise: a path in between can rewrite it, and this oracle would sign the rewrite |
| `source.feed_max_age` | how old the feed's own `_meta.updated` may be before this oracle refuses to re-sign its numbers. **Off unless you set it**, and set it only against a feed that publishes that field: an oracle asked for a check it cannot perform refuses to sign at all rather than read "cannot tell" as "fresh", and a key that signs nothing is one no loan under it can ever be liquidated |
| `signer` | `{"key": …, "log_v2": …, "status": …}`: publish what a separate signer writes instead of signing here (*The key in a separate signer* below). With it, `keyfile`, `source`, `max_jump`, `jump_rounds` and `flat_rounds` are refused, because they are the signer's, and `log_max_bytes` must be 0 |

8730 is the oracle's built-in listen default and 8741 is `pignusd`'s.
`deploy/oracle.example.json` listens on 8740 and `deploy/pignusd.example.json`
points its `oracle` there; whatever port the oracle listens on, the book's
`oracle` must name it.

`--once` signs one round, prints it and exits, without serving; `--print-pubkey`
prints the x-only key and exits. None of `--once`, `--print-pubkey` and
`--sign-seize` will create a key file: asking what a key is, checking a config,
or asking the key to co-sign must never answer with a new one. The serving
path creates one on its own only on a fresh install, where no attestation log
exists yet; a machine that holds this oracle's log but not its key is a lost
key, and it refuses to start until the key is restored or `--create-key` says
a new one is meant. Creation is announced loudly: back the file up then.

The key is created 0600 and its mode is re-checked on every start.
It is never logged and never served. Prices come from the price feed that
already drives the any-asset fee market (the node repository's
`contrib/price-server`) -- deliberately not a second price pipeline.

An `http_bulk` feed is a JSON object keyed by ticker, matched without regard
to case, each value a number or an object whose `field` (default `price`)
holds one; an optional `_meta.updated` in Unix seconds says when the feed
last refreshed its own numbers. Booleans, redirects and answers over a
megabyte are refused. The feed's `Date` header is compared with this machine's
clock: a gap over sixty seconds is reported in the journal and in `/healthz`
as `clock_skew`, because a book refuses an attestation dated in the future or
already stale. It is only reported, since the feed's clock may be the wrong
one; run NTP. `--once` prints `X is not in URL (have: ...)`, which is how to
discover the feed's names for `symbols`. `flat_rounds x interval` and
`source.max_age` should both sit under the book's `max_price_age`, or the book
will call a price stale that this oracle still serves.

The signing loop prints every transition to its journal -- a market that
stops being signed and why, the feed going quiet or answering again, the
feed frozen, and how many markets were signed when that changes -- so
`journalctl` says what `/healthz` says. `/healthz` also carries `signed` and
`clock_skew`.

Endpoints: `/v1/pubkey`, `/v1/markets`, `/v1/attestation/{market}` (use `_` for
the slash) and `/v1/attestation/{market}/at/{ts}`, `/v1/log`, `/v1/log/raw`,
`/v1/digest`, `/v1/seizures`, `/v1/seizure/{sighash}`, `/healthz`, and with a
`signer`, `/v2/attestation/{market}`, `/v2/log`, `/v2/log/raw` and
`/v2/digest`. All of them are in [`docs/api.md`](docs/api.md).

`/healthz` answers 503, not 200, when the oracle has not completed a signing
round within two intervals, or thirty seconds where that is longer: the process
staying up while the signing thread is dead is exactly the outage that
otherwise goes unnoticed until it reaches the `RECOVER` backstop.

Co-signing a Tier B seizure is an operator's command rather than an endpoint,
because it moves someone's bitcoin. It refuses unless this oracle's own last
published price is under the strike, and it publishes the co-signature next to
the attestation that justified it at `/v1/seizures`:

```
pignus-oracle --config oracle.json --sign-seize --request seizure.json
```

`seizure.json` is what `pignus-cli btc-seize-sighash --out` writes: it carries
the loan, so the oracle rebuilds the sighash from the terms rather than signing
a number somebody else computed. There is no hand-fed alternative: the oracle
key also signs format-2 price attestations, whose signed message is a 32-byte
digest as well, so a key that signed a hash it was handed could be made to
sign a price it never observed. `--market` and `--strike` only pin what the
request's loan must say. A request without a lender-signed offer is refused
unless `--allow-unpinned-strike` says the operator has checked the terms by
hand, and nothing then holds the lender to any strike. `--max-age`
(600 seconds by default) is how recent the justifying price must be, and
`--allow-stale` co-signs against an older one.

Before it co-signs, the oracle also asks whether the borrower has already
repaid: the configured `book` must serve this loan's take as `live` -- matched
by the payment hash the lender reported and the lender key the vault names,
and by nothing a borrower could copy -- and, with `rpc` (or `--rpc`), its own
Sequentia node must show no repayment and no claimed one. The repayment
address is built from the borrower's payout program as the borrower signed it
in their acceptance (`take_auth`), never from what the request merely says, so
a request without a verifiable acceptance is refused whenever `rpc` is
configured. With neither `rpc` nor `book` the seizure is refused unless
`--allow-unlisted` says the operator has checked the loan by hand;
`--allow-unpinned-strike` vouches for the strike only and does not waive this.

A book's `live` is a repayment check only when the book watches Sequentia: it
must serve `repayment_scan` with `enabled: true`, and the take's own
`repay_checked_at` must be at or after the moment the oracle first asked (it
asks again for up to a minute, then refuses). A book with no Sequentia node
has looked for nothing, so an oracle without `rpc` of its own refuses a
seizure on its word alone; with `rpc` the book is used for the take's status
and the oracle's node for the repayment. `--allow-unlisted` is the only
waiver.

A repayment the lender has already CLAIMED is in no UTXO set -- the claim
spent it -- and is visible only in the block that holds the claim. So
"nothing found" is believed only over every block since the loan began, and
both sides keep to that. The book records each take's start
(`repay_start_height`, its Sequentia tip less ten blocks when the take was
opened) and walks each take's blocks from there once, keeping a watermark
(`repay_scan`: the height walked to and that block's hash, as the walk read
it) so later passes walk only what is new; a take whose blocks are not all
walked yet is not stamped checked. The watermark moves only over blocks a
walk examined, as one chain: a repayment found before any walk (the reported
outpoint, the UTXO set, the mempool) leaves it where it was, and a walk the
chain changes under moves nothing. The oracle walks from just above the
book's watermark when its own node has the same block at that height, and
from the take's start otherwise, at most `--repay-scan-depth` blocks (2,000
by default); a start it cannot establish, one further back than that, or one
above its own node's tip, is a refusal, not a seizure. `--repay-from-height` names the start for a loan no book records.
An incomplete UTXO scan, a mempool transaction that could not be read, or any
other RPC failure is a refusal too.

A take marked `repaid` after one confirmation is not marked for good: the
book looks at it again on every pass, and when the repayment is no longer
unspent, claimed or physically in the mempool -- every check complete -- a
reorg has undone it, and the take goes back to `live` (`repay_reorged`
records what was undone), so a seizure is not blocked for ever by a block
that no longer exists. While a post-deadline repayment sits in the mempool,
a direct chain check ignores unconfirmed post-deadline repayments, whereas
the book keeps the take `repaid` (and a book-backed oracle therefore refuses
seizure) until the transaction confirms or leaves the mempool. A node that
cannot answer never does this.

The request also carries the lender's signed offer and the borrower's
acceptance of it, which pin the strike (*Native BTC collateral* above says
why a sighash alone cannot). The published record carries the loan and that
signature too, so a borrower disputing a seizure can re-check the judgement and
not only the price.

### Attestation formats, and the key in a separate signer

Every covenant this repository builds checks **format 1**: a 48-byte message
(feed id, timestamp, price) signed raw, which only `OP_CHECKSIGFROMSTACK` can
take. Contracts written since check **format 2**, the fixed-width message of
[`sequentia-oracle`](https://github.com/ConcatenaLabs/sequentia-oracle) (its
`doc/format.md`): signer key, base and quote asset ids, price, precision,
time and a beacon field, signed over a tagged hash that a Simplicity program
and a tapscript leaf both rebuild. `pignus/sequentia_oracle/` is a vendored
copy of that repository's reader and golden vectors, pinned by `PIN.json`.

Every loan in the book says which one its covenant checks
(`attestation_format` in `/v1/loans`); it is 1 for every vault built here, and
a format-2 attestation of the same observation cannot close it. So an oracle
whose key backs open loans keeps publishing format 1 for as long as any of
them is open, and publishes format 2 beside it.

That is what sequentia-oracle's signer does: a separate process that holds
the key, reads the price feed, and writes both formats for each observation
(the same time, the same integer price; format 2's precision is the power of
ten of format 1's `price_scale`) to append-only logs and a status file. It
listens on nothing. `pignus-oracle` with a `signer` section in its config
publishes those logs and never holds the key:

```json
{"logfile": "/root/sequentia/pignus-data/attestations.log",
 "listen": "127.0.0.1:8740", "interval": 60, "price_scale": 100000,
 "markets": ["GOLD/USDX"], "precisions": {"GOLD": 8, "USDX": 8},
 "signer": {"key": "<the signer's x-only key, --print-pubkey>",
            "log_v2": "/root/sequentia/pignus-data/attestations-v2.log",
            "status": "/root/sequentia/pignus-data/signer-status.json"}}
```

Each round it reads what the signer appended, verifies the newest record of
each market in each format under the configured key, and serves as a market's
attestation only a record that verifies: the log is the signer's, but this
process is the one putting it in front of people. `/v1/log` and `/v2/log` are
the files as written, and a reader verifies each record it takes from them. A newer record that does not verify, or a status file
naming another key, is reported in `/healthz` and the last verified record is
served, marked `stale`. Format 2 is served at `/v2/attestation/{market}`,
`/v2/log`, `/v2/log/raw` and `/v2/digest`; `/v1/pubkey` and `/healthz` list
the formats the signer publishes. `pignusd` reads format 2 from every oracle
that publishes it, keeps a record only when it verifies for that market's two
assets as the registry names them (native bitcoin is the unit `BTC`) at the
precision its format-1 scale implies, and serves it at
`/v2/attestation/{market}` and `/v2/attestations/{market}`.

### The beacon

Format 2 names the signer's beacon: the script where its beacon coins sit. A
contract that checks freshness accepts an attestation only while those coins
are at the script it names, and the signer rotates them to a new one on a
schedule and on request (sequentia-oracle `doc/format.md`, "The beacon").
The signer has no node; `pignus-oracle` with a `beacon` section and an `rpc`
section does the chain's part. It funds the beacon once (`--fund-beacon`
issues the beacon asset with no reissuance token straight to the beacon
script), puts each rotation the signer signs on chain from the signer's
beacon log, paying the fee from its node wallet in `beacon.fee_asset`, and
serves a format-2 record only while its beacon is live on its node. `pignus-oracle
--rotate-beacon` asks the signer for a rotation now. `/v2/beacon` shows the
asset, the current program and the coins; `deploy/DEPLOY.md`, *The beacon*,
has the steps.

`pignusd` checks every format-2 record's beacon on its own node, keeps one
only while its beacon is live, says why it dropped one in `oracle_errors`,
and shows each record's `beacon_state` and each loan's `beacon` (the beacon
its oracle names now; no vault here checks it, since they check format 1).

`--sign-seize` is the one act that needs the key. With a `signer` config it
takes `--keyfile`, the signer's own key file, read for that command only and
refused unless it is the key in `signer.key`.

### Verifying a liquidation

Anyone can check one afterwards, with nothing privileged:

1. Read the closing transaction's witness for the price and the timestamp
   (`pignus-cli explain` prints both).
2. Fetch the exact signed bytes:
   `GET /v1/attestation/{market}/at/{timestamp}`.
3. `pignus-cli check-attestation --attestation att.json --oracle-x <the key the
   VAULT bakes in> --price-scale <the loan's>`, which prints the attestation's
   own scale and refuses when it is not the loan's.
4. Download the log file it is in from `/v1/log/raw`, hash it, and compare with
   the `.sha256` beside it and the chain in `/v1/digest`. A log rewritten to add
   or remove an attestation stops matching a digest published before the
   rewrite.

## What is trusted, and what is not

The oracle can assert a price low enough to open `LIQUIDATE`. That is all of it.
It cannot move funds, choose a recipient, change how much is seized, trigger a
default before maturity, stop a repayment, or keep the borrower's surplus. Its
worst behaviour -- fabricating a dip -- costs a borrower the bonus and the price
difference on the seized portion, is bounded, and is permanently visible in the
published log. Section 6.1 of the design doc has the full accounting, and
section 5 has the one honest gap: nothing in tapscript can prove an attestation
is *recent*, only that it is newer than origination.

The platform is trusted for nothing: the book is discovery, the watcher is
read-only, and the liquidator bot is just whoever noticed first.

Three collateral types are weaker on purpose and are labelled as such:

- **Native BTC** (design doc section 7) is cross-chain. Repayment and release
  are bound by one hash carried in both chains' scripts, so neither can happen
  without the other -- but a lender who simply declines to claim the repayment
  keeps the collateral, which on an over-collateralised loan is worth more.
  Liquidation needs the oracle to co-sign, because Bitcoin has no introspection.
  Section 7.2 explains why that is not a DLC, and 7.1's exposure table says
  exactly what each party can lose.
- **OpenAMP restricted assets** never enter a vault at all: the issuer's policy
  server records a pledge and refuses transfers that would spend it. A release
  needs the lender's signature; a seizure needs the lender's signature plus
  either maturity or the borrower's countersignature. The lender's security is
  the issuer's promise rather than a script, so this is *not* non-custodial in
  the sense above -- it is inherent to a transfer-restricted asset, and the CLI
  labels every pledge issuer-permissioned.
- **OpenDAMP assets** cannot be collateral at any price, for three structural
  reasons the design doc sets out. What Pignus offers instead is a *repurchase*:
  the borrower sells the asset to the lender, and the lender's obligation to
  sell it back is secured by a bond in a two-leaf covenant vault (`repo-*`,
  design doc 8.1). It is never shown as a loan, because it is not one -- the
  borrower has sold their asset and holds a claim.

## Tests

`tests/run-tests.sh` runs everything below, fastest first, so a mistake surfaces
in seconds rather than after a two-chain rig has finished starting. Each file's
docstring says what it proves. A quick smoke test is `tests/cli_drill.sh`
followed by `pignus-cli selftest`: no node, a few seconds.

`tests/test_btc_collateral.py` and the other two-chain tests need a Bitcoin Core
`bitcoind` (`PIGNUS_BITCOIND`, default `~/bitcoin-28.0/bin/bitcoind`); the
`tests/*.mjs` browser checks need Node; and `tests/page_check.sh` needs a
headless Chromium, which it SKIPS rather than fails without.

Offline, no node. This half also runs in CI on every push:

```
tests/cli_drill.sh                 every CLI command, refusals included
tests/service_drill.sh             the oracle and pignusd together
tests/test_units.py                the covenant vectors + an oracle round trip
tests/test_openamp.py              the Tier C pledge message, pinned
tests/test_watcher.py              reorgs, and reading an exit back
tests/test_watcher_reorgs.py       a close undone below the restart tip, a dropped
                                   or replaced mempool take, a mid-poll block
tests/test_oracle_service.py       what the oracle will not sign
tests/test_attestation_formats.py  formats 1 and 2, the vendored reader, and
                                   the oracle publishing a separate signer's
                                   logs without its key
tests/test_liquidator.py           what the liquidation bot refuses
tests/test_btc_relay.py            the relay and the lender's responder
tests/test_btc_relay_auth.py       what the relay may be believed about
tests/test_btc_seize_guards.py     what a BTC seizure is judged on, and what
                                   the book may say about a repayment
tests/test_web.mjs                 web/pignus.js against the golden vectors
tests/test_offer_web.mjs           web/offer.js against them
tests/test_repurchase_web.mjs      web/repurchase.js against them
tests/test_btc_web.mjs             web/btc.js against web/btc_vectors.json
tests/test_adaptor_web.mjs         web/adaptor.js against adaptor_vectors.json
tests/test_btcborrow_web.mjs       what the browser's BTC borrow flow refuses
tests/test_takeoffer_web.mjs       what a take puts at output index 1
tests/test_format_web.mjs          the amounts the page shows, exactly
tests/test_alerts_web.mjs          what needs a person, per seat and per moment
tests/test_spend_depth.py          a cached spend's depth, and a reorg under it
tests/test_offer_expiry.py         a cross-chain offer's own end
tests/test_disburse_depth.py       how deep the collateral must be before a
                                   principal is paid, by loan size
tests/test_responder_waits.py      a responder's waits end: when the step is
                                   done, and when a funding never confirms;
                                   and a refund is recovered only from a spend
                                   through the refund leaf
tests/test_arith_parity.py         the same arithmetic, addresses and refusals
                                   in both languages, over a sweep
tests/test_v2.py                   version 2: the vendored templates and their
                                   vectors, the plan, the terms refused, the
                                   next state read off every kind of spend, a
                                   take's borrower, the five points
tests/test_v2_web.mjs              web/v2.js against web/v2_vectors.json
tests/test_vendor_web.mjs          web/shared/ against the seqdex-web commit it names
tests/page_check.sh                the page, in a real browser; it skips
                                   itself where there is no headless Chromium.
                                   PIGNUS_SHOTS=<dir> keeps a desktop and a
                                   phone screenshot there for a person to look at
```

Needing node binaries (a `sequentiad`, and for the BTC ones a `bitcoind`),
which the tests start themselves:

```
tests/test_btc_disburse.py         paying the principal
tests/test_platform.py             this library, end to end
tests/test_pset.py                 the browser's PSETs, accepted by a node
tests/test_flows.py                the browser's flows through a whole loan
tests/test_book.py                 the book and the watcher against a chain
tests/test_watcher_reorg.py        the watcher against a real reorg
tests/test_tiers.py                Tiers C and D
tests/test_repo_opendamp.py        Tier D settled against a real OpenDAMP asset; needs the
                                   `opendamp` binary ($OPENDAMP_BIN, or a build beside this
                                   checkout at ../opendamp/target/{release,debug}/opendamp)
tests/test_standing.py             standing offers: wallets refused by name,
                                   the faucet asked once, renewal before the
                                   close, a cross-chain offer replaced before
                                   it would expire, the check on an empty market
tests/test_lifecycle.py            the CLI through fund, take, repay,
                                   liquidate, withdraw, default, with the
                                   daemon discovering every step
tests/test_threshold.py            a 2-of-3 oracle loan, end to end
tests/test_beacon.py               the beacon on a chain: funded, rotated by
                                   the signer, put on chain by the oracle, an
                                   old attestation refused by pignusd
tests/test_lifecycle_v2.py         a version 2 loan through the CLI, pignusd and
                                   pignus-liquidator: offer, take, top-up,
                                   partial repay, two partial liquidations
                                   across a beacon rotation, full repay, and a
                                   reorg of the close; needs seqc
tests/test_threshold_v2.py         a 2-of-3 version 2 loan and each oracle's bond:
                                   three signers on one feed, bonded, in notice
                                   and unbonded on the book; a 2-of-3 offer
                                   taken; one signature not enough, two
                                   liquidating; needs seqc and sequentia-oracle
tests/test_v2_minute_blocks.py     a version 2 liquidation at a block and a feed
                                   record a minute (PIGNUS_SPACING, 60 s; the
                                   suite runs it at 10 s): the liquidator takes
                                   the newest record the chain's median time
                                   has passed; top-up and repay at that clock
tests/test_btc_collateral.py       Tier B's covenant and crypto
tests/test_btc_cli.py              the BTC-collateral library legs
tests/test_btc_cli_flow.py         the BTC-collateral CLI handshake
tests/test_prevault.py             origination on the Bitcoin side: the
                                   pre-vault, the upgrade, the abort
tests/test_btc_origination.py      a whole cross-chain loan, both chains,
                                   nobody trusting anybody
```

`tests/test_pset.mjs` and `tests/test_flows.mjs` are the browser halves of
`test_pset.py` and `test_flows.py` and are driven by them, because both need a
node behind them. `run-tests.sh` fails if a file in `tests/` is run by nothing
at all: a test nobody runs is a test nobody notices going red.

In the node repository, and in its `test_runner.py`:

```
test/functional/feature_pignus_vault.py      the covenant's exits and refusals
test/functional/feature_pignus_oracle_set.py the on-chain oracle set
test/functional/feature_pignus_offer.py      funded offers
test/functional/feature_pignus_hashlock.py   the signature-free hashlock both
                                             cross-chain legs are paid through
test/functional/feature_pignus_attack.py     the attack suite
```

`tests/test_platform.py` needs the `test/config.ini` a built checkout's
`configure` writes, and is skipped without one; the rest of the chain tests
start their nodes through `tests/rig.py` and need only the binaries.

`tests/gen_v2_web_vectors.py` writes `web/v2_vectors.json` from the vendored
templates; `tests/test_v2.py` fails if the file is anything else.

`tests/gen_web_vectors.py` regenerates the golden vectors the browser's Bitcoin
and adaptor code pins itself to. Run it only when the Python it mirrors changes,
in the same commit, and re-run `test_btc_web.mjs` and `test_adaptor_web.mjs`.

## Developing

### Covenants, vendored files, and vectors

- **Do not write a second Python implementation of the covenant.** For version 1
  loans, `pignus/compat.py` imports `test/functional/pignus_covenant.py` from
  the node repository and verifies it against `pignus/vectors.json` before use.
  For version 2 loans, `pignus/vault2.py` derives addresses through the vendored
  mirror in `pignus/sequentia_contracts/`. Only browser code that cannot import
  Python (`web/pignus.js`, `web/offer.js`, `web/repurchase.js`, `web/v2.js`,
  `web/btc.js`, `web/adaptor.js`) carries a second implementation, pinned byte
  for byte to golden vectors.
- **Do not hand-edit vendored directories.** `pignus/sequentia_contracts/`
  (version 2 vault, offer, threshold, and oracle bond templates plus the Python
  address mirror, proven by `sequentia-contracts` harness tests `l1` and `l2`)
  and `pignus/sequentia_oracle/` (attestation format reader and vectors from
  `sequentia-oracle`) are each pinned by their `PIN.json` and checked in CI.
  Update them only by pulling newer copies from the upstream repository and
  updating `PIN.json`.
- **Regenerating `pignus/vectors.json`:** only when the version 1 covenant
  itself changes, in the same change as the node-repository commit that modifies
  it:

```
cd <sequentia> && PYTHONPATH=test/functional \
    python3 test/functional/gen_pignus_vectors.py > <pignus>/pignus/vectors.json
```

Re-run both repositories' test suites afterwards. A change to
`pignus/vectors.json` without a corresponding covenant change in the node
repository means the pinning has been broken.

### Chain and composer invariants

- **A node wallet's change is blinded.** Every input of a covenant transaction
  must be explicit, and the wallet blinds change once it has ever held a blinded
  coin. `select_funding()` therefore pays the wallet's own unconfidential
  address the exact amount first. Do not work around a `short` error by passing
  blinded coins through.
- **Under water, output `2k+1` must not carry the collateral asset.** The
  version 1 covenant's return probe treats any collateral-asset output at `2k+1`
  as a return to the borrower and then demands the borrower's program. Both the
  Python and browser composers place the fee output there; keep them in step.
- **`borrower_ver` is part of an offer's address.** The take leaf rebuilds a
  vault for a 20-byte (v0) or 32-byte (v1) borrower program, so omitting the
  version when deriving an offer address makes the book disagree with the
  browser for extension-wallet lenders.
- **Version 2 state tracking.** Two vault rules allow the watcher to read a
  vault's next state off the chain without decoding a witness: a successor owes
  the old debt less what output `2k+1` paid the lender, and a liquidation's lock
  time is its attestation's time. Keep `vault2.follow` in step with them.
- **Native BTC collateral (Tier B):**
  - The Bitcoin `RECLAIM` leaf (`SHA256 <h> EQUALVERIFY <borrower> CHECKSIGVERIFY
    <lender> CHECKSIG`) deliberately binds both chains with a hashlock and an
    ordinary pre-verified lender signature, not an adaptor signature. Nothing a
    borrower can check proves that `SHA256(t) = h` and `t·G = T` refer to the
    same `t`, so a lender publishing an unrelated `h` could claim repayment and
    keep the collateral.
  - Both Sequentia legs are signature-free (`build_hashlock_leaf` outputs in
    `test/functional/pignus_covenant.py`). Browser wallet extensions can sign
    their own inputs and a Bitcoin sighash, not a covenant leaf, so a leg
    requiring a covenant signature cannot be settled from a browser.
  - Adaptor signatures live in `pignus/dlc.py` only (the standalone
    maturity-settlement library, wired into no command or page). SWK wasm's
    `adaptorSign` implements a different scheme (for DEX swaps) and is not
    interoperable with `pignus/adaptor.py`.
  - Check `anchor_safe` before acting on a revealed secret `t`. The claim that
    reveals `t` is a Sequentia transaction, and Sequentia reorgs when Bitcoin
    reorgs; do not spend BTC on the strength of a `t` that a reorg could undo.

### Safety invariants

- **`verify_funding()` before signing, always.** Rebuild the vault address from
  the terms, compare it to the funded output, and assert the internal key is
  NUMS on every origination path.
- **Verify attestations locally.** Never act on a price fetched over HTTP
  without checking its signature against the vault's baked oracle key.
- **Wait for buried funding.** Sequentia reorgs when Bitcoin reorgs. The watcher
  reporting an undone funding as `GHOST` is expected behaviour, not a bug to
  paper over.
- **The oracle key signs only what it computed itself.** It signs format-1
  attestations, format-2 digests, and seizure sighashes rebuilt from the loan in
  a request. Never add a path that signs an arbitrary caller-supplied 32-byte
  value, which could be a format-2 digest of a price nobody observed.
- **Explicit amounts only.** The covenant asserts every introspected asset and
  value prefix is `0x01`; refuse blinded outputs rather than guessing.
- **Secrets.** Never commit oracle private keys, `wallet.dat`, RPC credentials,
  `.env` files, or API tokens. Keep the oracle key file created mode `0600` and
  re-checked on every start.

### Testing and documentation

- **Test refusals, not just successes.** New features land with tests proving
  they refuse invalid cases (underpayment, redirected payouts, forged or
  replayed attestations, one payment settling two loans).
- **Run `tests/test_lifecycle.py`** after changing the daemon, the watcher, the
  CLI, or `pignus/vault.py`: it exercises a full lifecycle against a live node,
  oracle, and daemon, including an under-water seizure not covered by the node
  repository's own covenant test.
- **Keep [`docs/api.md`](docs/api.md) in sync.** Any HTTP endpoint added or
  changed in `bin/pignusd` or `bin/pignus-oracle` must be updated in
  `docs/api.md` in the same change, since the page, CLI, responder, and
  liquidator all depend on it.
- **Deployment:** see [`deploy/DEPLOY.md`](deploy/DEPLOY.md). The server pulls
  from GitHub and runs from that checkout; do not edit source or copy binaries
  onto it.
- **Related design docs:** [`docs/pignus-design.md`](docs/pignus-design.md)
  covers the trust surface, replay window, 64-bit bound, and collateral tiers;
  `DESIGN.md` in the `openamp` and `opendamp` repositories covers Tiers C and D;
  and `docs/simplicity-dex-covenant-offers-design.md` in `seqdex` documents the
  output-map and self-replication techniques.
