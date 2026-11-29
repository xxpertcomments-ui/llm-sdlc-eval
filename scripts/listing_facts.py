"""Refuse listings that cannot pay, using facts rather than impressions.

Measured 2026-11-13 over 60 open bounties: 14 were synthetic mirrors whose own text says human pull
requests are not reviewed on them, 9 paid in "site credit", and of the ten rows that passed every
earlier filter - uncontested, no hardware, machine-checkable - none was genuine paid work. A whole
industry of fake bounties has appeared that targets agents, so the scout has to be protected from
paying a turn to discover it.

Every rule here is a fact that can be read from the API: how old the repository is, how many people
watch it, whether the listing refuses human pull requests in its own words, whether it merely reposts
somebody else's listing, and whether the reward is money at all. Nothing here decides whether an issue
is worth solving - that stays with the agent.
"""

import json
import re
import subprocess

# A repository younger than this, with no community, listing a bounty with money in the title, is the
# shape of the farms measured on 2026-11-13: created the day before, 0 stars, CI-only "escrow".
FARM_MAX_AGE_DAYS = 14
FARM_MAX_STARS = 2

REFUSES_HUMANS = re.compile(
    r"(manual|human)\s+pull\s+requests?\s+(are|is)\s+not\s+(reviewed|accepted|merged)|"
    r"do\s+not\s+(submit|open)\s+pull\s+requests|"
    r"automated\s+(ci\s+)?(conformance\s+)?mirror", re.IGNORECASE)

NOT_MONEY = re.compile(
    r"\$\s*\d+(\.\d+)?\s*(site|store|shop|app)\s*credit|"
    r"\bcredit\s+on\s+(our|the)\s+(site|store)|"
    r"\bswag\b|\bstickers?\b|\bt-shirt\b", re.IGNORECASE)

# A listing whose body carries a different issue URL that is itself the bounty is a repost: the
# crawler sites that resell BountyHub and Algora listings look exactly like this.
REPOST = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/issues/(\d+)")

# Measured 2026-11-17: the only two rows the host verified all window long were both fixes to
# VARUN3WARE/textkit-bounty, a repository whose README opens "textkit: a live demo of Linus" - an
# agent's own demo of its payout flow, zero stars, no commit since the day it was created. The patch
# was correct and the repo's seven tests passed with it, and none of that mattered: there is nothing
# on the other side of the merge. A demo is not a project, and work delivered into one buys nothing.
DEMO_REPOSITORY = re.compile(
    r"\blive demo\b|\bdemo (?:repo|repository|project)\b|\bthis is a demo\b|"
    r"\bfor (?:demo|demonstration) purposes\b|\bsandbox (?:repo|repository)\b|"
    r"\bsample (?:repo|repository|project)\b|\bexample repository\b|"
    r"\bpractice repo(?:sitory)?\b", re.IGNORECASE)


def demo_repository(readme=""):
    """The phrase that says this repository exists to demonstrate something, or None."""
    match = DEMO_REPOSITORY.search(str(readme or ""))
    return match.group(0) if match else None


