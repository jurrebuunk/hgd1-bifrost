# hgd1-bifrost

Bifrost + CLIProxyAPI on the **hgd1** Kubernetes cluster. Plain Kustomize,
Flux, existing CloudNativePG/backups and SOPS; no custom images or build pipeline.

| Endpoint | Access |
| --- | --- |
| `https://bifrost.buunk.org` | Dashboard: existing Keycloak account, **`admins` only** |
| `https://ai.buunk.org/v1` | OpenAI-compatible HTTP/SSE API: **Bifrost virtual key required** |
| CLIProxyAPI | Cluster-internal only; provider login through admin port-forwards |

**Prepared, not deployed.** The encrypted secrets are already generated for the
cluster's and Jurre's existing age recipients. Platform registration is a normal
change on [`hgd1-k8s/prepare-bifrost`](https://github.com/jurrebuunk/hgd1-k8s/tree/prepare-bifrost),
not a patch shipped by this app. Deployment still requires merging that registration,
then publishing routes/DNS and completing interactive Claude/Codex subscription logins.
No accounts have been connected and no provider billing has been tested.

## Architecture and authentication

```text
Browser -> Cloudflare Tunnel -> OAuth2 Proxy -> private dashboard adapter -> Bifrost
                                | /admins       | shared admin credential
                                +-- Keycloak ---+

Apps -> Cloudflare Tunnel -> API path allow-list -> Bifrost -> CLIProxyAPI -> providers
                                                  virtual     subscription
                                                  keys        OAuth accounts
```

Keycloak issuer: `https://auth.buunk.org/realms/hgd1`, client `bifrost`.
Each person uses their **own Keycloak account**. Members of `/admins` share the
**same full Bifrost administrator privileges**. There is no per-person Bifrost
RBAC or reliable per-person attribution inside Bifrost. Proxy authentication logs
identify the Keycloak user; inference usage is attributable to virtual keys.

**Only one visible login.** Current Bifrost locks its management API if native
authentication is disabled. Instead, the loopback-only dashboard adapter presents
one strong shared backend admin credential after OAuth authorization. It reports
the proxy-authenticated session through the UI's session-status endpoint, so no
second Bifrost login appears. Credentials are never delivered to the browser.
Do not disable Bifrost authentication or change that shared password in the UI.

Both Bifrost (`127.0.0.1:8080`) and the dashboard adapter (`127.0.0.1:8082`) bind
only to loopback in the same Pod. No Service exposes them. The API listener has an
exact path allow-list and **never injects the dashboard credential**. The only
network-facing ports are OAuth2 Proxy and the restricted API. NetworkPolicies
admit Cloudflare Tunnel traffic and Bifrost-to-CLIProxyAPI traffic only.

Keycloak group removal is not instant for existing sessions: cookie refresh is
5 minutes and maximum lifetime 8 hours. For urgent revocation, rotate the proxy
cookie secret and restart the gateway. `/oauth2/sign_out` clears this app's proxy
session, not the user's global Keycloak session.

## State

- `bifrost/bifrost-db`: configuration, virtual keys, usage/log metadata.
- `cliproxyapi/cliproxyapi-db`: provider OAuth credentials and CLIProxyAPI config.
- Each database has **two CNPG instances on separate zones**, local NVMe and the
  cluster's existing S3 backups. No application PVC or unreplicated local state.
- One active Bifrost process (OSS live configuration is not synchronized between
  replicas); one CLIProxyAPI process (one active token refresher). These recover
  on another node from PostgreSQL, with brief downtime; this is not active/active HA.
- Bifrost content logging is disabled; usage metadata is retained 14 days.
  CLIProxyAPI request logging is disabled, but bounded diagnostic error files may
  exist in its ephemeral workspace. Treat databases, backups and diagnostics as sensitive.
- **Keep `encryption-key` unchanged** across restarts/restores. Losing it can make
  stored Bifrost credentials unreadable. CNPG database backups alone are not enough.

## Deploy

Requires the existing hgd1 Flux/CNPG/Keycloak/SOPS infrastructure and public
Cloudflare Tunnel. This does not install another cluster, ingress or database operator.

### 1. Validate and review the platform registration

Clone next to `hgd1-k8s`. Install Python 3.11+, Kustomize, kubeconform, kubectl,
Flux, SOPS and ssh-to-age (the cluster dev shell supplies the operator tools).

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
PYTHON=.venv/bin/python bash scripts/check.sh
# Optional: pinned images, disposable local databases, no model inference:
.venv/bin/python tests/runtime.py
```

`check.sh` renders exactly as Flux does by copying the platform's `components/`
to a disposable directory. Those components are imported by the GitRepository;
**do not commit a copy of them here**. Set `PLATFORM_DIR` for a different checkout.

Before the registration is merged, validate against a platform checkout on
`prepare-bifrost` (or set `PLATFORM_DIR` to a worktree of that branch). Afterwards,
use the normal platform `main` checkout. The checks build the app, the platform's
`apps/` and its Keycloak realm, and check that their registration agrees.

The ownership is the same as Cloudreve, Cypht and buunk-hub:

| This app repo | `hgd1-k8s` |
| --- | --- |
| `deploy/`: workloads, databases, app-side encrypted secrets | `apps/bifrost.yaml`: Flux pointer importing shared components |
| Dashboard proxy and API configuration | `platform/keycloak-realm/`: OIDC client, encrypted client secret, role/group mapping |
| Login helper and validation tests | Tunnel routes when publishing; platform application/route documentation |

There is no platform patch, patch generator, or duplicate Keycloak configuration
in this app repo. Review the ordinary platform branch before merging. Its
registration creates no tunnel routes or DNS records.

### 2. Deploy the services and Keycloak client first

**The remaining steps change the live cluster. Do not run them during preparation.**

When deployment is approved, merge the reviewed `prepare-bifrost` registration
into **`hgd1-k8s/main`** and push, using the same ordinary Git workflow as the
other apps. Flux watches `main`, not the review branch. This registers the app and
its Keycloak client; it does not publish the app.

Then wait for Flux, or reconcile and check explicitly:

```sh
export KUBECONFIG=~/.kube/hgd1.yaml
flux reconcile kustomization keycloak-realm --with-source
flux reconcile kustomization apps --with-source
flux reconcile kustomization bifrost --with-source
kubectl -n bifrost rollout status deployment/bifrost --timeout=15m
kubectl -n cliproxyapi rollout status deployment/cliproxyapi --timeout=15m
```

The Flux source fetches this public repo and imports the platform components.
No extra deploy key is necessary. Secrets decrypt using `flux-system/sops-age`.
CNPG creates the database login Secrets automatically.

### 3. Publish

Only after the Services work inside the cluster, edit
`hgd1-k8s/infrastructure/cloudflared/config.yaml` normally. Add these entries
**above** the final `http_status:404` route:

```yaml
  - hostname: bifrost.buunk.org
    service: http://dashboard.bifrost.svc.cluster.local:80
  - hostname: ai.buunk.org
    service: http://api.bifrost.svc.cluster.local:80
```

Validate, commit and push to the platform's `main`, then reconcile:

```sh
kustomize build ../hgd1-k8s/infrastructure/cloudflared >/dev/null
git -C ../hgd1-k8s add infrastructure/cloudflared/config.yaml
git -C ../hgd1-k8s commit -m "Publish Keycloak-protected Bifrost dashboard and keyed API"
git -C ../hgd1-k8s push
flux reconcile kustomization infrastructure --with-source
```

Create these **proxied CNAMEs** in Cloudflare (`buunk.org`):

| Name | Target |
| --- | --- |
| `bifrost` | `464b884a-410d-4066-8946-0532c41f1978.cfargotunnel.com` |
| `ai` | `464b884a-410d-4066-8946-0532c41f1978.cfargotunnel.com` |

The existing zone handles HTTPS; no separate Kubernetes Ingress/certificate.
Do not route either hostname directly to Bifrost or CLIProxyAPI. After verification,
move the prepared entries in the platform's routes/application docs to their live
tables and update its Keycloak documentation. Optional: add a link to
`bifrost.buunk.org` to buunk-hub's catalogue for the `bifrost-admin` role.

### 4. Connect subscription accounts

**Before Claude login:** disable extra usage/usage credits and auto-reload in
[Claude usage settings](https://claude.ai/settings/usage). Only included usage is
intended here. Requests for models outside the plan can still be rejected.

From the laptop with kubectl access, one account at a time:

```sh
python3 scripts/login.py claude
python3 scripts/login.py codex
```

The helper reads the management key in memory and temporarily forwards ports
8317, 54545 and 1455 to **127.0.0.1 only**. It opens the provider's actual login
flow, waits for completion and closes the forwards. Select the subscription
account, not Console/API billing. CLIProxyAPI stores and refreshes OAuth tokens
in PostgreSQL. Never paste token files into Git. A headless shell can open the
printed authorization URL in a browser on the **same laptop** as the forwards.

No direct Anthropic/OpenAI provider API keys or paid fallbacks are configured.
This cannot override the provider's own extra-usage settings or guarantee what
it bills: verify included usage and credit balances after a small first request.
Third-party subscription proxying is not an officially supported Anthropic
integration and may be blocked or violate provider terms. Use only your own
accounts and assess that risk before connecting them.

### 5. API keys and acceptance tests

Retrieve the initial virtual key without printing it:

```sh
export BIFROST_API_KEY=$(kubectl -n bifrost get secret bifrost-secrets \
  -o jsonpath='{.data.bootstrap-virtual-key}' | base64 -d)
curl --fail https://ai.buunk.org/v1/models \
  -H "Authorization: Bearer $BIFROST_API_KEY"
```

Use a model ID returned by the gateway, normally `subscriptions/<upstream-id>`:

```sh
curl --fail --no-buffer https://ai.buunk.org/v1/chat/completions \
  -H "Authorization: Bearer $BIFROST_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"subscriptions/REPLACE_WITH_AVAILABLE_MODEL","stream":true,"messages":[{"role":"user","content":"Reply with gateway-ok"}]}'
```

SDK base URL: `https://ai.buunk.org/v1`. The exposed routes are exactly
`/v1/models`, `/v1/chat/completions`, `/v1/responses` (HTTP/SSE; no WebSocket API).
No embeddings, uploads, batch API or management paths are published.

In the dashboard, issue a separate virtual key per app, restricting it to the
`subscriptions` provider and desired models/limits. Once those work, remove the
bootstrap virtual-key entry from `config.json` **and** revoke/delete it in the UI;
otherwise the file can recreate it on restart. Retain the backend CLIProxyAPI key.
Bifrost cost figures are estimates, not your subscription invoice or quota balance.

Before considering the deployment accepted:

- Anonymous dashboard and `/api/config` redirect to Keycloak; `admins` enters
  without a Bifrost login; a non-admin is denied.
- API with no/invalid key returns 401/403; `https://ai.buunk.org/api/config` returns 404.
- One Claude and one Codex call succeed, streaming arrives incrementally, included
  subscription usage changes, and paid credit balances do not decrease.
- Restart each app and confirm provider logins and virtual keys survive.
- Check CNPG backups for both databases. Test node loss/restore before relying on recovery.

The Docker test covers startup/auth/isolation/restarts with **no real provider
accounts**, not production Keycloak login, Cloudflare streaming, or subscription billing.

## Configuration and maintenance

- Bifrost `config.json` seeds file-managed settings into PostgreSQL. Default split
  reconciliation lets unrelated UI-created virtual keys survive restarts.
- CLIProxyAPI's config Secret is a **first-boot seed**. With PGSTORE, its database
  becomes authoritative. Editing the seed does **not** update an existing database.
  Use its loopback management API for later changes; do not delete the DB to apply config.
- To rotate the CLIProxyAPI client key, update its live `access.api-keys` through
  `/v8/management`, its encrypted seed, and Bifrost's matching encrypted key; restart
  Bifrost. Do not confuse client API keys with paid upstream provider API-key groups.
- To rotate the shared dashboard password, update `admin-password` and the matching
  `dashboard-auth.conf` Bearer value together, then restart Bifrost. Keep username fixed.
- After changing any Secret, restart its Deployment; ConfigMap changes roll Bifrost
  automatically. Rotate the OIDC secret in both app/platform Secrets and reapply
  the realm through the normal `hgd1-k8s` commit/push/Flux workflow.
- Images are version- and digest-pinned. Review release/migration notes and rerun
  checks when upgrading. Database migrations may make an image rollback unsafe.

Secrets: `SOPS_AGE_KEY_CMD="ssh-to-age -private-key -i ~/.ssh/id_ed25519" sops <file>`.
Secrets are already generated. The matching Keycloak-side OIDC secret is managed
only in `hgd1-k8s/platform/keycloak-realm/client-bifrost.sops.yaml`. Edit secrets
with SOPS as in the platform docs; never regenerate the whole secret set for this deployment.

Upstream references:
[Bifrost runtime](https://docs.getbifrost.ai/deployment-guides/runtime-contract) ·
[Bifrost config](https://docs.getbifrost.ai/deployment-guides/config-json) ·
[CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) ·
[OAuth2 Proxy + Keycloak](https://oauth2-proxy.github.io/oauth2-proxy/configuration/providers/keycloak_oidc/) ·
[hgd1 platform](https://jurrebuunk.github.io/hgd1-k8s/)
