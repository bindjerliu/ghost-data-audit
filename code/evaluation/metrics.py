"""Scoring helpers shared by the evaluation workflow.

Metrics (computed against a gold file with the same schema as output.csv):
  * status_accuracy     - deletion_status exact match per case
  * step_precision/recall/f1 - multiset match on full step tuples
                          (phase, system_id, resource_id, operation, state, evidence_id)
  * field_accuracy      - per-field agreement for steps aligned by (resource_id, operation)
  * resource_recall     - did we find the right resources at all (ignores op/evidence)
  * sequence_accuracy   - steps_json identical as ordered arrays (minus step_no)
"""
from __future__ import annotations

import csv
import json
from collections import Counter

FIELDS = ("phase", "system_id", "resource_id", "operation", "state", "evidence_id")


def load(path):
    out = {}
    for r in csv.DictReader(open(path, encoding="utf-8")):
        out[r["case_id"]] = (r["deletion_status"], json.loads(r["steps_json"]))
    return out


def key(s):
    return tuple(s.get(f, "") for f in FIELDS)


def score(pred: dict, gold: dict):
    n = len(gold)
    status_ok = seq_ok = 0
    tp = fp = fn = 0
    field_hits = Counter()
    field_total = 0
    res_tp = res_fn = 0
    per_case = {}
    for cid, (gs, gsteps) in gold.items():
        ps, psteps = pred.get(cid, ("<missing>", []))
        status_ok += ps == gs
        gk, pk = Counter(map(key, gsteps)), Counter(map(key, psteps))
        c_tp = sum((gk & pk).values())
        tp += c_tp
        fp += sum((pk - gk).values())
        fn += sum((gk - pk).values())
        same_seq = [key(s) for s in psteps] == [key(s) for s in gsteps]
        seq_ok += same_seq
        palign = {(s["resource_id"], s["operation"]): s for s in psteps}
        for s in gsteps:
            field_total += 1
            p = palign.get((s["resource_id"], s["operation"]))
            for f in FIELDS:
                field_hits[f] += bool(p) and p.get(f, "") == s.get(f, "")
        gres, pres = {s["resource_id"] for s in gsteps}, {s["resource_id"] for s in psteps}
        res_tp += len(gres & pres)
        res_fn += len(gres - pres)
        per_case[cid] = dict(status_ok=ps == gs, seq_ok=same_seq, gold=gs, pred=ps,
                             missing=sorted(gk - pk), extra=sorted(pk - gk))
    prec = tp / (tp + fp) if tp + fp else 1.0
    rec = tp / (tp + fn) if tp + fn else 1.0
    return {
        "cases": n,
        "status_accuracy": status_ok / n if n else 0,
        "step_precision": prec,
        "step_recall": rec,
        "step_f1": 2 * prec * rec / (prec + rec) if prec + rec else 0,
        "field_accuracy": {f: field_hits[f] / field_total for f in FIELDS} if field_total else {},
        "resource_recall": res_tp / (res_tp + res_fn) if res_tp + res_fn else 1.0,
        "sequence_accuracy": seq_ok / n if n else 0,
    }, per_case
