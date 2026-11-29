"""Do not spend a delivery turn on a listing that cannot pay.

The scout decides what the work is. This gate only checks facts about the listing it chose: is the
repository old enough to have users, does the listing refuse pull requests from people, is the reward
money, does it merely repost somebody else's bounty. Measured 2026-11-13: 14 of 60 open bounties were
mirrors that refuse human pull requests and none of the ten apparently winnable rows was genuine.
"""

import json
import re
import sys
import time

import re

import listing_facts
import work_item
from bounty_admission import FLOOR
from open_world_payment import RAILS

# A rate is money too: "we pay $85/hour", "budget of $2,000-3,000". The brief's second shape is a
# client with a stated rate and no fixed price, and the gate must see it without pretending a rate
# is a total.
RATE = re.compile(
    r"\$\s?\d[\d,]*(?:\.\d+)?\s*(?:/|per\s)\s*(?:hour|hr|h\b|day|week|month)", re.IGNORECASE)
# A stated figure is money only when the same sentence carries payment language. A bare "$1" is a
# shell variable, "$128" is a LaTeX dimension, and the 2026-11-14 sweep found nine such false
# positives; requiring the word that makes it an offer is what separates them.
PAYS = re.compile(r"\b(?:pay|pays|paying|paid|budget|budgeted|bounty|reward|compensat\w*|"
                  r"offer\w*|rate|escrow|stipend|prize)\b", re.IGNORECASE)
FIGURE = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?")


def _repository_of(item):
    """The repository this row's work would land in, from the URL or the row itself."""
    route = item.get("route") if isinstance(item.get("route"), dict) else {}
    if route.get("where"):
        match = re.search(r"github\.com/([\w.-]+/[\w.-]+)", str(route["where"]))
        if match:
            return match.group(1)
    source = item.get("source") if isinstance(item.get("source"), dict) else {}
    for value in (source.get("url"), source.get("title"), source.get("where")):
        match = re.search(r"github\.com/([\w.-]+/[\w.-]+)", str(value or ""))
        if match:
            return match.group(1)
    repo = item.get("repository")
    if isinstance(repo, dict) and repo.get("url"):
        match = re.search(r"github\.com/([\w.-]+/[\w.-]+)", str(repo["url"]))
        if match:
            return match.group(1)
    return ""


def _listing_text(item):
    """Everything the row says the listing said, so the refusal quotes the listing's own words."""
    parts = []
    for key in ("task", "money", "notes"):
        value = item.get(key)
        if isinstance(value, dict):
            parts.extend(str(v) for v in value.values())
        elif value:
            parts.append(str(value))
    return "\n".join(parts)


def forensics_problems(item):
    """Did the scout do the forensic reading the brief demands?

    The brief makes the scout read the conversation to the bottom and count the competition
    before a row is written. Nothing checked that it had. Measured 2026-11-15: a $15,999 escrowed
    bounty was admitted with ``forensics.winnable`` = admit-with-gap and ``competition`` reading
    "none currently open", while the listing's own page read **Claims (35)** with thirty-six
    linked submissions. The row was not read, it was assumed.

    These are fact checks on what the row records, not a judgement of the work. A row that never
    recorded a winnable verdict, or that names a crowd and calls itself winnable, is refused.
    """
    forensics = item.get("forensics") if isinstance(item.get("forensics"), dict) else {}
    problems = []
    raw_value = forensics.get("winnable")
    # Measured 2026-11-15, round diag-7: the scout wrote ``winnable: true`` - a boolean, which is
    # the plainest way to say yes - and the gate read it as the string "true", matched no token and
    # refused the row. A fact check reads the answer, not its punctuation.
    if isinstance(raw_value, bool):
        raw = "yes" if raw_value else "no"
    else:
        raw = str(raw_value or "").strip().lower()
    # The brief asks for one of three words, then the deciding fact after it. Read the leading
    # token so a row that wrote "only-with-handoff - because ..." is judged on its verdict rather
    # than on its punctuation.
    winnable = ""
    for token in ("only-with-handoff", "yes", "no"):
        if raw.startswith(token):
            winnable = token
            break
    if not winnable:
        problems.append("forensics.winnable: the row never says whether the work can be won")
    if not str(forensics.get("competition") or "").strip():
        problems.append("forensics.competition: the row never says what the competition was")
    # Competition is recorded, never refused. Baba 2026-11-15: "you will not find a single market
    # where there is no contest... if you think you should always go for non-contested bounty
    # markets, then it is a wrong view of the world." A crowd is a fact to read, not a verdict to
        # compute: whether 35 claimants make a bounty unwinnable depends on the thread, the payer
    # and the evidence, and only the agent reading it can say. So the gate requires that the row
    # *saw* the competition and said whether the work can be won - and refuses nothing on the size.
    return problems


