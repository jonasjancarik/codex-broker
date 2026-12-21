from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any


stdout_lock = threading.Lock()
response_condition = threading.Condition()
server_responses: dict[int, dict[str, Any]] = {}
next_thread = 1
next_turn = 1
injected_threads: set[str] = set()
thread_tools: dict[str, set[str]] = {}
thread_raw_events: dict[str, bool] = {}


def expected_params_match(env_name: str, params: dict[str, Any]) -> str | None:
    raw = os.environ.get(env_name)
    if not raw:
        return None
    expected = json.loads(raw)
    for key, value in expected.items():
        if params.get(key) != value:
            return f"{env_name} expected {key}={value!r}, got {params.get(key)!r}"
    return None


def send(message: dict[str, Any]) -> None:
    with stdout_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def request_server(method: str, request_id: int, params: dict[str, Any]) -> dict[str, Any]:
    send({"id": request_id, "method": method, "params": params})
    deadline = time.monotonic() + float(os.environ.get("FAKE_CODEX_SERVER_REQUEST_TIMEOUT", "5"))
    with response_condition:
        while request_id not in server_responses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"server request {method} timed out")
            response_condition.wait(timeout=remaining)
        return server_responses.pop(request_id)


def auth_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or ".codex").resolve()


def handle_login(args: list[str]) -> int:
    home = auth_home()
    home.mkdir(parents=True, exist_ok=True)
    auth_file = home / "auth.json"
    if args[:1] == ["status"]:
        if auth_file.exists():
            print("Logged in")
            return 0
        print("Not logged in", file=sys.stderr)
        return 1
    if "--with-api-key" in args:
        _ = sys.stdin.read()
        auth_file.write_text('{"OPENAI_API_KEY":"redacted"}', encoding="utf-8")
        print("Logged in with API key")
        return 0
    if "--device-auth" in args:
        line = "Open https://example.test/device and enter code ABCD-1234. This code expires in 15 minutes."
        if os.environ.get("FAKE_CODEX_DEVICE_AUTH_SECRET_OUTPUT") == "1":
            line += " access_token=secret-device-token"
        print(line)
        sys.stdout.flush()
        time.sleep(float(os.environ.get("FAKE_CODEX_DEVICE_AUTH_DELAY", "0.05")))
        auth_file.write_text('{"CHATGPT":"redacted"}', encoding="utf-8")
        print("Logged in")
        return 0
    return 0


def handle_logout() -> int:
    auth_file = auth_home() / "auth.json"
    if auth_file.exists():
        auth_file.unlink()
    print("Logged out")
    return 0


def handle_exec(args: list[str]) -> int:
    _ = args
    _ = sys.stdin.read()
    auth_file = auth_home() / "auth.json"
    if not auth_file.exists():
        print("Not logged in", file=sys.stderr)
        return 1
    if os.environ.get("FAKE_CODEX_AUTH_REFRESH_FAILURE") == "1":
        print(
            (
                "failed to refresh available models: unexpected status 401 Unauthorized: "
                "Your authentication token has been invalidated. Please try signing in again., "
                "auth error code: token_invalidated"
            ),
            file=sys.stderr,
        )
        print("refresh_token_invalidated", file=sys.stderr)
        return 1
    if os.environ.get("FAKE_CODEX_EXEC_FAILURE") == "1":
        print("Codex exec failed", file=sys.stderr)
        return 2
    print(json.dumps({"type": "thread.started", "thread_id": "probe_thread"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}))
    return 0


