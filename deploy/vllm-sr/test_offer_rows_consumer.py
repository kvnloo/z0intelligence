from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

SR_DIR = Path(__file__).resolve().parent
if str(SR_DIR) not in sys.path:
    sys.path.insert(0, str(SR_DIR))

import free_pool as fp
import offer_rows_consumer as orc
from functional_sr import registry

FIXTURE = SR_DIR / "functional_sr" / "fixtures" / "offer_rows.v1.json"
FRESH_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
STALE_NOW = datetime(2026, 12, 2, 15, 0, 0, tzinfo=timezone.utc).timestamp()


def test_pinned_contract_fixture_loads_only_usable_sr_free_rows():
    offers = orc.load_sr_free_offers(FIXTURE, now=FRESH_NOW)
    assert offers is not None
    assert "groq-gpt-oss-120b" in offers
    assert offers["groq-gpt-oss-120b"]["rpd"] == 1000
    assert offers["groq-gpt-oss-120b"]["tpd"] == 200000
    assert "claude-max-lane-1" not in offers
    assert "idea-row" not in offers
    assert "openai-promo-credits" not in offers
    assert "groot" not in offers


def test_stale_export_over_26h_treated_as_absent():
    assert orc.load_sr_free_offers(FIXTURE, now=STALE_NOW) is None


def test_missing_row_keeps_hardcoded_limits_and_logs_offers_no_row(tmp_path):
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for row in doc["rows"]:
        if row["id"] == "groq-gpt-oss-120b":
            for lim in row["limits"]:
                if lim["name"] == "rpd":
                    lim["limit"] = 1500
                    lim["remaining"] = 900
                    lim["remaining_source"] = "provider_header"
    offers_file = tmp_path / "offers.json"
    offers_file.write_text(json.dumps(doc), encoding="utf-8")

    logs: list[str] = []
    groq_limits = fp.limits("groq-gpt-oss-120b", offers_path=offers_file, now=FRESH_NOW, log=logs.append)
    assert groq_limits["req"][fp.DAY] == 1500
    assert groq_limits["tok"][fp.DAY] == 200000
    assert logs == []

    fallback_logs: list[str] = []
    other_limits = fp.limits("groq-gpt-oss-20b", offers_path=offers_file, now=FRESH_NOW, log=fallback_logs.append)
    assert other_limits["req"][fp.DAY] == 1000
    assert any("offers: no row" in msg for msg in fallback_logs)

    merged = registry._limit_rows(
        {"models": [{"provider": "groq", "model": "openai/gpt-oss-120b", "rpm": 30, "rpd": 1000, "tpm": 8000, "tpd": 200000}]},
        offers_json=offers_file,
        now=FRESH_NOW,
    )
    assert merged["groq-gpt-oss-120b"]["rpd"] == 1500
    assert merged["groq-gpt-oss-120b"]["offer_remaining"] == {"rpd": 900}