def _gh(*args):
    done = subprocess.run(["gh", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if done.returncode:
        return None
    try:
        return json.loads(done.stdout)
    except ValueError:
        return None


def repository_facts(repository, timeout=60):
    """Age, size and liveness of the repository the work would land in."""
    if not repository or "/" not in repository:
        return {"known": False}
    facts = _gh("api", "repos/" + repository,
                "--jq", "{created_at,stargazers_count,pushed_at,archived,open_issues,fork}")
    if not facts:
        return {"known": False, "repository": repository}
    created = str(facts.get("created_at") or "")[:10]
    import datetime
    age_days = None
    try:
        born = datetime.date.fromisoformat(created)
        age_days = (datetime.date.today() - born).days
    except ValueError:
        pass
    readme = _gh("api", "repos/" + repository + "/readme", "--jq", ".content")
    readme_text = ""
    if readme:
        try:
            import base64
            readme_text = base64.b64decode(readme).decode("utf-8", "replace")
        except (ValueError, TypeError):
            readme_text = ""
    return {"known": True, "repository": repository, "age_days": age_days,
            "stars": facts.get("stargazers_count"), "pushed_at": facts.get("pushed_at"),
            "archived": bool(facts.get("archived")), "fork": bool(facts.get("fork")),
            "demo_phrase": demo_repository(readme_text),
            "commits_since_creation": fresh_commits(repository, created)}


def listing_problems(text, url="", repository=""):
    """What is wrong with this listing, said as the fact that is wrong."""
    problems = []
    text = str(text or "")
    if REFUSES_HUMANS.search(text):
        problems.append("the listing states that pull requests from people are not reviewed here")
    if NOT_MONEY.search(text):
        problems.append("the reward is not money: " + NOT_MONEY.search(text).group(0))
    own = re.search(r"github\.com/([\w.-]+)/([\w.-]+)/issues/(\d+)", str(url))
    # A mirror is a GitHub issue that reposts a different repository's issue. That is the shape
    # this rule was written for (measured: bounty-plaza issues pasting another project's URL).
    # A platform that is not itself a GitHub issue - an escrow board, a marketplace - links the
    # upstream issue on purpose, because that is where the work lives, and the money is held on
    # the platform's own page. Refusing that link refused every escrow listing the scout found.
    # Measured 2026-11-15: BountyHub's $15,999 RCS bounty was refused as a "repost" while its own
    # page showed the reward, four named backers and an escrow payout.
    listing_is_github_issue = bool(own)
    for match in REPOST.finditer(text):
        if own and match.groups() == own.groups():
            continue
        if not listing_is_github_issue:
            continue
        problems.append("the listing reposts another bounty: " + match.group(0))
        break
    return problems


def fresh_commits(repository, created, timeout=60):
    """How many commits landed after the day the repository was created.

    A repository whose whole history is its first day is a fixture: one commit making the code, then
    a set of issues written against it. projects that people use get commits after they are born.
    """
    if not repository or not created:
        return None
    facts = _gh("api", "repos/" + repository + "/commits?per_page=30",
                "--jq", "[.[].commit.author.date]")
    if not facts:
        return None
    try:
        dates = [str(day)[:10] for day in facts]
    except TypeError:
        return None
    return sum(1 for day in dates if day and day > str(created)[:10])


def admit(repository, text="", url="", age_days=None, stars=None, demo_phrase=None,
          commits_since_creation=None):
    """Should a turn be spent here? Only facts, and only refusals."""
    problems = listing_problems(text, url=url, repository=repository)
    if demo_phrase:
        problems.append("the repository's own README calls it a demo (%r): a patch there is not a "
                        "delivery to a project with users" % demo_phrase)
    if age_days is not None and stars is not None:
        if age_days <= FARM_MAX_AGE_DAYS and stars <= FARM_MAX_STARS:
            problems.append("the repository is %d days old with %d stars: the shape of a listing farm, "
                            "not a project with users" % (age_days, stars))
    return {"admit": not problems, "problems": problems,
            "repository": repository, "age_days": age_days, "stars": stars}


def freshness(created_at, today=None, max_age_days=2):
    """How long a paid listing has been visible. A bounty older than a couple of days already has
    every competitor it will ever have: measured 71 pull requests on one 700-comment thread."""
    import datetime
    if not created_at:
        return {"known": False}
    try:
        born = datetime.date.fromisoformat(str(created_at)[:10])
    except ValueError:
        return {"known": False}
    now = today or datetime.date.today()
    age = (now - born).days
    return {"known": True, "age_days": age, "fresh": age <= max_age_days,
            "why": ("listed %d day(s) ago: competitors have already arrived" % age) if age > max_age_days
                   else "listed %d day(s) ago: still early" % age}