def request_dynamic_tools(thread_id: str, turn_id: str, request_base: int) -> None:
    """Emulate a model response that calls caller-defined tools, then wait for an interrupt."""
    calls = json.loads(os.environ["FAKE_CODEX_TOOL_CALLS_JSON"])
    raw = thread_raw_events.get(thread_id) and os.environ.get("FAKE_CODEX_OMIT_RAW_RESPONSE") != "1"
    preamble = os.environ.get("FAKE_CODEX_TOOL_PREAMBLE")
    if preamble:
        send({"method": "item/agentMessage/delta", "params": {"threadId": thread_id, "turnId": turn_id, "itemId": "msg1", "delta": preamble}})
        if raw:
            send({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {
                "id": "msg1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": preamble}],
            }}})
        send({"method": "item/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "msg1", "type": "agentMessage", "text": preamble}}})
    if raw:
        # Injected history is echoed without this turn id and must be ignored.
        send({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": "", "item": {
            "type": "function_call", "call_id": "call_history", "name": calls[0]["name"], "arguments": "{}",
        }}})
    code_mode = os.environ.get("FAKE_CODEX_CODE_MODE") == "1"
    if raw and code_mode:
        # Code-mode models call tools from one exec script instead of function calls.
        send({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {
            "type": "custom_tool_call", "call_id": "call_exec", "name": "exec", "input": "await tools.get_weather()",
        }}})
    elif raw:
        for call in calls:
            send({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {
                "type": "function_call", "call_id": call["id"], "name": call["name"], "arguments": call["arguments"],
            }}})
            if call is calls[0] and os.environ.get("FAKE_CODEX_RAW_CALLS_INTERLEAVED") == "1":
                send({"id": request_base + 3, "method": "item/tool/call", "params": {
                    "threadId": thread_id, "turnId": turn_id, "callId": call["id"],
                    "tool": call["name"], "arguments": json.loads(call["arguments"]),
                }})
                time.sleep(0.1)
    if os.environ.get("FAKE_CODEX_TOOL_CONTINUE") == "1":
        send({"method": "rawResponse/completed", "params": {"threadId": thread_id, "turnId": turn_id,
              "usage": {"totalTokens": 12, "inputTokens": 7, "cachedInputTokens": 2, "outputTokens": 5, "reasoningOutputTokens": 1}}})
        responses = []
        def run_call(index: int, call: dict[str, Any]) -> bool:
            reply = request_server("item/tool/call", request_base + 3 + index, {
                "threadId": thread_id, "turnId": turn_id, "callId": f"exec-{call['id']}" if code_mode else call["id"],
                "tool": call["name"], "arguments": json.loads(call["arguments"]),
            })
            result = reply.get("result", {})
            responses.append(result)
            return result.get("success") is True
        if os.environ.get("FAKE_CODEX_TOOL_PARALLEL") == "1":
            workers = [threading.Thread(target=run_call, args=(i, c)) for i, c in enumerate(calls)]
            for worker in workers: worker.start()
            for worker in workers: worker.join()
            if not all(r.get("success") is True for r in responses): return
        else:
            for i, call in enumerate(calls):
                if not run_call(i, call): return
        answer = json.dumps(responses)
        send({"method": "rawResponseItem/completed", "params": {"threadId": thread_id, "turnId": turn_id, "item": {
            "id": "final", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": answer}],
        }}})
        send({"method": "rawResponse/completed", "params": {"threadId": thread_id, "turnId": turn_id,
              "usage": {"totalTokens": 3, "inputTokens": 1, "outputTokens": 2}}})
        send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})
        return
    if os.environ.get("FAKE_CODEX_RAW_CALLS_INTERLEAVED") != "1":
        first = calls[0]
        send({"id": request_base + 3, "method": "item/tool/call", "params": {
            "threadId": thread_id, "turnId": turn_id, "callId": f"exec-{first['id']}" if code_mode else first["id"],
            "tool": first["name"], "arguments": json.loads(first["arguments"]),
        }})
    usage = {"totalTokens": 12, "inputTokens": 7, "cachedInputTokens": 2, "outputTokens": 5, "reasoningOutputTokens": 1}
    if raw:
        send({"method": "rawResponse/completed", "params": {
            "threadId": thread_id, "turnId": turn_id, "responseId": "resp_fake", "usage": usage,
        }})
    # Codex reports thread usage only after tool results, which never arrive here.


