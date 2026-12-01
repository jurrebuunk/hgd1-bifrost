# hgd1-bifrost

Bifrost + CLIProxyAPI on the **hgd1** Kubernetes cluster. Plain Kustomize,
Flux, existing CloudNativePG/backups and SOPS; no custom images or build pipeline.

| Endpoint | Access |
| --- | --- |
| `https://bifrost.buunk.org` | **WARP only**; dashboard: existing Keycloak account, **`admins` only** |
| `https://ai.buunk.org/v1` | **WARP only**; OpenAI-compatible HTTP/SSE API: **Bifrost virtual key required** |
| CLIProxyAPI | Cluster-internal only; provider login through admin port-forwards |

**Deployed on hgd1.** Flux/Keycloak registration was merged in
[hgd1-k8s#7](https://github.com/jurrebuunk/hgd1-k8s/pull/7). Both application
Deployments, two replicated databases and their first S3 backups are healthy.
The hub catalogue lists Bifrost as an internal app for `bifrost/bifrost-admin`.
Internal ingress tests passed using trusted production Let's Encrypt certificates:
Keycloak redirects, API key enforcement and management path isolation. App containers
have zero restarts after the database-wait fix; all `labctl health` checks pass.
Private hostname routes on `hgd1-internal` are live; both names resolve and pass
the same checks over WARP on the `default` network. There must be **no public DNS record or public tunnel route**
for either hostname. No provider accounts have been connected and no provider billing
or real model inference has been tested.

## Architecture and authentication

```text
Browser -> WARP -> hgd1-internal tunnel -> internal Traefik -> OAuth2 Proxy
                                                               | /admins
                                                               +-- Keycloak
       -> private dashboard adapter (shared admin credential) -> Bifrost

Apps -> WARP -> internal Traefik -> API path allow-list -> Bifrost -> CLIProxyAPI -> providers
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
admit internal Traefik traffic and Bifrost-to-CLIProxyAPI traffic only. Public
cloudflared cannot reach either gateway. TLS is terminated by internal Traefik
with cert-manager certificates, following the platform's internal-app pattern.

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
  Init containers wait for PostgreSQL/network readiness before starting each app,
  avoiding connection-refused restart loops during initial provisioning or rollout.
- Bifrost content logging is disabled; usage metadata is retained 14 days.
  CLIProxyAPI request logging is disabled, but bounded diagnostic error files may
  exist in its ephemeral workspace. Treat databases, backups and diagnostics as sensitive.
- **Keep `encryption-key` unchanged** across restarts/restores. Losing it can make
  stored Bifrost credentials unreadable. CNPG database backups alone are not enough.

## Deploy

Requires the existing hgd1 Flux/CNPG/Keycloak/SOPS infrastructure, **internal**
Cloudflare Tunnel (`hgd1-internal`) and internal Traefik. This does not install
another cluster, ingress controller or database operator.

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

Use the normal platform `main` checkout. The checks build the app, the platform's
`apps/` and its Keycloak realm, and check that their registration agrees.

The ownership is the same as Cloudreve, Cypht and buunk-hub:

| This app repo | `hgd1-k8s` |
| --- | --- |
| `deploy/`: workloads, databases, app-side encrypted secrets | `apps/bifrost.yaml`: Flux pointer importing shared components |
| Dashboard proxy and API configuration | `platform/keycloak-realm/`: OIDC client, encrypted client secret, role/group mapping |
| Internal Ingresses/TLS, login helper and validation tests | Internal CoreDNS names; platform application/route documentation |

There is no platform patch, patch generator, or duplicate Keycloak configuration
in this app repo. Registration is managed by ordinary platform commits and
creates no public tunnel routes or public DNS records. Private
hostname routes are managed in Cloudflare Zero Trust, not by the app manifests.

### 2. Deploy the services and Keycloak client first

**The remaining commands operate on the live cluster.** Registration is already
merged into `hgd1-k8s/main`; future changes use the ordinary commit/push/Flux
workflow. Flux watches `main`, not review branches. The registration creates
the app, its Keycloak client and internal CoreDNS names. Private hostname routes
in Cloudflare Zero Trust are a separate network publication step (done).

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

### 3. Publish over WARP, not public DNS

The app's Ingresses use class `internal` and cert-manager. The platform's
`infrastructure/coredns/coredns-custom.yaml` rewrites both exact hostnames to
`traefik-internal.traefik-internal.svc.cluster.local`, like Cypht.

After the Services work, add **private hostname routes** in Cloudflare Zero Trust
→ Networks → Tunnels → **hgd1-internal** (`46adc72d-f011-4a1d-b7fd-b4c22f3a8447`):

- `bifrost.buunk.org`
- `ai.buunk.org`

**Do not create public DNS records, proxied CNAMEs or hgd1-apps ingress routes.**
These names must resolve only through WARP. The owner's existing Gateway rule
1100 permits access; other people need an explicit per-host Gateway allow rule
in addition to the Keycloak dashboard group check.

Initially issue staging certificates; test the internal routing and authentication,
then change the two Ingress issuer annotations to `letsencrypt` through Git/Flux
and verify real TLS before using the dashboard.

The hub catalogue entry is managed in `buunk-hub/deploy/catalogue.yaml` with role
`bifrost/bifrost-admin` and **`internal: true`**, so Home shows it as a WARP app.
After adding the role, sign out/in to the hub or wait for its cached roles to refresh.

Checks on WARP: both hostnames resolve to Cloudflare's private-hostname range,
HTTPS has a valid certificate, dashboard redirects to Keycloak, unkeyed API
requests get 401/403, and management paths on the API hostname return 404.
Check via a public DNS resolver that neither hostname has A/AAAA/CNAME records.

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

SDK base URL: `https://ai.buunk.org/v1` (**WARP required**). The exposed routes are exactly
`/v1/models`, `/v1/chat/completions`, `/v1/responses` (HTTP/SSE; no WebSocket API),
`/v1/decisions` (decision models; the `typesafe` provider points at Laya on hgd1-gpu1),
plus the MCP gateway per Virtual MCP or client, `/mcp/<slug>` (not the combined `/mcp`).
A virtual key sees only the MCP tools granted to it (deny by default).
No embeddings, uploads, batch API or management paths are published.

MCP: `GitHub_Remote` (GitHub's remote MCP server, fine-grained token in its
headers, `allowed_extra_headers: [Mcp-Param-owner, Mcp-Param-repo]` so callers can
pass the per-call headers GitHub requires) and Virtual MCP `bitch-github` (all its
tools) attached to key `Hermes-bitch` were set up in the dashboard, so they live in
the database.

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
accounts**, not production Keycloak login, WARP streaming, or subscription billing.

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
