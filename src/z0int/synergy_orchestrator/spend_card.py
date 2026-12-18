"""Telegram spend-approval card: dry-run renderer and verified native command builder.

Follows the Hermes approval-telegram conventions (plugins/approval-telegram): HTML parse_mode,
a 🔐 bold head, KEVIN / WHY / RISK / UNDO lines, the command inside <blockquote expandable>,
a <=4000-char text budget, and an inline keyboard whose callback_data is `<prefix>|<id16>|<code>`.

There is no network code in this module. `to_sendmessage_payload` returns the Bot API body a
human-approved sender would post; nothing here posts it.
"""
from __future__ import annotations

import html
import json
import math
import shlex
from dataclasses import dataclass, field
from typing import Any, Sequence

from .schema import sha256_text

TEXT_BUDGET = 4000
CMD_MAX = 1500
CALLBACK_PREFIX = "sp"
LABELS = {"once": "✅ Approve", "deny": "⛔ Deny"}
CODES = {"once": "o", "deny": "d"}

FORBIDDEN_TOKENS = (
    "gcloud", "gsutil", "curl", "wget", "ssh", "scp", "boat", "sendmessage", "api.telegram.org",
    "hermes", "docker", "kubectl", "aws", "az",
)
FORBIDDEN_CHARS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n")


class SpendCardError(ValueError):
    pass


