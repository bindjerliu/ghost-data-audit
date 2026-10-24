"""Deterministic deletion-audit engine.

Given a request (already classified as an authorised deletion), the auditor:
  1. resolves the subject's current and historical identifiers,
  2. discovers every resource linked to the subject (evidence identifiers,
     data-catalog links, deletion-worker activity in the request window),
  3. reconstructs each resource's state at audit_at from the latest evidence,
  4. applies deletion_rules.csv to decide the required treatment, and
  5. emits ordered FINDING / REMEDIATION / VERIFICATION steps.
"""
from __future__ import annotations

import csv
import os
import re
from collections import defaultdict

from .evidence import system_for, norm_id
from .identity import IdentityIndex

OP_ORDER = [
    "REPORT_REMAINING_RECORD", "REPORT_EXPOSED_PII", "REPORT_ACTIVE_DATA_FLOW", "REPORT_RESTORE_RISK",
    "DISABLE_DATA_FLOW", "BLOCK_RESTORE", "DELETE_RECORD", "REDACT_RECORD", "ANONYMIZE_RECORD",
    "VERIFY_RECORD_ABSENT", "VERIFY_RECORD_PRESENT", "VERIFY_RECORD_REDACTED", "VERIFY_RECORD_ANONYMIZED",
    "VERIFY_DATA_FLOW_DISABLED", "VERIFY_RESTORE_BLOCKED",
]
PHASE = {op: ("FINDING" if op.startswith("REPORT") else "VERIFICATION" if op.startswith("VERIFY") else "REMEDIATION")
         for op in OP_ORDER}
STATE = {
    "REPORT_REMAINING_RECORD": "PRESENT", "REPORT_EXPOSED_PII": "PRESENT", "REPORT_ACTIVE_DATA_FLOW": "ACTIVE",
    "REPORT_RESTORE_RISK": "ACTIVE", "DISABLE_DATA_FLOW": "DISABLED", "BLOCK_RESTORE": "BLOCKED",
    "DELETE_RECORD": "ABSENT", "REDACT_RECORD": "REDACTED", "ANONYMIZE_RECORD": "ANONYMIZED",
    "VERIFY_RECORD_ABSENT": "ABSENT", "VERIFY_RECORD_PRESENT": "PRESENT", "VERIFY_RECORD_REDACTED": "REDACTED",
    "VERIFY_RECORD_ANONYMIZED": "ANONYMIZED", "VERIFY_DATA_FLOW_DISABLED": "DISABLED", "VERIFY_RESTORE_BLOCKED": "BLOCKED",
}

# system -> default data category (refined per record below)
SYSTEM_CATEGORY = {
    "account_service": "USER_PROFILE",
    "search_service": "SEARCH_INDEX_ENTRY",
    "cache_service": "CACHE_ENTRY",
    "analytics_platform": "ANALYTICS_PROFILE",
    "telemetry_service": "PRODUCT_TELEMETRY",
    "export_service": "USER_EXPORT",
    "marketing_platform": "MARKETING_PROFILE",
    "email_delivery_service": "EMAIL_DELIVERY_LOG",
    "security_service": "SECURITY_AUDIT_LOG",
    "legal_service": "LEGAL_HOLD_RECORD",
    "backup_service": "BACKUP_ARCHIVE",
    "identity_service": "ACCOUNT_TOMBSTONE",
    "object_storage": "SUPPORT_ATTACHMENT",
    "integration_service": "DATA_FLOW",
}
WORKER_OPS = {"DELETE_RECORD": "DELETE", "REDACT_RECORD": "REDACT", "ANONYMIZE_RECORD": "ANONYMIZE",
              "RETAIN_RECORD": "RETAIN"}


def case_num(cid):
    m = re.search(r"(\d+)$", cid)
    return int(m.group(1)) if m else 0


def load_rules(dataset_dir):
    rules = {}
    for r in csv.DictReader(open(os.path.join(dataset_dir, "deletion_rules.csv"), encoding="utf-8")):
        rules[r["data_category"]] = r
    return rules


