"""Iteration log of the evaluation-driven development (sample set, measured)."""

HISTORY = [
    {"failure": "Baseline: every deletion-worker resource in the request window was attributed to the case "
                "(other people's anonymous deletions leaked in).",
     "change": "Initial engine: evidence parsers, identity resolution, state-at-audit, rules, ordering.",
     "f1": "29.2%", "seq": "0.0%"},
    {"failure": "Precision collapse from identifier-less workflow events.",
     "change": "Only identifier-linked resources by default; identifier-less events assigned globally, one request "
               "each, by their characteristic offset from reported_at.",
     "f1": "90.5%", "seq": "43.8%"},
    {"failure": "Retained security-audit records missing when their only evidence was captured after audit_at; "
                "requests sharing a reported_at slot swapped accounts.",
     "change": "Post-cutoff evidence may establish a retained record for future verification (never cited); "
               "FIFO tie-break for competing requests.",
     "f1": "94.3%", "seq": "59.4%"},
    {"failure": "Already-anonymised analytics attached to requests that were still failing (INCOMPLETE pattern).",
     "change": "Two-pass assignment: success-path policy actions only go to requests that are otherwise complete.",
     "f1": "96.1%", "seq": "75.0%"},
    {"failure": "A long-gone second account of the same person (looked up months earlier) was verified again.",
     "change": "Keep only accounts deleted by the workflow run that handled this request.",
     "f1": "96.3%", "seq": "78.1%"},
    {"failure": "Keyword intent fallback rejected 3 genuine deletion requests mentioning 'copy'/'download'.",
     "change": "Deletion wording checked before non-deletion topics; explicit negations checked first.",
     "f1": "96.3%", "seq": "78.1%"},
    {"failure": "Output-contract check on the evaluation set: 12 COMPLETE rows verified an account with no evidence; "
                "pipe-delimited log lines starting with '|' were silently skipped.",
     "change": "Fixed the pipe-log parser; service exports and snapshot bundles now count as coverage for "
               "absence-by-omission. 0 contract violations; 8 more evaluation cases gained real findings.",
     "f1": "96.3%", "seq": "78.1%"},
    {"failure": "First live Claude run: intent model read 'please verify / audit my deletion' follow-ups and "
                "'close account + stop integrations' as non-deletion (6 sample cases -> NOT_APPLICABLE); vision "
                "surfaced records from the same person's *earlier* deletion request.",
     "change": "Intent prompt now states that verification/follow-up of one's own deletion authorises the audit; "
               "records whose whole history lies inside an earlier request's window are left to that request.",
     "f1": "97.7%", "seq": "81.3%"},
]
