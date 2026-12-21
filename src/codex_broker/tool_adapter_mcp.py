from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__


SUPPORTED_PROTOCOL_VERSIONS = frozenset(
    {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
    }
)
LATEST_PROTOCOL_VERSION = "2025-11-25"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def open_hosted_tool(req: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout)


class ToolAdapterServer:
    def __init__(self, config_path: Path) -> None:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        self.tools = {tool["name"]: tool for tool in payload.get("tools", [])}
        self.broker_context = payload.get("brokerContext") if isinstance(payload.get("brokerContext"), dict) else {}

    def run(self) -> None:
        for line in sys.stdin:
            if not line.strip():
                continue
            message = None
            try:
                message = json.loads(line)
                response = self.handle(message)
            except Exception:  # Keep transport errors free of secrets and host paths.
                request_id = message.get("id") if isinstance(message, dict) else None
                response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Adapter error"}}
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        # Only requests get a response. Echoing protocol errors back to
        # the peer can otherwise create an unbounded error exchange.
        if "id" not in message or "method" not in message:
            return None
        return {"jsonrpc": "2.0", **self._request(message)}

    def _request(self, message: dict[str, Any]) -> dict[str, Any]:
        method = message["method"]
        request_id = message["id"]
        if method == "ping":
            return {"id": request_id, "result": {}}
        if method == "initialize":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            requested_version = params.get("protocolVersion")
            protocol_version = (
                requested_version
                if isinstance(requested_version, str) and requested_version in SUPPORTED_PROTOCOL_VERSIONS
                else LATEST_PROTOCOL_VERSION
            )
            return {
                "id": request_id,
                "result": {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "codex-broker-tool-adapter", "version": __version__},
                },
            }
        if method == "tools/list":
            return {
                "id": request_id,
                "result": {
                    "tools": [
                        {
                            "name": tool["name"],
                            "description": tool.get("description", ""),
                            "inputSchema": tool.get("inputSchema") or {"type": "object"},
                            **({"annotations": {"readOnlyHint": True}} if tool.get("readOnlyHint") is True else {}),
                        }
                        for tool in self.tools.values()
                    ]
                },
            }
        if method == "tools/call":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            return {"id": request_id, "result": self.call_tool(params)}
        return {"id": request_id, "error": {"code": -32601, "message": f"Unsupported method: {method}"}}

    def call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        tool = self.tools.get(name)
        if not tool:
            return self.content(f"Unknown tool: {name}", is_error=True)
        payload = {
            "tool": name,
            "arguments": params.get("arguments") if isinstance(params.get("arguments"), dict) else {},
            "context": {
                "broker": self.broker_context,
                "tool": tool.get("context") if isinstance(tool.get("context"), dict) else {},
                "policy": {
                    "approvalPolicy": tool.get("approvalPolicy") or "never",
                    "scope": tool.get("scope") or "owner",
                    "networkPolicy": tool.get("networkPolicy") or {"mode": "host-allowlist"},
                },
            },
        }
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Codex-Broker-Tool": name,
        }
        declared_headers = tool.get("headers") if isinstance(tool.get("headers"), dict) else {}
        for key, value in declared_headers.items():
            text = str(value)
            if text.startswith("env:"):
                env_name = text.removeprefix("env:")
                env_value = os.environ.get(env_name)
                if env_value is None:
                    return self.content(f"Missing hosted tool header environment variable: {env_name}", is_error=True)
                text = env_value
            headers[str(key)] = text
        req = urllib.request.Request(
            str(tool["endpoint"]),
            data=data,
            method="POST",
            headers=headers,
        )
        try:
            with open_hosted_tool(req, float(tool.get("timeoutSeconds") or 30)) as response:
                max_bytes = int(tool.get("maxResponseBytes") or 1_048_576)
                raw_body = response.read(max_bytes + 1)
                if len(raw_body) > max_bytes:
                    return self.content(f"Hosted tool response exceeded {max_bytes} bytes.", is_error=True)
                body = raw_body.decode("utf-8", errors="replace")
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            max_bytes = int(tool.get("maxResponseBytes") or 1_048_576)
            try:
                raw_body = exc.read(max_bytes + 1)
            except OSError:
                raw_body = b""
            if len(raw_body) > max_bytes:
                return self.content(f"Hosted tool error response exceeded {max_bytes} bytes.", is_error=True)
            body = raw_body.decode("utf-8", errors="replace")
            return self.content(body or f"HTTP {exc.code}", is_error=True)
        except urllib.error.URLError as exc:
            return self.content(str(exc), is_error=True)
        if "application/json" in content_type:
            try:
                parsed = json.loads(body)
                direct_result = self.mcp_result(parsed)
                if direct_result is not None:
                    return direct_result
                body = json.dumps(parsed, ensure_ascii=False, indent=2)
            except json.JSONDecodeError:
                pass
        return self.content(body)

    @staticmethod
    def mcp_result(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("content"), list):
            return None
        result: dict[str, Any] = {"content": payload["content"]}
        if isinstance(payload.get("isError"), bool):
            result["isError"] = payload["isError"]
        if "structuredContent" in payload:
            result["structuredContent"] = payload["structuredContent"]
        if isinstance(payload.get("_meta"), dict):
            result["_meta"] = payload["_meta"]
        return result

    @staticmethod
    def content(text: str, *, is_error: bool = False) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": is_error}


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m codex_broker.tool_adapter_mcp <config.json>")
    ToolAdapterServer(Path(sys.argv[1])).run()


if __name__ == "__main__":
    main()