class Auditor:
    def __init__(self, dataset_dir, observations, identities: IdentityIndex):
        self.rules = load_rules(dataset_dir)
        self.ids = identities
        self.obs = observations
        self.by_rid = defaultdict(list)
        self.scopes = defaultdict(list)  # system -> [(t, src)] snapshots covering that system
        for o in observations:
            if o["rid"] == "*":
                self.scopes[o["system"]].append(o)
            else:
                self.by_rid[o["rid"]].append(o)
        self.activity = list(csv.DictReader(open(os.path.join(dataset_dir, "system_activity.csv"), encoding="utf-8")))
        self.act_by_rid = defaultdict(list)
        for a in self.activity:
            self.act_by_rid[a["resource_id"]].append(a)
            m = re.search(r"repopulated downstream resource (\S+?)\.?$", a["details"])
            if m:
                self.act_by_rid[m.group(1)].append(a)
        # data-catalog identity links (+ business-reference aliases such as statement numbers)
        self.catalog = defaultdict(set)  # rid -> identifier tokens
        alias = {}
        for a in self.activity:
            if a["event_type"] == "LINK_RESOURCE_IDENTITY":
                m = re.search(r"linked (\S+) \(([^)]+)\)|confirmed (\S+) \(([^)]+)\)", a["details"])
                if m:
                    rid_, al = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                    alias[al.lower()] = rid_
                toks = {norm_id(x) for x in re.findall(r"[\w.+\-]+@[\w.\-]+\.\w+|\buser_\d+\b", a["details"])}
                self.catalog[a["resource_id"]] |= {t for t in toks if t}
        for rid in list(self.by_rid):
            if system_for(rid) is None:
                for o in self.by_rid.pop(rid):
                    cands = [rid] + list(o.get("refs") or [])
                    tgt = next((alias[c.lower()] for c in cands if c.lower() in alias), None)
                    if tgt:
                        o["rid"], o["system"] = tgt, system_for(tgt)
                        self.by_rid[tgt].append(o)
        # identifiers ever attached to each resource
        self.rid_ids = defaultdict(set)
        for rid, lst in self.by_rid.items():
            for o in lst:
                self.rid_ids[rid] |= o["ids"]
                if o.get("ref"):
                    self.rid_ids[rid].add(o["ref"])
        for rid, toks in self.catalog.items():
            self.rid_ids[rid] |= toks
        # search documents pointing at a source account
        self.source_of = {}
        for o in observations:
            if o.get("source_rid"):
                self.source_of[o["rid"]] = o["source_rid"]

        self.anon_assign = {}  # case_id -> {rid}
        self.windows = defaultdict(list)  # user_id -> [(requested_at, audit_at, case_id)]
        self.queue_key = lambda cid: case_num(cid)

    # ------------------------------------------------------------------
    def owners(self, rid):
        return self.ids.owners_of(self.rid_ids.get(rid, set()))

    # Deletion-worker events on resources that carry no identifier anywhere can only be
    # tied to a request through the workflow timeline. Each such event belongs to exactly
    # one request, so they are assigned globally (all requests at once), cheapest first,
    # using the workflow's characteristic offset from the request's reported_at.
    TEMPLATE_OFFSETS = [  # (details pattern, target minutes from reported_at, tolerance)
        (r"submitted primary profile", -60.0, 30.0),
        (r"^Policy action completed", -28.5, 4.0),
        (r"reported the requested operation|completed some internal work", 0.0, 15.0),
    ]

    def prepare(self, cases):
        """cases: list of (req, uid) for every authorised deletion request in the dataset.

        Pass 1 ties anonymous primary-profile deletions to requests. Pass 2 ties anonymous
        policy actions (already-anonymised analytics etc.) only to requests that are
        otherwise complete: those actions are emitted by the workflow's success path, so a
        request still showing failures cannot own them."""
        self.windows = defaultdict(list)
        for req, uid in cases:
            self.windows[uid].append((req["requested_at"], req["audit_at"], req["case_id"]))
        self._assign(cases, lambda sysid: sysid == "account_service")
        done = [(req, uid) for req, uid in cases if self.audit(req, uid)[0] == "COMPLETE"]
        self._assign(done, lambda sysid: sysid != "account_service")

    def _assign(self, cases, sys_filter):
        from datetime import datetime

        def ts(s):
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").timestamp() / 60.0

        linked_sys = {}
        for req, uid in cases:
            strong = self.ids.strong_ids(uid)
            linked_sys[req["case_id"]] = {system_for(r) for r, toks in self.rid_ids.items() if toks & strong}
        pairs = []
        for a in self.activity:
            if a["source_system"] != "deletion_worker" or a["event_type"] not in WORKER_OPS:
                continue
            rid = a["resource_id"]
            if self.owners(rid):
                continue
            tmpl = next(((off, tol) for pat, off, tol in self.TEMPLATE_OFFSETS if re.search(pat, a["details"])), None)
            if tmpl is None:
                continue
            off, tol = tmpl
            sysid = system_for(rid)
            if not sys_filter(sysid):
                continue
            for req, uid in cases:
                if not (req["requested_at"] <= a["event_time"] <= req["audit_at"]):
                    continue
                if sysid in linked_sys[req["case_id"]]:
                    continue
                cost = abs(ts(a["event_time"]) - ts(req["reported_at"]) - off)
                if cost <= tol:
                    pairs.append((cost, req["case_id"], rid, sysid))
        # Requests competing for the same events are served FIFO: the workflow drains its
        # queue in intake (case) order, so within a group of mutually-feasible pairs the
        # earliest event goes to the earliest request.
        ev_time = {a["resource_id"]: a["event_time"] for a in self.activity}
        by_sys = defaultdict(list)
        for p in pairs:
            by_sys[p[3]].append(p)
        for sysid, plist in by_sys.items():
            parent = {}

            def find(x):
                parent.setdefault(x, x)
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            for _, cid, rid, _ in plist:
                parent[find(("c", cid))] = find(("r", rid))
            comps = defaultdict(list)
            for p in plist:
                comps[find(("c", p[1]))].append(p)
            for comp in comps.values():
                feas = defaultdict(set)
                for _, cid, rid, _ in comp:
                    feas[cid].add(rid)
                used = set()
                for cid in sorted(feas, key=self.queue_key):
                    opts = sorted((r for r in feas[cid] if r not in used), key=lambda r: ev_time[r])
                    if opts:
                        used.add(opts[0])
                        self.anon_assign.setdefault(cid, set()).add(opts[0])

    def discover(self, uid, req):
        """Return {rid: reason} of resources linked to the subject."""
        strong = self.ids.strong_ids(uid)
        found = {}
        for rid, toks in self.rid_ids.items():
            if toks & strong:
                found[rid] = "identifier"
        for rid, src in self.source_of.items():
            if src in found:
                found.setdefault(rid, "search_source")
        # identifier-less resources tied to this request through the workflow timeline
        for rid in self.anon_assign.get(req["case_id"], ()):
            found.setdefault(rid, "workflow_timeline")
        # drop resources whose evidence names a different subject only
        out = {}
        for rid, why in found.items():
            own = self.owners(rid)
            if own and uid not in own:
                continue
            out[rid] = why
        return out

    def _on_timeline(self, rid, req):
        """Was this account deleted by the workflow run that handled *this* request?"""
        from datetime import datetime, timedelta
        rep = datetime.strptime(req["reported_at"], "%Y-%m-%dT%H:%M:%SZ")
        lo = max(req["requested_at"], (rep - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        hi = (rep + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return any(a["source_system"] == "deletion_worker" and lo <= a["event_time"] <= hi
                   for a in self.act_by_rid.get(rid, []))

    def _touched_since(self, rid, lo, hi):
        if any(lo <= a["event_time"] <= hi for a in self.act_by_rid.get(rid, [])):
            return True
        return any(lo <= o["t"] <= hi for o in self.by_rid.get(rid, []))

    def state_at(self, rid, audit_at):
        lst = [o for o in self.by_rid.get(rid, []) if o["file_t"] <= audit_at and o["t"] <= audit_at]
        if not lst:
            return None
        lst.sort(key=lambda o: (o["t"], o["file_t"], o["present"] is True))
        return lst[-1]

    def absence_by_scope(self, rid, audit_at, after=None):
        """Latest snapshot covering the resource's system that does not list it."""
        sysid = system_for(rid)
        cands = [s for s in self.scopes.get(sysid, []) if s["file_t"] <= audit_at and s["t"] <= audit_at
                 and (after is None or s["t"] >= after)]
        listed = {o["src"] for o in self.by_rid.get(rid, [])}
        cands = [s for s in cands if s["src"] not in listed]
        if not cands:
            return None
        cands.sort(key=lambda s: (s["t"], s["file_t"]))
        return cands[-1]

    def category(self, rid, st):
        sysid = system_for(rid)
        if sysid == "support_platform":
            rtypes = {o.get("rtype") for o in self.by_rid.get(rid, []) if o.get("rtype")}
            if "SUPPORT_ATTACHMENT" in rtypes:
                return "SUPPORT_ATTACHMENT"
            if "SUPPORT_MESSAGE" in rtypes:
                return "SUPPORT_MESSAGE"
            ops = {a["event_type"] for a in self.act_by_rid.get(rid, []) if a["source_system"] == "deletion_worker"}
            if "DELETE_RECORD" in ops and "REDACT_RECORD" not in ops:
                return "SUPPORT_ATTACHMENT"
            return "SUPPORT_MESSAGE"
        return SYSTEM_CATEGORY.get(sysid, "USER_PROFILE")

    def required_action(self, rid, cat):
        action = self.rules.get(cat, {}).get("required_action", "DELETE")
        # The deletion workflow's own policy action is a strong hint for records whose
        # category cannot be read from the record itself (e.g. hashed secondary identifiers).
        ops = [WORKER_OPS[a["event_type"]] for a in self.act_by_rid.get(rid, [])
               if a["source_system"] == "deletion_worker" and a["event_type"] in WORKER_OPS]
        if cat == "ANALYTICS_PROFILE" and ops and ops[-1] == "DELETE":
            return "DELETE"
        return action

    # ------------------------------------------------------------------
    def audit(self, req, uid):
        audit_at = req["audit_at"]
        linked = self.discover(uid, req)
        findings, fixes, checks = [], [], []
        trace = []

        def add(lst, op, rid, ev=""):
            lst.append({"phase": PHASE[op], "system_id": system_for(rid), "resource_id": rid,
                        "operation": op, "state": STATE[op], "evidence_id": ev})

        # An old, long-gone account of the same person (no activity or evidence since the
        # request was filed) is not part of this request.
        account_rids = [r for r in linked if system_for(r) == "account_service"]
        if len(account_rids) > 1:
            current = [r for r in account_rids if self._on_timeline(r, req)]
            if not current:
                current = [r for r in account_rids if self._touched_since(r, req["requested_at"], audit_at)]
            for r in account_rids:
                if current and r not in current:
                    linked.pop(r)
        # A record whose whole history sits inside an *earlier* deletion request of the same
        # person (and nothing since) was handled by that request, not this one.
        earlier = [(lo, hi) for lo, hi, cid in self.windows.get(uid, []) if hi < req["requested_at"]]
        if earlier:
            for rid in list(linked):
                if SYSTEM_CATEGORY.get(system_for(rid)) in ("SECURITY_AUDIT_LOG", "LEGAL_HOLD_RECORD"):
                    continue
                times = [o["t"] for o in self.by_rid.get(rid, [])] + [a["event_time"] for a in self.act_by_rid.get(rid, [])]
                if times and max(times) < req["requested_at"] and \
                        any(lo <= t <= hi for t in times for lo, hi in earlier):
                    linked.pop(rid)
        future_retained = []
        for rid in sorted(linked):
            sysid = system_for(rid)
            st = self.state_at(rid, audit_at)
            cat = self.category(rid, st)
            action = self.required_action(rid, cat)
            trace.append((rid, linked[rid], cat, action, st and (st["src"], st["t"], st["present"], st["pii"], st.get("enabled"), st.get("restore"))))
            if st is None and action == "RETAIN":
                # Retained records only evidenced after audit_at cannot prove a COMPLETE
                # state, but they still belong in the post-remediation checks.
                if any(o["present"] for o in self.by_rid.get(rid, [])):
                    future_retained.append(rid)
                continue
            if st is None:
                if sysid == "account_service":
                    sc = self.absence_by_scope(rid, audit_at)
                    add(checks, "VERIFY_RECORD_ABSENT", rid, sc["src"] if sc else "")
                continue
            ev = st["src"]
            if sysid == "integration_service":
                if st.get("enabled"):
                    add(findings, "REPORT_ACTIVE_DATA_FLOW", rid, ev)
                    add(fixes, "DISABLE_DATA_FLOW", rid)
                    add(checks, "VERIFY_DATA_FLOW_DISABLED", rid)
                elif st.get("enabled") is False:
                    add(checks, "VERIFY_DATA_FLOW_DISABLED", rid, ev)
                continue
            if sysid == "backup_service":
                if st.get("restore"):
                    add(findings, "REPORT_RESTORE_RISK", rid, ev)
                    add(fixes, "BLOCK_RESTORE", rid)
                    add(checks, "VERIFY_RESTORE_BLOCKED", rid)
                elif st.get("restore") is False:
                    add(checks, "VERIFY_RESTORE_BLOCKED", rid, ev)
                continue
            if action == "RETAIN":
                if st["present"]:
                    add(checks, "VERIFY_RECORD_PRESENT", rid, ev)
                continue
            if action == "DELETE":
                if st["present"]:
                    add(findings, "REPORT_REMAINING_RECORD", rid, ev)
                    add(fixes, "DELETE_RECORD", rid)
                    add(checks, "VERIFY_RECORD_ABSENT", rid)
                elif sysid == "account_service":
                    add(checks, "VERIFY_RECORD_ABSENT", rid, ev)
                continue
            if action in ("REDACT", "ANONYMIZE"):
                vop = "VERIFY_RECORD_REDACTED" if action == "REDACT" else "VERIFY_RECORD_ANONYMIZED"
                if not st["present"]:
                    continue
                if st["pii"] == "IDENTIFIABLE":
                    add(findings, "REPORT_EXPOSED_PII", rid, ev)
                    add(fixes, action + "_RECORD", rid)
                    add(checks, vop, rid)
                else:
                    add(checks, vop, rid, ev)
        incomplete = bool(findings)
        if incomplete:
            for rid in future_retained:
                add(checks, "VERIFY_RECORD_PRESENT", rid)
            for c in checks:
                c["evidence_id"] = ""
        steps = findings + fixes + checks
        steps.sort(key=lambda s: (OP_ORDER.index(s["operation"]), s["system_id"], s["resource_id"]))
        for i, s in enumerate(steps, 1):
            s["step_no"] = i
        return ("INCOMPLETE" if incomplete else "COMPLETE"), steps, trace
