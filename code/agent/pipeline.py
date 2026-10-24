"""End-to-end pipeline: requests CSV -> output rows."""
from __future__ import annotations

import csv
import json
import os

from .auditor import Auditor
from .evidence import load_observations
from .identity import IdentityIndex


def load_requests(path):
    return list(csv.DictReader(open(path, encoding="utf-8")))


class Pipeline:
    def __init__(self, dataset_dir, intent_classifier, multimodal=None, verbose=False):
        self.dataset_dir = dataset_dir
        self.intent = intent_classifier
        self.identities = IdentityIndex(dataset_dir)
        self.observations = load_observations(dataset_dir, multimodal)
        self.auditor = Auditor(dataset_dir, self.observations, self.identities)
        self.verbose = verbose
        self.traces = {}

    def run_case(self, req):
        decision = self.intent.classify(req)
        if not decision["authorizes_deletion"]:
            self.traces[req["case_id"]] = {"intent": decision}
            return "NOT_APPLICABLE", []
        uids = self.identities.resolve_email(req["email"])
        if not uids:
            self.traces[req["case_id"]] = {"intent": decision, "identity": None}
            return "COMPLETE", []
        status, steps, trace = self.auditor.audit(req, uids[0])
        self.traces[req["case_id"]] = {"intent": decision, "user": uids[0], "resources": trace}
        return status, steps

    def prepare(self, all_requests):
        """Global pass over every request in the shared data world (samples included):
        anonymous workflow events are each assigned to exactly one request."""
        cases = []
        for req in all_requests:
            if not self.intent.classify(req)["authorizes_deletion"]:
                continue
            uids = self.identities.resolve_email(req["email"])
            if uids:
                cases.append((req, uids[0]))
        self.auditor.prepare(cases)

    def run(self, requests):
        rows = []
        for req in sorted(requests, key=lambda r: r["case_id"]):
            status, steps = self.run_case(req)
            rows.append({"case_id": req["case_id"], "deletion_status": status,
                         "steps_json": json.dumps(steps, ensure_ascii=False, separators=(",", ":"))})
        return rows


def write_rows(rows, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["case_id", "deletion_status", "steps_json"])
        w.writeheader()
        w.writerows(rows)
