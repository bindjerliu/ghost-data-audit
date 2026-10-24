"""Evaluation workflow.

    python3 code/evaluation/main.py            # writes code/evaluation/evaluation_report.md

1. Runs the full pipeline on the 32 public sample requests and scores it against
   dataset/sample_output.csv (status, step P/R/F1, field accuracy, sequence accuracy).
2. Runs the team-created custom cases (evaluation/custom_cases.py).
3. Checks output-contract invariants on every produced row (samples, custom cases,
   and the submission output.csv if present).
"""
from __future__ import annotations

import copy
import csv
import datetime as dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CODE = os.path.dirname(HERE)
ROOT = os.path.dirname(CODE)
sys.path.insert(0, CODE)

from agent.auditor import OP_ORDER, PHASE, STATE  # noqa: E402
from agent.intent import IntentClassifier  # noqa: E402
from agent.llm import LLM  # noqa: E402
from agent.pipeline import Pipeline, load_requests  # noqa: E402
from agent.vision import extract_all  # noqa: E402
from evaluation.custom_cases import CUSTOM_CASES  # noqa: E402
from evaluation.history import HISTORY  # noqa: E402
from evaluation.metrics import key, score  # noqa: E402

DATASET = os.path.join(ROOT, "dataset")


def manifest_times():
    return {r["file_id"]: r["captured_at"] for r in csv.DictReader(open(os.path.join(DATASET, "evidence_files.csv")))}


def check_invariants(cid, status, steps, req, ftimes, valid_ids):
    """Return a list of contract violations for one output row."""
    errs = []
    if status not in ("COMPLETE", "INCOMPLETE", "NOT_APPLICABLE"):
        errs.append(f"bad status {status}")
    if status == "NOT_APPLICABLE" and steps:
        errs.append("NOT_APPLICABLE must have []")
    if [s.get("step_no") for s in steps] != list(range(1, len(steps) + 1)):
        errs.append("step_no not consecutive from 1")
    order = [(OP_ORDER.index(s["operation"]), s["system_id"], s["resource_id"]) for s in steps]
    if order != sorted(order):
        errs.append("steps not in phase/operation/system/resource order")
    for s in steps:
        if set(s) != {"step_no", "phase", "system_id", "resource_id", "operation", "state", "evidence_id"}:
            errs.append(f"step fields {sorted(s)}")
        if PHASE.get(s["operation"]) != s["phase"] or STATE.get(s["operation"]) != s["state"]:
            errs.append(f"phase/state mismatch {s['operation']}")
        ev = s["evidence_id"]
        if status == "COMPLETE":
            if s["phase"] != "VERIFICATION":
                errs.append("COMPLETE with non-verification step")
            if not ev:
                errs.append(f"COMPLETE verification without evidence ({s['resource_id']})")
        if status == "INCOMPLETE":
            if s["phase"] == "FINDING" and not ev:
                errs.append(f"finding without evidence ({s['resource_id']})")
            if s["phase"] != "FINDING" and ev:
                errs.append("remediation/verification must have empty evidence")
        if ev:
            if ev not in valid_ids:
                errs.append(f"unknown evidence id {ev}")
            elif ev in ftimes and ftimes[ev] > req["audit_at"]:
                errs.append(f"cites {ev} captured after audit_at")
    if status == "INCOMPLETE" and not any(s["phase"] == "FINDING" for s in steps):
        errs.append("INCOMPLETE without findings")
    return errs


def run_world(pipe, world, targets):
    pipe.auditor.anon_assign = {}
    pipe.prepare(world)
    return {r["case_id"]: pipe.run_case(r) for r in targets}


