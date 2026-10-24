# Ghost Data Still Exists — Deletion-Audit Agent

An AI-assisted agent that audits whether a customer's personal data is really gone, and produces the
evidence-backed verification checks or the ordered remediation plan required by `deletion_rules.csv`.

## Quick start

```bash
pip install -r code/requirements.txt     # Python 3.10+
export ANTHROPIC_API_KEY=...              # read from the environment only; never committed
python3 code/main.py                      # -> ./output.csv (518 rows) + code/evaluation/usage_report.md
python3 code/evaluation/main.py           # -> code/evaluation/evaluation_report.md
```

* `--offline` runs with no API calls: cached model answers (`code/cache/llm_cache.json`) are reused, and
  anything not cached falls back to deterministic rules (keyword intent classifier; text evidence only).
* Optional: `AUDIT_MODEL` picks the Claude model (default `claude-opus-5-5`).
* A full run takes a few seconds once the model answers are cached.

## Architecture

```
            ┌────────────── Claude (perception & language) ──────────────┐
 screenshots/PDFs ──► vision.py ── structured records ──┐                   │
 request_text ─────► intent.py ── authorises deletion? ─┼──┐                │
            └────────────────────────────────────────────┘  │                │
 JSON / SQL / logs / handover ──► evidence.py ─► observations                │
 identities + audit log ────────► identity.py ─► current+historical ids+hashes
 system_activity ─────────────────────────────┐                              │
                                               ▼                              
                         auditor.py  (deterministic, explainable)
         1. discover resources linked to the subject
         2. reconstruct each resource's state at audit_at
         3. apply deletion_rules.csv  →  findings / remediation / verification
         4. order + number steps, attach evidence ids
                                               ▼
                                         output.csv
```

The model is used where perception or language judgement is needed. Everything that must be exact
(identifier matching, time cut-offs, policy rules, step ordering, evidence ids) is deterministic code,
so every answer can be traced and re-run identically.

| Module | Responsibility |
|---|---|
| `agent/evidence.py` | Parses every evidence family into one observation schema: snapshot bundles, service exports, SQL snapshots (primary + read/regional/reporting/failover replicas, executed in SQLite), readback traces and five observability log dialects (key=value, JSON, pipe, bracket, syslog; lines grouped by trace id), handover text, record-lookup ledgers, plus the VLM records. |
| `agent/identity.py` | Current snapshot + `user_audit_log` history → every email/phone/name/user_id, plus SHA-256 hashes of every email ever held (records keyed by an old email hash are found). |
| `agent/intent.py` + `prompts/intent_classifier.md` | Claude decides whether the text authorises deletion (any language). Distinct texts are batched 40 per call with a strict JSON schema. A multilingual keyword classifier is the offline fallback, and disagreements are recorded. |
| `agent/vision.py` + `prompts/multimodal_extractor.md` | Claude vision reads each screenshot/PDF once (PDF text layer attached) into structured records: resource id, business references, identifiers, state, enabled/restore flags. Statement or ticket numbers are mapped to resource ids through data-catalog links. |
| `agent/auditor.py` | Discovery, state reconstruction, policy, planning (below). |
| `agent/llm.py` | Claude client: structured outputs, server-side refusal fallback, content-hash disk cache, per-call token accounting. |

### How a request is audited

1. **Intent.** A non-deletion request (access, correction, marketing opt-out, login help, or an explicit "don't delete") becomes `NOT_APPLICABLE` with `[]`.
2. **Identity.** The request email may be current or historical (case-insensitive). All identifiers of that `user_id` are collected.
3. **Discovery.** A resource belongs to the subject when any evidence shows one of the subject's strong identifiers (email, phone, hash, `user_id` reference), a data-catalog link names them, or a search document points at their account. A resource whose evidence names *another* person is excluded. This handles decoys with look-alike emails.
4. **Identifier-less workflow events.** Some resources never carry an identifier, such as primary accounts that were never observed or already-anonymised analytics. They are tied to requests through the deletion workflow's timeline: each event has a characteristic offset from the request's `reported_at`. Each event is assigned to exactly one request, globally across all 550 requests in the shared data world. Competing requests are served FIFO. Success-path policy actions are only attributed to requests that are otherwise complete.
5. **State at `audit_at`.** The latest observation captured at or before `audit_at` wins. Reported statuses and activity results are treated as claims, never as proof. Replica tables count as live copies (replication drift). A scoped snapshot that omits a known record proves absence. Evidence captured after `audit_at` is never cited. It may only establish that a *retained* record exists, for post-remediation checks.
6. **Policy.** The category comes from the system and record type; the action comes from `deletion_rules.csv`:
   * DELETE: profile, search, export, attachment, marketing, cache.
   * REDACT: support messages with shared context, tombstones (stable `user_id` kept), email-delivery logs.
   * ANONYMIZE: analytics, telemetry.
   * RETAIN: security audit, legal hold, backups with restore blocked.
   * Active syncs, and backups that can still restore, are recreation risks.
7. **Plan.** Findings, then remediation, then verification. Within a phase, steps follow the operation table order, then `system_id`, then `resource_id`. Flows are disabled and restores blocked before records are changed. `COMPLETE` rows cite the evidence that proves each verified state; `INCOMPLETE` remediation and verification steps use an empty `evidence_id`.

## Evaluation

`code/evaluation/main.py` reruns the pipeline on the 32 public samples and scores it against
`sample_output.csv`. It reports status accuracy, step precision/recall/F1, field accuracy and sequence
accuracy. It also runs team-made perturbation cases (`evaluation/custom_cases.py`) and checks every
row of `output.csv` against the output contract. Results are in `evaluation/evaluation_report.md`;
token and cost figures for the run that produced `output.csv` are in `evaluation/usage_report.md`.

## Repository layout

```
code/
  main.py                    entry point
  agent/                     pipeline modules (see table)
  prompts/                   the two prompts sent to Claude
  cache/llm_cache.json       cached model answers (reproducible, offline re-runs)
  evaluation/                metrics, custom cases, report generators, reports
```
