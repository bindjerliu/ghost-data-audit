"""Evidence normalisation.

Every participant-visible evidence source (JSON records, SQL snapshots, logs,
plain-text handovers, and the cached VLM extractions of PDFs/screenshots) is
turned into a flat list of *observations*:

    {
      "src":      evidence_id that proves the observation (file_id),
      "file_t":   capture time of that evidence file (manifest),
      "t":        time the observation describes,
      "system":   system_id, "rid": resource_id,
      "present":  True / False / None (unknown),
      "pii":      "IDENTIFIABLE" | "CLEAN" | None  (direct identifiers exposed?),
      "ref":      stable user reference left on the record (user_xx) or None,
      "enabled":  data-flow state, "restore": backup restore allowed,
      "rtype":    record type / data category hint (e.g. SUPPORT_ATTACHMENT),
      "ids":      set of normalised identifiers seen on the record,
      "where":    short description of the table / log / section,
    }

Downstream code never needs to know which format an observation came from.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
from collections import defaultdict

PREFIX_SYSTEM = [
    ("account_", "account_service"),
    ("search_", "search_service"),
    ("analytics_", "analytics_platform"),
    ("support_", "support_platform"),
    ("export_", "export_service"),
    ("data_flow_", "integration_service"),
    ("backup_", "backup_service"),
    ("audit_record_", "security_service"),
    ("tombstone_", "identity_service"),
    ("legal_hold_", "legal_service"),
    ("cache_", "cache_service"),
    ("marketing_", "marketing_platform"),
    ("object_", "object_storage"),
    ("email_delivery_", "email_delivery_service"),
    ("telemetry_", "telemetry_service"),
]

RID_RE = re.compile(
    r"\b(?:account|search|analytics|support|export|data_flow|backup|audit_record|"
    r"tombstone|legal_hold|cache|marketing|object|email_delivery|telemetry)_\d+\b"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
USER_RE = re.compile(r"\buser_\d+\b")
HASH_RE = re.compile(r"\b[0-9a-f]{64}\b")

NULLS = {None, "", "null", "None", "NULL"}


def system_for(rid: str) -> str | None:
    for p, s in PREFIX_SYSTEM:
        if rid.startswith(p):
            return s
    return None


def norm_phone(p: str) -> str:
    d = re.sub(r"\D", "", p or "")
    return "tel:" + d if len(d) >= 7 else ""


def norm_id(v) -> str | None:
    """Normalise a single identifier value into a comparable token."""
    if v in NULLS or not isinstance(v, str):
        return None
    v = v.strip()
    if v in NULLS or v == "[REDACTED]":
        return None
    if "@" in v:
        return v.lower()
    if USER_RE.fullmatch(v):
        return v
    if HASH_RE.fullmatch(v.lower()):
        return v.lower()
    if re.fullmatch(r"\+?[\d ()\-.]{7,}", v):
        return norm_phone(v)
    return "name:" + v.lower()


def ids_in_text(text: str) -> set:
    out = set()
    for m in EMAIL_RE.findall(text or ""):
        out.add(m.lower())
    for m in USER_RE.findall(text or ""):
        out.add(m)
    for m in HASH_RE.findall(text or ""):
        out.add(m)
    return out


def _nn(v) -> bool:
    return v not in NULLS and v != "[REDACTED]"


def _obs(src, file_t, t, rid, **kw):
    o = {
        "src": src, "file_t": file_t, "t": t or file_t, "rid": rid,
        "system": kw.pop("system", None) or system_for(rid),
        "present": kw.pop("present", None), "pii": kw.pop("pii", None),
        "ref": kw.pop("ref", None), "enabled": kw.pop("enabled", None),
        "restore": kw.pop("restore", None), "rtype": kw.pop("rtype", None),
        "ids": set(kw.pop("ids", set())), "where": kw.pop("where", ""),
    }
    o.update(kw)
    return o


# ---------------------------------------------------------------------------
# Record-shaped dictionaries (JSON snapshots, SQL rows, export payloads)
# ---------------------------------------------------------------------------
DIRECT_FIELDS = (
    "email", "phone", "full_name", "name", "display_name", "email_hash",
    "requester_email", "requester_name", "requester_phone", "owner_email",
    "owner_phone", "customer_email", "uploaded_by",
)
REF_FIELDS = ("customer_reference", "user_id", "subject_reference")


def _flatten(rec: dict) -> dict:
    out = dict(rec)
    doc = rec.get("document")
    if isinstance(doc, dict):
        for k, v in doc.items():
            out.setdefault(k, v)
    return out


def record_obs(src, file_t, t, rec: dict, where: str, system=None, rtype=None):
    rec = _flatten(rec)
    rid = rec.get("resource_id")
    if not rid:
        return None
    ids = set()
    direct = False
    for f in DIRECT_FIELDS:
        v = rec.get(f)
        if _nn(v):
            direct = True
            n = norm_id(v)
            if n:
                ids.add(n)
    ref = None
    for f in REF_FIELDS:
        v = rec.get(f)
        if _nn(v):
            n = norm_id(v)
            if n:
                ids.add(n)
                if n.startswith("user_"):
                    ref = n
                else:
                    # subject_reference sometimes carries an email directly
                    direct = True
    sel = rec.get("subject_selector")
    if _nn(sel):
        ids.add(norm_id(sel))
        direct = True
    for f in ("message_text", "message_excerpt"):
        if _nn(rec.get(f)):
            found = ids_in_text(rec[f])
            if found:
                direct = True
                ids |= found
    o = _obs(src, file_t, t, rid, system=system, present=True,
             pii="IDENTIFIABLE" if direct else "CLEAN", ref=ref, ids=ids,
             where=where, rtype=rtype)
    if "enabled" in rec and rec["enabled"] is not None:
        o["enabled"] = bool(int(rec["enabled"])) if not isinstance(rec["enabled"], bool) else rec["enabled"]
    if "restore_allowed" in rec and rec["restore_allowed"] is not None:
        ra = rec["restore_allowed"]
        o["restore"] = bool(int(ra)) if not isinstance(ra, bool) else ra
    if "download_available" in rec:
        o["available"] = bool(rec["download_available"])
    if rec.get("account_status") == "DELETED" and o["system"] == "account_service":
        o["present"] = True
    if rec.get("file_name") and o["system"] == "support_platform":
        o["rtype"] = o["rtype"] or "SUPPORT_ATTACHMENT"
    if rec.get("ticket_id") and rec.get("message_text") is not None:
        o["rtype"] = o["rtype"] or "SUPPORT_MESSAGE"
    return o


# result vocabulary of the "record lookup" family
RESULT_STATE = {
    "FOUND": dict(present=True),
    "NOT_FOUND": dict(present=False),
    "IDENTIFIABLE": dict(present=True, pii="IDENTIFIABLE"),
    "ANONYMIZED": dict(present=True, pii="CLEAN"),
    "REDACTED": dict(present=True, pii="CLEAN"),
    "ACTIVE": dict(present=True),
    "BLOCKED": dict(present=True, restore=False),
    "DISABLED": dict(present=True, enabled=False),
}


def lookup_obs(src, file_t, t, system, rid, rtype, result, subject, where):
    st = dict(RESULT_STATE.get(result, {}))
    if result == "ACTIVE":
        if rtype == "DATA_FLOW" or rid.startswith("data_flow_"):
            st["enabled"] = True
        elif rtype == "BACKUP_ARCHIVE" or rid.startswith("backup_"):
            st["restore"] = True
    ids = set()
    n = norm_id(subject or "")
    ref = None
    if n:
        ids.add(n)
        if n.startswith("user_"):
            ref = n
    if st.get("present") and "pii" not in st and rtype in ("SUPPORT_ATTACHMENT", "USER_EXPORT", "SEARCH_INDEX_ENTRY", "USER_PROFILE"):
        st["pii"] = "IDENTIFIABLE" if n and not n.startswith("user_") else None
    return _obs(src, file_t, t, rid, system=system, rtype=rtype, ids=ids, ref=ref,
                where=where, result=result, **st)


# ---------------------------------------------------------------------------
# Format-specific readers
# ---------------------------------------------------------------------------
def read_json(path, src, file_t):
    d = json.load(open(path, encoding="utf-8"))
    out = []
    if "snapshots" in d:  # records-assurance snapshot bundle
        for s in d["snapshots"]:
            ct = s.get("captured_at") or file_t
            where = f"{s.get('data_store')}.{s.get('collection')}"
            recs = s.get("records") or []
            if recs and s.get("data_store") and "record_type" not in recs[0]:
                out.append(dict(_obs(src, file_t, ct, "*", system=s.get("data_store"), where=where), empty_scope=True, scope_only=True))
            if not recs:
                # an empty collection capture is evidence of absence for that store
                out.append(dict(_obs(src, file_t, ct, "*", system=s.get("data_store"), where=where), empty_scope=True))
            for r in recs:
                if "record_type" in r and "result" in r:
                    out.append(lookup_obs(src, file_t, r.get("recorded_at") or ct, r["system"], r["resource_id"],
                                          r["record_type"], r["result"], r.get("lookup_value") or r.get("subject_reference"), where))
                else:
                    o = record_obs(src, file_t, ct, r, where, system=s.get("data_store"))
                    if o:
                        out.append(o)
    elif "service_exports" in d:
        for sysid, groups in d["service_exports"].items():
            out.append(dict(_obs(src, file_t, d.get("exported_at") or file_t, "*", system=sysid, where="service_export"),
                            empty_scope=True, scope_only=True))
            for gname, items in groups.items():
                where = f"{sysid}.{gname}"
                for it in items:
                    t = it.get("observed_at") or file_t
                    rid = it.get("resource_id")
                    if sysid == "account_service":
                        prof = it.get("profile")
                        if it.get("status_code") == 404 or prof is None:
                            out.append(_obs(src, file_t, t, rid, system=sysid, present=False, where=where))
                        else:
                            r = dict(prof)
                            r["resource_id"] = rid
                            out.append(record_obs(src, file_t, t, r, where, system=sysid))
                    elif sysid == "search_service":
                        docs = (it.get("hits") or {}).get("documents") or []
                        q = norm_id(it.get("query") or "")
                        if not docs:
                            out.append(_obs(src, file_t, t, rid, system=sysid, present=False,
                                            ids={q} if q else set(), where=where))
                        for doc in docs:
                            o = record_obs(src, file_t, t, doc, where, system=sysid)
                            if q:
                                o["ids"].add(q)
                            out.append(o)
                    else:
                        o = record_obs(src, file_t, t, it, where, system=sysid)
                        if o:
                            out.append(o)
    elif "records" in d and isinstance(d["records"], list):
        coll = d.get("collection") or d.get("origin") or ""
        for r in d["records"]:
            if "record_type" in r and "result" in r:
                out.append(lookup_obs(src, file_t, r.get("recorded_at") or file_t, r["system"], r["resource_id"],
                                      r["record_type"], r["result"], r.get("subject_reference") or r.get("lookup_value"), coll))
            else:
                o = record_obs(src, file_t, d.get("captured_at") or file_t, r, coll)
                if o:
                    if coll == "customer_export_jobs" and r.get("download_available") is False:
                        o["present"] = False
                    out.append(o)
    return out


def read_handover(path, src, file_t):
    out = []
    for line in open(path, encoding="utf-8"):
        m = re.match(r"-\s*(\S+)\s*\|\s*(\w+)\s*\|\s*(\S+)\s*\|\s*(\w+)\s*\|\s*(\w+)\s*\|\s*(.+)$", line.strip())
        if m:
            t, sysid, rid, rtype, result, subj = m.groups()
            subj = subj.strip()
            if subj.lower().startswith("no direct identifier"):
                subj = ""
            out.append(lookup_obs(src, file_t, t, sysid, rid, rtype, result, subj, "handover"))
    return out


def read_sql(path, src, file_t):
    con = sqlite3.connect(":memory:")
    con.executescript(open(path, encoding="utf-8").read())
    out = []
    cur = con.cursor()
    tables = [r[0] for r in cur.execute("select name from sqlite_master where type='table'")]
    m = re.search(r"Captured at:\s*(\S+)", open(path, encoding="utf-8").read(400))
    cap = m.group(1) if m else file_t
    scope = {}
    if "snapshot_scope" in tables:
        scope = dict(cur.execute("select origin_system, captured_at from snapshot_scope"))
    covered = set()
    for tb in tables:
        if tb == "snapshot_scope":
            continue
        cols = [c[1] for c in cur.execute(f'pragma table_info("{tb}")')]
        rows = cur.execute(f'select * from "{tb}"').fetchall()
        for row in rows:
            rec = dict(zip(cols, row))
            sysid = rec.get("origin_system")
            if "record_json" in rec:
                inner = json.loads(rec["record_json"])
                inner.setdefault("resource_id", rec["resource_id"])
                rec = inner
            t = scope.get(sysid or system_for(rec.get("resource_id", "")) or "", cap)
            o = record_obs(src, file_t, t, rec, f"sql:{tb}", system=sysid)
            if o:
                if tb == "search_documents_primary" and rec.get("source_resource_id"):
                    o["source_rid"] = rec["source_resource_id"]
                o["table"] = tb
                out.append(o)
                covered.add(o["system"])
    for sysid in set(scope) | covered:
        out.append(dict(_obs(src, file_t, scope.get(sysid, cap), "*", system=sysid, where=f"sql:{os.path.basename(path)}"), empty_scope=True, scope_only=True))
    return out


KV_RE = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|[^\s"]+)')


def _parse_log_line(line: str):
    line = line.rstrip("\n")
    m = re.match(r"(\d{4}-\d\d-\d\dT[\d:]+Z)\s+(.*)$", line)
    if not m:
        return None
    ts, rest = m.groups()
    kv = {}
    service = trace = event = None
    if rest.startswith("{"):
        try:
            kv = json.loads(rest)
        except json.JSONDecodeError:
            kv = {}
    else:
        b = re.match(r"\[(\w+)\]\s+\[([\w-]+)\]\s+\[([\w-]+)\]\s+(\w+):\s*(.*)$", rest)
        p = re.match(r"\|?\s*(\w+)\s*\|\s*([\w-]+)\s*\|\s*([\w-]+)\s*\|\s*(\w+)\s*\|\s*(.*)$", rest)
        s = re.match(r"<\d+>\d+\s+\S+\s+([\w-]+)\s+([\w-]+)\s+-\s+-\s+(.*)$", rest)
        body = rest
        if b:
            _, service, trace, event, body = b.groups()
        elif p:
            _, service, trace, event, body = p.groups()
        elif s:
            service, trace, body = s.groups()
        body = body.replace('\\"', '"')
        for k, v in KV_RE.findall(body):
            if v.startswith('"') and v.endswith('"'):
                v = v[1:-1]
            kv[k] = v
        if "message" in kv and "=" in kv["message"]:
            for k, v in KV_RE.findall(kv["message"]):
                kv[k] = v.strip('"')
    service = kv.get("service") or kv.get("function") or kv.get("logger") or service
    trace = kv.get("trace_id") or kv.get("requestId") or trace
    event = kv.get("event") or event
    return ts, service, trace, event, kv


ID_KEYS = ("lookup_key", "match_key", "subject_key", "scan_key", "correlation_key", "subject_ref",
           "subject_reference", "customer_reference", "customer_email", "email", "owner_email",
           "requester_email", "matched_value", "requester_name", "requester_phone", "phone", "email_hash")


def read_log(path, src, file_t):
    groups = defaultdict(list)
    out = []
    for i, line in enumerate(open(path, encoding="utf-8")):
        p = _parse_log_line(line)
        if not p:
            continue
        ts, service, trace, event, kv = p
        if event == "record_lookup" and kv.get("resource_id"):
            out.append(lookup_obs(src, file_t, ts, kv.get("system"), kv["resource_id"], kv.get("record_type"),
                                  kv.get("result"), kv.get("subject_reference"), "log:record_lookup"))
            continue
        groups[trace or f"line{i}"].append((ts, service, event, kv))
    for trace, lines in groups.items():
        ids = set()
        for ts, service, event, kv in lines:
            for k in ID_KEYS:
                n = norm_id(kv.get(k))
                if n:
                    ids.add(n)
        for ts, service, event, kv in lines:
            rid = kv.get("resource_id")
            if not rid or not system_for(rid):
                continue
            st = _log_state(event, kv)
            if st is None:
                continue
            o = _obs(src, file_t, ts, rid, ids=ids, where=f"log:{event}", **st)
            if o["ref"] is None:
                for x in ids:
                    if x.startswith("user_"):
                        o["ref"] = x
            out.append(o)
    return out


def _truthy(v):
    return str(v).lower() in ("true", "1", "yes")


def _log_state(event, kv):
    def ident(keys):
        return any(_nn(kv.get(k)) for k in keys)

    if event in ("profile_lookup_completed",):
        rows = kv.get("rows")
        status = kv.get("http_status")
        present = (rows not in (None, "0")) if rows is not None else status == "200"
        if status == "404":
            present = False
        return dict(present=present, pii="IDENTIFIABLE" if present else None)
    if event == "index_query_completed":
        hit = kv.get("result") == "hit" or (kv.get("total_hits") not in (None, "0"))
        return dict(present=hit, pii="IDENTIFIABLE" if hit else None)
    if event in ("audit_record_read_completed",):
        return dict(present=kv.get("rows", "1") != "0")
    if event == "analytics_profile_read_completed":
        idf = ident(("customer_reference", "email", "phone", "email_hash"))
        return dict(present=True, pii="IDENTIFIABLE" if idf else "CLEAN")
    if event == "analytics_profile_read":
        idf = kv.get("direct_identifiers", "0") != "0" or ident(("email", "phone"))
        return dict(present=True, pii="IDENTIFIABLE" if idf else "CLEAN")
    if event in ("analytics_identity_scan", "message_pii_scan"):
        return dict(present=True, pii="IDENTIFIABLE")
    if event == "attachment_pii_scan":
        return dict(present=True, pii="IDENTIFIABLE", rtype="SUPPORT_ATTACHMENT")
    if event == "message_read":
        red = kv.get("message_text") == "[REDACTED]"
        return dict(present=True, pii="CLEAN" if red else "IDENTIFIABLE", rtype="SUPPORT_MESSAGE")
    if event == "support_ticket_read_completed":
        idf = ident(("requester_name", "requester_email", "requester_phone"))
        return dict(present=True, pii="IDENTIFIABLE" if idf else "CLEAN")
    if event in ("connector_config_read_completed", "connector_config_loaded", "connector_heartbeat"):
        return dict(present=True, enabled=_truthy(kv.get("enabled")))
    if event == "restore_policy_read_completed":
        return dict(present=_truthy(kv.get("archive_present", "true")), restore=_truthy(kv.get("restore_allowed")))
    if event == "restore_candidate_evaluated":
        return dict(present=True, restore=_truthy(kv.get("eligible")) and not _truthy(kv.get("deletion_block")))
    if event == "restore_authorization_completed":
        return dict(present=True, restore=kv.get("decision") != "deny")
    if event in ("export_download_check_completed", "export_metadata_read_completed"):
        av = _truthy(kv.get("available"))
        return dict(present=av, pii="IDENTIFIABLE" if av else None)
    if event in ("contact_query_completed", "contact_lookup_completed"):
        return dict(present=kv.get("rows", "1") != "0", pii="IDENTIFIABLE")
    if event == "deletion_marker_check":
        return dict(present=not _truthy(kv.get("marker_found")))
    if event == "retained_order_loaded":
        return dict(present=True)
    return None


# ---------------------------------------------------------------------------
def load_manifest(dataset_dir):
    return list(csv.DictReader(open(os.path.join(dataset_dir, "evidence_files.csv"), encoding="utf-8")))


def load_observations(dataset_dir, multimodal_extractions: dict | None = None):
    """Parse every evidence file listed in the manifest into observations."""
    obs = []
    for row in load_manifest(dataset_dir):
        path = os.path.join(dataset_dir, row["file_path"])
        src, ft = row["file_id"], row["captured_at"]
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext == ".json":
                obs += read_json(path, src, ft)
            elif ext == ".sql":
                obs += read_sql(path, src, ft)
            elif ext == ".log":
                obs += read_log(path, src, ft)
            elif ext == ".txt":
                obs += read_handover(path, src, ft)
            elif ext in (".png", ".jpg", ".jpeg", ".pdf"):
                ext_obs = (multimodal_extractions or {}).get(src)
                if ext_obs:
                    obs += multimodal_to_obs(ext_obs, src, ft)
        except Exception as e:  # keep going: one bad file must not sink the run
            print(f"[evidence] failed to parse {row['file_path']}: {e}")
    for o in obs:
        o["ids"].discard(None)
        o["ids"].discard("")
    return obs


def multimodal_to_obs(extraction: dict, src, file_t):
    """Convert a VLM extraction (see vision.py schema) to observations."""
    out = []
    for r in extraction.get("records", []):
        rid = (r.get("resource_id") or "").strip()
        refs = [x for x in (r.get("references") or []) if x]
        if not system_for(rid):
            # keep business references (statement / ticket numbers); the auditor maps
            # them to resource ids through data-catalog links
            alt = next((x for x in refs if system_for(x)), None)
            refs = refs + [rid]
            rid = alt or rid
        if not rid:
            continue
        ids = set()
        for v in r.get("identifiers", []) or []:
            n = norm_id(v)
            if n:
                ids.add(n)
        ref = next((x for x in ids if x.startswith("user_")), None)
        st = {}
        state = (r.get("state") or "").upper()
        if state in ("PRESENT", "FOUND", "ACTIVE", "IDENTIFIABLE", "AVAILABLE"):
            st["present"] = True
        elif state in ("ABSENT", "NOT_FOUND", "DELETED"):
            st["present"] = False
        if r.get("direct_identifiers_visible") is True:
            st["pii"] = "IDENTIFIABLE"
        elif r.get("direct_identifiers_visible") is False:
            st["pii"] = "CLEAN"
        if r.get("enabled") is not None:
            st["enabled"] = bool(r["enabled"])
        if r.get("restore_allowed") is not None:
            st["restore"] = bool(r["restore_allowed"])
        if st.get("present") and "pii" not in st and ids - {ref}:
            st["pii"] = "IDENTIFIABLE"
        obs_t = r.get("observed_at") or file_t
        if obs_t > file_t:
            obs_t = file_t
        out.append(_obs(src, file_t, obs_t, rid, ids=ids, ref=ref, refs=refs,
                        rtype=r.get("record_type"), where="multimodal", **st))
    return out
