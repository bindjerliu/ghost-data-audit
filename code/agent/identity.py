"""Identity resolution: current snapshot + historical audit log -> identifier set."""
from __future__ import annotations

import csv
import hashlib
import os
from collections import defaultdict

from .evidence import norm_id


class IdentityIndex:
    def __init__(self, dataset_dir: str):
        self.users = {}
        self.audit = defaultdict(list)  # user_id -> audit rows
        for r in csv.DictReader(open(os.path.join(dataset_dir, "user_identities.csv"), encoding="utf-8")):
            self.users[r["user_id"]] = r
        for r in csv.DictReader(open(os.path.join(dataset_dir, "user_audit_log.csv"), encoding="utf-8")):
            self.audit[r["user_id"]].append(r)
        # token -> set(user_id)
        self.owner = defaultdict(set)
        self.idsets = {}
        for uid in self.users:
            ids = self._build(uid)
            self.idsets[uid] = ids
            for t in ids:
                self.owner[t].add(uid)

    def _build(self, uid: str) -> set:
        u = self.users[uid]
        vals = [u["name"], u["email"], u["phone"], u["email_hash"], uid]
        for a in self.audit.get(uid, []):
            vals += [a["old_value"], a["new_value"]]
        ids = set()
        for v in vals:
            n = norm_id(v)
            if n:
                ids.add(n)
        for e in [x for x in ids if "@" in x]:
            ids.add(hashlib.sha256(e.encode()).hexdigest())
        return ids

    def resolve_email(self, email: str) -> list[str]:
        """Return user_ids whose current or historical email matches."""
        return sorted(self.owner.get((email or "").strip().lower(), set()))

    def strong_ids(self, uid: str) -> set:
        """Identifiers that uniquely identify the user (names are excluded: they collide)."""
        return {t for t in self.idsets[uid] if not t.startswith("name:")}

    def owners_of(self, tokens) -> set:
        out = set()
        for t in tokens:
            if t.startswith("name:"):
                continue
            out |= self.owner.get(t, set())
        return out

    def history(self, uid: str) -> list[dict]:
        return self.audit.get(uid, [])
