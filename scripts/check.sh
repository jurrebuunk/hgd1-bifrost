#!/usr/bin/env bash
# Local rendering/schema/security checks. Never contacts or modifies Kubernetes.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
platform=${PLATFORM_DIR:-"$root/../hgd1-k8s"}
python=${PYTHON:-python3}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp -R "$root/deploy" "$tmp/deploy"
cp -R "$platform/components" "$tmp/components"
kustomize build "$tmp/deploy" > "$tmp/rendered.yaml"
"$python" "$root/tests/manifests.py" "$tmp/rendered.yaml"
# SOPS is Flux metadata, not part of the Kubernetes Secret schema.
"$python" - "$tmp/rendered.yaml" > "$tmp/schema.yaml" <<'PY'
import sys, yaml
docs = list(yaml.safe_load_all(open(sys.argv[1])))
for doc in docs:
    doc.pop('sops', None)
yaml.safe_dump_all(docs, sys.stdout)
PY
kubeconform -strict -summary -skip Cluster,ObjectStore,ScheduledBackup "$tmp/schema.yaml"
"$python" -m py_compile "$root"/scripts/*.py "$root"/tests/*.py
if ! grep -q 'clientId: bifrost' "$platform/platform/keycloak-realm/hgd1.yaml"; then
  git -C "$platform" apply --check "$root/integration/hgd1-k8s.patch"
fi
printf 'Manifest checks and platform patch checks passed. Nothing deployed.\n'
