"""Request-intent classification: does the request text authorise deletion?

Primary path: Claude, batched (many distinct texts per call, duplicates collapsed)
with a strict JSON schema. Fallback path (no API key / model unavailable): a
multilingual keyword classifier. Both are recorded so disagreements surface in
the evaluation report.
"""
from __future__ import annotations

import hashlib
import os
import re

PROMPT_PATH = os.path.join(os.path.dirname(__file__), "..", "prompts", "intent_classifier.md")
BATCH = 40

SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "authorizes_deletion": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "authorizes_deletion", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

DELETE_WORDS = re.compile(
    r"\b(delet\w*|eras\w*|remov\w*|close\w*|clos\w*)\b|exclus[aã]o|elimina\w*|suppression|supprim\w*|"
    r"löschen|削除|삭제|删除", re.I)
NEGATIONS = re.compile(
    r"do not (close|delete)|don't (delete|close|change)|keep the account|leave (the|my) (account|profile)|"
    r"continue using|still (want|use|need)|marketing lists only|only\b.*marketing|stop the promotional|"
    r"not (asking|a request) (for|to) (delet|eras|remov)|without (removing|deleting)", re.I)
NON_DELETION_TOPICS = re.compile(
    r"\b(copy of|download|portable|what personal information|invoice|misspelled|out of date|"
    r"change the email|resetting the login|unsubscribe|promotional)\b", re.I)


def heuristic(text: str) -> dict:
    t = text or ""
    if NEGATIONS.search(t):
        return {"authorizes_deletion": False, "reason": "explicitly keeps the account (keyword rules)"}
    if DELETE_WORDS.search(t) or re.search(r"\bis gone\b|cannot identify me|no longer (exists|identif)", t, re.I):
        return {"authorizes_deletion": True, "reason": "deletion wording (keyword rules)"}
    if NON_DELETION_TOPICS.search(t):
        return {"authorizes_deletion": False, "reason": "access/correction/marketing request (keyword rules)"}
    return {"authorizes_deletion": False, "reason": "no deletion wording (keyword rules)"}


class IntentClassifier:
    def __init__(self, llm=None):
        self.llm = llm
        self.system = open(PROMPT_PATH, encoding="utf-8").read()
        self.decisions = {}  # text hash -> decision

    @staticmethod
    def _h(text):
        return hashlib.sha256((text or "").strip().encode()).hexdigest()[:16]

    def warm(self, requests):
        """Classify all distinct request texts up front in a few batched calls."""
        todo = {}
        for r in requests:
            h = self._h(r["request_text"])
            if h not in self.decisions:
                todo[h] = r["request_text"]
        items = sorted(todo.items())
        for i in range(0, len(items), BATCH):
            chunk = items[i:i + BATCH]
            res = None
            if self.llm is not None:
                lines = "\n".join(f"<request id=\"{h}\">{t}</request>" for h, t in chunk)
                res = self.llm.json_call("intent", self.system, [{"type": "text", "text": lines}], SCHEMA,
                                         effort="low", max_tokens=8000)
            got = {x["id"]: x for x in (res or {}).get("results", [])}
            for h, t in chunk:
                fb = heuristic(t)
                if h in got:
                    d = {"authorizes_deletion": got[h]["authorizes_deletion"], "reason": got[h]["reason"],
                         "source": "llm", "heuristic_agrees": fb["authorizes_deletion"] == got[h]["authorizes_deletion"]}
                else:
                    d = dict(fb, source="heuristic")
                self.decisions[h] = d

    def classify(self, req):
        h = self._h(req["request_text"])
        if h not in self.decisions:
            self.warm([req])
        return self.decisions[h]
