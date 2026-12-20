"""Evaluate reply understanding on eval/replies.jsonl.

  python eval/run_eval.py            rules only (offline)
  python eval/run_eval.py --model    rules, Bedrock model alone, and the fused decision Saans actually uses

The metric that matters is SYMPTOM RECALL: a missed symptom is a family that is not woken up.
False alarms (symptom precision) cost a neighbour's knock and are reported, not optimised away.
"""
import json
import os
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app"))
import core  # noqa: E402

rows = [json.loads(l) for l in open(os.path.join(HERE, "replies.jsonl"), encoding="utf-8") if l.strip()]


def report(name, preds):
    gold = [r["intent"] for r in rows]
    acc = sum(p == g for p, g in zip(preds, gold)) / len(rows)
    tp = sum(p == g == "symptoms" for p, g in zip(preds, gold))
    recall = tp / gold.count("symptoms")
    precision = tp / max(preds.count("symptoms"), 1)
    missed = [r["text"] for r, p in zip(rows, preds) if r["intent"] == "symptoms" and p != "symptoms"]
    print(f"\n{name}\n  accuracy {acc:.1%}   symptom recall {recall:.1%} ({tp}/{gold.count('symptoms')})"
          f"   symptom precision {precision:.1%}")
    for t in missed:
        print(f"  MISSED symptom: {t}")
    wrong = Counter((g, p) for g, p in zip(gold, preds) if g != p and g != "symptoms")
    for (g, p), n in wrong.most_common():
        print(f"  {g} -> {p}: {n}")
    return {"accuracy": acc, "symptom_recall": recall, "symptom_precision": precision}


print(f"{len(rows)} replies, intents: {dict(Counter(r['intent'] for r in rows))}")
results = {"rules": report("rules only", [core.rule_intent(r["text"]) for r in rows])}

if "--model" in sys.argv:
    os.environ.setdefault("AWS_REGION", "ap-south-1")
    import handler  # noqa: E402
    model_out = [handler.understand(r["text"]) for r in rows]
    results["model"] = report("Bedrock model alone",
                              [(m or {}).get("intent", "confused") for m, _ in model_out])
    results["fused"] = report("Saans decision (model + safety layer)",
                              [core.decide(r["text"], m)[0] for r, (m, _) in zip(rows, model_out)])
    lat = sorted(ms for _, ms in model_out)
    results["latency_ms"] = {"p50": lat[len(lat) // 2], "p95": lat[int(len(lat) * 0.95)]}
    print(f"\nmodel latency p50 {lat[len(lat) // 2]} ms, p95 {lat[int(len(lat) * 0.95)]} ms ({handler.MODEL})")
    json.dump(results, open(os.path.join(HERE, "results.json"), "w"), indent=1)
