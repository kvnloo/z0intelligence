# pc card (DRAFT, do not run from a sandboxed agent): install the Functional SR LaunchAgent on Studio

Kanban parent: `default/t_d2cd482b` (Workstream 4). Needs Kevin's OK before it runs: it adds a LaunchAgent (service change).

Preconditions
- PR with `deploy/vllm-sr/functional_sr/` merged to `live`; the deployed z0intelligence clone is fast-forwarded with `pc deploy z0intelligence`.
- `python3` on Studio is 3.11+ (stdlib only, no pip install). Nothing else is installed or modified.
- Optional env, set in the plist `EnvironmentVariables` before loading: `FUNCTIONAL_SR_LOCAL_URL` (Studio llama-server base URL; default
  `http://127.0.0.1:11530/v1`, not running at draft time), `FUNCTIONAL_SR_SEAT_BRIDGE_URL` (Hermes DirectSDK bridge for paid seats; unset = seats
  show `configured:false` and paid requests get 503 `seat_unconfigured`), `FUNCTIONAL_SR_CHATGPT_URL`.

Steps (run by `pc` on Studio, as `kvn`)
```
REPO=<deployed z0intelligence clone>
mkdir -p ~/.local/state/functional-sr
(cd "$REPO/deploy/vllm-sr" && python3 -m pytest -q functional_sr)                       # must pass before anything is loaded
python3 -m functional_sr plist --repo "$REPO" > ~/Library/LaunchAgents/com.zer0.functional-sr.plist   # run from $REPO/deploy/vllm-sr
plutil -lint ~/Library/LaunchAgents/com.zer0.functional-sr.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.zer0.functional-sr.plist
launchctl kickstart -k gui/$(id -u)/com.zer0.functional-sr
```

Verify (all three must hold)
```
curl -s http://127.0.0.1:8749/health | python3 -m json.tool        # control_plane up, mbp_live ok, boat ok, live_json.present true
curl -s -XPOST http://127.0.0.1:8749/v1/lanes -d '{"lanes":6,"models":3,"tier":"T0"}' | python3 -m json.tool   # ok:true, 6 lanes
curl -s -o /dev/null -w '%{http_code}\n' -XPOST http://127.0.0.1:8749/v1/chat/completions \
  -H 'X-Privacy-Tier: T2' -d '{"model":"vllm-sr/free-private","messages":[{"role":"user","content":"hi"}]}'   # must print 403
```

Rollback
```
launchctl bootout gui/$(id -u)/com.zer0.functional-sr && rm ~/Library/LaunchAgents/com.zer0.functional-sr.plist
```
Nothing else depends on the service; the mbp router and the Boat shim are untouched.
