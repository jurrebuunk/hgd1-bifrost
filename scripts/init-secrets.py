#!/usr/bin/env python3
"""Generate a matched secret set, encrypting in memory before any disk write.

Run once for a new installation. Existing files are never overwritten. Do NOT use
this to rotate an existing deployment: in particular keep its encryption key.
"""
import base64
import json
from pathlib import Path
import secrets
import subprocess

import bcrypt

ROOT = Path(__file__).resolve().parents[1]
TARGETS = [
    "deploy/bifrost/secrets.sops.yaml",
    "deploy/cliproxyapi/credentials.sops.yaml",
    "integration/keycloak-client-secret.sops.yaml",
]


def document(name, namespace, values):
    return {"apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": name, "namespace": namespace},
            "type": "Opaque", "stringData": values}


def main():
    if any((ROOT / path).exists() for path in TARGETS):
        raise SystemExit("Refusing to overwrite existing secrets. Edit/rotate with sops instead.")
    client = secrets.token_urlsafe(32)
    upstream = "sk-cpa-" + secrets.token_hex(32)
    management = secrets.token_urlsafe(32)
    admin_user = "keycloak-proxy"
    admin_password = secrets.token_urlsafe(48)
    bearer = base64.b64encode((admin_user + ":" + admin_password).encode()).decode()
    config = {
        "config-version": 8,
        "server": {"host": "0.0.0.0", "port": 8317,
                   "max-request-body-bytes": 20971520, "shutdown-timeout": 60,
                   "kv-store": {"disabled": True}},
        "management": {"allow-remote": False,
                       "secret-key": bcrypt.hashpw(management.encode(), bcrypt.gensalt()).decode(),
                       "disable-control-panel": True},
        "access": {"api-keys": [upstream]},
        "routing": {"strategy": "fill-first", "retry": {"request-retry": 0}},
        # No api-keys provider groups: OAuth accounts ONLY. No paid fallback.
        "observability": {
            "logs": {"debug": False, "logging-to-file": False,
                     "request-log": False, "logs-max-total-size-mb": 10,
                     "error-logs-max-files": 2},
            "usage": {"usage-statistics-enabled": False},
            "pprof": {"enable": False}},
    }
    docs = [
        document("bifrost-secrets", "bifrost", {
            "encryption-key": secrets.token_hex(32),
            "setup-token": secrets.token_urlsafe(32),
            "admin-username": admin_user,
            "admin-password": admin_password,
            "dashboard-auth.conf": 'proxy_set_header Authorization "Bearer ' + bearer + '";\n',
            "bootstrap-virtual-key": "sk-bf-" + secrets.token_hex(32),
            "cliproxy-api-key": upstream,
            "oidc-client-secret": client,
            "cookie-secret": base64.b64encode(secrets.token_bytes(32)).decode(),
        }),
        document("cliproxyapi-credentials", "cliproxyapi", {
            "management-key": management,
            "config.yaml": json.dumps(config, indent=2) + "\n",
        }),
        document("keycloak-client-bifrost", "keycloak", {"client-secret": client}),
    ]
    # Finish ALL encryption before writing any file; never print secret content.
    encrypted = []
    for path, doc in zip(TARGETS, docs):
        result = subprocess.run(
            ["sops", "--encrypt", "--input-type", "json", "--output-type", "yaml",
             "--filename-override", path, "/dev/stdin"],
            input=json.dumps(doc).encode(), stdout=subprocess.PIPE, check=True, cwd=ROOT)
        encrypted.append(result.stdout)
    for path, data in zip(TARGETS, encrypted):
        target = ROOT / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        print("Created " + path + " (encrypted)")


if __name__ == "__main__":
    main()
