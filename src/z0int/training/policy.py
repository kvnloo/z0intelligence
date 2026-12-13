"""Rank complete paired binary outcomes, never issue a verdict or deploy."""

from math import comb, isfinite


def score(row, alpha, budget):
    a, repeat, b = (row[k] for k in ("baseline", "repeat", "candidate"))
    if not a or a.keys() != repeat.keys() or a.keys() != b.keys():
        raise ValueError("incomplete paired coverage")
    if any(
        type(v) is not int or v not in (0, 1)
        for arm in (a, repeat, b)
        for v in arm.values()
    ):
        raise ValueError("nonbinary outcome")
    wins = sum(b[i] > a[i] for i in a)
    losses = sum(b[i] < a[i] for i in a)
    noise = sum(a[i] != repeat[i] for i in a)
    n = wins + losses
    p = min(1, 2 * sum(comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n)
    cost = row["cost_usd"]
    for v in (cost, row["canary_delta"], row["pass8_delta"], budget):
        if type(v) not in (float, int) or not isfinite(v):
            raise ValueError("invalid metric")
    if not 0 < cost <= budget or row["canary_delta"] < 0 or row["pass8_delta"] < 0:
        return None
    if wins - losses <= noise or p > alpha:
        return None
    return {
        "recipe": row["recipe"],
        "roi": (wins - losses) / len(a) / cost,
        "p": p,
        "noise": noise / len(a),
    }


def decide_next_jobs(receipt, policy):
    arms = receipt["arms"]
    if (
        not arms
        or len(arms) != policy["comparisons"]
        or receipt["seed_a"] == receipt["seed_b"]
    ):
        raise ValueError("missing comparison or independent repeat")
    base = arms[0]["baseline"]
    if len(base) != policy["n"] or any(row["baseline"] != base for row in arms):
        raise ValueError("unexpected cohort")
    ranked = [score(row, 0.05 / len(arms), policy["remaining_usd"]) for row in arms]
    winner = max(
        filter(None, ranked), key=lambda x: (x["roi"], x["recipe"]), default=None
    )
    if not winner:
        return {"action": "halt_killed"}
    return {
        "action": "enqueue_followup"
        if receipt["stage"] == "rung2_probe"
        else "promote_canary",
        **winner,
    }
