"""LAN-mode smoke check (docs/LAN.md): everything a colleague would do, but through this Mac's LAN name / IP instead of
localhost, plus what must NOT be reachable from the network. Run after `make lan-up`:

    uv run --project mcp-gateway python scripts/lan_smoke.py [--host <name>.local]

Leaves one disposable tenant behind: company `lan-smoke` (sample `acme` schema), suspended at the end; each run's key
is suspended too. Exit 1 on the first failed check. Prints no secrets."""

import argparse
import asyncio
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

ROOT = Path(__file__).resolve().parent.parent
CID = "lan-smoke"
# host ports that exist only on 127.0.0.1 (this stack + ~/dev/aws-local): must refuse connections on the LAN address
LOOPBACK_ONLY = {6379: "redis", 55432: "pg-sample", 58123: "clickhouse http", 59000: "clickhouse native", 57017: "mongo",
                 8000: "dynamodb", 9000: "minio", 9001: "minio console", 5566: "moto", 8002: "kms"}
failed = False


def check(ok: bool, what: str, detail: str = "") -> None:
    global failed
    print(f"{'PASS' if ok else 'FAIL'}  {what}" + (f"  ({detail})" if detail and not ok else ""))
    failed |= not ok


def secret(name: str) -> str:
    for line in (ROOT / "env/secrets/backend.env").read_text().splitlines():
        if line.startswith(f"{name}="):
            return line.split("=", 1)[1]
    sys.exit(f"{name} missing in env/secrets/backend.env (run make lan-init)")


def lan_ip() -> str:
    for iface in ("en0", "en1"):
        r = subprocess.run(["ipconfig", "getifaddr", iface], capture_output=True, text=True, check=False)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    sys.exit("no LAN IPv4 on en0/en1")


