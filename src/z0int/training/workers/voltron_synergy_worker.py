"""Route before looking at gold. Only verified survivors above a frozen threshold exit early."""

from math import comb, isfinite


def cascade(items, reflex, govern, escalate, threshold):
    if not 0 < threshold <= 1:
        raise ValueError("invalid confidence threshold")
    rows = {}
    for item in items:
        key = item["id"]
        if not key or key in rows:
            raise ValueError("invalid item id")
        prompt = item["prompt"]
        answer, confidence = reflex(prompt)
        if not isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("uncalibrated confidence")
        fallback = confidence < threshold or govern(prompt, answer) is not True
        if fallback:
            answer = escalate(prompt, num_passes=3)
        if not answer:
            raise ValueError("missing answer")
        rows[key] = {"answer": answer, "escalated": fallback}
    if not rows:
        raise ValueError("empty panel")
    return rows


def paired(gold, solo, routed):
    if not gold or not gold.keys() == solo.keys() == routed.keys():
        raise ValueError("incomplete pairs")
    a = {k for k, v in gold.items() if solo[k] == v}
    b = {k for k, v in gold.items() if routed[k]["answer"] == v}
    wins, losses = len(b - a), len(a - b)
    n = wins + losses
    return {
        "n": len(gold),
        "solo_correct": len(a),
        "cascade_correct": len(b),
        "escalations": sum(r["escalated"] for r in routed.values()),
        "wins": wins,
        "losses": losses,
        "p": min(1, 2 * sum(comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n),
    }
