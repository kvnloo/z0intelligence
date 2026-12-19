"""Shadow-only finite domain for StatePacket transition kinds. Never authorizes actions."""

from dataclasses import asdict, dataclass
from itertools import combinations, product

from z0int.state_packet import _transitions


@dataclass(frozen=True)
class State:
    default: bool
    dirty: bool
    blocked: bool
    ahead: bool
    behind: bool
    remote_unknown: bool

    def __post_init__(self):
        if any(type(value) is not bool for value in asdict(self).values()):
            raise ValueError("expected boolean predicates")

    def incumbent(self, action):
        branch = "main" if self.default else "topic"
        values = {
            "branch": branch,
            "default_branch": "origin/main",
            "dirty": {"modified_count": int(self.dirty)},
            "upstream": {"ahead": int(self.ahead), "behind": int(self.behind)},
        }
        claims = {"git." + k: {"id": k, "value": v} for k, v in values.items()}
        blocking = [{"key": "missing", "reason": "unavailable"}] if self.blocked else []
        unknowns = [{"key": "git.remote_state"}] if self.remote_unknown else []
        rows = _transitions(claims, blocking, [], unknowns)
        return next((r["kind"] for r in rows if r["action"] == action), "ABSENT")


FIELDS = tuple(State.__annotations__)
ACTIONS = (
    "commit_local",
    "continue_on_branch",
    "branch_before_commit",
    "push_or_open_pr",
    "rebase_or_merge_upstream",
    "git_fetch",
)


def compile_table(action, versions):
    if (
        action not in ACTIONS
        or not versions
        or not all(type(v) is str and v for v in versions.values())
    ):
        raise ValueError("unknown contract or dependencies")
    rows = [
        (asdict(s), s.incumbent(action))
        for s in (State(*bits) for bits in product((False, True), repeat=len(FIELDS)))
    ]
    witnesses = []
    for size in range(len(FIELDS) + 1):
        for fields in combinations(FIELDS, size):
            table = {}
            first = {}
            for state, label in rows:
                key = "".join(str(int(state[k])) for k in fields)
                if key in table and table[key] != label:
                    witnesses.append(
                        {
                            "fields": list(fields),
                            "left": first[key],
                            "right": state,
                            "labels": [table[key], label],
                        }
                    )
                    break
                table[key] = label
                first[key] = state
            else:
                return {
                    "action": action,
                    "fields": list(fields),
                    "table": table,
                    "versions": dict(versions),
                    "counterexamples": witnesses,
                }
    raise ValueError("non-deterministic oracle")


def shadow(artifact, action, state, versions, *, fresh):
    if (
        fresh is not True
        or versions != artifact["versions"]
        or action != artifact["action"]
        or type(state) is not State
    ):
        return None
    key = "".join(str(int(getattr(state, k))) for k in artifact["fields"])
    return artifact["table"].get(key)
