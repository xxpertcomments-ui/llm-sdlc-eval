"""The one link between the sovereign scout and the delivery engine.

A work item is the only thing that crosses from the scout to the delivery engine. It is a
fact document: where the work is published, what is asked, what money is attested and by
whom, how work is submitted there, how a result is proven, and what could stop delivery.
It carries no verdict about whether the work should be done; the scout decided that before
writing it.

Legacy GitHub rows are accepted and normalized into the same shape, so one reader serves
both the open world and an old shortlist. This module decides nothing: it names fields,
fills absent ones with empty values, and reports which facts are missing.
"""
from __future__ import annotations

FIELDS = ("source", "task", "money", "route", "proof", "risk", "minute_eye", "forensics",
          "reproduction")

SOURCE_FIELDS = ("platform", "url", "kind", "codebase")
TASK_FIELDS = ("title", "body", "deliverable")
MONEY_FIELDS = ("amount_usd", "currency", "quote", "payer", "payer_url", "authority", "rail")
ROUTE_FIELDS = ("kind", "where", "instructions", "record", "signup", "contact", "next_step")
PROOF_FIELDS = ("method", "acceptance", "evidence")
RISK_FIELDS = ("hardware", "credentials", "access", "ambiguity", "competition")
EYE_FIELDS = ("acceptance_criteria", "prerequisites", "payment_terms", "clarifications")
# What reading the conversation turned up. Measured 2026-11-13: microG GmsCore #2994 was admitted with
# $15,999 attached while its thread held 704 comments and two pull requests already closed unmerged,
# and reviewers were asking every author for a real-device test. Nothing in the row recorded that,
# because nothing was required to. These fields are that obligation in data form.
FORENSIC_FIELDS = ("comments_read", "prior_attempts", "competition", "reviewer_asks",
                   "hidden_caveats", "evidence_gap", "winnable", "verdict", "claim")
# The fact that separates money promised from money claimable. Measured 2026-11-15: a round
    # found three real engineering tasks and could deliver none of them as paid work - one had no
    # amount, one's bounty had already been filed by the issue's own author, one was a security
    # programme. Baba: "money is everywhere, claimable money is the rare thing." So the scout
    # records who may still claim it: open, taken-by-author, assigned, requires-account,
    # expired, or unpriced.
# The defect stated as something that can be run. Measured 2026-11-13: one approved pull request never
# merged because the claim was "it feels the same on my device" and no check could settle it. A row
# whose defect has a command either passes that command or does not.
REPRODUCTION_FIELDS = ("command", "fails_because", "expected")

SHAPE = {
    "source": SOURCE_FIELDS,
    "task": TASK_FIELDS,
    "money": MONEY_FIELDS,
    "route": ROUTE_FIELDS,
    "proof": PROOF_FIELDS,
    "risk": RISK_FIELDS,
    "minute_eye": EYE_FIELDS,
    "forensics": FORENSIC_FIELDS,
    "reproduction": REPRODUCTION_FIELDS,
}


def _text(value):
    if isinstance(value, str):
        return value.strip()
    if value is None:
        return ""
    return str(value)


def _mapping(value):
    return dict(value) if isinstance(value, dict) else {}


