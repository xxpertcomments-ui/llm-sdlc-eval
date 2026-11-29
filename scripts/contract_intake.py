"""One production intake contract and bounded retention of research receipts."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil


def task(verifier, commercial_tool):
    from bounty_admission import FLOOR, escrow_only_enabled
    from actions_dispatch import CAPACITY_MAX_REPOSITORY_KB
    return f'''Find paid software work through read-only source investigation. Do not modify GitHub from this scout.
The effective reward floor for this execution is {FLOOR} USD. This value is the verifier's actual configured floor.
The effective repository capacity is {CAPACITY_MAX_REPOSITORY_KB} KB; platform-only funding is {escrow_only_enabled()}.
These are runtime policy values. Use the verifier for decisions instead of inferring policy from source-code defaults.
You are the entry door scout at the FRONT of the intake pipeline. You have no handcuffs and the whole open world
to explore. GitHub is indexed via major search engines: use internet search, search engines, web queries, `gh`, and
API tools to explore real commercial opportunities across repositories, platforms, and programs.
You own discovery: no fixed-query sweep runs before your turn. Any source-collection command supplied in
the round context is an optional tool you may invoke, not a required first step or the boundary of the market.
Read coverage-report.json, coverage-index.jsonl and task-history.json when present. Select from ALL raw candidates,
not only pre-swept-candidates.jsonl. That ranked file is an optional, incomplete heuristic index; it proves neither
funding nor authority nor software scope nor low competition. Read individual bodies from coverage-candidates.jsonl
as needed. Continue source searches when useful; do not claim the sampled corpus is the whole market.

Before admission read the complete issue conversation, relevant neighbouring issues and open PRs, product code,
contribution/assignment rules, acceptance criteria, actual payment offer and supported settlement terms.
Do not invent an unrequested CLI feature or cite an unrelated product file to turn a documentation-only advertisement
into a code task. The actual requested deliverable, not the existence of source code somewhere in the repo, owns scope.
Required assignment must be granted to us before coding. A CLA needs review, not automatic refusal. Refuse work
requiring unavailable hardware or access; tests must prove the actual deliverable. Never manufacture evidence.
Only explicit authorized paid offers meeting the configured floor qualify; no unpriced owner incident belongs
in this paid shortlist. An old issue can have a new offer, but unrelated recent activity does not renew payment.
Preserve the existing monetary, permission, code, commercial, competition and publication gates.

Use this real commercial evidence tool (replace OWNER/REPO and NUMBER):
{commercial_tool}
Its work_context contains a bounded issue/PR index and exact document revisions. Inspect full relevant sources.
Compare underlying deliverables and payment commitments, not just issue numbers or titles. Duplicate advertisements
for the same work use ONE canonical issue, preferably the original active task's issue. Different titles can still
mean the same work; the same title can describe different work. Independently payable scopes require actual owner
evidence of distinct deliverables and commitments. When unclear, HOLD rather than assuming multiple rewards.
Do not submit a new issue when task-history.json or an existing PR already owns its underlying contract.

For each considered lead append assessments.jsonl with repo, issue, decision (candidate/hold/reject), reason,
source_url and literal quote. These are research claims, not verifier decisions. Record what remains unchecked.
Save useful partial evidence promptly. Do not debate scoring or the submit tool's verified label.

Append complete rows to shortlist.jsonl and run:
{verifier}
Its JSON describes actual admissions/refusals. Exit 1 with no admissions is not a broken parser or permission to
invent work. Repair factual transcription faults from real sources; a substantive refusal means find other work
or record a hold for missing authorization/payment evidence. An honest zero is allowed, not a commercial success.

Row shape (replace all example values with source-backed facts):
{{"repo":"OWNER/REPO","issue":1,"source_lane":"normal","is_code_task":true,
"reward_usd":100,"reward_quote":"literal priced offer","scope_quote":"literal requested change",
"funding":{{"amount":"100","currency":"USD","payer":"actual source author","source_url":"exact permalink"}},
"admission_reason":"why the actual contract is payable, permitted, bounded and deliverable",
"admission_receipt":{{"acceptance_criteria":"owner requirements","prerequisites":"real access/assignment/eligibility",
"payment_terms":"actual current commitment and settlement","clarifications":"none, or hold instead"}},
"code_evidence":{{"path":"actual/source.py","sha":"actual blob SHA","quote":"literal product source","is_product_code":true}},
"commercial_review":{{"decision":"proceed","source_revision":"tool's exact source_revision","reason":"source-backed interpretation",
"evidence":[{{"source_url":"document permalink","quote":"literal excerpt"}}]}},
"work_contract":{{"canonical_issue":1,"canonical_revision":"work_context candidate_revision, or canonical issue's document_revision",
"reason":"source-backed comparison with related issues, PRs and task history",
"evidence":[{{"source_url":"actual issue/comment permalink","quote":"literal scope excerpt"}}]}}}}
If canonical_issue differs, cite both candidate and canonical scopes. The verifier re-fetches them. Work identity
is reserved durably at dispatch. It survives restarts and must never be reset to bypass another task's ownership.
Read prior-refusals.json as history, not permanent truth; changed facts need explicit source-backed reconsideration.
If inbox-leads.json or founder-leads.json exist, they are also unverified sources to investigate.
Use source_lane from the active lanes supplied in the runtime prompt. Never claim merged work or earned payment
from registration, admission, dispatch, test counts, an open PR or a workflow success label.
'''


def retain(workdir, state_root):
    source = Path(workdir)
    run = os.environ.get('GITHUB_RUN_ID', 'manual')
    target = Path(state_root) / 'intake-research' / run / source.name
    target.mkdir(parents=True, exist_ok=True)
    receipt = {'workspace': str(source), 'files': [], 'research_claims': {}, 'invalid_assessment_lines': 0}
    names = ('TASK.md', 'assessments.jsonl', 'shortlist.jsonl', 'decisions.jsonl',
             'admitted-stream.jsonl', 'unpriced-leads.jsonl', 'coverage-continuation.json',
             *sorted(path.name for path in source.glob('SCOUT-ROUND-*.md')))
    for name in names:
        path = source / name
        if not path.is_file() or path.is_symlink():
            continue
        size = path.stat().st_size
        if size > 10_000_000:
            receipt['files'].append({'file': name, 'bytes': size, 'error': 'Retention limit exceeded'})
            continue
        shutil.copyfile(path, target / name)
        receipt['files'].append({'file': name, 'bytes': size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
    assessment = target / 'assessments.jsonl'
    counts = Counter()
    if assessment.exists():
        for line in assessment.read_text(encoding='utf-8').splitlines():
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or row.get('decision') not in ('candidate', 'hold', 'reject'):
                    raise ValueError('Invalid research decision')
                counts[row['decision']] += 1
            except (ValueError, TypeError):
                receipt['invalid_assessment_lines'] += 1
    receipt['research_claims'] = dict(counts)
    receipt['basis'] = 'Retained untrusted research; research counts are not verifier decisions or admissions.'
    (target / 'retention.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    return {'path': str(target), **receipt}
