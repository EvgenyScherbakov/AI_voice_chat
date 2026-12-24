"""Smoke test against a running stand.

Usage:
  python backend/scripts/smoke_test.py --base-url http://localhost:8080 --username demo --password demo123

Checks: /api/health -> /api/auth/login -> /api/auth/me -> /api/chat (SSE + поиск) -> /api/auth/logout
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List

import httpx


def chat_sse(client: httpx.Client, base: str, question: str, timeout: float) -> Dict[str, Any]:
    payload = {"messages": [{"role": "user", "content": question}]}
    result: Dict[str, Any] = {
        "delta": False,
        "done": False,
        "error": None,
        "states": [],
        "sources": None,
        "text": "",
    }
    with client.stream(
        "POST",
        f"{base}/api/chat",
        json=payload,
        headers={"Accept": "text/event-stream"},
        timeout=timeout,
    ) as resp:
        if resp.status_code != 200:
            body = resp.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"{resp.status_code} {body}")
        event_name = None
        for line in resp.iter_lines():
            if not line:
                continue
            if line.startswith("event:"):
                event_name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                try:
                    evt_data = json.loads(line[len("data:"):].strip())
                except Exception:
                    evt_data = {}
                if event_name == "delta" and evt_data.get("text"):
                    result["delta"] = True
                    result["text"] += evt_data["text"]
                elif event_name == "status" and evt_data.get("state"):
                    result["states"].append(evt_data["state"])
                elif event_name == "sources":
                    result["sources"] = evt_data.get("items") or []
                elif event_name == "done":
                    result["done"] = True
                    break
                elif event_name == "error":
                    result["error"] = evt_data.get("message")
                    break
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8080")
    parser.add_argument("--username", default="demo")
    parser.add_argument("--password", default="demo123")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    client = httpx.Client(timeout=args.timeout, follow_redirects=True)

    def ok(name: str):
        print(f"[OK] {name}")

    def fail(name: str, msg: str):
        print(f"[FAIL] {name}: {msg}")
        return 1

    # 1. health
    r = client.get(f"{base}/api/health")
    if r.status_code != 200 or r.json().get("status") != "ok":
        return fail("health", f"{r.status_code} {r.text}")
    ok("GET /api/health")

    # 2. login wrong password
    r = client.post(f"{base}/api/auth/login", json={"username": args.username, "password": "wrong-password"})
    if r.status_code != 401:
        return fail("login wrong password", f"expected 401, got {r.status_code} {r.text}")
    ok("POST /api/auth/login (wrong password -> 401)")

    # 3. login
    r = client.post(f"{base}/api/auth/login", json={"username": args.username, "password": args.password})
    if r.status_code != 200:
        return fail("login", f"{r.status_code} {r.text}")
    data = r.json()
    if not data.get("ok"):
        return fail("login", f"unexpected body: {data}")
    ok("POST /api/auth/login")

    # 4. me
    r = client.get(f"{base}/api/auth/me")
    if r.status_code != 200 or not r.json().get("username"):
        return fail("me", f"{r.status_code} {r.text}")
    ok(f"GET /api/auth/me (user={r.json().get('username')})")

    # 5. chat (SSE, базовый вопрос из БЗ)
    try:
        base_res = chat_sse(client, base, "Как найти свой избирательный участок?", args.timeout)
    except Exception as e:
        return fail("chat", str(e))
    if base_res["error"]:
        return fail("chat", f"error event: {base_res['error']}")
    if not base_res["delta"] or not base_res["done"]:
        return fail("chat", "no delta/done events received")
    ok("POST /api/chat (SSE delta+done)")

    # 6. chat + веб-поиск
    search_enabled = os.environ.get("SEARCH_ENABLED", "true").strip().lower() not in ("0", "false", "no")
    if search_enabled:
        try:
            res = chat_sse(client, base, "Какие последние новости ЦИК России?", args.timeout)
        except Exception as e:
            return fail("chat search", str(e))
        if res["error"]:
            return fail("chat search", f"error event: {res['error']}")
        if not res["delta"] or not res["done"]:
            return fail("chat search", "no delta/done events received")
        if res["sources"] is None:
            return fail("chat search", "no sources event received")
        urls = [s.get("url") for s in res["sources"] if isinstance(s, dict) and s.get("url")]
        ok(f"POST /api/chat (поиск: sources={len(urls)}, states={res['states']})")
        for u in urls[:5]:
            print(f"       source: {u}")

    # 7. logout
    r = client.post(f"{base}/api/auth/logout")
    if r.status_code != 200:
        return fail("logout", f"{r.status_code} {r.text}")
    ok("POST /api/auth/logout")

    # 8. me after logout
    r = client.get(f"{base}/api/auth/me")
    if r.status_code != 401:
        return fail("me after logout", f"expected 401, got {r.status_code}")
    ok("GET /api/auth/me after logout -> 401")

    print("\nAll smoke checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
