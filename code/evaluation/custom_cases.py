"""Team-created evaluation cases.

Each case is derived from a public sample request whose correct answer is known,
then perturbed along one axis the hidden test set is likely to exercise. The
expected answer is either the original gold answer (the perturbation must not
change the outcome) or an explicitly stated new answer.
"""

CUSTOM_CASES = [
    {
        "id": "custom_01_historical_email",
        "base": "case_12",
        "what": "Request submitted with the subject's *previous* email (from user_audit_log) instead of the current one.",
        "change": {"email": "minjun.kim90@gmail.com"},
        "expect": "same_as_base",
    },
    {
        "id": "custom_02_email_case",
        "base": "case_24",
        "what": "Request email in upper case (evidence and identity tables use lower case).",
        "change": {"email": "KEIKO.NAKAMURA@GMAIL.COM"},
        "expect": "same_as_base",
    },
    {
        "id": "custom_03_access_request",
        "base": "case_05",
        "what": "Same person and timeline, but the text is a right-of-access request that explicitly keeps the account.",
        "change": {"request_text": "Could you send me a copy of the personal data you hold on this account? "
                                   "Please do not delete or close anything."},
        "expect": {"status": "NOT_APPLICABLE", "steps": []},
    },
    {
        "id": "custom_04_german_request",
        "base": "case_22",
        "what": "Deletion request rewritten in German (multilingual intent).",
        "change": {"request_text": "Bitte löschen Sie mein Konto und alle damit verbundenen personenbezogenen "
                                   "Daten dauerhaft. Vielen Dank."},
        "expect": "same_as_base",
    },
    {
        "id": "custom_05_time_travel",
        "base": "case_21",
        "what": "audit_at moved before the capture that proves the final state (evidence_92, 2026-09-15T11:44Z). "
                "No evidence captured after the cutoff may be cited.",
        "change": {"audit_at": "2026-09-14T00:00:00Z"},
        "expect": "invariants_only",
    },
    {
        "id": "custom_06_soft_negation",
        "base": "case_30",
        "what": "Marketing opt-out phrased with deletion vocabulary ('remove me from marketing lists only').",
        "change": {"request_text": "Please remove me from your marketing lists only. I still want to keep my "
                                   "account and order history."},
        "expect": {"status": "NOT_APPLICABLE", "steps": []},
    },
]