def main():
    llm = LLM(os.path.join(CODE, "cache", "llm_cache.json"), offline="--offline" in sys.argv)
    multimodal = extract_all(DATASET, llm)
    intent = IntentClassifier(llm)
    samples = load_requests(os.path.join(DATASET, "sample_deletion_requests.csv"))
    tests = load_requests(os.path.join(DATASET, "deletion_requests.csv"))
    world = samples + tests
    intent.warm(world)
    pipe = Pipeline(DATASET, intent, multimodal)
    ftimes = manifest_times()
    acts = {r["activity_id"] for r in csv.DictReader(open(os.path.join(DATASET, "system_activity.csv")))}
    audits = {r["audit_id"] for r in csv.DictReader(open(os.path.join(DATASET, "user_audit_log.csv")))}
    valid_ids = set(ftimes) | acts | audits

    gold = {}
    for r in csv.DictReader(open(os.path.join(DATASET, "sample_output.csv"))):
        gold[r["case_id"]] = (r["deletion_status"], json.loads(r["steps_json"]))
    pred = run_world(pipe, world, samples)
    metrics, per_case = score(pred, gold)
    sample_req = {r["case_id"]: r for r in samples}
    inv = {cid: check_invariants(cid, st, steps, sample_req[cid], ftimes, valid_ids) for cid, (st, steps) in pred.items()}

    # custom cases
    custom_rows = []
    for c in CUSTOM_CASES:
        base = sample_req[c["base"]]
        req = copy.deepcopy(base)
        req.update(c["change"])
        req["case_id"] = c["base"]  # takes the base request's place in the shared world
        w = [req if r["case_id"] == c["base"] else r for r in world]
        intent.warm([req])
        st, steps = run_world(pipe, w, [req])[c["base"]]
        errs = check_invariants(c["id"], st, steps, req, ftimes, valid_ids)
        if c["expect"] == "same_as_base":
            exp = gold[c["base"]]
        elif c["expect"] == "invariants_only":
            exp = None
        else:
            exp = (c["expect"]["status"], c["expect"]["steps"])
        if exp is None:
            ok = not errs
            detail = f"status {st}, {len(steps)} steps"
        elif c["expect"] == "same_as_base":
            # invariance: the perturbation must not change the pipeline's own answer
            bst, bsteps = pred[c["base"]]
            ok = st == bst and [key(s) for s in steps] == [key(s) for s in bsteps] and not errs
            m, _ = score({"x": (st, steps)}, {"x": exp})
            detail = (f"{'identical to' if ok else 'differs from'} unperturbed answer; status {st} "
                      f"(gold {exp[0]}), step F1 vs gold {m['step_f1']:.2f}")
        else:
            ok = st == exp[0] and [key(s) for s in steps] == [key(s) for s in exp[1]] and not errs
            m, _ = score({"x": (st, steps)}, {"x": exp})
            detail = f"status {st} (expected {exp[0]}), step F1 {m['step_f1']:.2f}"
        custom_rows.append((c, ok, detail, errs))

    # invariants on the submission file
    sub_path = os.path.join(ROOT, "output.csv")
    sub_summary = None
    if os.path.exists(sub_path):
        test_req = {r["case_id"]: r for r in tests}
        rows = list(csv.DictReader(open(sub_path, encoding="utf-8")))
        bad = {}
        for r in rows:
            e = check_invariants(r["case_id"], r["deletion_status"], json.loads(r["steps_json"]),
                                 test_req[r["case_id"]], ftimes, valid_ids)
            if e:
                bad[r["case_id"]] = e
        ids = [r["case_id"] for r in rows]
        counts = {}
        for r in rows:
            counts[r["deletion_status"]] = counts.get(r["deletion_status"], 0) + 1
        sub_summary = dict(n=len(rows), sorted=ids == sorted(ids), complete_set=set(ids) == set(test_req),
                           counts=counts, bad=bad)

    write_report(metrics, per_case, inv, custom_rows, sub_summary, llm)
    print(json.dumps(metrics, indent=1))