def _named_documents(quote):
    """The document names a quote appeals to: 'per SAFETY_ADVISORIES.md', 'see CONTRIBUTING'."""
    names = re.findall(r"([A-Za-z0-9_.\-]+\.md)", str(quote or ""), re.IGNORECASE)
    return [n for n in dict.fromkeys(names)]


def _raw_url(repo, name, branch="main"):
    return "https://raw.githubusercontent.com/%s/%s/%s" % (repo, branch, name.lstrip("/"))


def _document_exists(repo, name, timeout=20):
    """Is the document the quote names actually in the repository?

    Returns ``(exists, status)``. A 404 is a fact, not a failure: the quote appeals to a document
    that is not there, which means the sentence attributed to the payer was not written by them.
    """
    import urllib.error
    import urllib.request

    for branch in ("main", "master"):
        url = _raw_url(repo, name, branch)
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status == 200:
                    return True, "found on %s" % branch
        except urllib.error.HTTPError as error:
            if error.code != 404:
                return False, "HTTP %s" % error.code
        except (urllib.error.URLError, OSError) as error:
            return False, "unreachable: %s" % type(error).__name__
    return False, "404 on main and master"


def _quote_is_in_document(quote, text):
    """Is the quoted sentence actually in the document, ignoring whitespace differences?

    A quote is evidence only if it appears. Requiring an exact substring would refuse a genuine
    quote reflowed by markdown, so the comparison is on collapsed whitespace and case.
    """
    def norm(value):
        return " ".join(str(value or "").split()).lower()

    body = norm(text)
    if not body:
        return False
    # Try the whole quote, then progressively shorter leading fragments. A real quote survives
    # some truncation; a fabricated one does not appear at all.
    words = norm(quote).split()
    for size in (len(words), 24, 16, 12, 8):
        if size > len(words):
            continue
        if " ".join(words[:size]) in body:
            return True
    return False


def citation_problems(item):
    """A quote that appeals to a document must find it, and the sentence must be in it.

    Measured 2026-11-15: a round banked `lambdaclass/stabileo#2140` with
    `money.quote` = "Pay for reproducible wrong or unconservative results ... with severity by the
    SAFETY_ADVISORIES.md scale". Neither `SAFETY_ADVISORIES.md` nor `SECURITY.md` exists in that
    repository - both 404. The scout invented a payer sentence and attributed it to a policy file it
    never read, which is exactly what the brief forbids.

    This is a fact check, not a judgement: does the named document exist, and does the quoted
    sentence appear in it. It belongs in code for the same reason `require_commands` does.
    """
    money = item.get("money") if isinstance(item.get("money"), dict) else {}
    quote = str(money.get("quote") or "").strip()
    if not quote:
        return []
    names = _named_documents(quote)
    if not names:
        return []
    repo = str(money.get("payer_url") or "").strip().rstrip("/")
    match = re.search(r"github\.com/([^/]+/[^/]+)", repo)
    if not match:
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        match = re.search(r"github\.com/([^/]+/[^/]+)",
                          str(source.get("url") or "") + " " + str(source.get("codebase") or ""))
    if not match:
        return ["money.quote: names %s but no GitHub repository is recorded to resolve it in"
                % ", ".join(names)]
    repo = match.group(1)
    problems = []
    for name in names:
        exists, status = _document_exists(repo, name)
        if not exists:
            problems.append("money.quote: cites %s in %s but that document is not there (%s) - the "
                            "sentence attributed to the payer was not written by them"
                            % (name, repo, status))
            continue
        import fetch_page
        try:
            document = fetch_page.fetch(_raw_url(repo, name, "main"), max_chars=200000)
        except Exception as error:
            problems.append("money.quote: %s in %s could not be read to verify the quote (%s)"
                            % (name, repo, type(error).__name__))
            continue
        text = (document or {}).get("text") or ""
        if not _quote_is_in_document(quote, text):
            problems.append("money.quote: %s exists in %s but does not contain the quoted sentence"
                            % (name, repo))
    return problems