def complete_turn(thread_id: str, turn_id: str, input_items: list[Any] | None = None) -> None:
    delay = float(os.environ.get("FAKE_CODEX_TURN_DELAY", "0.01"))
    request_base = 9000 + int(turn_id.rsplit("_", 1)[-1]) * 10
    send({"method": "turn/started", "params": {"threadId": thread_id, "turn": {"id": turn_id}}})
    if os.environ.get("FAKE_CODEX_TOOL_CALLS_JSON") and thread_tools.get(thread_id) and input_items:
        request_dynamic_tools(thread_id, turn_id, request_base)
        return
    if os.environ.get("FAKE_CODEX_REQUEST_APPROVAL") == "1":
        request_server(
            "item/commandExecution/requestApproval",
            request_base,
            {"threadId": thread_id, "turnId": turn_id, "command": "printf test"},
        )
    if os.environ.get("FAKE_CODEX_REQUEST_USER_INPUT") == "1":
        request_server(
            "item/tool/requestUserInput",
            request_base + 1,
            {
                "threadId": thread_id,
                "turnId": turn_id,
                "itemId": "input_1",
                "questions": [{"id": "color", "question": "Color?"}],
                "autoResolutionMs": 5000,
            },
        )
    if os.environ.get("FAKE_CODEX_REQUEST_MCP_ELICITATION") == "1":
        request_server(
            "mcpServer/elicitation/request",
            request_base + 2,
            {"threadId": thread_id, "turnId": turn_id, "serverName": "host", "mode": "form", "message": "Continue?"},
        )
    response_text = os.environ.get("FAKE_CODEX_RESPONSE_TEXT", "hello")
    raw_splits = os.environ.get("FAKE_CODEX_RESPONSE_SPLITS_JSON")
    response_parts = json.loads(raw_splits) if raw_splits else [response_text]
    if not isinstance(response_parts, list) or not all(isinstance(part, str) for part in response_parts):
        raise ValueError("FAKE_CODEX_RESPONSE_SPLITS_JSON must contain a JSON string array")
    response_text = "".join(response_parts)
    for response_part in response_parts:
        send(
            {
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "itemId": "msg1",
                    "delta": response_part,
                },
            }
        )
    time.sleep(delay)
    if os.environ.get("FAKE_CODEX_OMIT_RAW_RESPONSE") != "1":
        send(
            {
                "method": "rawResponseItem/completed",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "item": {
                        "id": "msg1",
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": response_text}],
                    },
                },
            }
        )
    send(
        {
            "method": "item/completed",
            "params": {"threadId": thread_id, "turnId": turn_id, "item": {"id": "msg1", "type": "agentMessage", "text": response_text}},
        }
    )
    if os.environ.get("FAKE_CODEX_OMIT_TOKEN_USAGE") != "1":
        malformed = os.environ.get("FAKE_CODEX_MALFORMED_TOKEN_USAGE") == "1"
        last = (
            {"totalTokens": "bad"}
            if malformed
            else {
                "totalTokens": 12,
                "inputTokens": 7,
                "cachedInputTokens": 2,
                "outputTokens": 5,
                "reasoningOutputTokens": 1,
            }
        )
        send(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "tokenUsage": {
                        "total": last,
                        "last": last,
                        "modelContextWindow": 200000,
                    },
                },
            }
        )
    if os.environ.get("FAKE_CODEX_TURN_COMPLETED_ERROR"):
        error_text = os.environ["FAKE_CODEX_TURN_COMPLETED_ERROR"]
        try:
            error = json.loads(error_text)
        except ValueError:
            error = {"message": error_text}
        send(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": thread_id,
                    "turn": {
                        "id": turn_id,
                        "status": "failed",
                        "error": error,
                    },
                },
            }
        )
        return
    send({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}}})


