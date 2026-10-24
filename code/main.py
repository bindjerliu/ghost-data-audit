"""Ghost Data Still Exists - deletion-audit agent entry point.

    python3 code/main.py                      # full run -> ./output.csv
    python3 code/main.py --offline            # no LLM calls (cache + heuristics only)
    python3 code/main.py --requests dataset/sample_deletion_requests.csv --out /tmp/sample.csv

Pipeline
  1. Claude vision extracts records from screenshots / PDFs        (agent/vision.py)
  2. All evidence is normalised into observations                   (agent/evidence.py)
  3. Claude classifies every request's intent (batched)             (agent/intent.py)
  4. Identities are resolved (current + historical + hashes)        (agent/identity.py)
  5. Global pass ties identifier-less workflow events to requests   (agent/auditor.py)
  6. Per request: discover resources, reconstruct state at audit_at,
     apply deletion_rules.csv, emit ordered steps                   (agent/auditor.py)
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from agent.intent import IntentClassifier  # noqa: E402
from agent.llm import LLM  # noqa: E402
from agent.pipeline import Pipeline, load_requests, write_rows  # noqa: E402
from agent.vision import extract_all  # noqa: E402
from evaluation.usage import write_usage_report  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default=os.path.join(ROOT, "dataset"))
    ap.add_argument("--requests", default=None, help="requests CSV (default: dataset/deletion_requests.csv)")
    ap.add_argument("--out", default=os.path.join(ROOT, "output.csv"))
    ap.add_argument("--offline", action="store_true", help="never call the API; use cache + fallbacks")
    ap.add_argument("--trace", default=os.path.join(HERE, "evaluation", "run_trace.json"))
    ap.add_argument("--no-usage-report", action="store_true")
    args = ap.parse_args(argv)

    dataset = args.dataset
    req_path = args.requests or os.path.join(dataset, "deletion_requests.csv")
    llm = LLM(os.path.join(HERE, "cache", "llm_cache.json"), offline=args.offline)
    print(f"[main] model={llm.model} live_api={'yes' if llm.available else 'no (cache/fallback only)'}")

    multimodal = extract_all(dataset, llm)
    print(f"[main] multimodal extractions: {len(multimodal)}")

    intent = IntentClassifier(llm)
    # every request in the shared data world (samples + evaluation set)
    world = load_requests(os.path.join(dataset, "sample_deletion_requests.csv")) + \
        load_requests(os.path.join(dataset, "deletion_requests.csv"))
    seen = {r["case_id"] for r in world}
    targets = load_requests(req_path)
    world += [r for r in targets if r["case_id"] not in seen]
    intent.warm(world)

    pipe = Pipeline(dataset, intent, multimodal)
    pipe.prepare(world)
    rows = pipe.run(targets)
    write_rows(rows, args.out)

    counts = {}
    for r in rows:
        counts[r["deletion_status"]] = counts.get(r["deletion_status"], 0) + 1
    print(f"[main] wrote {len(rows)} rows to {args.out}: {counts}")
    print(f"[main] LLM calls this run: {len(llm.calls)} live, {llm.cache_hits} cached")

    os.makedirs(os.path.dirname(args.trace), exist_ok=True)
    json.dump({cid: t for cid, t in pipe.traces.items()}, open(args.trace, "w", encoding="utf-8"),
              indent=1, default=str, ensure_ascii=False)
    if not args.no_usage_report and os.path.abspath(args.out) == os.path.abspath(os.path.join(ROOT, "output.csv")):
        write_usage_report(llm, len(rows), os.path.join(HERE, "evaluation", "usage_report.md"))


if __name__ == "__main__":
    main()
