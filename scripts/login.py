#!/usr/bin/env python3
"""Admin-only provider login through loopback kubectl port-forwards.

Usage: KUBECONFIG=~/.kube/hgd1.yaml python3 scripts/login.py claude|codex
No provider password or token is printed, copied into Git, or passed via argv.
"""
import base64
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("claude", "codex"):
        raise SystemExit("Usage: python3 scripts/login.py claude|codex")
    provider = sys.argv[1]
    for port in (8317, 54545, 1455):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
    secret = json.loads(subprocess.check_output([
        "kubectl", "-n", "cliproxyapi", "get", "secret", "cliproxyapi-credentials", "-o", "json"]))
    key = base64.b64decode(secret["data"]["management-key"]).decode()
    forward = subprocess.Popen([
        "kubectl", "-n", "cliproxyapi", "port-forward", "deployment/cliproxyapi",
        "--address=127.0.0.1", "8317:8317", "54545:54545", "1455:1455"],
        stdout=subprocess.DEVNULL)
    try:
        def call(path):
            request = urllib.request.Request("http://127.0.0.1:8317/v0/management/" + path,
                                             headers={"Authorization": "Bearer " + key})
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.load(response)
        for _ in range(60):
            if forward.poll() is not None:
                raise SystemExit("kubectl port-forward exited; check cluster access.")
            try:
                call("auth-files")
                break
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                time.sleep(1)
        else:
            raise SystemExit("Timed out opening the local management API.")
        endpoint = "anthropic" if provider == "claude" else "codex"
        data = call(endpoint + "-auth-url?is_webui=true")
        if "url" not in data or "state" not in data:
            raise SystemExit("Provider did not return a login URL.")
        print("Opening the provider's login page. Use your SUBSCRIPTION account, not API billing.")
        print("If no browser opens, open this authorization URL locally:\n" + data["url"])
        webbrowser.open(data["url"])
        for _ in range(150):
            time.sleep(2)
            state = call("get-auth-status?" + urllib.parse.urlencode({"state": data["state"]}))
            if state.get("status") == "ok":
                print("Login complete. Credentials saved by CLIProxyAPI in PostgreSQL.")
                return
            if state.get("status") == "error":
                raise SystemExit("Login failed; inspect CLIProxyAPI's local management status.")
        raise SystemExit("Login timed out. No paid API fallback is configured.")
    finally:
        forward.terminate()
        try:
            forward.wait(timeout=10)
        except subprocess.TimeoutExpired:
            forward.kill()
            forward.wait()


if __name__ == "__main__":
    main()
