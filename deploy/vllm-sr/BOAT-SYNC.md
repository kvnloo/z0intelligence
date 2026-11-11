# Boat sync: hill-climb every free provider (default/t_62777d2b)

Boat's srfree lane vendors this directory as `scripts/srfree/z0int/`, but its `cycle.py`, `free_router.py` and `srlane.py`
keep their own provider tables, so re-vendoring alone adds nothing. `boat_shim.py` is the one source for the additions and
`boat-sync.patch` is the exact edit that wires it in. **Nothing here touches `~/.local/state/boat-lane/` or Studio**:
apply it through a `pc` card (draft at the end), after this PR is on `live`.

## What changes on Boat

| File (boat-lane root) | Change |
|---|---|
| `scripts/srfree/cycle.py` | `import boat_shim as shim`; `PROV.update(shim.prov_extra()); CONC.update(shim.CONC); GAP.update(shim.GAP)`; `inventory()` adds `shim.inventory(fp)` (strict $0 / open-weight catalogs, records the in-process $0 proof) and writes `catalogs.json` with `_at` stamps plus a copy at `~/lane/srfree-catalogs.json`; `candidates()` accepts a key through `sp.has_key` (so `AI_GATEWAY_API_KEY` works for Vercel) and needs `CLOUDFLARE_ACCOUNT_ID` for Cloudflare; `summary.json` gains `price_zero` |
| `srlane.py` | ledger rows carry `price_zero: true` for models in `summary.price_zero`; `best.json` rows keep `ttft_p50` and `price_zero`. `sync_boat_pool.py` refuses a Vercel/Nous entry without it |
| `scripts/srfree/free_router.py` | `PROV` gains the six providers; `pool()` serves a Vercel/Nous model only with a fresh `$0` proof from `~/lane/srfree-catalogs.json`; `upstream()` resolves the Cloudflare URL and re-checks the proof, so Boat's own router can never spend credit either |
| `scripts/srfree/z0int/` | re-vendor this directory (new: `boat_shim.py`, `profiles/sr_providers.py`; changed: `free_pool.py`, `profiles/{eval_free,score}.py`, `limits.json`); update `SOURCE_SHA` |

The tables the patch merges (`python3 boat_shim.py tables`):

```
PROV  (cycle.py, base URL -> Boat provider)        CONC  GAP(s)
https://ai-gateway.vercel.sh/v1               vercel      2   3.0
https://inference-api.nousresearch.com/v1     nous        1   6.0
https://api.mistral.ai/v1                     mistral     1   1.5   (Experiment ~1 request/s: never under 1 s)
https://models.github.ai/inference            github      1   6.0   (free tier ~10-15 RPM, 50-150 RPD)
https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1   cloudflare  2   3.0
https://opencode.ai/zen/v1                    opencode    2   3.0
```

Apply and check on the Boat box (from the boat-lane root, after the re-vendor):

```
patch -p1 --dry-run < scripts/srfree/z0int/boat-sync.patch   # must be clean against the files of 2026-12-02
patch -p1 < scripts/srfree/z0int/boat-sync.patch
python3 scripts/srfree/z0int/boat_shim.py check              # ok
python3 -m py_compile scripts/srfree/cycle.py scripts/srfree/free_router.py srlane.py
```

The patch was generated against the live files read on 2026-12-06 (`cycle.py` 297 lines, `free_router.py` 271, `srlane.py`)
and verified to apply cleanly to copies of them; it was not applied to Boat.

## Keys (names only, never values)

`python3 boat_shim.py env` prints the allow-list. State on 2026-12-06:

| Name | Studio `vault/apply.py` allow-list | In the vault now | Boat `secrets.enc.yaml` |
|---|---|---|---|
| `VERCEL_AI_GW_KEY` / `AI_GATEWAY_API_KEY` | yes (aliased) | yes, works; $0 probe cost 0 | add one name; safe because only $0 models are callable |
| `NOUS_API_KEY` | **missing: add** | no (a Hermes `nous` OAuth login exists on this Mac, ~30 min agent key, not usable on Boat) | needs a long-lived key from the Nous Portal |
| `MISTRAL_API_KEY` | yes | no | needs sign-up (Experiment plan) |
| `GITHUB_MODELS_TOKEN` | yes | no | needs a token with `models:read` |
| `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` | yes | no | needs sign-up; keep the account on the Free plan |
| `OPENCODE_ZEN_API_KEY` | yes | yes but **expired** (401 `api_key_expired`) | needs a new key; `/zen/v1/models` lists the `-free` SKUs keyless, so discovery works without one |

Google/Gemini names must never enter Boat's sops file or any srfree allow-list (`GOOGLE_API_KEY` is in `apply.py` for other
lanes: leave it out of `secrets.enc.yaml`). Cerebras stays out (402).

## `pc` follow-up card (draft: not created)

```yaml
title: "Boat bl-sr-1 + Studio: wire the six t_62777d2b free providers into srfree"
needs: [PR kvnloo/z0intelligence "srfree: wire every free provider" merged to live]
steps:
  - "Re-vendor deploy/vllm-sr into Boat scripts/srfree/z0int (new boat_shim.py, profiles/sr_providers.py); bump SOURCE/SOURCE_SHA"
  - "On bl-sr-1: patch -p1 < z0int/boat-sync.patch (dry-run first); boat_shim.py check; py_compile cycle.py free_router.py srlane.py"
  - "Studio ~/.local/share/harness/vault/apply.py: add NOUS_API_KEY to the aliases table (names only); back up first"
  - "Kevin to supply (never paste in chat): NOUS_API_KEY (portal key), MISTRAL_API_KEY, GITHUB_MODELS_TOKEN, CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID, a fresh OPENCODE_ZEN_API_KEY"
  - "sops set each name into scripts/srfree/secrets.enc.yaml (AI_GATEWAY_API_KEY/VERCEL_AI_GW_KEY already in the vault)"
  - "Run one cycle (--minutes 15): expect inventory lines for vercel/nous/opencode, 'candidates' up, no GOOGLE/gemini in candidates, no cerebras"
  - "Check the Vercel balance (GET /v1/credits) before and after the cycle: unchanged = the $0 gate held"
  - "After a verified best.json: python3 sync_boat_pool.py --best-json ... --out DIR; review; then the usual router deploy card"
rules: [no key values in logs/commits/chat, no edits to Boat state outside this card, no Google, no Cerebras]
rollback: "restore backups/{cycle.py,free_router.py,srlane.py}.bak-<date>-allproviders; drop the new sops names"
```
