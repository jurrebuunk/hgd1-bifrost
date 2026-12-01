#!/usr/bin/env python3
"""Disposable Docker smoke test. No cluster, real accounts, or model usage.

Tests the pinned images, PostgreSQL bootstrapping, API auth/isolation, dashboard
redirect and database-backed restarts. Real Keycloak/provider login is a separate
post-deployment acceptance test. Requires Docker and PyYAML.
"""
import base64
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "bifrost-test-" + secrets.token_hex(4)
CONTAINERS = []


def docker(*args, capture=True):
    return subprocess.check_output(["docker", *args], stderr=subprocess.STDOUT).decode().strip()


def image(file, name):
    doc = next(d for d in yaml.safe_load_all((ROOT / file).read_text()) if d["kind"] == "Deployment")
    return next(c["image"] for c in doc["spec"]["template"]["spec"]["containers"] if c["name"] == name)


def start(name, *args):
    name = PREFIX + "-" + name
    CONTAINERS.append(name)
    docker("run", "-d", "--name", name, *args)
    return name


def wait(fn, label):
    for _ in range(90):
        try:
            if fn():
                return
        except (subprocess.CalledProcessError, urllib.error.URLError, ConnectionError, TimeoutError, ValueError):
            pass
        time.sleep(1)
    raise AssertionError("Timed out: " + label)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http(port, path, key=None, data=None):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(f"http://127.0.0.1:{port}" + path, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers


def port(container, target):
    return int(docker("port", container, str(target)).split(":")[-1])


def main():
    docker("network", "create", PREFIX)
    try:
        with tempfile.TemporaryDirectory(prefix=PREFIX) as directory:
            tmp = Path(directory)
            # Published container users need to traverse the host bind mount.
            tmp.chmod(0o755)
            config = json.loads((ROOT / "deploy/bifrost/config.json").read_text())
            config["encryption_key"] = "test-encryption-" + "x" * 32
            config["setup_token"] = "test-setup"
            config["governance"]["auth_config"].update(
                is_enabled=True, admin_username="keycloak-proxy", admin_password="runtime-admin")
            credential = base64.b64encode(b"keycloak-proxy:runtime-admin").decode()
            (tmp / "dashboard-auth.conf").write_text('proxy_set_header Authorization "Bearer ' + credential + '";\n')
            config["governance"]["virtual_keys"][0]["value"] = "sk-bf-runtime-test"
            config["providers"]["subscriptions"]["keys"][0]["value"] = "runtime-upstream"
            config["providers"]["subscriptions"]["network_config"]["base_url"] = "http://proxy:8317"
            for store in ("config_store", "logs_store"):
                config[store]["config"].update(host="pg", user="app", password="local-test", ssl_mode="disable")
            (tmp / "config.json").write_text(json.dumps(config))
            seed = {
                "config-version": 8,
                "server": {"host": "0.0.0.0", "port": 8317, "kv-store": {"disabled": True}},
                "management": {"allow-remote": False, "secret-key": "", "disable-control-panel": True},
                "access": {"api-keys": ["runtime-upstream"]},
                "observability": {"logs": {"logging-to-file": False, "request-log": False}},
            }
            (tmp / "seed.yaml").write_text(json.dumps(seed))
            oidc = {
                "issuer": "http://127.0.0.1:9000",
                "authorization_endpoint": "http://127.0.0.1:9000/authorize",
                "token_endpoint": "http://127.0.0.1:9000/token",
                "jwks_uri": "http://127.0.0.1:9000/jwks",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
            }
            nginx = (ROOT / "deploy/bifrost/nginx.conf").read_text()
            extra = "\n    server { listen 9000; location = /.well-known/openid-configuration { default_type application/json; return 200 '" + json.dumps(oidc) + "'; } location = /jwks { return 200 '{\"keys\":[]}'; } }\n"
            nginx = nginx.rsplit("\n}", 1)[0] + extra + "}\n"
            (tmp / "nginx.conf").write_text(nginx)
            shutil.copy(ROOT / "deploy/bifrost/oauth2-proxy.cfg", tmp / "oauth2-proxy.cfg")
            pg = start("pg", "--network", PREFIX, "--network-alias", "pg",
                       "-e", "POSTGRES_USER=app", "-e", "POSTGRES_PASSWORD=local-test",
                       "-e", "POSTGRES_DB=bifrost", "postgres:18.3-alpine")
            wait(lambda: docker("exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "app") and True, "PostgreSQL")
            docker("exec", pg, "psql", "-U", "app", "-d", "bifrost", "-c", "CREATE DATABASE cliproxyapi;")
            proxy = start("proxy", "--network", PREFIX, "--network-alias", "proxy", "--user", "1000:1000",
                "--read-only", "--tmpfs", "/state:uid=1000,gid=1000,mode=0700", "--tmpfs", "/tmp",
                "-e", "PGSTORE_DSN=postgresql://app:local-test@pg/cliproxyapi?sslmode=disable",
                "-e", "PGSTORE_LOCAL_PATH=/state", "-e", "WRITABLE_PATH=/state", "-e", "HOME=/state",
                "-v", f"{tmp}/seed.yaml:/CLIProxyAPI/config.example.yaml:ro",
                "-p", "127.0.0.1::8317", image("deploy/cliproxyapi/proxy.yaml", "cliproxyapi"))
            cp_port = port(proxy, 8317)
            wait(lambda: http(cp_port, "/v1/models", "runtime-upstream")[0] == 200, "CLIProxyAPI")
            assert http(cp_port, "/v1/models")[0] == 401
            assert http(cp_port, "/v0/management/auth-files")[0] == 404
            print("PASS CLIProxyAPI starts non-root/read-only with PostgreSQL and requires API key")
            bf = start("gateway", "--network", PREFIX,
                "-e", "APP_HOST=127.0.0.1", "-e", "APP_DIR=/app/data",
                "--tmpfs", "/app/data:uid=1000,gid=1000,mode=0770",
                "-v", f"{tmp}/config.json:/app/data/config.json:ro",
                "-p", "127.0.0.1::8081", "-p", "127.0.0.1::4180",
                image("deploy/bifrost/gateway.yaml", "bifrost"))
            wait(lambda: docker("exec", bf, "wget", "-q", "-O", "-", "http://127.0.0.1:8080/health") and True,
                 "Bifrost PostgreSQL migrations")
            nginx_container = start("nginx", "--network", "container:" + bf, "--read-only", "--tmpfs", "/tmp:uid=101,gid=101",
                  "-v", f"{tmp}/nginx.conf:/etc/nginx/nginx.conf:ro",
                  "-v", f"{tmp}/dashboard-auth.conf:/etc/nginx/dashboard-auth.conf:ro", "--entrypoint", "nginx",
                  image("deploy/bifrost/gateway.yaml", "api"), "-g", "daemon off;")
            api = port(bf, 8081)
            wait(lambda: http(api, "/health")[0] == 200, "API frontend")
            for path in ("/", "/api/config", "/api/providers", "/mcp", "/metrics", "/v1/unknown", "/v1/models/../api/config", "/v1/%2e%2e/api/config"):
                assert http(api, path)[0] in (400, 404), path
            for key in (None, "sk-bf-invalid"):
                assert http(api, "/v1/models", key)[0] in (401, 403)
                assert http(api, "/mcp/github", key)[0] in (401, 403), "unauthorized MCP"
                status, _, _ = http(api, "/v1/chat/completions", key,
                    b'{"model":"subscriptions/nonexistent","messages":[{"role":"user","content":"test"}]}')
                assert status in (401, 403), f"unauthorized chat: HTTP {status}"
            status, body, _ = http(api, "/v1/models", "sk-bf-runtime-test")
            assert status == 200, f"valid virtual key on models: HTTP {status}: {body!r}"
            status, _, _ = http(api, "/v1/chat/completions", "sk-bf-runtime-test",
                b'{"model":"subscriptions/nonexistent","messages":[{"role":"user","content":"test"}]}')
            assert status in (400, 500, 502, 503), f"expected no-account failure, got HTTP {status}"
            print("PASS Bifrost API virtual keys enforced; management paths blocked; no-account call fails closed")
            auth = start("oauth", "--network", "container:" + bf,
                "-v", f"{tmp}/oauth2-proxy.cfg:/config/oauth2-proxy.cfg:ro",
                "-e", "OAUTH2_PROXY_CLIENT_SECRET=runtime-test",
                "-e", "OAUTH2_PROXY_COOKIE_SECRET=MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTI=",
                "-e", "OAUTH2_PROXY_OIDC_ISSUER_URL=http://127.0.0.1:9000",
                image("deploy/bifrost/gateway.yaml", "dashboard-auth"), "--config=/config/oauth2-proxy.cfg")
            dashboard = port(bf, 4180)
            wait(lambda: http(dashboard, "/ping")[0] == 200, "OAuth2 Proxy config")
            status, _, headers = http(dashboard, "/")
            assert status == 302 and "/authorize" in headers.get("Location", "")
            assert "Secure" in headers.get("Set-Cookie", "")
            # Even management endpoints are gated by OAuth, not just the index page.
            assert http(dashboard, "/api/config")[0] == 302
            inside = json.loads(docker("exec", bf, "wget", "-q", "-O", "-",
                                        "http://127.0.0.1:8082/api/session/is-auth-enabled"))
            assert inside["has_valid_token"] is True and inside["setup_required"] is False, inside
            # The transparent credential really authenticates management calls.
            providers = json.loads(docker("exec", bf, "wget", "-q", "-O", "-",
                                           "http://127.0.0.1:8082/api/providers"))
            assert providers
            native = json.loads(docker("exec", bf, "wget", "-q", "-O", "-",
                                        "http://127.0.0.1:8080/api/session/is-auth-enabled"))
            assert native["is_auth_enabled"] is True and native["has_valid_token"] is False
            print("PASS dashboard requires OAuth; transparent shared admin auth works; no second login")
            docker("restart", proxy)
            # Docker may allocate a new ephemeral published port on restart.
            cp_port = port(proxy, 8317)
            wait(lambda: http(cp_port, "/v1/models", "runtime-upstream")[0] == 200, "CLIProxyAPI restart")
            assert int(docker("exec", pg, "psql", "-U", "app", "-d", "cliproxyapi", "-tAc",
                              "SELECT count(*) FROM config_store;")) == 1
            docker("restart", bf)
            # A K8s container restart retains the Pod network namespace. Docker's
            # anchor-container restart doesn't, so reconnect both test sidecars.
            docker("restart", nginx_container)
            docker("restart", auth)
            api = port(bf, 8081)
            wait(lambda: http(api, "/v1/models", "sk-bf-runtime-test")[0] == 200, "Bifrost restart")
            print("PASS PostgreSQL-backed restart")
    except Exception as error:
        if isinstance(error, subprocess.CalledProcessError):
            print(error.output.decode(errors="replace"))
        # Test credentials only, never production secrets. Keep diagnostics local.
        for container in CONTAINERS:
            try:
                print("--- " + container + " ---\n" + docker("logs", "--tail", "25", container))
                print(docker("inspect", "--format", "{{.State.Status}} {{.State.ExitCode}} {{json .NetworkSettings.Ports}}", container))
            except subprocess.CalledProcessError:
                pass
        raise
    finally:
        for container in reversed(CONTAINERS):
            subprocess.run(["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "rm", PREFIX], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