@dataclass(frozen=True)
class SpendApprovalCard:
    goal: str
    models: tuple[str, ...]
    hard_cap_usd: float
    oracle: str
    kill_criteria: tuple[str, ...]
    expected_lift: str
    dry_run_cmd: str
    estimate_usd: float | None = None
    why: str = ""
    risk: str = ""
    undo: str = "Nothing runs until approved. Deny ends it; spend stops at the hard cap."
    proposal_id: str = field(default="")

    def __post_init__(self) -> None:
        for name in ("goal", "oracle", "expected_lift", "dry_run_cmd"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                raise SpendCardError(f"{name} must be a non-empty string")
        if not self.models or not all(isinstance(m, str) and m for m in self.models):
            raise SpendCardError("models must be a non-empty tuple of model ids")
        if isinstance(self.hard_cap_usd, bool) or not isinstance(self.hard_cap_usd, (int, float)) \
                or not math.isfinite(self.hard_cap_usd) or self.hard_cap_usd <= 0:
            raise SpendCardError("hard_cap_usd must be a finite number > 0")
        if not self.kill_criteria or not all(isinstance(k, str) and k.strip() for k in self.kill_criteria):
            raise SpendCardError("kill_criteria must list at least one condition")
        if self.estimate_usd is not None and self.estimate_usd > self.hard_cap_usd:
            raise SpendCardError(f"estimate ${self.estimate_usd:.2f} exceeds hard cap ${self.hard_cap_usd:.2f}")
        if "--dry-run" not in shlex.split(self.dry_run_cmd):
            raise SpendCardError("dry_run_cmd must carry --dry-run")
        if len(self.dry_run_cmd) > CMD_MAX:
            raise SpendCardError(f"dry_run_cmd exceeds {CMD_MAX} chars")
        pid = sha256_text(json.dumps(self._content(), sort_keys=True))[:16]
        if self.proposal_id and self.proposal_id != pid:
            raise SpendCardError("proposal_id does not match card content")
        object.__setattr__(self, "proposal_id", pid)

    def _content(self) -> dict[str, Any]:
        return {"goal": self.goal, "models": list(self.models), "hard_cap_usd": float(self.hard_cap_usd),
                "oracle": self.oracle, "kill_criteria": list(self.kill_criteria),
                "expected_lift": self.expected_lift, "dry_run_cmd": self.dry_run_cmd,
                "estimate_usd": self.estimate_usd}

    def to_dict(self) -> dict[str, Any]:
        return {"proposal_id": self.proposal_id, **self._content()}

    # -- rendering ------------------------------------------------------------------------------
    def render_html(self) -> str:
        e = html.escape
        est = f" (worst-case estimate ${self.estimate_usd:.2f})" if self.estimate_usd is not None else ""
        lines = [
            f"🔐 <b>Spend approval: up to ${self.hard_cap_usd:,.2f}</b>",
            f"<b>KEVIN:</b> {e(self.goal)}",
            f"<b>WHY:</b> {e(self.why or self.expected_lift)}",
            f"<b>RISK:</b> {e(self.risk or f'Spends at most ${self.hard_cap_usd:,.2f}{est} on paid model calls.')}",
            f"<b>UNDO:</b> {e(self.undo)}",
            "",
            f"<b>Models:</b> {e(', '.join(self.models))}",
            f"<b>Oracle:</b> {e(self.oracle)}",
            f"<b>Expected lift:</b> {e(self.expected_lift)}",
            "<b>Kill if:</b>",
            *[f"• {e(k)}" for k in self.kill_criteria],
            "",
            f"<b>Dry run</b> (proposal <code>{self.proposal_id}</code>):",
            f"<blockquote expandable><code>{e(self.dry_run_cmd)}</code></blockquote>",
        ]
        text = "\n".join(lines)
        if len(text) > TEXT_BUDGET:
            raise SpendCardError(f"card is {len(text)} chars; Telegram budget is {TEXT_BUDGET}")
        return text

    def keyboard(self) -> dict[str, Any]:
        rid = self.proposal_id[:16]
        return {"inline_keyboard": [[
            {"text": LABELS[k], "callback_data": f"{CALLBACK_PREFIX}|{rid}|{CODES[k]}"} for k in ("once", "deny")
        ]]}

    def to_sendmessage_payload(self, chat_id: str | int = "<KEVIN_CHAT_ID>") -> dict[str, Any]:
        """The Bot API body for sendMessage. Returned only; never sent from here."""
        return {"chat_id": chat_id, "text": self.render_html(), "parse_mode": "HTML",
                "disable_web_page_preview": True, "reply_markup": self.keyboard()}


def parse_callback(data: str, card: SpendApprovalCard) -> str:
    """Map a callback_data string back to 'once'/'deny' for this card; anything else is refused."""
    parts = (data or "").split("|")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX or parts[1] != card.proposal_id[:16]:
        raise SpendCardError("callback does not belong to this card")
    inv = {v: k for k, v in CODES.items()}
    if parts[2] not in inv:
        raise SpendCardError(f"unknown decision code {parts[2]!r}")
    return inv[parts[2]]


class NativeCommandBuilder:
    """Build the dry-run arena command for a card and verify it with the CLI's own parser."""

    def __init__(self, python: str = "python3"):
        self.python = python

    def build(self, *, tasks: str, policies: Sequence[str], hard_cap_usd: float, out: str | None = None) -> list[str]:
        if not policies:
            raise SpendCardError("at least one policy is required")
        argv = [self.python, "-m", "z0int.synergy_orchestrator", "arena", "--tasks", tasks,
                "--policies", ",".join(policies), "--hard-cap-usd", f"{float(hard_cap_usd):.2f}", "--dry-run"]
        if out:
            argv += ["--out", out]
        self.verify(argv, hard_cap_usd=hard_cap_usd)
        return argv

    @staticmethod
    def to_shell(argv: Sequence[str]) -> str:
        return shlex.join(argv)

    def verify(self, cmd: Sequence[str] | str, *, hard_cap_usd: float | None = None) -> None:
        if isinstance(cmd, str):
            for ch in FORBIDDEN_CHARS:
                if ch in cmd:
                    raise SpendCardError(f"shell metacharacter {ch!r} refused")
            argv = shlex.split(cmd)
        else:
            argv = list(cmd)
        for a in argv:
            low = a.lower()
            if any(ch in a for ch in FORBIDDEN_CHARS):
                raise SpendCardError(f"shell metacharacter in argument {a!r}")
            for tok in FORBIDDEN_TOKENS:
                if low == tok or low.endswith("/" + tok) or (tok in low and "." in tok):
                    raise SpendCardError(f"forbidden command token {tok!r}")
        if len(argv) < 4 or argv[1:3] != ["-m", "z0int.synergy_orchestrator"]:
            raise SpendCardError("command must invoke `-m z0int.synergy_orchestrator`")
        from .cli import build_parser
        parser = build_parser()
        try:
            ns = parser.parse_args(argv[3:])
        except SystemExit:
            raise SpendCardError("command does not parse with the synergy_orchestrator CLI") from None
        if ns.command != "arena":
            raise SpendCardError("only the arena subcommand may appear on a spend card")
        if not ns.dry_run:
            raise SpendCardError("command must be --dry-run")
        if hard_cap_usd is not None and not math.isclose(ns.hard_cap_usd, float(hard_cap_usd), abs_tol=0.005):
            raise SpendCardError("command hard cap does not match the card")
