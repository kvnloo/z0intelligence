#!/usr/bin/env bash
# Install free-pace.timer + free-scout.timer on the router node (user systemd). The units in this directory carry the
# old groot paths; rewrite them for a checkout at $REPO (default ~/z0int-vsr) and the k8s-secret env shim
# (env-exec-k8s.py, copied to ~/.local/lib/vllm-sr) in place of dsh-env-exec. Needs a timer-guard REGISTRY row first.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${REPO:-$HOME/z0int-vsr}
DST=$HOME/.config/systemd/user
mkdir -p "$DST" "$HOME/.local/lib/vllm-sr"
install -m755 "$HERE/env-exec-k8s.py" "$HOME/.local/lib/vllm-sr/env-exec-k8s.py"
for u in free-pace.service free-pace.timer free-scout.service free-scout.timer; do
  sed -e "s|/mnt/zer0models/workspace/zer0/oss/tools/dsh-env-exec.py|%h/.local/lib/vllm-sr/env-exec-k8s.py|g" \
      -e "s|/mnt/zer0models/z0-wt/z0int-sr-lanes|$REPO|g" "$HERE/$u" > "$DST/$u"
done
# scout reads the cluster too (free_pool.py scout), so it needs the kube config like pace.
grep -q KUBECONFIG "$DST/free-scout.service" || sed -i '/^\[Service\]/a Environment=KUBECONFIG=%h/.kube/k3s.yaml' "$DST/free-scout.service"
systemctl --user daemon-reload
systemctl --user enable --now free-pace.timer free-scout.timer
systemctl --user list-timers free-pace.timer free-scout.timer --no-pager
