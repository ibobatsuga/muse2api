"""MCP Server for IVO Gateway (muse2api Phase 5 — without TTS).

Exposes brand combos, async task tools, model registry, and thread inspection
to Claude orchestrator over stdio (default) or SSE.

Security (REQ-MCP-04, SEC-04):
* Refuses to start (fail-fast) if ``MUSE2API_API_KEY`` is not configured.
* Contains no hardcoded fallback keys, no ``muse_raw``, and no unversioned protocol.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

CONTENT_TYPE_JSON = "application/json"


def _load_required_keys(
    env: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Load ``(base_url, api_key, admin_key)`` or fail fast if API key is missing."""
    source = env if env is not None else os.environ
    base_url = source.get("MUSE2API_URL", "http://127.0.0.1:18610").rstrip("/")
    api_key = source.get("MUSE2API_API_KEY", "").strip()
    key_file = source.get("MUSE2API_KEY_FILE", "").strip()
    if not api_key and key_file:
        p = Path(key_file)
        if p.is_file():
            api_key = p.read_text(encoding="utf-8").strip()

    if not api_key:
        msg = (
            "FATAL [IVO Gateway MCP]: MUSE2API_API_KEY (or MUSE2API_KEY_FILE) is not set. "
            "Refusing to start with a predictable default key (REQ-MCP-04)."
        )
        sys.stderr.write(msg + "\n")
        raise SystemExit(msg)

    admin_key = source.get("MUSE2API_ADMIN_KEY", "").strip() or api_key
    return base_url, api_key, admin_key


# ---------------- Core Async Tool Implementations ----------------