def write_report(metrics, per_case, inv, custom_rows, sub, llm):
    L = ["# Evaluation Report\n"]
    L.append(f"Generated by `code/evaluation/main.py` at {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}. "
             f"Intent model path: {'Claude (cached/live)' if (llm.available or llm.cache) else 'keyword fallback (no API key)'}; "
             f"multimodal extractions: {'available' if any(k.startswith('vision:') for k in llm.cache) else 'not available'}.\n")
    L.append("## 1. Public sample set (32 requests, gold = `dataset/sample_output.csv`)\n")
    L.append("| Metric | Value |\n|---|---:|")
    L.append(f"| Case-level status accuracy | {metrics['status_accuracy']:.1%} |")
    L.append(f"| Step precision (exact 6-field match) | {metrics['step_precision']:.1%} |")
    L.append(f"| Step recall (exact 6-field match) | {metrics['step_recall']:.1%} |")
    L.append(f"| Step F1 | {metrics['step_f1']:.1%} |")
    L.append(f"| Resource recall (right resource found, any step) | {metrics['resource_recall']:.1%} |")
    L.append(f"| Sequence accuracy (whole `steps_json` identical, in order) | {metrics['sequence_accuracy']:.1%} |")
    L.append("\nField-level accuracy (gold steps aligned to predicted steps by resource + operation):\n")
    L.append("| Field | Accuracy |\n|---|---:|")
    for f, v in metrics["field_accuracy"].items():
        L.append(f"| `{f}` | {v:.1%} |")
    L.append("\n### Per-case results\n")
    L.append("| Case | Gold | Predicted | Exact sequence | Missing steps | Extra steps |")
    L.append("|---|---|---|---|---:|---:|")
    for cid, c in per_case.items():
        L.append(f"| {cid} | {c['gold']} | {c['pred']} | {'yes' if c['seq_ok'] else 'no'} | {len(c['missing'])} | {len(c['extra'])} |")
    fails = {cid: c for cid, c in per_case.items() if c["missing"] or c["extra"]}
    if fails:
        L.append("\n### Remaining sample discrepancies\n")
        for cid, c in fails.items():
            for m in c["missing"]:
                L.append(f"- {cid} missing `{m[3]} {m[2]}` (evidence `{m[5] or '-'}`)")
            for m in c["extra"]:
                L.append(f"- {cid} extra `{m[3]} {m[2]}` (evidence `{m[5] or '-'}`)")
    n_inv = sum(1 for v in inv.values() if v)
    L.append(f"\nContract invariant violations on sample outputs: **{n_inv}**.\n")

    L.append("## 2. Team-created evaluation cases\n")
    L.append("Defined in `code/evaluation/custom_cases.py`. Each perturbs a public sample along one axis; the expected "
             "answer is the sample's gold answer unless stated.\n")
    L.append("| Case | Base | What it tests | Result | Detail |")
    L.append("|---|---|---|---|---|")
    for c, ok, detail, errs in custom_rows:
        exp = c["expect"] if isinstance(c["expect"], str) else f"{c['expect']['status']}"
        L.append(f"| {c['id']} | {c['base']} | {c['what']} (expect: {exp}) | {'PASS' if ok else 'FAIL'} | {detail}"
                 f"{'; ' + '; '.join(errs) if errs else ''} |")

    if sub:
        L.append("\n## 3. Submission file checks (`output.csv`)\n")
        L.append(f"- Rows: {sub['n']} (expected 518); sorted by case_id: {sub['sorted']}; exactly the request ids: {sub['complete_set']}")
        L.append(f"- Status distribution: {sub['counts']}")
        L.append(f"- Rows violating the output contract (ordering, numbering, evidence rules, no post-audit_at citations): "
                 f"**{len(sub['bad'])}**")
        for cid, e in list(sub["bad"].items())[:15]:
            L.append(f"  - {cid}: {'; '.join(e)}")

    L.append("\n## 4. Failures found and improvements made\n")
    L.append("Development was driven by this evaluation loop on the 32 public samples (scores are step F1 / "
             "sequence accuracy at each iteration).\n")
    L.append("| # | Failure observed | Change made | Step F1 | Seq. acc. |")
    L.append("|---|---|---|---:|---:|")
    for i, h in enumerate(HISTORY, 1):
        L.append(f"| {i} | {h['failure']} | {h['change']} | {h['f1']} | {h['seq']} |")
    L.append("\n### Known limitations\n")
    L.append("- Two sample security-audit records (`audit_record_6645`, `audit_record_5569`) appear in no participant-"
             "visible file, so they cannot be discovered from evidence.")
    L.append("- Accounts that never appear in any evidence file are tied to a request only through the workflow "
             "timeline. When several requests share the same `reported_at` slot the assignment is ambiguous; the "
             "FIFO tie-break is right for most but not all such slots.")
    L.append("- Screenshot/PDF evidence depends on the Claude vision extraction; without an API key those few "
             "hand-made cases fall back to text evidence only.")
    open(os.path.join(HERE, "evaluation_report.md"), "w", encoding="utf-8").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