def wait_ready(base: str, timeout_s: float = 120) -> None:
    """Right after `make lan-up` / a reboot the containers start in any order: wait until nginx, backend and the MCP
    gateway all answer (backend 401 on a bad login, gateway 401 without a key)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if (httpx.post(f"{base}/api/v1/auth/login", json={"email": "x@example.com", "password": "x" * 12}, timeout=5).status_code == 401
                    and httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, timeout=5).status_code == 401):
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    sys.exit(f"stack not ready after {timeout_s:.0f}s")


async def mcp(url: str, key: str | None):
    async with Client(StreamableHttpTransport(url, headers={"Authorization": f"Bearer {key}"} if key else {})) as cl:
        tools = await cl.list_tools()
        pg = next(t.name for t in tools if t.name.endswith("__run_select"))
        r = await cl.call_tool(pg, {"sql": "select name from customers order by id"})
        return [t.name for t in tools], r.structured_content


def main() -> None:
    ap = argparse.ArgumentParser()
    name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, check=False).stdout.strip()
    ap.add_argument("--host", default=f"{name}.local")
    host = ap.parse_args().host
    ip = lan_ip()
    # Talk to the LAN IP (the path a colleague's packets take; on this Mac the own name resolves to 127.0.0.1 first) and
    # send the Bonjour name as Host, which is what the Vite host check and nginx see from a colleague using the name.
    base = f"http://{ip}:19000"
    hdr = {"Host": f"{host}:19000"}
    print(f"target: {base} (Host: {host})")
    wait_ready(base)
    mdns = subprocess.run(["dscacheutil", "-q", "host", "-a", "name", host], capture_output=True, text=True, check=False).stdout
    check(f"ip_address: {ip}" in mdns, f"{host} resolves to {ip} (mDNS)", mdns.strip()[:200])

    # ── reachability: health + console (Vite host check) by IP and by name ──
    for h in ({}, hdr):
        r = httpx.get(f"{base}/healthz", headers=h, timeout=5)
        check(r.status_code == 200, f"healthz (Host: {h.get('Host', ip)})", str(r.status_code))
        r = httpx.get(f"{base}/login", headers=h, timeout=10)
        check(r.status_code == 200 and '<div id="root">' in r.text, f"console (Host: {h.get('Host', ip)})", f"{r.status_code} {r.text[:80]!r}")
    api = f"{base}/api/v1"

    # ── the console is the static build: no dev-server source, config or HMR client on the network ──
    for path, marker in (("/vite.config.ts", "defineConfig"), ("/src/lib/api.ts", "VITE_API_BASE"), ("/@vite/client", "hmr"),
                         ("/e2e/conftest.py", "password")):
        r = httpx.get(f"{base}{path}", timeout=10)
        check(marker not in r.text, f"{path} not served from source", f"{r.status_code}")

    # ── the public dev credentials must not work ──
    r = httpx.post(f"{api}/auth/login", json={"email": "master@example.com", "password": "master-dev-password-123"}, timeout=10)
    check(r.status_code == 401, "dev master password rejected", str(r.status_code))

    # ── unauthenticated surfaces ──
    r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, timeout=10)
    check(r.status_code == 401, "/mcp without key -> 401", str(r.status_code))
    for path in ("/metrics", "/mcp-postgres/metrics", "/mcp-clickhouse/metrics", "/mcp-mongo/metrics", "/mcp-hacker/metrics"):
        r = httpx.get(f"{base}{path}", timeout=10)
        check(r.status_code == 401, f"{path} without token -> 401", str(r.status_code))
    r = httpx.get(f"{api}/companies", timeout=10)
    check(r.status_code in (401, 403), "admin API without login rejected", str(r.status_code))

    # ── loopback-only ports are closed on the LAN address ──
    for port, what in LOOPBACK_ONLY.items():
        with socket.socket() as s:
            s.settimeout(2)
            open_ = s.connect_ex((ip, port)) == 0
        check(not open_, f"{ip}:{port} ({what}) not reachable")

    # ── a colleague's path: member without password, server access, own key, MCP over the LAN name ──
    with httpx.Client(base_url=api, timeout=20) as c:
        r = c.post("/auth/login", json={"email": "master@example.com", "password": secret("MASTER_PASSWORD")})
        check(r.status_code == 200, "master login with env/secrets password", str(r.status_code))
        if r.status_code != 200:
            sys.exit(1)
        c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        pgs = c.get("/servers", params={"server_type": "postgres", "status": "active"}).json()["items"]
        pg = pgs[0] if pgs else c.post("/servers", json={"server_type": "postgres", "name": "sample-postgres"}).json()
        if c.post("/companies", json={"company_id": CID, "name": "LAN smoke"}).status_code == 409:
            c.patch(f"/companies/{CID}", json={"status": "active"})
        b = c.post(f"/companies/{CID}/bindings", json={"server_id": pg["server_id"], "tenant": {"mode": "schema", "schema_name": "acme"}})
        check(b.status_code in (201, 409), "binding lan-smoke -> sample postgres (acme)", b.text[:200])
        users = c.get(f"/companies/{CID}/users").json()["items"]
        u = users[0] if users else c.post(f"/companies/{CID}/users", json={"email": "lan-smoke@example.com", "name": "LAN smoke", "role": "member"}).json()
        check("user_id" in u, "member without password created", str(u)[:200])
        if u.get("status") != "active":
            c.patch(f"/companies/{CID}/users/{u['user_id']}", json={"status": "active"})
        a = c.post(f"/companies/{CID}/users/{u['user_id']}/access", json={"server_id": pg["server_id"], "permissions": ["read"], "allowed_tools": ["run_select", "list_tables"]})
        if a.status_code == 409:
            a = c.patch(f"/companies/{CID}/users/{u['user_id']}/access/{pg['server_id']}", json={"status": "active"})
        check(a.status_code in (200, 201), "server access (read: run_select, list_tables)", a.text[:200])
        k = c.post(f"/companies/{CID}/api-keys", json={"user_id": u["user_id"], "server_ids": [pg["server_id"]], "name": "lan-smoke"}).json()
        r = c.post("/auth/login", json={"email": "lan-smoke@example.com", "password": "x" * 12})
        check(r.status_code == 401, "member has no console login", str(r.status_code))
        try:
            names, rows = asyncio.run(mcp(f"{base}/mcp", k["raw_key"]))
            got = [x["name"] for x in rows["rows"]]
            check(got == ["Acme Alice", "Acme Bob"], f"MCP tools/list + run_select via {base}/mcp", f"{names} {got}")
        finally:
            c.patch(f"/companies/{CID}/api-keys/{k['key']['key_id']}", json={"status": "suspended"})
            c.patch(f"/companies/{CID}", json={"status": "suspended"})
        r = httpx.post(f"{base}/mcp", headers={"Authorization": f"Bearer {k['raw_key']}"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, timeout=10)
        check(r.status_code in (401, 403) or "unauthorized" in r.text, "suspended key rejected immediately", f"{r.status_code} {r.text[:120]}")
    print("\nRESULT:", "FAIL" if failed else "ALL PASS")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