async def call_muse_chat(
    prompt: str,
    system_prompt: str = "",
    model: str = "muse-chat",
    user: str = "claude-orchestrator",
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": CONTENT_TYPE_JSON}
    payload = {"model": model, "messages": messages, "stream": False, "user": user}

    async with httpx.AsyncClient(timeout=300.0, transport=transport) as client:
        try:
            resp = await client.post(f"{base_url}/v1/chat/completions", headers=headers, json=payload)
            if resp.status_code != 200:
                return f"Error ({resp.status_code}): {resp.text}"
            data = resp.json()
            return str(data["choices"][0]["message"]["content"])
        except Exception as exc:
            return f"Failed to connect to IVO Gateway at {base_url}: {exc}"


async def call_muse_generate_image(
    prompt: str,
    size: str = "16:9",
    model: str = "muse-image",
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": CONTENT_TYPE_JSON}
    payload = {"model": model, "prompt": prompt, "size": size, "response_format": "url"}

    async with httpx.AsyncClient(timeout=240.0, transport=transport) as client:
        try:
            resp = await client.post(f"{base_url}/v1/images/generations", headers=headers, json=payload)
            if resp.status_code != 200:
                return f"Error ({resp.status_code}): {resp.text}"
            data = resp.json()
            url = data["data"][0]["url"]
            return f"Image generated: {url}"
        except Exception as exc:
            return f"Image generation failed: {exc}"


async def call_muse_generate_video(
    prompt: str,
    duration: int = 5,
    size: str = "16:9",
    model: str = "muse-video",
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": CONTENT_TYPE_JSON}
    payload = {"model": model, "prompt": prompt, "duration": duration, "size": size}

    async with httpx.AsyncClient(timeout=300.0, transport=transport) as client:
        try:
            resp = await client.post(f"{base_url}/v1/videos", headers=headers, json=payload)
            if resp.status_code != 200:
                return f"Error ({resp.status_code}): {resp.text}"
            task = resp.json()
            task_id = task["id"]

            for _ in range(60):
                await asyncio.sleep(5)
                poll = await client.get(f"{base_url}/v1/videos/{task_id}", headers=headers)
                if poll.status_code == 200:
                    pdata = poll.json()
                    status = pdata.get("status")
                    if status == "succeeded":
                        return f"Video generated successfully: {(pdata.get('result') or {}).get('url')}"
                    if status in ("failed", "cancelled", "interrupted"):
                        return f"Video generation {status}: {pdata.get('error')}"

            return f"Video task {task_id} timed out polling."
        except Exception as exc:
            return f"Video generation failed: {exc}"


async def call_muse_gateway_status(
    *,
    base_url: str,
    api_key: str,
    admin_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    admin_headers = {"Authorization": f"Bearer {admin_key}"}
    api_headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        try:
            h_resp = await client.get(f"{base_url}/healthz")
            st_resp = await client.get(f"{base_url}/admin/status", headers=admin_headers)
            acc_resp = await client.get(f"{base_url}/admin/accounts", headers=admin_headers)
            cmb_resp = await client.get(f"{base_url}/admin/combos", headers=admin_headers)
            mod_resp = await client.get(f"{base_url}/v1/models", headers=api_headers)

            summary: dict[str, Any] = {
                "health": h_resp.json() if h_resp.status_code == 200 else h_resp.text,
                "status": st_resp.json() if st_resp.status_code == 200 else st_resp.text,
                "combos": (cmb_resp.json().get("data") if cmb_resp.status_code == 200 else []),
                "accounts": [
                    {
                        "id": a.get("id"),
                        "label": a.get("label"),
                        "status": a.get("status"),
                        "enabled": a.get("enabled"),
                        "vm_reachable": a.get("vm_reachable"),
                        "cap": a.get("cap"),
                        "busy": a.get("busy"),
                        "queued": a.get("queued"),
                    }
                    for a in (acc_resp.json().get("data", []) if acc_resp.status_code == 200 else [])
                ],
                "models": [
                    m.get("id")
                    for m in (mod_resp.json().get("data", []) if mod_resp.status_code == 200 else [])
                ],
            }
            return json.dumps(summary, ensure_ascii=False, indent=2)
        except Exception as exc:
            return f"Gateway unreachable at {base_url}: {exc}"


async def call_muse_import_cookies(
    hatch_sess: str,
    hatch_native_auth_device: str,
    hatch_gw: str = "",
    label: str = "primary",
    *,
    base_url: str,
    admin_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {admin_key}", "Content-Type": CONTENT_TYPE_JSON}
    cookies = {
        "hatch_sess": hatch_sess.strip(),
        "hatch_native_auth_device": hatch_native_auth_device.strip(),
    }
    if hatch_gw.strip():
        cookies["hatch_gw"] = hatch_gw.strip()

    payload = {"label": label, "cookies": cookies}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        try:
            resp = await client.post(f"{base_url}/admin/accounts", headers=headers, json=payload)
            if resp.status_code in (200, 201):
                return f"Successfully imported muse.ai account '{label}': {resp.text}"
            return f"Failed to import account ({resp.status_code}): {resp.text}"
        except Exception as exc:
            return f"Failed to connect to gateway: {exc}"


async def call_muse_get_task(
    task_id: str,
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.get(f"{base_url}/v1/tasks/{task_id}", headers=headers)
        return resp.text


async def call_muse_list_tasks(
    limit: int = 20,
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    safe_limit = max(1, min(100, int(limit)))
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.get(f"{base_url}/v1/tasks", params={"limit": safe_limit}, headers=headers)
        return resp.text


async def call_muse_cancel_task(
    task_id: str,
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.delete(f"{base_url}/v1/tasks/{task_id}", headers=headers)
        return resp.text


async def call_muse_list_models(
    *,
    base_url: str,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.get(f"{base_url}/v1/models", headers=headers)
        return resp.text


async def call_muse_threads(
    *,
    base_url: str,
    admin_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {admin_key}"}
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.get(f"{base_url}/admin/threads", headers=headers)
        return resp.text


async def call_muse_history(
    thread: str,
    limit: int = 20,
    *,
    base_url: str,
    admin_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    headers = {"Authorization": f"Bearer {admin_key}"}
    safe_limit = max(1, min(200, int(limit)))
    clean_id = thread.rstrip("/").split("/")[-1]
    async with httpx.AsyncClient(timeout=15.0, transport=transport) as client:
        resp = await client.get(
            f"{base_url}/admin/threads/{clean_id}/history",
            params={"limit": safe_limit},
            headers=headers,
        )
        return resp.text


def build_mcp_server(env: dict[str, str] | None = None) -> Any:
    """Create and configure the FastMCP server after verifying required API keys."""
    base_url, api_key, admin_key = _load_required_keys(env)

    try:
        from mcp.server.mcpserver import MCPServer  # type: ignore[import-not-found]
    except ImportError:
        from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[import-not-found]

    mcp = MCPServer(name="ivo-gateway")

    @mcp.tool()
    async def muse_chat(
        prompt: str,
        system_prompt: str = "",
        model: str = "muse-chat",
        user: str = "claude-orchestrator",
    ) -> str:
        """Send a chat prompt to an IVO brand combo (admin-dj, bikin-jingle, indovoiceover, print-pose) or muse model."""
        return await call_muse_chat(
            prompt, system_prompt, model, user, base_url=base_url, api_key=api_key,
        )

    @mcp.tool()
    async def muse_generate_image(prompt: str, size: str = "16:9", model: str = "muse-image") -> str:
        """Generate an image via IVO Gateway."""
        return await call_muse_generate_image(
            prompt, size, model, base_url=base_url, api_key=api_key,
        )

    @mcp.tool()
    async def muse_generate_video(
        prompt: str, duration: int = 5, size: str = "16:9", model: str = "muse-video",
    ) -> str:
        """Submit a video task and poll until completion."""
        return await call_muse_generate_video(
            prompt, duration, size, model, base_url=base_url, api_key=api_key,
        )

    @mcp.tool()
    async def muse_gateway_status() -> str:
        """Inspect health, combos, LaneTuner caps, and per-account VM reachability."""
        return await call_muse_gateway_status(
            base_url=base_url, api_key=api_key, admin_key=admin_key,
        )

    @mcp.tool()
    async def muse_import_cookies(
        hatch_sess: str,
        hatch_native_auth_device: str,
        hatch_gw: str = "",
        label: str = "primary",
    ) -> str:
        """Import muse.ai session cookies into the IVO Gateway account pool."""
        return await call_muse_import_cookies(
            hatch_sess, hatch_native_auth_device, hatch_gw, label,
            base_url=base_url, admin_key=admin_key,
        )

    @mcp.tool()
    async def muse_get_task(task_id: str) -> str:
        """Fetch status and result of a background task (GET /v1/tasks/{task_id})."""
        return await call_muse_get_task(task_id, base_url=base_url, api_key=api_key)

    @mcp.tool()
    async def muse_list_tasks(limit: int = 20) -> str:
        """List recent background tasks (GET /v1/tasks?limit=)."""
        return await call_muse_list_tasks(limit, base_url=base_url, api_key=api_key)

    @mcp.tool()
    async def muse_cancel_task(task_id: str) -> str:
        """Cancel a running or queued background task (DELETE /v1/tasks/{task_id})."""
        return await call_muse_cancel_task(task_id, base_url=base_url, api_key=api_key)

    @mcp.tool()
    async def muse_list_models() -> str:
        """List all available brand combos, models, and aliases (GET /v1/models)."""
        return await call_muse_list_models(base_url=base_url, api_key=api_key)

    @mcp.tool()
    async def muse_threads() -> str:
        """List active Muse threads/sessions across the 4 brand accounts (REQ-MCP-05)."""
        return await call_muse_threads(base_url=base_url, admin_key=admin_key)

    @mcp.tool()
    async def muse_history(thread: str, limit: int = 20) -> str:
        """Read recent message history of a Muse thread (REQ-MCP-05)."""
        return await call_muse_history(thread, limit, base_url=base_url, admin_key=admin_key)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="IVO Gateway MCP Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "sse"),
        default=os.environ.get("MUSE2API_MCP_TRANSPORT", "stdio"),
        help="MCP transport mode (default: stdio)",
    )
    args = parser.parse_args(argv)
    server = build_mcp_server()
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
