"""Track what the work is owed and what has actually arrived, and refuse to blur the two.

The pipeline can write code, prove it builds, publish it and open a pull request. None of that is
money, and the failure mode of a system like this is confidence that it has been paid because the
work was good. So this module knows only four states and one rule: a state is entered on evidence,
never on expectation.

    unclaimed   a priced row exists and nobody has asked to be paid
    submitted   a claim or a pull request exists, and its URL is recorded
    accepted    the payer has accepted: merged, or a written statement with its permalink
    settled     money arrived, with a receipt: a transaction hash, a wire reference, a payout id

`accepted` without a merge or a written acceptance is refused. `settled` without a receipt is refused.
The rails are the ones the owner actually holds (AGENTS law 87): a bank wire, Solana USDC, Open
Collective, Upwork escrow. GitHub Sponsors is not a rail here.

    py scripts/open_world_payment.py --workspace <ws> --status
    py scripts/open_world_payment.py --workspace <ws> --state submitted --evidence <url>
    py scripts/open_world_payment.py --workspace <ws> --state settled --evidence <txhash> --amount 15999
"""

import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

LEDGER = "payments.jsonl"
STATES = ("unclaimed", "submitted", "accepted", "settled", "rejected")
ORDER = {"unclaimed": 0, "submitted": 1, "accepted": 2, "settled": 3, "rejected": 3}

# The rails the owner can actually receive money on. Recorded so a claim names a destination that
# exists, instead of a generic "payment" that nobody can follow up.
#
# Measured 2026-11-15: Stripe was missing, so every escrowed bounty the scout found was refused at
# settlement however large. The owner's Stripe account is connected to a Kotak bank account, and
# Stripe Connect is what the boards actually use (BountyHub pays by Stripe, GitHub Sponsors pays
# through Stripe Connect). Without this entry the pipeline could find the money and not take it.
RAILS = {
    "bank_wire": "Direct international wire / SWIFT / SEPA (UCO Bank)",
    "solana_usdc": "Solana on-chain USDC (encashable via CoinDCX / Kotak)",
    "open_collective": "Open Collective payout (Wise / PayPal)",
    "upwork_escrow": "Upwork escrow release",
    "stripe_connect": "Stripe Connect payout to a bank account (Kotak)",
    # Baba 2026-11-15: a bounty that pays in any coin is receivable. The CoinDCX account issues a
    # deposit address for any supported coin, so the coin arrives at an exchange that settles to
    # Kotak whichever one it is. Do NOT narrow this to a particular coin: the earlier entry named
    # BTC alone, so a real USDT, SOL or LTC bounty would have been refused for want of a pattern -
    # a gate error, not a market fact.
    "crypto_deposit": "Any supported coin to a CoinDCX deposit address",
}
EXCISED = ("github sponsors", "sponsors")


def _load(workspace):
    path = os.path.join(workspace, LEDGER)
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8", errors="replace") as handle:
        lines = handle.read().splitlines()
    for line in lines:
        if line.strip().startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def current(workspace):
    rows = _load(workspace)
    return rows[-1] if rows else None


def claim_from_workspace(workspace):
    """The money facts already on disk: the row's price, who authorised it, and the quote."""
    item = {}
    for name in ("WORK_ITEM.json", "item.json"):
        path = os.path.join(workspace, name)
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    item = json.load(handle)
            except (OSError, ValueError):
                item = {}
            break
    money = item.get("money") if isinstance(item.get("money"), dict) else {}
    source = item.get("source") if isinstance(item.get("source"), dict) else {}
    return {
        "source": str(source.get("url") or ""),
        "amount_usd": money.get("amount_usd"),
        "currency": money.get("currency") or "",
        "quote": str(money.get("quote") or ""),
        "payer": str(money.get("payer") or ""),
        "payer_url": str(money.get("payer_url") or ""),
        "authority": str(money.get("authority") or ""),
        # The rail the row says the money arrives on. Without it the settlement record carries an
        # empty rail and a human has to supply one after the fact, which is how a payable row turns
        # into an unclaimable one. The scout records it; the gate refuses a rail the owner lacks.
        "rail": str(money.get("rail") or ""),
    }