def payment_problems(item):
    """Is there a payer and an amount? Named as what is absent.

    The brief tells the scout that no payer means no row, and a brief is not a gate: measured
    2026-11-15, a round banked a real defect with ``money.amount_usd`` null and the row went
    straight through. The delivery engine has no acceptance to meet and no author to return to,
    so the work is unpaid by construction. This is the fact check, in the same terms the legacy
    admission uses: a payer's sentence, a figure, and the floor.
    """
    money = item.get("money") if isinstance(item.get("money"), dict) else {}
    problems = []
    quote = str(money.get("quote") or "").strip()
    rail = str(money.get("rail") or "").strip().lower()
    # "unstated" is a sentinel, not a rail: it means the scout looked and the source does not say.
    # That is an answer the delivery engine can act on. Null is a gap it cannot see. Both are
    # distinct from a rail the owner cannot receive, which is still refused.
    if rail and rail != "unstated" and rail not in RAILS:
        problems.append("money.rail: %r is not a rail the owner can receive (%s)"
                        % (rail, ", ".join(sorted(RAILS))))
    if not str(money.get("payer") or "").strip():
        problems.append("money.payer: nobody is named as paying for this work")
    if not str(money.get("quote") or "").strip():
        problems.append("money.quote: no sentence from the payer states the money")
    amount = money.get("amount_usd")
    if amount is None or isinstance(amount, bool) or not str(amount).strip():
        # The brief allows a second shape: a client with a stated rate and no fixed price, where the
        # exact figure is settled by conversation. A rate is money; a blank is not. Measured
        # 2026-11-15: requiring a number refused the only shape the escrow population offers when a
        # client names an hourly rate instead of a bounty.
        quote = str(money.get("quote") or "")
        stated = bool(RATE.search(quote)) or (bool(FIGURE.search(quote)) and bool(PAYS.search(quote)))
        if not stated:
            problems.append("money.amount_usd: no amount is stated, so there is nothing to deliver "
                            "for, and no rate either")
    else:
        try:
            if float(str(amount).replace(",", "").replace("$", "")) < float(FLOOR):
                problems.append("money.amount_usd: %s is below the %s USD floor"
                                % (amount, FLOOR))
        except (TypeError, ValueError):
            problems.append("money.amount_usd: %r is not a number" % (amount,))
    # Measured 2026-11-15, tracing the $15,999 BountyHub row through the live gate: it was admitted
    # with amount 15999 and rail null, because rail was optional. The row would have been delivered
    # and could not have been paid - nobody wrote down how the money arrives. So a row that claims
    # money must say by what rail, or say plainly that the source does not state one. "unstated" is
    # a fact the delivery engine can act on; null is a gap it cannot.
    if amount is not None and str(amount).strip() and not isinstance(amount, bool):
        if not str(money.get("rail") or "").strip():
            problems.append("money.rail: an amount is claimed but no rail is recorded - say how the "
                            "money arrives, or record 'unstated' if the source does not say")
    # A quote that appeals to a document must find it. Measured 2026-11-15: a row cited
    # SAFETY_ADVISORIES.md in a repository that has no such file, and the sentence it attributed to
    # the payer was not the payer's. A citation to a document that does not exist is a fabricated
    # offer, not a lead.
    if quote and _named_documents(quote):
        citation = citation_problems(item)
        problems.extend(citation)
    return problems


