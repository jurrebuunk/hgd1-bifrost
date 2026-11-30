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
"$python" "$root/tests/manifests.py" "$tmp/rendered.yaml" "$platform"
kustomize build "$platform/apps" > "$tmp/apps.yaml"
kustomize build "$platform/platform/keycloak-realm" > "$tmp/keycloak.yaml"
# SOPS is Flux metadata, not part of the Kubernetes Secret schema.
"$python" - "$tmp/rendered.yaml" "$tmp/apps.yaml" "$tmp/keycloak.yaml" > "$tmp/schema.yaml" <<'PY'
import sys, yaml
docs = [doc for path in sys.argv[1:] for doc in yaml.safe_load_all(open(path))]
for doc in docs:
    doc.pop('sops', None)
yaml.safe_dump_all(docs, sys.stdout)
PY
kubeconform -strict -summary -skip Cluster,ObjectStore,ScheduledBackup,GitRepository,Kustomization "$tmp/schema.yaml"
"$python" -m py_compile "$root"/scripts/*.py "$root"/tests/*.py
printf 'App manifests and normal platform registration checks passed. Nothing deployed.\n'