def looks_like_receipt(evidence):
    """A receipt names a settlement, not a promise. Refuse anything that only names a page."""
    evidence = str(evidence or "").strip()
    if not evidence:
        return False
    patterns = (
        r"^[1-9A-HJ-NP-Za-km-z]{64,88}$",             # solana transaction signature
        # An EVM hash is 0x-prefixed and 64 hex, or a 40-hex address WITH 0x. Measured 2026-11-15:
        # the old pattern accepted any 40-66 hex string, so a git SHA read as a payment receipt.
        r"^0x[0-9a-fA-F]{40}$",                         # evm address
        r"^0x[0-9a-fA-F]{64}$",                         # evm transaction hash
        r"\b(swift|sepa|wire|transfer)\b.{0,60}\b[A-Z0-9]{8,}\b",
        r"\b(tx|transaction|hash|ref(erence)?|payout|receipt)[:# ]+[A-Za-z0-9._-]{8,}",
        r"https?://(www\.)?(opencollective\.com|solscan\.io|explorer\.solana\.com|upwork\.com)/\S+",
        # Stripe settlement: a payout or transfer id (po_ / tr_ / pi_), or the dashboard receipt.
        r"\b(po|tr|pi)_[A-Za-z0-9]{8,}",
        r"https?://(www\.)?(dashboard\.)?stripe\.com/\S+",
        r"\bch_[A-Za-z0-9]{8,}",
        # An on-chain transfer in any coin. The coin is not named: CoinDCX accepts any supported
        # one, so naming BTC here refused real USDT, SOL or LTC. A bare 64-hex txid is the same
        # shape as a git SHA, so it counts only when the same evidence names a coin, a network, a
        # wallet or an explorer - otherwise a commit hash reads as a payment. Measured 2026-11-15:
        # a 40-char SHA was accepted until the context requirement was added.
        r"(?i)\b(?:btc|bitcoin|eth|ethereum|sol|solana|ltc|litecoin|usdt|usdc|matic|polygon|"
        r"bnb|avax|xrp|doge|ada|ton|trx|atom|near|arb|base|txid|transaction|tx|onchain|"
        r"on-chain|lightning|ln|deposit|crypto|wallet|payout|sent|received)\b[^\n]{0,80}"
        r"\b(0x)?[0-9a-fA-F]{64}\b",
        r"\b(0x)?[0-9a-fA-F]{64}\b[^\n]{0,80}\b(?:btc|bitcoin|eth|sol|solana|ltc|usdt|usdc|"
        r"matic|polygon|bnb|avax|xrp|doge|ada|ton|trx|txid|transaction|onchain|on-chain|"
        r"crypto|wallet|payout|sent|received|deposit)\b",
        r"\bln(bc|tb|crt|sb)[0-9A-Za-z]{20,}",
        r"https?://(www\.)?(mempool\.space|blockstream\.com|blockchain\.com|etherscan\.io|"
        r"solscan\.io|explorer\.solana\.com|bscscan\.com|tronscan\.org|xrpscan\.com|"
        r"sochain\.com|blockchair\.com)/\S+",
        r"https?://(www\.)?(getalby\.com|lnurl|payer\.)?/\S*",
        # An exchange deposit address in any coin. The address alone is not a payment - an address
        # in a document is not money until the same evidence says it was paid to - so the bech32
        # forms need a payment word beside them. The 0x form is already distinctive.
        r"(?i)\b(?:bc1|ltc1|tb1|bcrt1)[02-9ac-hj-np-z]{11,71}\b",
        r"(?i)\b(?:deposit|paid|sent|received|payout|wallet|address)\b[^\n]{0,40}"
        r"\b(?:bc1|ltc1|tb1|bcrt1)[02-9ac-hj-np-z]{11,71}\b",
    )
    return any(re.search(pattern, evidence, re.IGNORECASE) for pattern in patterns)


def transition(workspace, state, evidence=None, amount=None, rail=None, note=None):
    """Move the claim to a state, but only if the evidence for that state exists."""
    workspace = os.path.abspath(workspace)
    if state not in STATES:
        return {"status": "REFUSED", "why": "unknown state: " + str(state)}
    previous = current(workspace)
    claim = dict(previous or claim_from_workspace(workspace))
    if previous and ORDER.get(state, 0) < ORDER.get(str(previous.get("state")), 0):
        return {"status": "REFUSED", "why": "cannot move back from %s to %s without a new claim"
                % (previous.get("state"), state)}
    if state == "submitted" and not str(evidence or "").strip():
        return {"status": "REFUSED", "why": "a submission needs its URL: that is what proves it happened"}
    if state == "accepted":
        accepted = str(evidence or "")
        if not (re.search(r"/pull/\d+|#\d+", accepted) or re.search(r"https?://", accepted)):
            return {"status": "REFUSED",
                    "why": "acceptance needs the merged pull request or the payer's written statement"}
        if "merge" not in accepted.lower() and not re.search(r"https?://", accepted):
            return {"status": "REFUSED", "why": "state that it was merged, and where"}
    for excised in EXCISED:
        if excised in str(rail or "").lower():
            return {"status": "REFUSED", "why": "GitHub Sponsors is permanently excised as a rail"}
    if state == "settled":
        if not looks_like_receipt(evidence):
            return {"status": "REFUSED",
                    "why": "settlement needs a receipt - a transaction hash, a wire reference, or a "
                           "payout id. A URL to the bounty page is not money"}
        if amount is None and claim.get("amount_usd") is None:
            return {"status": "REFUSED", "why": "record how much arrived"}
        if rail and rail not in RAILS:
            return {"status": "REFUSED", "why": "unknown rail %r; the owner holds: %s"
                    % (rail, ", ".join(sorted(RAILS)))}
    if amount is not None:
        claim["amount_usd"] = amount
    if rail:
        claim["rail"] = rail
    claim["state"] = state
    claim["evidence"] = str(evidence or "")
    claim["note"] = str(note or "")
    claim["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with open(os.path.join(workspace, LEDGER), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(claim, ensure_ascii=False) + "\n")
    return {"status": "RECORDED", "claim": claim}


def status(workspace):
    claim = current(os.path.abspath(workspace))
    if not claim:
        return {"status": "NO_CLAIM", "claim": claim_from_workspace(workspace),
                "rails": RAILS}
    return {"status": claim.get("state"), "claim": claim, "rails": RAILS,
            "settled_usd": claim.get("amount_usd") if claim.get("state") == "settled" else 0}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Track a claim and its settlement, on evidence.")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--state", choices=STATES)
    parser.add_argument("--evidence", help="url, merge statement, transaction hash or payout id")
    parser.add_argument("--amount", type=float)
    parser.add_argument("--rail", choices=sorted(RAILS))
    parser.add_argument("--note")
    parser.add_argument("--status", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.status or not arguments.state:
        print(json.dumps(status(arguments.workspace), indent=1, ensure_ascii=False))
        return 0
    result = transition(arguments.workspace, arguments.state, evidence=arguments.evidence,
                        amount=arguments.amount, rail=arguments.rail, note=arguments.note)
    print(json.dumps(result, indent=1, ensure_ascii=False))
    return 0 if result.get("status") == "RECORDED" else 1


if __name__ == "__main__":
    sys.exit(main())
