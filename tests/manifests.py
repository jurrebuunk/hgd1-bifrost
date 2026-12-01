#!/usr/bin/env python3
"""Deployment invariants on the fully rendered Flux-style artifact."""
import json
from pathlib import Path
import sys
import tomllib
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCS = list(yaml.safe_load_all(Path(sys.argv.pop(1)).read_text()))
PLATFORM = Path(sys.argv.pop(1)).resolve()


def resource(kind, name, namespace):
    matches = [d for d in DOCS if d["kind"] == kind and d["metadata"]["name"] == name
               and d["metadata"].get("namespace") == namespace]
    assert len(matches) == 1, (kind, name, namespace)
    return matches[0]


class DeploymentChecks(unittest.TestCase):
    def test_no_unencrypted_credentials(self):
        for path in ROOT.rglob("*.sops.yaml"):
            if path.name == ".sops.yaml" or ".git" in path.parts or "components" in path.parts:
                continue
            secret = yaml.safe_load(path.read_text())
            self.assertIn("sops", secret)
            for value in secret.get("stringData", {}).values():
                self.assertTrue(value.startswith("ENC["), path)
        for doc in DOCS:
            if doc["kind"] == "Secret":
                self.assertIn("sops", doc)

    def test_database_storage(self):
        clusters = [d for d in DOCS if d["kind"] == "Cluster"]
        self.assertEqual(len(clusters), 2)
        for cluster in clusters:
            self.assertEqual(cluster["spec"]["instances"], 2)
            self.assertEqual(cluster["spec"]["storage"]["storageClass"], "local-path")
            self.assertEqual(cluster["spec"]["affinity"]["topologyKey"], "topology.kubernetes.io/zone")
            self.assertEqual(cluster["spec"]["plugins"][0]["name"], "barman-cloud.cloudnative-pg.io")
        self.assertEqual(len([d for d in DOCS if d["kind"] == "ScheduledBackup"]), 2)
        self.assertFalse(any(d["kind"] == "PersistentVolumeClaim" for d in DOCS))

    def test_all_app_images_and_permissions(self):
        for d in DOCS:
            if d["kind"] != "Deployment":
                continue
            self.assertEqual(d["spec"]["replicas"], 1)
            self.assertEqual(d["spec"]["strategy"]["type"], "Recreate")
            pod = d["spec"]["template"]["spec"]
            self.assertFalse(pod["automountServiceAccountToken"])
            self.assertTrue(pod["securityContext"]["runAsNonRoot"])
            for c in pod["containers"]:
                self.assertIn("@sha256:", c["image"])
                self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
                self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])
                self.assertIn("limits", c["resources"])
                self.assertIn("readinessProbe", c)

    def test_database_wait_before_start(self):
        for namespace, name in (("bifrost", "bifrost"), ("cliproxyapi", "cliproxyapi")):
            pod = resource("Deployment", name, namespace)["spec"]["template"]["spec"]
            wait = pod["initContainers"][0]
            self.assertEqual(wait["name"], "wait-for-postgres")
            self.assertIn("@sha256:", wait["image"])
            self.assertIn("until pg_isready", wait["args"][0])
            self.assertIn("sleep 2", wait["args"][0])
            self.assertTrue(wait["securityContext"]["readOnlyRootFilesystem"])
            self.assertFalse(wait["securityContext"]["allowPrivilegeEscalation"])

    def test_dashboard_cannot_bypass_oauth(self):
        pod = resource("Deployment", "bifrost", "bifrost")["spec"]["template"]["spec"]
        bf = next(c for c in pod["containers"] if c["name"] == "bifrost")
        self.assertIn({"name": "APP_HOST", "value": "127.0.0.1"}, bf["env"])
        self.assertNotIn("ports", bf)
        self.assertEqual(resource("Service", "dashboard", "bifrost")["spec"]["ports"][0]["targetPort"], "dashboard")
        cfg = tomllib.loads((ROOT / "deploy/bifrost/oauth2-proxy.cfg").read_text())
        self.assertEqual(cfg["allowed_groups"], ["/admins"])
        self.assertEqual(cfg["provider"], "keycloak-oidc")
        self.assertEqual(cfg["oidc_issuer_url"], "https://auth.buunk.org/realms/hgd1")
        self.assertTrue(cfg["cookie_secure"])
        self.assertTrue(cfg["cookie_httponly"])
        self.assertEqual(cfg["code_challenge_method"], "S256")
        self.assertNotIn("skip_auth_routes", cfg)

    def test_inference_is_key_protected_not_paid_provider(self):
        cfg = json.loads((ROOT / "deploy/bifrost/config.json").read_text())
        self.assertTrue(cfg["client"]["enforce_auth_on_inference"])
        self.assertTrue(cfg["governance"]["auth_config"]["is_enabled"])
        self.assertEqual(cfg["governance"]["auth_config"]["admin_password"], "env.BIFROST_ADMIN_PASSWORD")
        self.assertNotIn("disable_auth_on_inference", cfg["governance"]["auth_config"])
        self.assertTrue(cfg["client"]["disable_content_logging"])
        self.assertEqual(cfg["client"]["log_retention_days"], 14)
        self.assertFalse(cfg["client"]["allow_per_request_content_storage_override"])
        self.assertEqual(list(cfg["providers"]), ["subscriptions"])
        self.assertEqual(cfg["providers"]["subscriptions"]["network_config"]["base_url"],
                         "http://cliproxyapi.cliproxyapi.svc.cluster.local:8317")
        for store in ("config_store", "logs_store"):
            self.assertEqual(cfg[store]["type"], "postgres")
            self.assertEqual(cfg[store]["config"]["ssl_mode"], "require")
        nginx = (ROOT / "deploy/bifrost/nginx.conf").read_text()
        self.assertIn("location / { return 404; }", nginx)
        self.assertIn("proxy_buffering off;", nginx)
        self.assertIn("^/v1/(chat/completions|responses|models|decisions)$", nginx)
        self.assertIn("^/mcp/[a-z0-9-]+$", nginx)  # per Virtual MCP/client only, never bare /mcp
        public, private = nginx.split("# PRIVATE dashboard adapter:", 1)
        self.assertNotIn("dashboard-auth.conf", public)
        self.assertIn("listen 127.0.0.1:8082;", private)
        self.assertIn("include /etc/nginx/dashboard-auth.conf;", private)
        self.assertTrue(cfg["providers"]["subscriptions"]["network_config"]["allow_private_network"])

    def test_cliproxy_private_and_postgres(self):
        pod = resource("Deployment", "cliproxyapi", "cliproxyapi")["spec"]["template"]["spec"]
        env = pod["containers"][0]["env"]
        self.assertTrue(any(e["name"] == "PGSTORE_DSN" and "valueFrom" in e for e in env))
        policy = resource("NetworkPolicy", "proxy-ingress", "cliproxyapi")["spec"]
        self.assertEqual(len(policy["ingress"]), 1)
        ns = policy["ingress"][0]["from"][0]["namespaceSelector"]["matchLabels"]
        self.assertEqual(ns["kubernetes.io/metadata.name"], "bifrost")
        self.assertFalse(any(d["kind"] in ("Ingress", "Gateway", "HTTPRoute")
                             and d["metadata"].get("namespace") == "cliproxyapi" for d in DOCS))

    def test_warp_only_ingress(self):
        ingresses = [d for d in DOCS if d["kind"] == "Ingress"]
        self.assertEqual(len(ingresses), 2)
        self.assertEqual({d["spec"]["rules"][0]["host"] for d in ingresses},
                         {"bifrost.buunk.org", "ai.buunk.org"})
        for ingress in ingresses:
            self.assertEqual(ingress["spec"]["ingressClassName"], "internal")
            self.assertIn(ingress["metadata"]["annotations"]["cert-manager.io/cluster-issuer"],
                          ("letsencrypt-staging", "letsencrypt"))
        rule = resource("NetworkPolicy", "gateway-ingress", "bifrost")["spec"]["ingress"]
        self.assertEqual(len(rule), 1)
        self.assertEqual(rule[0]["from"][0]["namespaceSelector"]["matchLabels"],
                         {"kubernetes.io/metadata.name": "traefik-internal"})
        routes = yaml.safe_load((PLATFORM / "infrastructure/cloudflared/config.yaml").read_text())["ingress"]
        self.assertFalse(any(r.get("hostname") in ("bifrost.buunk.org", "ai.buunk.org") for r in routes))

    def test_platform_registration(self):
        docs = list(yaml.safe_load_all((PLATFORM / "apps/bifrost.yaml").read_text()))
        source = next(d for d in docs if d["kind"] == "GitRepository")
        deploy = next(d for d in docs if d["kind"] == "Kustomization")
        self.assertEqual(source["spec"]["url"], "https://github.com/jurrebuunk/hgd1-bifrost")
        self.assertEqual(source["spec"]["ref"], {"branch": "main"})
        self.assertEqual(source["spec"]["include"][0]["toPath"], "components")
        self.assertEqual(deploy["spec"]["path"], "./deploy")
        self.assertEqual(deploy["spec"]["sourceRef"]["name"], source["metadata"]["name"])
        self.assertEqual(deploy["spec"]["decryption"]["provider"], "sops")
        apps = yaml.safe_load((PLATFORM / "apps/kustomization.yaml").read_text())
        self.assertIn("bifrost.yaml", apps["resources"])
        realm_files = yaml.safe_load((PLATFORM / "platform/keycloak-realm/kustomization.yaml").read_text())
        self.assertIn("client-bifrost.sops.yaml", realm_files["resources"])
        secret = yaml.safe_load((PLATFORM / "platform/keycloak-realm/client-bifrost.sops.yaml").read_text())
        self.assertIn("sops", secret)
        self.assertTrue(secret["stringData"]["client-secret"].startswith("ENC["))
        job = yaml.safe_load((PLATFORM / "platform/keycloak-realm/job.yaml").read_text())
        env = job["spec"]["template"]["spec"]["containers"][0]["env"]
        client_secret = next(e for e in env if e["name"] == "BIFROST_CLIENT_SECRET")
        self.assertEqual(client_secret["valueFrom"]["secretKeyRef"]["name"], secret["metadata"]["name"])

    def test_keycloak_client(self):
        realm = yaml.safe_load((PLATFORM / "platform/keycloak-realm/hgd1.yaml").read_text())
        clients = [c for c in realm["clients"] if c["clientId"] == "bifrost"]
        self.assertEqual(len(clients), 1)
        cfg = clients[0]
        self.assertEqual(cfg["secret"], "$(env:BIFROST_CLIENT_SECRET)")
        admins = next(g for g in realm["groups"] if g["name"] == "admins")
        self.assertEqual(admins["clientRoles"]["bifrost"], ["bifrost-admin"])
        self.assertFalse(cfg["publicClient"])
        self.assertFalse(cfg["directAccessGrantsEnabled"])
        self.assertEqual(cfg["redirectUris"], ["https://bifrost.buunk.org/oauth2/callback"])
        group = next(m for m in cfg["protocolMappers"] if m["name"] == "groups")
        self.assertEqual(group["config"]["full.path"], "true")
        self.assertEqual(group["config"]["id.token.claim"], "true")
        self.assertTrue(any(m["protocolMapper"] == "oidc-audience-mapper" for m in cfg["protocolMappers"]))


if __name__ == "__main__":
    unittest.main()
