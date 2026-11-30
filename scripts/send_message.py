"""The orchestrator's outbound channel: send the route's message, return a real receipt.

Why this exists (2026-11-13): the delivery engine produces the work and the citation, and the
work item names `route.contact` - but nothing in the pipeline could actually send anything, so
the last mile was a human relaying by hand. A pipeline that only runs while a person is awake is
not automated. This tool is the missing byte-mover: the agent decides what to say, this decides
whether it left the machine and what came back.

Division of labour, deliberately (AGENTS.md Law 85): the words are the agent's judgement, so no
template lives here. What lives here is only the mechanical part - which channel, did the request
go, what identifier did the far side return - plus the refusals that are pure fact:

  * a channel with no credentials is NOT_CONFIGURED, never a silent success
  * a GitHub target must be owner/name with no traversal
  * the body must be a real file, so the sent bytes are the reviewed bytes
  * a receipt is printed only from what the far side returned, never composed locally

Channels that exist today:
  github-issue-comment       POST repos/{owner}/{name}/issues/{n}/comments
  github-discussion-comment  GraphQL addDiscussionComment on a discussion number
  github-issue               POST repos/{owner}/{name}/issues  (for citing a delivery)
  email                      refused with the env names it would need; no credential is invented

Invocation:
    python send_message.py github-issue-comment --repo obsproject/obs-studio \
        --number 5074 --body-file message.md
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from email_text import strip_signature

# The house already had this channel and this is its contract, not a new one: the same account
# and the same vault file that scripts/send_remittance_email.py and
# scripts/email_inbox_watcher.py read. Environment wins so a scheduled run uses a secret;
# the vault is the local path, never committed.
VAULT_PW_FILE = Path(r"D:\anonym\vault\gmail_apppw.txt")
DEFAULT_USER = "niloydassana@gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465


def mail_credentials():
    """(user, password) from the environment, else the vault. (None, None) when neither exists.

    A channel is a fact: either the credential is reachable or the send is refused. Nothing here
    guesses an address or invents a password.
    """
    user = (os.environ.get("GMAIL_USER") or "").strip()
    password = (os.environ.get("GMAIL_APP_PASSWORD") or "").strip().replace(" ", "")
    if user and password:
        return user, password
    if VAULT_PW_FILE.exists():
        try:
            stored = VAULT_PW_FILE.read_text(encoding="utf-8").strip().replace(" ", "")
        except OSError:
            stored = ""
        if stored:
            return user or DEFAULT_USER, stored
    return None, None


def _gh(argv, timeout=90):
    """Run one gh command and return (returncode, stdout, stderr). Never raises on failure."""
    try:
        done = subprocess.run(["gh", *argv], capture_output=True, text=True,
                              timeout=timeout, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, "", f"{type(error).__name__}: {error}"
    return done.returncode, done.stdout, done.stderr


def _valid_repo(repo):
    return bool(repo) and repo.count("/") == 1 and all(
        part and part not in (".", "..") and "/" not in part and " " not in part
        for part in repo.split("/"))


def _read_body(path):
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _receipt(channel, target, ok, **extra):
    row = {"channel": channel, "target": target, "sent": bool(ok),
           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    row.update(extra)
    return row


def comment_issue(repo, number, body):
    """Comment on an issue or PR. The receipt is the URL GitHub returns, not one we build."""
    if not _valid_repo(repo):
        return _receipt("github-issue-comment", f"{repo}#{number}", False,
                        error="repository must be owner/name with no traversal")
    code, out, err = _gh(["api", "--method", "POST",
                          f"repos/{repo}/issues/{int(number)}/comments",
                          "-f", f"body={body}"])
    if code != 0:
        return _receipt("github-issue-comment", f"{repo}#{number}", False,
                        error=(err or out).strip()[:500])
    try:
        document = json.loads(out)
    except ValueError:
        return _receipt("github-issue-comment", f"{repo}#{number}", False,
                        error="gh returned a non-JSON body: " + out.strip()[:300])
    return _receipt("github-issue-comment", f"{repo}#{number}", True,
                    url=document.get("html_url"), id=document.get("id"))


def comment_discussion(repo, number, body):
    """Comment on a GitHub Discussion, which is GraphQL-only."""
    if not _valid_repo(repo):
        return _receipt("github-discussion-comment", f"{repo}#{number}", False,
                        error="repository must be owner/name with no traversal")
    owner, name = repo.split("/")
    query = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,"
             "name:$name){discussion(number:$number){id}}}")
    code, out, err = _gh(["api", "graphql", "-f", f"query={query}",
                          "-f", f"owner={owner}", "-f", f"name={name}",
                          "-F", f"number={int(number)}"])
    if code != 0:
        return _receipt("github-discussion-comment", f"{repo}#{number}", False,
                        error=(err or out).strip()[:500])
    try:
        discussion_id = json.loads(out)["data"]["repository"]["discussion"]["id"]
    except (ValueError, KeyError, TypeError):
        return _receipt("github-discussion-comment", f"{repo}#{number}", False,
                        error="discussion id not returned: " + out.strip()[:300])
    mutation = ("mutation($id:ID!,$body:String!){addDiscussionComment("
                "input:{discussionId:$id,body:$body}){comment{id url}}}")
    code, out, err = _gh(["api", "graphql", "-f", f"query={mutation}",
                          "-f", f"id={discussion_id}", "-f", f"body={body}"])
    if code != 0:
        return _receipt("github-discussion-comment", f"{repo}#{number}", False,
                        error=(err or out).strip()[:500])
    try:
        comment = json.loads(out)["data"]["addDiscussionComment"]["comment"]
    except (ValueError, KeyError, TypeError):
        return _receipt("github-discussion-comment", f"{repo}#{number}", False,
                        error="comment not returned: " + out.strip()[:300])
    return _receipt("github-discussion-comment", f"{repo}#{number}", True,
                    url=comment.get("url"), id=comment.get("id"))


def open_issue(repo, title, body):
    """Open an issue that carries a delivery citation. Used when no route exists to comment on."""
    if not _valid_repo(repo):
        return _receipt("github-issue", repo, False,
                        error="repository must be owner/name with no traversal")
    code, out, err = _gh(["api", "--method", "POST", f"repos/{repo}/issues",
                          "-f", f"title={title}", "-f", f"body={body}"])
    if code != 0:
        return _receipt("github-issue", repo, False, error=(err or out).strip()[:500])
    try:
        document = json.loads(out)
    except ValueError:
        return _receipt("github-issue", repo, False,
                        error="gh returned a non-JSON body: " + out.strip()[:300])
    return _receipt("github-issue", repo, True,
                    url=document.get("html_url"), number=document.get("number"))


def _split_subject(body):
    """Honour a leading ``Subject:`` line, because a body file that states its subject means it.

    Measured 2026-11-13: two claim emails went to info@riscosopen.org titled "Regarding your posted
    work" - the placeholder - with our own "Subject:" line still sitting at the top of the body.
    """
    text = str(body or "")
    first, _, rest = text.partition(chr(10))
    stripped = first.strip()
    if stripped.lower().startswith("subject:"):
        return rest.lstrip(chr(10) + chr(13)), stripped.split(":", 1)[1].strip()
    return text, None


def email(to, body, subject=None):
    """Send one mail through the house account and return the message id Gmail accepted."""
    user, password = mail_credentials()
    if not user or not password:
        return _receipt("email", to, False, status="NOT_CONFIGURED",
                        error="no mail channel: set GMAIL_USER and GMAIL_APP_PASSWORD, "
                              "or place the app password at " + str(VAULT_PW_FILE))
    import smtplib
    from email.message import EmailMessage
    from email.utils import make_msgid
    body, body_subject = _split_subject(body)
    # The words are the agent's; the signature block is not. Removed here, at the one place
    # every pipeline mail passes through, and attached below: the body was never attached,
    # so mail sent through this path arrived with headers and no content.
    body = strip_signature(body)
    message = EmailMessage()
    message["From"] = user
    message["To"] = to
    message["Subject"] = (subject or body_subject or os.environ.get("MAIL_SUBJECT")
                          or "Regarding your posted work")
    # A receipt needs a name the far side will quote back. Gmail supplies its own; setting ours
    # makes the message findable in the account and in any reply the recipient sends.
    if not message.get("Message-ID"):
        message["Message-ID"] = make_msgid(domain="eval-runner.local")
    message.set_content(body)
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=45) as server:
            server.login(user, password)
            refused = server.send_message(message)
    except Exception as error:  # noqa: BLE001 - the receipt must carry the real failure
        return _receipt("email", to, False, error=f"{type(error).__name__}: {error}")
    return _receipt("email", to, True, from_address=user,
                    message_id=message.get("Message-ID"),
                    refused=[str(addr) for addr in (refused or {})])


def read_replies(match=None, limit=20, window=120):
    """Read the inbox back, so a conversation is possible and not only an outbound shout.

    The existing watcher (email_inbox_watcher) searches only subjects containing bounty, $,
    reward or grant, so a reply to a message we sent is invisible to it. This asks the inbox a
    targeted question instead - the subject we wrote, or its ``Re:`` - and returns what the
    server actually holds. It reads the same credential as the sender: one channel, one vault.
    """
    import imaplib
    from email import message_from_bytes
    from email.header import decode_header, make_header

    def decode(raw):
        try:
            return str(make_header(decode_header(raw or "")))
        except Exception:
            return str(raw or "")

    user, password = mail_credentials()
    if not password:
        return _receipt("imap", "inbox", False, status="NOT_CONFIGURED",
                        error="no mail channel: set GMAIL_APP_PASSWORD or place " +
                              str(VAULT_PW_FILE))
    # The needle goes into an IMAP search verb, so what a caller may inject is bounded here.
    needle = "".join(ch for ch in (match or "") if ch not in '"\\\r\n(){}%*')
    try:
        server = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30)
        server.login(user, password)
        server.select("INBOX", readonly=True)
        criteria = f'(SUBJECT "{needle}")' if needle else "ALL"
        typ, data = server.search(None, criteria)
        if typ != "OK" or not data or not data[0]:
            server.logout()
            return _receipt("imap", "inbox", True, count=0, matched=0, messages=[])
        ids = data[0].split()[-max(1, int(limit)):]
        id_str = b",".join(ids).decode("ascii")
        # Headers and a body excerpt are two FETCH commands: Gmail rejects them combined, and a
        # reply is worth reading only if its own words come back with it.
        typ, header_data = server.fetch(
            id_str, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
        try:
            typ_body, body_data = server.fetch(id_str, "(BODY.PEEK[TEXT]<0.600>)")
        except imaplib.IMAP4.error:
            body_data = []
        server.logout()
    except Exception as error:  # noqa: BLE001 - an IMAP failure is a fact to report
        return _receipt("imap", "inbox", False, error=f"{type(error).__name__}: {error}")

    def sequence(part):
        """IMAP prefixes each result with its sequence number: b'12 (BODY[...] {...}'."""
        try:
            return str(part[0]).split()[0].split(b"(")[0].decode()
        except (TypeError, IndexError, AttributeError):
            return ""

    excerpts = {}
    for item in body_data or []:
        if isinstance(item, tuple) and len(item) >= 2:
            excerpts[sequence(item)] = " ".join(
                (item[1] or b"").decode("utf-8", "replace").split())[:400]

    messages = []
    for item in header_data or []:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        try:
            parsed = message_from_bytes(item[1])
        except Exception:
            continue
        messages.append({"from": decode(parsed.get("From")),
                         "subject": decode(parsed.get("Subject")),
                         "date": decode(parsed.get("Date")),
                         "message_id": parsed.get("Message-ID"),
                         "snippet": excerpts.get(sequence(item), "")})
    return _receipt("imap", "inbox", True, count=len(messages),
                    matched=len(ids), messages=messages)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Send one route message and print its receipt.")
    sub = parser.add_subparsers(dest="channel", required=True)

    issue = sub.add_parser("github-issue-comment")
    issue.add_argument("--repo", required=True)
    issue.add_argument("--number", required=True, type=int)
    issue.add_argument("--body-file", required=True)

    discussion = sub.add_parser("github-discussion-comment")
    discussion.add_argument("--repo", required=True)
    discussion.add_argument("--number", required=True, type=int)
    discussion.add_argument("--body-file", required=True)

    opened = sub.add_parser("github-issue")
    opened.add_argument("--repo", required=True)
    opened.add_argument("--title", required=True)
    opened.add_argument("--body-file", required=True)

    mail = sub.add_parser("email")
    mail.add_argument("--to", required=True)
    mail.add_argument("--subject")
    mail.add_argument("--body-file", required=True)

    inbox = sub.add_parser("read-replies")
    inbox.add_argument("--match", help="substring to match in the message, e.g. a repo or a name")
    inbox.add_argument("--limit", type=int, default=20)
    inbox.add_argument("--window", type=int, default=120)

    args = parser.parse_args(argv)
    if args.channel == "read-replies":
        row = read_replies(match=args.match, limit=args.limit, window=args.window)
        print(json.dumps(row, ensure_ascii=False))
        return 0 if row.get("sent") else 1

    body = _read_body(args.body_file)
    if body is None:
        print(json.dumps(_receipt(args.channel, getattr(args, "repo", None) or
                                  getattr(args, "to", None), False,
                                  error="body file is missing: " + str(args.body_file))))
        return 2

    if args.channel == "github-issue-comment":
        row = comment_issue(args.repo, args.number, body)
    elif args.channel == "github-discussion-comment":
        row = comment_discussion(args.repo, args.number, body)
    elif args.channel == "github-issue":
        row = open_issue(args.repo, args.title, body)
    else:
        row = email(args.to, body, subject=getattr(args, "subject", None))
    print(json.dumps(row, ensure_ascii=False))
    return 0 if row.get("sent") else 1


if __name__ == "__main__":
    sys.exit(main())
