#!/usr/bin/env python3
"""dsh-env-exec stand-in on mbp: run a command with only the --allow'd API keys, read from the live
vllm-sr k8s env secret (the same keys the router already holds). Values never touch disk or logs.
usage: env-exec-k8s.py --allow NAME [--allow NAME ...] -- cmd args..."""
import base64, json, os, subprocess, sys

def main():
    a = sys.argv[1:]
    allow, i = [], 0
    while i < len(a) and a[i] != "--":
        if a[i] == "--allow":
            allow.append(a[i + 1]); i += 2
        else:
            sys.exit(f"env-exec-k8s: unknown arg {a[i]}")
    cmd = a[i + 1:]
    if not cmd:
        sys.exit("env-exec-k8s: no command after --")
    env = dict(os.environ)
    kc = env.setdefault("KUBECONFIG", os.path.expanduser("~/.kube/k3s.yaml"))
    out = subprocess.run(["kubectl", "-n", "vllm-sr", "get", "secret", "-o", "json"],
                         capture_output=True, text=True, env=env)
    if out.returncode:
        sys.exit("env-exec-k8s: kubectl failed: " + out.stderr[:200])
    secs = [s for s in json.loads(out.stdout)["items"] if s["metadata"]["name"].startswith("vllm-sr-env-")]
    secs.sort(key=lambda s: s["metadata"]["creationTimestamp"])
    got = []
    for s in secs:  # oldest first, newest wins
        for k, v in (s.get("data") or {}).items():
            if k in allow:
                env[k] = base64.b64decode(v).decode(); got.append(k)
    print("env-exec-k8s: provided " + ",".join(sorted(set(got))), file=sys.stderr)
    os.execvpe(cmd[0], cmd, env)

main()
