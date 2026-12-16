#!/usr/bin/env bash
# Deploy or refresh the turbo router (vLLM Semantic Router) in the local k3s cluster.
#   deploy/vllm-sr/deploy.sh            # uses deploy/vllm-sr/config.yaml
#   deploy/vllm-sr/deploy.sh other.yaml
# Idempotent: the upstream chart is fetched once at a pinned commit, patched with chart-local.patch
# (pinned image digest, desktop-safe memory caps). configMap.applyValuesRevision is set to the
# config file's hash so a changed config always replaces the live ConfigMap and an unchanged one never does.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
CFG=$(realpath "${1:-$HERE/config.yaml}")
SR_COMMIT=62c4f39e35aa2dfe929eb18223a7509ebeff6563   # vllm-project/semantic-router chart the patch applies to
CACHE=${XDG_CACHE_HOME:-$HOME/.cache}/vllm-sr-chart/$SR_COMMIT
export KUBECONFIG=${KUBECONFIG:-$HOME/.kube/k3s.yaml}
VSR=${VSR:-$HOME/.local/share/vllm-sr/venv/bin/vllm-sr}
ENV_EXEC=${ENV_EXEC:-/mnt/zer0models/workspace/zer0/oss/tools/dsh-env-exec.py}
ENV_PY=${ENV_PY:-$HOME/.hermes/hermes-agent/venv/bin/python}
# k3s node that holds the hostPath router binary and serves the NodePort. Default kept for the old cluster; on mbp
# set VLLM_SR_NODE to that node's name (kubectl get nodes).
VLLM_SR_NODE=${VLLM_SR_NODE:-groot}
# Existing models PVC to mount (mbp: semantic-router-models-mbp, bound to the mbp node). Empty = chart-created PVC.
VLLM_SR_PVC=${VLLM_SR_PVC:-}
# Keep a running router image instead of the digest chart-local.patch pins (image bumps are their own audited step).
VLLM_SR_IMAGE_TAG=${VLLM_SR_IMAGE_TAG:-}
# vllm-sr CLI >= 0.4 renamed the target kubernetes -> k8s; set VSR_TARGET=k8s with those.

if [[ ! -f $CACHE/.patched ]]; then
  rm -rf "$CACHE.tmp" && mkdir -p "$CACHE.tmp"
  git -C "$CACHE.tmp" init -q
  git -C "$CACHE.tmp" remote add origin https://github.com/vllm-project/semantic-router
  git -C "$CACHE.tmp" sparse-checkout set deploy/helm/semantic-router
  git -C "$CACHE.tmp" fetch -q --depth 1 origin "$SR_COMMIT"
  git -C "$CACHE.tmp" checkout -q FETCH_HEAD
  (cd "$CACHE.tmp/deploy/helm/semantic-router" && patch -s -p1 < "$HERE/chart-local.patch")
  # Minimal mode enables none of the subcharts (redis, milvus, jaeger, prometheus, grafana);
  # drop them so helm does not demand five external chart repos.
  "$(dirname "$VSR")/python" - "$CACHE.tmp/deploy/helm/semantic-router" <<'PY'
import pathlib, sys, yaml
root = pathlib.Path(sys.argv[1])
chart = yaml.safe_load((root / "Chart.yaml").read_text())
chart.pop("dependencies", None)
(root / "Chart.yaml").write_text(yaml.safe_dump(chart, sort_keys=False))
(root / "Chart.lock").unlink(missing_ok=True)
PY
  touch "$CACHE.tmp/.patched"
  rm -rf "$CACHE" && mv "$CACHE.tmp" "$CACHE"
fi
# REQUIREMENTS.md invariants (spread, task decisions, fallback codes) are tests: a failing render never deploys.
"$ENV_PY" -m pytest -q -p no:cacheprovider "$HERE/test_free_pool.py" >/dev/null || { echo "deploy refused: test_free_pool.py fails" >&2; exit 1; }
# Owner rule: no Google/Gemini route or key may ever reach the router (Gemini only via the agy CLI).
python3 "$HERE/no_google_guard.py" "$CFG" "$0" || { echo "deploy refused by no_google_guard" >&2; exit 1; }
CHART=$CACHE/deploy/helm/semantic-router
REV="cfg-$(sha256sum "$CFG" | cut -c1-12)"
sed -i -E "s/^  applyValuesRevision: .*/  applyValuesRevision: \"$REV\"/" "$CHART/values.yaml"
# Patched router binary (build-router.sh), named by router.patch hash: a patch change without a rebuild refuses to deploy.
ROUTER_BIN=${ROUTER_BIN:-$HOME/.local/lib/vllm-sr/router-e38f1fe7-$(sha256sum "$HERE/router.patch" | cut -c1-12)}
[[ -x $ROUTER_BIN ]] || { echo "deploy refused: $ROUTER_BIN missing; run $HERE/build-router.sh" >&2; exit 1; }
"$(dirname "$VSR")/python" - "$CHART/values.yaml" "$ROUTER_BIN" "$VLLM_SR_NODE" "$VLLM_SR_PVC" "$VLLM_SR_IMAGE_TAG" <<'PY'
import pathlib, sys, yaml
p, binary, node, pvc, tag = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
v = yaml.safe_load(p.read_text())
v["nodeSelector"] = {"kubernetes.io/hostname": node}  # the hostPath binary lives on this node
v["extraVolumes"] = [{"name": "router-bin", "hostPath": {"path": binary, "type": "File"}}]
v["extraVolumeMounts"] = [{"name": "router-bin", "mountPath": "/usr/local/bin/router", "readOnly": True}]
if pvc:
    v.setdefault("persistence", {})["existingClaim"] = pvc
