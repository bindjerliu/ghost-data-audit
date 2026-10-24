"""Multimodal evidence extraction (screenshots + PDFs) with Claude vision.

Each image/PDF listed in evidence_files.csv is sent once to Claude with a strict
JSON schema; the structured records are cached and converted into ordinary
observations by evidence.multimodal_to_obs(). PDFs also get their extracted
text layer attached so the model can copy identifiers exactly.
"""
from __future__ import annotations

import os

from .evidence import load_manifest

PROMPT_PATH = os.path.join(os.path.dirname(__file__), "..", "prompts", "multimodal_extractor.md")

NULLABLE_STR = {"type": ["string", "null"]}
NULLABLE_BOOL = {"type": ["boolean", "null"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "artifact_summary": {"type": "string"},
        "records": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "resource_id": {"type": "string"},
                    "references": {"type": "array", "items": {"type": "string"}},
                    "record_type": {"type": "string"},
                    "identifiers": {"type": "array", "items": {"type": "string"}},
                    "direct_identifiers_visible": {"type": "boolean"},
                    "state": {"type": "string", "enum": ["PRESENT", "ABSENT", "UNKNOWN"]},
                    "enabled": NULLABLE_BOOL,
                    "restore_allowed": NULLABLE_BOOL,
                    "retained_until": NULLABLE_STR,
                    "observed_at": NULLABLE_STR,
                },
                "required": ["resource_id", "references", "record_type", "identifiers",
                             "direct_identifiers_visible", "state", "enabled", "restore_allowed",
                             "retained_until", "observed_at"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["artifact_summary", "records"],
    "additionalProperties": False,
}


def pdf_text(path):
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages)
    except Exception:
        return ""


def extract_all(dataset_dir, llm):
    """Return {file_id: extraction} for every image/PDF evidence file."""
    system = open(PROMPT_PATH, encoding="utf-8").read()
    out = {}
    for row in load_manifest(dataset_dir):
        path = os.path.join(dataset_dir, row["file_path"])
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".pdf"):
            continue
        meta = f"Evidence file {row['file_id']} ({row['file_path']}), source system {row['origin']}, captured at {row['captured_at']}."
        if ext == ".pdf":
            content = [llm.pdf_block(path),
                       {"type": "text", "text": meta + "\nText layer of the PDF:\n" + pdf_text(path)}]
        else:
            content = [llm.image_block(path), {"type": "text", "text": meta}]
        res = llm.json_call(f"vision:{row['file_id']}", system, content, SCHEMA, effort="medium", max_tokens=16000)
        if res is not None:
            out[row["file_id"]] = res
        else:
            print(f"[vision] no extraction for {row['file_path']} (model unavailable and not cached)")
    return out
