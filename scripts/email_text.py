"""Outgoing mail carries no signature block.

Measured 2026-11-30: the reply that closed the InfoBay thread ended with a name, a title, a
portfolio URL and a DIN lookup link. The no-signature law was written for LinkedIn DMs, but a
pitch that ends in a business card reads like a brochure on both channels, so the rule now lives
in one place and every sender applies it at the moment of sending.

The stripper is deliberately narrow: it only removes a trailing run of signature-shaped lines
(RFC 3676 delimiter, sign-off, name, title, links), and never touches body text above them.
"""
import re

DELIMITER = re.compile(r"(?m)^-- ?$")
SIGNOFF = re.compile(r"(?i)^\s*(?:best|kind|warm|many thanks)?\s*(?:regards|thanks|thank you|cheers|sincerely|best)\s*[,.]?\s*$")
NAME = re.compile(r"(?i)^\s*[-–]?\s*Kunal\s+Das\s*$")
IDENTITY = re.compile(
    r"(?i)(isearchxsolve|Principal Systems Architect|linkedin\.com/in/kunal|kaggle\.com|"
    r"DIN\s*10386590|indiafilings|myfastx|bitbucket\.org/isearchxsolve|no calls|"
    r"i work in writing only|@gmail\.com\s*$)")


def strip_signature(body):
    """Return the message without its trailing signature block, and nothing else changed."""
    text = str(body or "").replace("\r\n", "\n").replace("\r", "\n")
    cut = DELIMITER.search(text)
    if cut:
        text = text[:cut.start()]
    lines = text.split("\n")
    index = len(lines)
    while index > 0:
        line = lines[index - 1]
        if not line.strip():
            index -= 1
            continue
        if NAME.match(line) or SIGNOFF.match(line) or IDENTITY.search(line):
            index -= 1
            continue
        break
    kept = "\n".join(lines[:index])
    kept = re.sub(r"\n{3,}", "\n\n", kept)
    return kept.strip()
