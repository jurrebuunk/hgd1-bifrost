# hgd1-bifrost

Plain Kubernetes/Kustomize deployment, no custom app build or image pipeline.

- Read README.md before changing deployment or platform integration.
- Never deploy, push platform changes, log in to providers, or enable paid fallback without permission.
- Secrets must be SOPS encrypted before writing to disk. Do not rotate the Bifrost encryption key casually.
- Bifrost must bind only to loopback. Dashboard access must go through Keycloak group authorization; API access must require a virtual key and must never expose management routes.
- Keep CLIProxyAPI private, one active token refresher, PostgreSQL-backed. No provider API keys.
- Follow hgd1-k8s storage rules: CNPG plus backups, no single local-path application volume.
- Validate with scripts/check.sh; optional tests/runtime.py uses disposable local Docker containers, not Kubernetes.