def normalize(row):
    """Return one work item with every field present.

    A row already in the open-world shape passes through. A legacy GitHub row
    (repo/issue/reward_quote/reward_usd/funding/code_evidence) is mapped into the same
    shape, so the delivery engine never has to know which kind of row it received.
    """
    row = _mapping(row)
    # Measured 2026-11-15, round e2e-1: the scout wrote ``"source": "<url>"`` - a bare string - and
    # normalize() discarded it, so a row carrying a perfectly good URL reached delivery with
    # source.url empty. A fact present in another shape is not an absent fact.
    if isinstance(row.get("source"), str):
        row = {**row, "source": {"url": row["source"]}}
    if isinstance(row.get("task"), str):
        row = {**row, "task": {"body": row["task"]}}
    item = {name: _mapping(row.get(name)) for name in FIELDS}
    source, task, money, route, proof, risk, eye, forensics, reproduction = (
        item[name] for name in FIELDS)

    # The schema puts the reproduction at the top level, and older rows carried it inside proof.
    # Normalize both directions, so the gate reads the fact wherever the row put it. Measured
    # 2026-11-15: a top-level reproduction survived normalize as {} while proof.reproduction held
    # the real one, and the fact check read the empty field and refused a row that had the fact.
    nested = _mapping(proof.get("reproduction"))
    if not _text(reproduction.get("command")) and _text(nested.get("command")):
        reproduction = dict(nested)
    if not _text(nested.get("command")) and _text(reproduction.get("command")):
        proof["reproduction"] = dict(reproduction)
    item["proof"] = proof
    item["reproduction"] = reproduction

    funding = _mapping(row.get("funding"))
    evidence = _mapping(row.get("code_evidence"))
    receipt = _mapping(row.get("admission_receipt"))
    repo = _text(row.get("repo"))
    number = row.get("issue")
    if not isinstance(number, int) or isinstance(number, bool):
        number = row.get("issue_number")
    if not isinstance(number, int) or isinstance(number, bool):
        number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        number = None
    url = _text(row.get("url")) or _text(funding.get("source_url"))

    source.setdefault("platform", "github" if repo else "")
    source.setdefault("url", url)
    source.setdefault("kind", "issue" if repo else "")
    source.setdefault("codebase", repo)

    task.setdefault("title", _text(row.get("title")))
    task.setdefault("body", _text(row.get("scope_quote")))
    task.setdefault("deliverable", _text(row.get("scope_quote")) or _text(row.get("title")))

    amount = row.get("reward_usd")
    if amount is None:
        amount = funding.get("amount")
    money.setdefault("amount_usd", amount)
    money.setdefault("currency", _text(funding.get("currency")) or ("USD" if amount is not None else ""))
    money.setdefault("quote", _text(row.get("reward_quote")))
    money.setdefault("payer", _text(funding.get("payer")))
    money.setdefault("payer_url", _text(funding.get("source_url")) or url)
    money.setdefault("authority", _text(funding.get("authority")))

    if repo and number:
        route.setdefault("kind", "pull_request")
        route.setdefault("where", "https://github.com/" + repo)
        route.setdefault("instructions", "Open a pull request against " + repo + " that closes #" + str(number) + ".")
    else:
        route.setdefault("kind", "")
        route.setdefault("where", "")
        route.setdefault("instructions", "")
    route.setdefault("record", "")

    proof.setdefault("method", "native tests" if repo else "")
    proof.setdefault("acceptance", _text(row.get("admission_reason")))
    proof.setdefault("evidence", _text(evidence.get("path")))

    for name in RISK_FIELDS:
        risk.setdefault(name, "")
    for name in EYE_FIELDS:
        eye.setdefault(name, _text(receipt.get(name)))

    item["legacy"] = {"repo": repo, "issue": number}
    return item


def missing_facts(item):
    """Name the facts a delivery needs and does not have. Not a verdict, a checklist."""
    missing = []
    if not _text(item.get("source", {}).get("url")):
        missing.append("source.url")
    if not _text(item.get("task", {}).get("deliverable")):
        missing.append("task.deliverable")
    if not _text(item.get("route", {}).get("kind")):
        missing.append("route.kind")
    if not _text(item.get("proof", {}).get("method")):
        missing.append("proof.method")
    return missing


def _block(title, mapping, fields):
    lines = ["## " + title, ""]
    for name in fields:
        value = mapping.get(name)
        if value in (None, "", []):
            value = "null"
        lines.append("- " + name + ": " + _text(value))
    lines.append("")
    return lines


def render(item):
    """The work item as markdown, for the delivery engine to read as its brief."""
    item = normalize(item)
    lines = ["# Work item", ""]
    for name in FIELDS:
        lines += _block(name, item[name], SHAPE[name])
    legacy = item.get("legacy") or {}
    lines += ["## legacy", "",
              "- repo: " + (_text(legacy.get("repo")) or "null"),
              "- issue: " + (_text(legacy.get("issue")) or "null"), ""]
    return "\n".join(lines)


def route_line(item):
    """One sentence the delivery engine can act on: how this work goes back."""
    item = normalize(item)
    route = item["route"]
    kind = _text(route.get("kind")) or "unspecified"
    where = _text(route.get("where")) or "unspecified"
    return kind + " at " + where