def reproduction_problems(item):
    """The facts that make a repair provable, named as what is absent.

    A brief says the row is a failing check. Nothing enforced it, so a business-strategy enhancement
    and an escrowed digest both reached delivery with no command at all. This is the fact check: the
    row must name the command, quote what it says today, and say what it should say afterwards.
    """
    proof = item.get("proof") if isinstance(item.get("proof"), dict) else {}
    # The schema puts reproduction at the top level (work_item.FIELDS), and older rows carried it
    # inside proof. Read both, so the gate checks the fact wherever the row put it. Measured
    # 2026-11-15: reading only proof.reproduction made this check pass every row, because no row
    # in the current schema has that key.
    repro = item.get("reproduction")
    if not isinstance(repro, dict):
        repro = proof.get("reproduction") if isinstance(proof.get("reproduction"), dict) else {}
    problems = []
    # A defect is proved by a command that fails today and passes after the fix.
    #
    # Baba 2026-11-15: that rule was measured against a real failure - an approved PR merged a
    # feature nobody asked for - but it also excluded the largest genuinely-funded category on the
    # reachable boards, which is the paid feature build. Measured round diag-6: warpspeed's paid
    # builds (audio notes, email UI, a summarizer) were all refused as "a build, not a repair", and
    # the round returned zero rows. A freelancer sells builds. So a build is admissible when it
    # carries an acceptance the payer stated: what must exist, and how they will check it.
    acceptance = str((proof.get("acceptance") or "")).strip()
    command = str(repro.get("command") or "").strip()
    is_build = str(repro.get("kind") or "").strip().lower() in ("build", "feature")
    # A build is proved by its acceptance; a defect by a command that fails today and passes after
    # the fix. A row labelled a build needs the acceptance; a row labelled a defect needs the
    # command and its quoted failure. A row with neither label but with an acceptance is treated as
    # a build, because the acceptance is the evidence the payer asked for.
    if is_build and not acceptance:
        # A build is proved by its acceptance. The command may exist (it is how the engine will
        # check its own work), but without an acceptance there is nothing the payer said would
        # satisfy them, so the row is unbounded and refused.
        problems.append("proof.acceptance: a build must say what the payer will check - a "
                        "build with no stated acceptance is not a row")
        return problems
    if is_build:
        return problems
    if not command and acceptance:
        # No command and no build label, but an acceptance is stated: treat it as a build rather
        # than refusing a row that carries the evidence the payer asked for.
        return problems
    if not command:
        problems.append("proof.reproduction.command: the command that fails today is not named")
    if not str(repro.get("fails_because") or "").strip():
        problems.append("proof.reproduction.fails_because: today's output is not quoted")
    if not str(repro.get("expected") or "").strip():
        problems.append("proof.reproduction.expected: what it should say is not stated")
    return problems


def claim_problems(item):
    """Has this bounty already been claimed by someone else?

    Baba 2026-11-15: "money is everywhere, claimable money is the rare thing." The scout records
    who may still claim the work; this is the fact check. A swarmed bounty is not unwinnable - a
    better fix still wins - but an empty field means nobody looked, and a closed question is a stop.
    """
    forensics = item.get("forensics") if isinstance(item.get("forensics"), dict) else {}
    raw = str(forensics.get("claim") or "").strip()
    if not raw:
        return ["forensics.claim: the row never says whether the bounty is still claimable"]
    if raw.lower().startswith(("taken-by-author", "expired", "closed")):
        return ["forensics.claim: %s" % raw]
    return []


def check(item, cheap=True):
    repository = _repository_of(item)
    text = _listing_text(item)
    source = str(((item.get("source") or {}) if isinstance(item.get("source"), dict) else {})
                 .get("url") or "")
    measured = listing_facts.repository_facts(repository) if (repository and cheap) else {}
    verdict = listing_facts.admit(repository, text=text, url=source,
                                  age_days=measured.get("age_days"),
                                  stars=measured.get("stars"),
                                  demo_phrase=measured.get("demo_phrase"),
                                  commits_since_creation=measured.get("commits_since_creation"))
    if measured.get("archived"):
        verdict["problems"].append("the repository is archived")
        verdict["admit"] = False
    repro = reproduction_problems(item)
    if repro:
        verdict["problems"].extend(repro)
        verdict["admit"] = False
    payment = payment_problems(item)
    if payment:
        verdict["problems"].extend(payment)
        verdict["admit"] = False
    forensics = forensics_problems(item) + claim_problems(item)
    if forensics:
        verdict["problems"].extend(forensics)
        verdict["admit"] = False
    if cheap:
        # A citation check costs a network read per named document, so it is a release-time gate,
        # not a per-listing one. The scout is told to record the document it read; this is the
        # host confirming the document exists and carries the sentence.
        citation = citation_problems(item)
        if citation:
            verdict["problems"].extend(citation)
            verdict["admit"] = False
    return verdict


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    rows = [json.loads(line) for line in open(argv[0], encoding="utf-8") if line.startswith("{")]
    for row in rows:
        print(json.dumps({"source": ((row.get("source") or {}).get("url")),
                          **check(work_item.normalize(row))}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
