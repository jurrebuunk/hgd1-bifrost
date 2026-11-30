#!/usr/bin/env python3
"""Generate a reviewable platform patch. Never modifies hgd1-k8s itself."""
import difflib
from pathlib import Path
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[1]


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise SystemExit("Platform layout changed; refusing ambiguous replacement: " + old[:70])
    return text.replace(old, new, 1)


def main():
    platform = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT.parent / "hgd1-k8s").resolve()
    changes = {}
    realm_path = "platform/keycloak-realm/hgd1.yaml"
    realm = (platform / realm_path).read_text()
    if "clientId: bifrost" in realm:
        raise SystemExit("Bifrost already registered. Edit the existing integration instead.")
    realm = replace_once(realm, "  - name: admins\n    clientRoles:\n",
                         "  - name: admins\n    clientRoles:\n      bifrost: [bifrost-admin]\n")
    realm = replace_once(realm, "roles:\n  client:\n", "roles:\n  client:\n    bifrost:\n"
                         "      - name: bifrost-admin\n"
                         "        description: May open the shared AI Gateway administrator dashboard\n")
    client = yaml.safe_load((ROOT / "integration/keycloak-client.yaml").read_text())
    rendered_client = yaml.safe_dump([client], sort_keys=False)
    addition = "  # Bifrost: oauth2-proxy checks /admins, not native Bifrost user accounts.\n"
    addition += "".join("  " + line + "\n" for line in rendered_client.splitlines())
    realm = replace_once(realm, "# Service accounts. Not people:", addition + "# Service accounts. Not people:")
    # Guard against accidentally inserting inside another section.
    if not any(c.get("clientId") == "bifrost" for c in yaml.safe_load(realm)["clients"]):
        raise SystemExit("Client insertion did not produce a valid realm client.")
    changes[realm_path] = realm

    path = "platform/keycloak-realm/kustomization.yaml"
    changes[path] = replace_once((platform / path).read_text(), "resources: [job.yaml,",
                                 "resources: [job.yaml, client-bifrost.sops.yaml,")
    path = "platform/keycloak-realm/job.yaml"
    changes[path] = replace_once((platform / path).read_text(), "            - name: KEYCLOAK_SMTP_PASSWORD\n",
        "            - name: BIFROST_CLIENT_SECRET\n"
        "              valueFrom: { secretKeyRef: { name: keycloak-client-bifrost, key: client-secret } }\n"
        "            - name: KEYCLOAK_SMTP_PASSWORD\n")
    changes["platform/keycloak-realm/client-bifrost.sops.yaml"] = (
        ROOT / "integration/keycloak-client-secret.sops.yaml").read_text()
    changes["apps/bifrost.yaml"] = (ROOT / "integration/flux.yaml").read_text()
    path = "apps/kustomization.yaml"
    changes[path] = (platform / path).read_text().rstrip() + "\n  - bifrost.yaml\n"
    path = "infrastructure/cloudflared/config.yaml"
    changes[path] = replace_once((platform / path).read_text(), "  - service: http_status:404\n",
        "  # AI Gateway: dashboard is Keycloak-protected; API requires virtual keys.\n"
        "  - hostname: bifrost.buunk.org\n"
        "    service: http://dashboard.bifrost.svc.cluster.local:80\n"
        "  - hostname: ai.buunk.org\n"
        "    service: http://api.bifrost.svc.cluster.local:80\n"
        "  - service: http_status:404\n")
    patch = ""
    for path, new in changes.items():
        target = platform / path
        old = target.read_text() if target.exists() else ""
        patch += "".join(difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True),
            fromfile="a/" + path if target.exists() else "/dev/null", tofile="b/" + path))
    out = ROOT / "integration/hgd1-k8s.patch"
    out.write_text(patch)
    subprocess.run(["git", "-C", str(platform), "apply", "--check", str(out)], check=True)
    print("Generated integration/hgd1-k8s.patch; git apply --check passed. Platform unchanged.")


if __name__ == "__main__":
    main()