def handle_app_server() -> int:
    global next_thread, next_turn
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if request_id is not None and ("result" in message or "error" in message):
            with response_condition:
                server_responses[int(request_id)] = message
                response_condition.notify_all()
            continue
        if method is None:
            continue
        if method == "initialized":
            continue
        if method == "initialize":
            send({"id": request_id, "result": {"serverInfo": {"name": "fake-codex"}}})
        elif method == "command/exec":
            command_value = params.get("command")
            if not isinstance(command_value, list) or not all(isinstance(arg, str) for arg in command_value):
                send({"id": request_id, "error": {"code": -32602, "message": "command must be an argv array"}})
                continue
            command = " ".join(command_value)
            if os.environ.get("FAKE_CODEX_PROBE_HANG") == "1":
                continue
            if os.environ.get("FAKE_CODEX_PROBE_START_FAILURE") == "1":
                send({"id": request_id, "error": {"message": "fake sandbox start failure"}})
            elif "sandbox-probe-read-only-write" in command:
                cwd = params.get("cwd")
                if os.environ.get("FAKE_CODEX_PROBE_READ_ONLY_WRITABLE") == "1" and cwd:
                    Path(str(cwd), ".sandbox-probe-read-only-write").write_text("bad", encoding="utf-8")
                    send({"id": request_id, "result": {"exitCode": 0}})
                else:
                    send({"id": request_id, "result": {"exitCode": 1}})
            elif "sandbox-probe-write" in command:
                cwd = params.get("cwd")
                if cwd:
                    Path(str(cwd), ".sandbox-probe-write").write_text("ok", encoding="utf-8")
                send({"id": request_id, "result": {"exitCode": 0}})
            elif "sandbox-probe-skill-v1" in command:
                send({"id": request_id, "result": {"exitCode": 1 if os.environ.get("FAKE_CODEX_PROBE_SKILL_UNREADABLE") == "1" else 0}})
            elif "sandbox-probe-skill-mutated" in command:
                source = Path(os.environ["FAKE_CODEX_PROBE_SKILL_SOURCE"])
                snapshot = Path(os.environ["FAKE_CODEX_PROBE_SKILL_SNAPSHOT"])
                if os.environ.get("FAKE_CODEX_PROBE_SNAPSHOT_CONTENT_CHANGED") == "1":
                    snapshot.chmod(0o644)
                    snapshot.write_text("changed", encoding="utf-8")
                if os.environ.get("FAKE_CODEX_PROBE_SNAPSHOT_MODE_CHANGED") == "1":
                    snapshot.chmod(0o644)
                if os.environ.get("FAKE_CODEX_PROBE_SKILL_CONTENT_CHANGED") == "1":
                    source.chmod(0o644)
                    source.write_text("changed", encoding="utf-8")
                if os.environ.get("FAKE_CODEX_PROBE_SKILL_MODE_CHANGED") == "1":
                    source.chmod(0o644)
                send(
                    {
                        "id": request_id,
                        "result": {
                            "exitCode": 0
                            if os.environ.get("FAKE_CODEX_PROBE_SKILL_SNAPSHOT_MUTABLE") == "1"
                            else 1
                        },
                    }
                )
            elif "sibling-job" in command:
                send({"id": request_id, "result": {"exitCode": 1 if os.environ.get("FAKE_CODEX_PROBE_SIBLING_READABLE") == "1" else 0}})
            elif "test ! -r" in command:
                send({"id": request_id, "result": {"exitCode": 1 if os.environ.get("FAKE_CODEX_PROBE_CANARY_READABLE") == "1" else 0}})
            else:
                send({"id": request_id, "result": {"exitCode": 0}})
        elif method == "model/list":
            models = [
                {
                    "id": "sol-preset",
                    "model": "gpt-5.6-sol",
                    "upgrade": None,
                    "upgradeInfo": None,
                    "availabilityNux": None,
                    "displayName": "GPT-5.6 Sol",
                    "description": "Fast coding model.",
                    "hidden": False,
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "low", "description": "Lower latency"},
                        {"reasoningEffort": "max", "description": "Maximum reasoning"},
                        {"reasoningEffort": "ultra", "description": "Maximum reasoning with delegation"},
                    ],
                    "defaultReasoningEffort": "medium",
                    "inputModalities": (
                        ["text"]
                        if os.environ.get("FAKE_CODEX_DISABLE_IMAGE_INPUT") == "1"
                        else ["text", "image"]
                    ),
                    "supportsPersonality": True,
                    "additionalSpeedTiers": ["fast"],
                    "serviceTiers": [
                        {"id": "fast", "name": "Fast", "description": "Lower-latency execution"},
                    ],
                    "defaultServiceTier": None,
                    "isDefault": True,
                },
                {
                    "id": "terra-preset",
                    "model": "gpt-5.6-terra",
                    "upgrade": None,
                    "upgradeInfo": None,
                    "availabilityNux": None,
                    "displayName": "GPT-5.6 Terra",
                    "description": "Hidden test model.",
                    "hidden": True,
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": "medium", "description": "Balanced reasoning"},
                    ],
                    "defaultReasoningEffort": "medium",
                    "inputModalities": (
                        ["text"]
                        if os.environ.get("FAKE_CODEX_DISABLE_IMAGE_INPUT") == "1"
                        else ["text", "image"]
                    ),
                    "supportsPersonality": False,
                    "additionalSpeedTiers": [],
                    "serviceTiers": [],
                    "defaultServiceTier": None,
                    "isDefault": False,
                },
            ]
            if not params.get("includeHidden"):
                models = [model for model in models if not model["hidden"]]
            offset = int(params.get("cursor") or 0)
            limit = int(params.get("limit") or 20)
            page = models[offset : offset + limit]
            next_cursor = str(offset + limit) if offset + limit < len(models) else None
            send({"id": request_id, "result": {"data": page, "nextCursor": next_cursor}})
        elif method == "account/usage/read":
            send(
                {
                    "id": request_id,
                    "result": {
                        "totalTokens": 1200,
                        "daily": [{"date": "2026-07-11", "tokens": 1200}],
                    },
                }
            )
        elif method == "account/rateLimits/read":
            send(
                {
                    "id": request_id,
                    "result": {
                        "primary": {"usedPercent": 25, "resetsAt": "2026-07-11T16:00:00Z"},
                        "resetCredits": 1,
                    },
                }
            )
        elif method == "account/rateLimitResetCredit/consume":
            send(
                {
                    "id": request_id,
                    "result": {
                        "consumed": True,
                        "idempotencyKey": params.get("idempotencyKey"),
                    },
                }
            )
        elif method == "thread/start":
            mismatch = expected_params_match("FAKE_CODEX_EXPECT_THREAD_PARAMS", params)
            if mismatch:
                send({"id": request_id, "error": {"code": -32602, "message": mismatch}})
                continue
            thread_id = f"thr_fake_{uuid.uuid4().hex}"
            ephemeral = params.get("ephemeral") is True
            if ephemeral:
                if not (params.get("isolatedDynamicTools") and params.get("dynamicTools") == []
                        and params.get("environments") == [] and params.get("approvalPolicy") == "never"
                        and params.get("baseInstructions") and params.get("developerInstructions")
                        and params.get("config", {}).get("web_search") == "disabled"
                        and params.get("config", {}).get("features.image_generation") is False
                        and params.get("config", {}).get("features.shell_tool") is False):
                    send({"id": request_id, "error": {"message": "missing isolation controls"}})
                    continue
                (Path(os.environ["HOME"]) / "synthetic-log").write_text("private runtime data")
            else:
                session = auth_home() / "synthetic-sessions" / thread_id
                session.parent.mkdir(exist_ok=True)
                session.write_text("synthetic session")
            next_thread += 1
            thread_tools[thread_id] = {str(tool.get("name")) for tool in params.get("dynamicTools") or []}
            thread_raw_events[thread_id] = params.get("experimentalRawEvents") is True
            permission_profile = params.get("permissions")
            send(
                {
                    "id": request_id,
                    "result": {
                        "thread": {"id": thread_id, "ephemeral": ephemeral, "path": None, "environments": []},
                        "isolatedDynamicTools": ephemeral and not os.getenv("FAKE_CODEX_IGNORE_ISOLATION"),
                        "sandbox": {"type": "readOnly", "networkAccess": False},
                        "activePermissionProfile": (None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else (
                            {
                                "id": permission_profile,
                                "extends": ":workspace" if permission_profile == "broker-workspace-write" else ":read-only",
                            }
                            if permission_profile
                            else None
                        )),
                        "instructionSources": None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else [],
                        "runtimeWorkspaceRoots": None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else params.get("runtimeWorkspaceRoots", []),
                    },
                }
            )
            send({"method": "thread/started", "params": {"thread": {"id": thread_id}}})
        elif method in ("thread/delete", "thread/read"):
            native = params["threadId"]
            if not native.startswith("thr_fake_") or not native.removeprefix("thr_fake_").isalnum():
                send({"id": request_id, "error": {"message": "invalid synthetic session"}})
                continue
            session = auth_home() / "synthetic-sessions" / native
            if not session.is_file():
                send({"id": request_id, "error": {"message": f"no rollout found for thread id {native}"}})
            elif method == "thread/delete":
                session.unlink()
                send({"id": request_id, "result": {}})
            else:
                send({"id": request_id, "result": {"thread": {"id": native}}})
        elif method == "thread/resume":
            mismatch = expected_params_match("FAKE_CODEX_EXPECT_THREAD_RESUME_PARAMS", params)
            if mismatch:
                send({"id": request_id, "error": {"code": -32602, "message": mismatch}})
                continue
            permission_profile = params.get("permissions")
            send(
                {
                    "id": request_id,
                    "result": {
                        "thread": {"id": params.get("threadId")},
                        "activePermissionProfile": (None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else (
                            {
                                "id": permission_profile,
                                "extends": ":workspace" if permission_profile == "broker-workspace-write" else ":read-only",
                            }
                            if permission_profile
                            else None
                        )),
                        "instructionSources": None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else [],
                        "runtimeWorkspaceRoots": None if os.environ.get("FAKE_CODEX_OMIT_SECURITY_PROVENANCE") == "1" else params.get("runtimeWorkspaceRoots", []),
                    },
                }
            )
            send({"method": "thread/resumed", "params": {"threadId": params.get("threadId"), "thread": {"id": params.get("threadId")}}})
        elif method == "thread/inject_items":
            thread_id = str(params.get("threadId"))
            mismatch = expected_params_match("FAKE_CODEX_EXPECT_INJECT_ITEMS", {"items": params.get("items")})
            if mismatch:
                send({"id": request_id, "error": {"code": -32602, "message": mismatch}})
                continue
            injected_threads.add(thread_id)
            send({"id": request_id, "result": {}})
        elif method == "turn/start":
            mismatch = expected_params_match("FAKE_CODEX_EXPECT_TURN_PARAMS", params)
            if mismatch:
                send({"id": request_id, "error": {"code": -32602, "message": mismatch}})
                continue
            forbidden = os.environ.get("FAKE_CODEX_FORBID_TURN_PARAMS")
            if forbidden:
                forbidden_keys = json.loads(forbidden)
                if not isinstance(forbidden_keys, list) or not all(isinstance(key, str) for key in forbidden_keys):
                    raise ValueError("FAKE_CODEX_FORBID_TURN_PARAMS must contain a JSON string array")
                present = [key for key in forbidden_keys if key in params]
                if present:
                    send(
                        {
                            "id": request_id,
                            "error": {
                                "code": -32602,
                                "message": f"FAKE_CODEX_FORBID_TURN_PARAMS found {present!r}",
                            },
                        }
                    )
                    continue
            if os.environ.get("FAKE_CODEX_HANG_ON_TURN_START_ONCE") == "1":
                marker = auth_home() / ".fake-hung-turn-start-once"
                if not marker.exists():
                    marker.write_text("hung", encoding="utf-8")
                    while True:
                        time.sleep(60)
            if os.environ.get("FAKE_CODEX_CRASH_ON_TURN_ONCE") == "1":
                marker = auth_home() / ".fake-crashed-once"
                if not marker.exists():
                    marker.write_text("crashed", encoding="utf-8")
                    os._exit(42)
            if os.environ.get("FAKE_CODEX_CRASH_ON_TURN") == "1":
                os._exit(42)
            turn_id = f"turn_fake_{next_turn}"
            next_turn += 1
            thread_id = str(params.get("threadId"))
            if os.environ.get("FAKE_CODEX_REQUIRE_INJECT_BEFORE_TURN") == "1" and thread_id not in injected_threads:
                send({"id": request_id, "error": {"code": -32602, "message": "history was not injected before turn/start"}})
                continue
            send({"id": request_id, "result": {"turn": {"id": turn_id}}})
            if os.environ.get("FAKE_CODEX_AUTH_REFRESH_FAILURE") == "1":
                send(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": thread_id,
                            "turn": {
                                "id": turn_id,
                                "status": "failed",
                                "error": {
                                    "message": (
                                        "Your access token could not be refreshed because your refresh token was "
                                        "already used. Please log out and sign in again."
                                    )
                                },
                            },
                        },
                    }
                )
                continue
            threading.Thread(
                target=complete_turn,
                args=(thread_id, turn_id, params.get("input")),
                daemon=True,
            ).start()
        elif method == "turn/steer":
            if not isinstance(params.get("expectedTurnId"), str):
                send({"id": request_id, "error": {"code": -32600, "message": "Invalid request: missing field `expectedTurnId`"}})
            else:
                send({"id": request_id, "result": {"turnId": params["expectedTurnId"]}})
        elif method == "turn/interrupt":
            send({"id": request_id, "result": {"accepted": True}})
            send({"method": "turn/interrupted", "params": {"threadId": params.get("threadId"), "turnId": params.get("turnId")}})
        else:
            send({"id": request_id, "error": {"code": -32601, "message": f"unknown method {method}"}})
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--version" in args:
        print(os.environ.get("FAKE_CODEX_VERSION", "fake-codex 0.1"))
        return 0
    if args[:1] == ["login"]:
        return handle_login(args[1:])
    if args[:1] == ["logout"]:
        return handle_logout()
    if "exec" in args:
        return handle_exec(args)
    if "app-server" in args:
        return handle_app_server()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