if tag:
    v.setdefault("image", {})["tag"] = tag
p.write_text(yaml.safe_dump(v, sort_keys=False))
PY

cd "$HERE"
# `vllm-sr serve` waits with `kubectl wait pod -l ...`, which can latch onto the outgoing pod and block
# until its 600s timeout after a rollout. Bound it and gate on the Deployment rollout instead.
LOG=$(mktemp)
set +e
timeout 420 "$ENV_PY" "$ENV_EXEC" --allow GROQ_API_KEY --allow CEREBRAS_API_KEY --allow NVIDIA_API_KEY --allow OPENROUTER_API_KEY --allow SAMBANOVA_API_KEY --allow COHERE_API_KEY --allow ZAI_API_KEY --allow SILICONFLOW_API_KEY --allow VERCEL_AI_GW_KEY --allow NOUS_API_KEY --allow MISTRAL_API_KEY --allow GITHUB_MODELS_TOKEN --allow CLOUDFLARE_API_TOKEN --allow OPENCODE_ZEN_API_KEY --allow VLLM_SR_SUBPROXY_TOKEN -- \
  env FREE_ANON_API_KEY=anonymous PATH="$(dirname "$VSR"):$HOME/.local/bin:$PATH" KUBECONFIG="$KUBECONFIG" \
  "$VSR" serve --target "${VSR_TARGET:-kubernetes}" --config "$CFG" --chart-dir "$CHART" --namespace vllm-sr \
  --profile dev --platform cpu --minimal > "$LOG" 2>&1
rc=$?
set -e
grep -v API_KEY "$LOG" | grep -E 'upgraded|deployed|rror' || true
# Helm's success line is the contract. After it, any CLI exit (124 = our timeout, 1 = its pod wait hit the
# deleted outgoing pod: "kubectl wait failed ... NotFound") is the CLI's wait, not the deploy; the rollout gate below decides.
if ! grep -qE 'has been upgraded|Install complete|deployed successfully' "$LOG"; then
  echo "deploy failed (rc=$rc); log: $LOG" >&2; exit 1
fi
rm -f "$LOG"
kubectl -n vllm-sr rollout status deploy/semantic-router --timeout=300s
# Invariant: the serving pod runs the patched router, not the image's stock binary.
POD=$(kubectl -n vllm-sr get pod -l app.kubernetes.io/name=semantic-router --field-selector=status.phase=Running -o name | head -1)
[[ $(kubectl -n vllm-sr exec "$POD" -- sha256sum /usr/local/bin/router | cut -d' ' -f1) == $(sha256sum "$ROUTER_BIN" | cut -d' ' -f1) ]] \
  || { echo "deploy check failed: $POD is not running $ROUTER_BIN" >&2; exit 1; }

# One stable URL that survives cluster rebuilds: a fixed NodePort on the router node's tailnet IP
# (ClusterIPs change per cluster and are reachable only from nodes). Separate Service, not helm-owned.
NODEPORT=${NODEPORT:-30899}
kubectl -n vllm-sr apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Service
metadata: {name: semantic-router-nodeport, namespace: vllm-sr}
spec:
  type: NodePort
  selector: $(kubectl -n vllm-sr get svc semantic-router -o jsonpath='{.spec.selector}')
  ports: [{name: http, port: 8899, targetPort: 8899, nodePort: $NODEPORT}]
YAML
NODE_IP=$(kubectl get node "$VLLM_SR_NODE" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
echo "router: http://$NODE_IP:$NODEPORT/v1  config revision: $REV"
echo "hermes: hermes -p clean config set providers.vllm-sr.base_url http://$NODE_IP:$NODEPORT/v1"
