from __future__ import annotations

import hashlib
import json
import os
import threading
import re
import time
from collections import deque
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .app_server import AppServerClient, AppServerError, AppServerPool
from .auth import AuthManager
from .bundles import BundleError, BundleRegistry, ResolvedBundle
from .config import BrokerConfig
from .deletion import ThreadDeletion
from .ephemeral import EphemeralRuns
from .fair_executor import FairExecutor
from .events import normalize_app_server_event, normalize_token_usage
from .openai_protocol import TOOL_CALL_EVENT
from .runtime_errors import (
    CODEX_AUTH_REQUIRES_ADMIN,
    SANDBOX_UNAVAILABLE,
    SANDBOX_UNAVAILABLE_PUBLIC_MESSAGE,
    RuntimeErrorInfo,
    classify_app_server_error,
    classify_runtime_exception,
    classify_runtime_error,
)
from .sandbox_probe import SandboxProbe
from .scheduler_errors import ActiveTurnError, ConflictError, DigestMismatch, NotFoundError
from . import scheduler_config, scheduler_interactions, scheduler_threads
from .scheduler_continuations import Continuations
from .state import StateStore
from .security import SecretSanitizer, StreamingSecretSanitizer
from .util import json_dumps, json_log, utc_now


def metric_key(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", value).strip("_").lower()


def optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


TEXT_DELTA_EVENT_TYPES = {
    "message.delta",
    "reasoning.summary.delta",
    "plan.delta",
    "tool.output.delta",
}


@dataclass
class ThreadGate:
    binding_lock: threading.RLock = field(default_factory=threading.RLock)
    active_context: "BrokerTurnContext | None" = None
    running: bool = False
    queue: deque["QueuedTurn"] | None = None

    def pending(self) -> deque["QueuedTurn"]:
        if self.queue is None:
            self.queue = deque()
        return self.queue
@dataclass(frozen=True)
class QueuedTurn:
    owner_hash: str
    thread_id: str
    turn_id: str
    body: dict[str, Any]
    danger_full_access_authorized: bool = False


@dataclass(frozen=True)
class OpenAICompatTurn:
    metadata: dict[str, Any]
    history_items: tuple[dict[str, Any], ...] = ()
    dynamic_tools: tuple[dict[str, Any], ...] = ()
    isolate_builtin_tools: bool = False
    continuation_key: str | None = None
    full_history: tuple[dict[str, Any], ...] = ()
    resume_context: Any = None
    tool_outputs: tuple[dict[str, Any], ...] = ()


# A returned tool call carries the usage of the model response that made it.
TOOL_STOP_USAGE_WAIT_SECONDS = 3.0
TOOL_STOP_INTERRUPT_WAIT_SECONDS = 5.0


class BrokerTurnContext:
    def __init__(
        self,
        *,
        state: StateStore,
        owner_hash: str,
        auth_principal_hash: str,
        thread_id: str,
        turn_id: str,
        codex_thread_id: str | None,
        product_correlation_id: str | None,
        debug_raw_events: bool,
        sanitizer: SecretSanitizer | None = None,
        dynamic_tool_names: frozenset[str] = frozenset(),
    ) -> None:
        self.state = state
        self.owner_hash = owner_hash
        self.auth_principal_hash = auth_principal_hash
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.codex_thread_id = codex_thread_id
        self.product_correlation_id = product_correlation_id
        self.codex_turn_id: str | None = None
        self.client: AppServerClient | None = None
        self.completed_event = threading.Event()
        self.final_reply: str | None = None
        self.final_status: str | None = None
        self.error_text: str | None = None
        self.error_code: str | None = None
        self.public_message: str | None = None
        self.admin_message: str | None = None
        self.debug_raw_events = debug_raw_events
        self.sanitizer = sanitizer or state.sanitizer
        self.streaming_sanitizer = StreamingSecretSanitizer(self.sanitizer)
        self.terminal_event_type: str | None = None
        self.terminal_payload: dict[str, Any] | None = None
        self.terminal_raw_method: str | None = None
        self.terminal_raw_params: dict[str, Any] | None = None
        self.terminal_ambiguous = False
        self.internal_stop = False
        self.interrupt_sent = False
        self.interrupt_confirmed = False
        self._stream_metadata: dict[
            tuple[str, str], tuple[str, dict[str, Any], str, dict[str, Any], bool]
        ] = {}
        self._lock = threading.RLock()
        # Caller-defined (OpenAI-compatible) tools are answered by the caller in a
        # later HTTP request, so the turn stops once the model asks for them.
        self.dynamic_tool_names = dynamic_tool_names
        self.tool_calls: list[dict[str, str]] = []
        self.pending_tool_requests: list[Any] = []
        self.tool_stop = False
        self.response_in_progress = False
        self.responses_completed = 0
        self.responses_completed_at_tool_stop = 0
        self.last_response_usage: dict[str, Any] | None = None
        self.response_event = threading.Event()
        self.codex_turn_done = threading.Event()
        self.retained = False
        self.allow_continuation = False
        self.retention_started = time.monotonic()
        self.auth_profile = ""
        self.auth_profile_instance = ""
        self.auth_profile_fingerprint: str | None = None
        self.handoff_sealed = False
        self.published_call_ids: set[str] = set()
        self.dynamic_requests: dict[str, Any] = {}
        self.reply_outputs: dict[str, str] = {}
        self.last_tool_request_at = 0.0
        self.segment_usage: dict[str, int] = {}
        self.segment_index = 0
        self.segment_generations = 0


    def register_thread(self, codex_thread_id: str) -> None:
        with self._lock:
            self.codex_thread_id = codex_thread_id
            self.state.set_codex_thread_id(self.owner_hash, self.thread_id, codex_thread_id)

    def register_turn(self, codex_turn_id: str) -> None:
        with self._lock:
            self.codex_turn_id = codex_turn_id
            self.state.update_turn(self.owner_hash, self.thread_id, self.turn_id, codex_turn_id=codex_turn_id)

    def handle_notification(self, method: str, params: dict[str, Any], *, ambiguous: bool) -> None:
        with self._lock:
            self._handle_notification_locked(method, params, ambiguous=ambiguous)

    def _handle_notification_locked(self, method: str, params: dict[str, Any], *, ambiguous: bool) -> None:
        if method in {"turn/completed", "turn/interrupted"}:
            if ambiguous:
                return
            self.codex_turn_done.set()
        if self.completed_event.is_set() and not self.tool_stop:
            return
        # Do not let an unattributed prefix enter a later, attributed
        # sanitizer flush for an item with the same ID.
        if ambiguous and method in {"item/agentMessage/delta", "rawResponseItem/completed", "rawResponse/completed"}:
            return
        if method == "rawResponseItem/completed" and params.get("turnId") != self.codex_turn_id:
            # Raw items also echo injected history; only this turn's model output counts.
            return
        with self._lock:
            if method == "rawResponse/completed":
                # Ends one model response; its usage is what a returned tool call cost.
                usage = params.get("usage")
                self.last_response_usage = usage if isinstance(usage, dict) else None
                if self.allow_continuation:
                    self.segment_generations += 1
                if self.allow_continuation and isinstance(usage, dict):
                    for key in ("totalTokens", "inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens"):
                        self.segment_usage[key] = self.segment_usage.get(key, 0) + int(usage.get(key) or 0)
                self.response_in_progress = False
                self.responses_completed += 1
                self.response_event.set()
                if self.tool_calls and not self.tool_stop:
                    self._stop_for_tool_calls(response_completed=True)
                return
            if self.allow_continuation and (self.responses_completed or self.segment_index) and method == "thread/tokenUsage/updated":
                # Upstream totals span several HTTP responses; use raw per-response usage.
                return
            if self.tool_stop:
                return
            if method == "rawResponseItem/completed":
                self.response_in_progress = True
                self._collect_tool_call(params.get("item"))
        event_type, payload = self._normalize(method, params)
        error_info: RuntimeErrorInfo | None = None
        if event_type == "message.completed" and not ambiguous:
            item = payload.get("item")
            if (isinstance(item, dict) and item.get("type") == "agentMessage"
                    and item.get("phase") in (None, "final_answer") and isinstance(item.get("text"), str)):
                self.final_reply = item["text"]
        if method == "turn/interrupted" or (
            method == "turn/completed" and isinstance(params.get("turn"), dict)
            and params["turn"].get("status") == "interrupted"
        ):
            with self._lock:
                if not ambiguous and not self.internal_stop and not self.completed_event.is_set():
                    self.interrupt_confirmed = True
                    self.finish("interrupted", "Turn interrupted.", "turn.interrupted")
            return
        if method == "turn/completed":
            if self.completed_event.is_set():
                return
            self._flush_stream_turn()
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            status = str(turn.get("status") or "completed")
            error = turn.get("error")
            self.final_status = "completed" if status == "completed" else "failed"
            error_info = classify_app_server_error(error)
            self._set_error_info(error_info)
            if error_info:
                payload = payload | error_info.public_payload()
            self.terminal_event_type = event_type
            self.terminal_payload = payload
            self.terminal_raw_method = method if self.debug_raw_events else None
            self.terminal_raw_params = self.sanitizer.redact(params) if self.debug_raw_events else None
            self.terminal_ambiguous = ambiguous
            self.completed_event.set()
        else:
            item_id = self._completed_item_id(payload)
            if item_id:
                self._flush_stream_item(item_id)
            if event_type in TEXT_DELTA_EVENT_TYPES and isinstance(payload.get("delta"), str):
                self._append_stream_delta(event_type, payload, method, params, ambiguous=ambiguous)
            else:
                self._append_event(event_type, payload, method, params, ambiguous=ambiguous)
        if event_type in {"approval.requested", "approval.resolved"}:
            self.state.append_audit(
                self.owner_hash,
                event_type,
                payload,
                auth_principal_hash=self.auth_principal_hash,
                thread_id=self.thread_id,
                turn_id=self.turn_id,
            )

    def _collect_tool_call(self, item: Any, *, arguments: Any = None) -> None:
        if not isinstance(item, dict) or item.get("type") != "function_call" or item.get("namespace"):
            return
        call_id, name = item.get("call_id"), item.get("name")
        if not isinstance(call_id, str) or not call_id or name not in self.dynamic_tool_names:
            return
        if any(call["callId"] == call_id for call in self.tool_calls):
            return
        raw_arguments = item.get("arguments") if arguments is None else arguments
        if not isinstance(raw_arguments, str):
            raw_arguments = json_dumps(raw_arguments if raw_arguments is not None else {})
        self.tool_calls.append({"callId": call_id, "name": str(name), "arguments": raw_arguments})

    def _stop_for_tool_calls(self, *, response_completed: bool) -> None:
        self._flush_stream_turn()
        self.tool_stop = True
        # Wait for the end of the model response only while one is still streaming.
        finished = response_completed or not self.response_in_progress
        self.responses_completed_at_tool_stop = self.responses_completed - (1 if finished else 0)
        self.final_status = "completed"
        self._set_error_info(None)
        self.terminal_event_type = "turn.completed"
        self.terminal_payload = {"finishReason": "tool_calls"}
        self.completed_event.set()

    def handle_dynamic_tool_request(self, message_id: Any, params: dict[str, Any]) -> bool:
        """Hold Codex's item/tool/call until the caller's next request; False if not ours."""
        with self._lock:
            if params.get("namespace") or params.get("tool") not in self.dynamic_tool_names:
                return False
            call_id = params.get("callId")
            if not isinstance(call_id, str) or not call_id or self.client is None:
                return False
            if call_id in self.reply_outputs:
                output = self.reply_outputs.pop(call_id)
                self.client.send({"id": message_id, "result": {"contentItems": [{"type": "inputText", "text": output}], "success": True}})
                return True
            self.pending_tool_requests.append(message_id)
            self.dynamic_requests[call_id] = message_id
            self.last_tool_request_at = time.monotonic()
            if not self.handoff_sealed or self.allow_continuation:
                already_collected = any(call["callId"] == call_id for call in self.tool_calls)
                self._collect_tool_call(
                    {"type": "function_call", "call_id": call_id, "name": params.get("tool")},
                    arguments=params.get("arguments"),
                )
                # A known raw function call must wait for rawResponse/completed,
                # otherwise later raw calls in the same response would be lost.
                if not already_collected and self.tool_calls and not self.tool_stop:
                    self._stop_for_tool_calls(response_completed=False)
            return True

    def record_tool_requested(self, method: str, params: dict[str, Any], *, ambiguous: bool) -> None:
        self._append_event("tool.requested", {"method": method, "params": params}, method, params, ambiguous=ambiguous)

    def _append_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        method: str,
        params: dict[str, Any],
        *,
        ambiguous: bool,
    ) -> None:
        raw_method = method if self.debug_raw_events else None
        raw_params = self.sanitizer.redact(params) if self.debug_raw_events else None
        self.state.append_event(
            self.owner_hash,
            self.thread_id,
            self.turn_id,
            event_type,
            payload,
            product_correlation_id=self.product_correlation_id,
            codex_thread_id=self.codex_thread_id,
            codex_turn_id=self.codex_turn_id,
            raw_method=raw_method,
            raw_params=raw_params,
            ambiguous=ambiguous,
        )

    def _append_stream_delta(
        self,
        event_type: str,
        payload: dict[str, Any],
        method: str,
        params: dict[str, Any],
        *,
        ambiguous: bool,
    ) -> None:
        item_id = str(payload.get("itemId") or "")
        stream_type = self._stream_type(event_type, payload)
        metadata = {key: value for key, value in payload.items() if key != "delta"}
        emitted = self.streaming_sanitizer.sanitize_delta(
            self.turn_id,
            item_id,
            stream_type,
            str(payload["delta"]),
        )
        if self.sanitizer.mode != "raw":
            self._stream_metadata[(item_id, stream_type)] = (
                event_type,
                metadata,
                method,
                dict(params),
                ambiguous,
            )
        if emitted:
            self._append_event(
                event_type,
                {**metadata, "delta": emitted},
                method,
                params,
                ambiguous=ambiguous,
            )

    def _flush_stream_item(self, item_id: str) -> None:
        for stream_type, text in self.streaming_sanitizer.flush_item(self.turn_id, item_id).items():
            self._append_flushed_delta(item_id, stream_type, text)

    def _flush_stream_turn(self) -> None:
        for (item_id, stream_type), text in self.streaming_sanitizer.flush_turn(self.turn_id).items():
            self._append_flushed_delta(item_id, stream_type, text)

    def _append_flushed_delta(self, item_id: str, stream_type: str, text: str) -> None:
        metadata = self._stream_metadata.pop((item_id, stream_type), None)
        if not metadata or not text:
            return
        event_type, payload, method, params, ambiguous = metadata
        self._append_event(
            event_type,
            {**payload, "delta": text},
            method,
            params,
            ambiguous=ambiguous,
        )

    @staticmethod
    def _stream_type(event_type: str, payload: dict[str, Any]) -> str:
        summary_id = payload.get("summaryId")
        return f"{event_type}:{summary_id}" if isinstance(summary_id, str) and summary_id else event_type

    @staticmethod
    def _completed_item_id(payload: dict[str, Any]) -> str | None:
        item = payload.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return None
        return str(item["id"])

    def finish(self, status: str, message: str, event_type: str | None = None) -> None:
        with self._lock:
            if self.completed_event.is_set():
                return
            self._flush_stream_turn()
            error_info = classify_runtime_error(message)
            self.final_status = status
            self._set_error_info(error_info)
            self.terminal_event_type = event_type or ("turn.failed" if status != "interrupted" else "turn.interrupted")
            self.terminal_payload = error_info.public_payload()
            self.completed_event.set()

    def fail(self, message: str) -> None:
        self.finish("failed", message, "turn.failed")

    def _normalize(self, method: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        return normalize_app_server_event(
            method,
            params,
            codex_thread_id=self.codex_thread_id,
            codex_turn_id=self.codex_turn_id,
        )

    def _set_error_info(self, error_info: RuntimeErrorInfo | None) -> None:
        if not error_info:
            self.error_text = None
            self.error_code = None
            self.public_message = None
            self.admin_message = None
            return
        self.error_text = self.sanitizer.redact_text(error_info.public_message)
        self.error_code = error_info.code
        self.public_message = self.error_text
        self.admin_message = error_info.admin_message


def _send_steer(active: BrokerTurnContext, input_items: list[dict[str, Any]]) -> None:
    if not active.client or not active.codex_thread_id or not active.codex_turn_id:
        raise ConflictError("Active turn is not steerable yet.")
    active.client.request("turn/steer", {
        "threadId": active.codex_thread_id,
        "expectedTurnId": active.codex_turn_id,
        "input": scheduler_config.codex_image_items(input_items),
    })


class TurnScheduler:
    def __init__(
        self,
        *,
        config: BrokerConfig,
        state: StateStore,
        auth: AuthManager,
        bundles: BundleRegistry,
        pool: AppServerPool,
        sanitizer: SecretSanitizer | None = None,
        sandbox_probe: SandboxProbe | None = None,
    ) -> None:
        self.config = config
        self.state = state
        self.auth = auth
        self.bundles = bundles
        self.pool = pool
        self.sanitizer = sanitizer or state.sanitizer
        self.sandbox_probe = sandbox_probe
        self._gates: dict[tuple[str, str], ThreadGate] = {}
        self._gates_lock = threading.RLock()
        self._shutdown = threading.Event()
        self._shutdown_mode = "interrupt"
        worker_limit = config.max_active_turns if config.max_active_turns > 0 else min(32, config.max_queued_turns)
        self._worker_limit = worker_limit
        self._outstanding_turns = 0
        self._executor = FairExecutor(worker_limit, config.max_active_turns_per_owner)
        self._workers: set[Future[None]] = set()
        self._future_work: dict[Future[None], QueuedTurn] = {}
        self._workers_lock = threading.RLock()
        self._metrics_lock = threading.Lock()
        self.continuations = Continuations(self)
        self.deletions = ThreadDeletion(self)
        self.ephemeral = EphemeralRuns(self)
        self._metrics = {
            "active_turns": 0,
            "queued_turns": 0,
            "turns_started": 0,
            "turns_completed": 0,
            "turns_failed": 0,
            "turns_interrupted": 0,
            "turns_recovered": 0,
            "raw_events_pruned": 0,
            "turns_rejected_sandbox_unavailable": 0,
        }

    def bundle_readiness(self, owner_id: str, bundle_id: str, profile: str = "default") -> dict[str, Any]:
        self.auth.resolve_scope(owner_id)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", bundle_id):
            raise ValueError("Invalid bundle id.")
        checks = dict.fromkeys(("configProfile", "manifest", "resources", "requiredEnvironment", "sandbox"), "unchecked")
        result = {"bundleId": bundle_id, "ready": False, "checks": checks, "connectivity": "untested"}
        stage = "configProfile"
        try:
            if not self.config.config_profiles and profile != "default":
                raise ValueError("Unknown configuration profile.")
            config = self._config_profile_config(profile)
            self._validate_config_profile_bundle(config, bundle_id)
            checks[stage] = "ok"
            stage = "manifest"
            bundle = self.bundles.resolve(bundle_id, record=False, mounted_only=True)
            if not bundle:
                raise BundleError("Bundle unavailable.")
            checks[stage] = "ok"
            stage = "resources"
            for path in bundle.allowed_paths:
                self._validate_config_profile_cwd(path, config)
                if not path.exists():
                    raise BundleError("Path unavailable.")
            result["digest"] = self.bundles.inspect_digest(bundle)
            result["version"] = bundle.version if re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", bundle.version or "") else None
            checks[stage] = "ok"
            stage = "requiredEnvironment"
            self.bundles.validate_environment(bundle)
            checks[stage] = "ok"
            stage = "sandbox"
            self._thread_params(self.config.overlay_root / "preview", {}, bundle, config, allow_internal_overlay=True)
            checks[stage] = "ok"
            result["ready"] = True
        except (ValueError, TypeError, OSError, RuntimeError, OverflowError):
            checks[stage] = "failed"
        return result

    def create_thread(self, owner_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return scheduler_threads.create_thread(self, owner_id, body)

    def get_thread(self, owner_id: str, thread_id: str) -> dict[str, Any]:
        return scheduler_threads.get_thread(self, owner_id, thread_id)

    def archive_thread(self, owner_id: str, thread_id: str) -> dict[str, Any]:
        return scheduler_threads.archive_thread(self, owner_id, thread_id)

    def start_turn(
        self,
        owner_id: str,
        thread_id: str,
        body: dict[str, Any],
        *,
        danger_full_access_authorized: bool = False,
    ) -> dict[str, Any]:
        if any(isinstance(options, dict) and {"ephemeral", "retention"} & options.keys()
               for options in (body, body.get("codexOptions"), body.get("runtime"))):
            raise ValueError("Use the dedicated ephemeral endpoint for one-shot execution.")
        if "_openaiCompat" in body:
            raise ValueError("_openaiCompat is reserved for broker-internal use.")
        return self._start_turn(
            owner_id,
            thread_id,
            body,
            danger_full_access_authorized=danger_full_access_authorized,
        )

    def start_openai_turn(
        self,
        owner_id: str,
        thread_id: str,
        body: dict[str, Any],
        *,
        metadata: dict[str, Any],
        history_items: list[dict[str, Any]] | None = None,
        dynamic_tools: list[dict[str, Any]] | None = None,
        isolate_builtin_tools: bool = False,
        continuation_key: str | None = None,
        full_history: list[dict[str, Any]] | None = None,
        resume_context: Any = None,
        tool_outputs: list[dict[str, Any]] | None = None,
        danger_full_access_authorized: bool = False,
    ) -> dict[str, Any]:
        internal_body = dict(body)
        internal_body["_openaiCompat"] = OpenAICompatTurn(
            metadata=dict(metadata),
            history_items=tuple(dict(item) for item in (history_items or [])),
            dynamic_tools=tuple(dict(tool) for tool in (dynamic_tools or [])),
            isolate_builtin_tools=isolate_builtin_tools,
            continuation_key=continuation_key,
            full_history=tuple(full_history or ()),
            resume_context=resume_context,
            tool_outputs=tuple(tool_outputs or ()),
        )
        return self._start_turn(
            owner_id,
            thread_id,
            internal_body,
            danger_full_access_authorized=danger_full_access_authorized,
        )

    @staticmethod
    def _turn_key(body: dict[str, Any]) -> str:
        key = body.get("idempotencyKey")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("idempotencyKey must be a non-empty string.")
        return key

    def lookup_turn(self, owner_id: str, thread_id: str, body: dict[str, Any]) -> dict[str, Any]:
        key = self._turn_key(body)
        owner_hash = self.auth.hash_owner(owner_id)
        turn = self.state.find_turn_by_idempotency(owner_hash, thread_id, key)
        if not turn:
            blocked = self.state.blocked_key(owner_hash, thread_id, key)
            if blocked:
                raise ConflictError(blocked)
            raise NotFoundError("turn_not_found")
        return self._turn_response(owner_id, turn)

    def _turn_response(self, owner_id: str, turn: dict[str, Any]) -> dict[str, Any]:
        public = self._public_turn(turn)
        public["streamUrl"] = self._stream_url(owner_id, turn["thread_id"], turn["turn_id"])
        return public

    def _start_turn(
        self,
        owner_id: str,
        thread_id: str,
        body: dict[str, Any],
        *,
        danger_full_access_authorized: bool = False,
    ) -> dict[str, Any]:
        if self._shutdown.is_set():
            raise ConflictError("Broker is shutting down.")
        compat = body.get("_openaiCompat")
        if compat is not None and not isinstance(compat, OpenAICompatTurn):
            raise ValueError("_openaiCompat is reserved for broker-internal use.")
        request_body = {key: value for key, value in body.items() if key != "_openaiCompat"}
        owner_hash = self.auth.hash_owner(owner_id)
        thread = self.state.get_thread(owner_hash, thread_id)
        if not thread:
            raise NotFoundError("Thread not found.")
        key = self._turn_key(body) if body.get("idempotencyKey") is not None else None
        fingerprint = hashlib.sha256(json_dumps(request_body).encode("utf-8")).hexdigest()
        comparison = hashlib.sha256(json.dumps(
            request_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")).hexdigest() if key else None

        def replay() -> dict[str, Any] | None:
            if not key:
                return None
            existing = self.state.find_turn_by_idempotency(owner_hash, thread_id, key)
            if existing:
                if existing.get("comparison_hash"):
                    matches = existing["comparison_hash"] == comparison
                else:
                    matches = existing.get("request_fingerprint") == fingerprint
                if not matches:
                    raise ConflictError("idempotency_conflict")
                return self._turn_response(owner_id, existing)
            blocked = self.state.blocked_key(owner_hash, thread_id, key)
            if blocked:
                raise ConflictError(blocked)
            return None

        if thread["status"] == "deleting":
            raise ConflictError("thread_deleted")
        scope = scheduler_threads.validate_turn_auth_binding(self, owner_id, thread, body)
        if existing := replay():
            return existing
        if thread["status"] == "archived":
            raise ConflictError("Thread is archived.")
        input_items = body.get("input")
        # A compatible request that ends in tool results continues from injected history.
        if not isinstance(input_items, list) or (not input_items and not isinstance(compat, OpenAICompatTurn)):
            raise ValueError("input must be a non-empty array.")
        mode = str(body.get("mode") or "reject")
        if mode not in {"reject", "queue", "steer"}:
            raise ValueError("mode must be reject, queue, or steer.")
        if mode == "steer":
            if key:
                raise ConflictError("idempotency_not_supported_for_steering")
            if "expectedBundleDigest" in body:
                raise ConflictError("bundle_precondition_not_supported_for_steering")
            steered = self._steer_active(owner_hash, thread_id, input_items)
            if steered:
                return steered
            mode = "reject"
        correlation_id = body.get("productCorrelationId") or body.get("correlationId")
        bundle_id = str(body.get("bundleId") or thread.get("bundle_id") or "") or None
        config_profile = self._request_config_profile(body, thread.get("config_profile") or "default")
        config_profile_config = self._config_profile_config(config_profile)
        host_app = optional_text(body.get("hostApp")) or thread.get("host_app")
        profile = str(thread["profile"])
        self._validate_config_profile_bundle(config_profile_config, bundle_id)
        expected = body.get("expectedBundleDigest")
        if "expectedBundleDigest" in body and (
            not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected)
        ):
            raise ValueError("expectedBundleDigest must be a lowercase SHA-256 digest.")
        try:
            bundle = self.bundles.resolve(bundle_id) if bundle_id else None
            digest = self.bundles.inspect_digest(bundle) if bundle else None
            if bundle:
                self.bundles.validate_environment(bundle)
                if expected is not None:
                    for path in bundle.allowed_paths:
                        self._validate_config_profile_cwd(path, config_profile_config)
                        if not path.exists():
                            raise BundleError("Path unavailable.")
        except (ValueError, TypeError, OSError, RuntimeError, OverflowError) as exc:
            raise ConflictError("bundle_unavailable") from exc
        if expected is not None and digest != expected:
            raise DigestMismatch(bundle_id, expected, digest)
        cwd = self.bundles.validate_cwd(body.get("cwd") or thread.get("cwd"), bundle)
        self._validate_config_profile_cwd(cwd, config_profile_config)
        preview_cwd = cwd or (self.config.overlay_root / "preview" if bundle else self.config.allowed_workspace_roots[0])
        policy_preview = self._thread_params(
            preview_cwd,
            body,
            bundle,
            config_profile_config,
            allow_internal_overlay=bool(bundle and not cwd),
            danger_full_access_authorized=danger_full_access_authorized,
        )
        with self._gates_lock:
            if existing := replay():
                return existing
            gate = self._gate_locked(owner_hash, thread_id)
            if gate.active_context and gate.active_context.allow_continuation and (
                not isinstance(compat, OpenAICompatTurn) or compat.resume_context is not gate.active_context
            ):
                raise ActiveTurnError("Thread is waiting for OpenAI tool results.")
            busy = gate.running or bool(gate.pending())
            if mode == "reject" and busy:
                raise ActiveTurnError("active_turn_exists")
            queued_count = sum(len(item.pending()) for item in self._gates.values())
            if busy and queued_count >= self.config.max_queued_turns:
                raise ConflictError("Turn queue is full.")
            self._check_capacity(owner_hash)
            turn = self.state.create_turn(
                owner_hash,
                thread_id,
                auth_principal_hash=scope.auth_principal_hash,
                auth_profile_instance_id=str(thread["auth_profile_instance_id"]),
                profile=profile,
                config_profile=config_profile,
                host_app=host_app,
                bundle_id=bundle_id,
                cwd=str(cwd) if cwd else None,
                mode=mode,
                input_items=input_items,
                idempotency_key=key if isinstance(key, str) and key else None,
                product_correlation_id=correlation_id if isinstance(correlation_id, str) and correlation_id else None,
                status="queued" if busy else "starting",
                request_fingerprint=fingerprint,
                comparison_hash=comparison,
                bundle_digest=digest,
                resolved_options={
                    "authPrincipalHash": scope.auth_principal_hash,
                    "profile": profile,
                    "configProfile": config_profile,
                    "hostApp": host_app,
                    "bundleId": bundle_id,
                    "cwd": str(cwd) if cwd else None,
                    "codexOptions": self._request_codex_options(body),
                    "configProfileOptions": config_profile_config,
                    "sandbox": self._request_codex_options(body).get("sandbox")
                    or (bundle.sandbox_mode if bundle else None)
                    or config_profile_config.get("sandbox")
                    or "read-only",
                    "permissionProfile": policy_preview.get("permissions"),
                    "approvalsReviewer": policy_preview.get("approvalsReviewer"),
                    "eventSanitizationMode": self.config.event_sanitization_mode,
                    "sandboxPreflightStatus": (
                        self.sandbox_probe.result().status
                        if self.sandbox_probe and self.sandbox_probe.result()
                        else "unavailable"
                    ),
                    "dangerFullAccessAuthorized": bool(
                        danger_full_access_authorized and policy_preview.get("sandbox") == "danger-full-access"
                    ),
                    **({"openaiCompat": compat.metadata} if isinstance(compat, OpenAICompatTurn) else {}),
                },
                broker_version=self.config.client_version,
            )
            if turn.pop("_created", False):
                self._outstanding_turns += 1
                work = QueuedTurn(
                    owner_hash,
                    thread_id,
                    turn["turn_id"],
                    dict(body),
                    danger_full_access_authorized,
                )
                if busy:
                    gate.pending().append(work)
                    self._metric("queued_turns", 1)
                else:
                    gate.running = True
                    self._submit_work(work)
        return self._turn_response(owner_id, turn)

    def get_turn(self, owner_id: str, thread_id: str, turn_id: str) -> dict[str, Any]:
        owner_hash = self.auth.hash_owner(owner_id)
        turn = self.state.get_turn(owner_hash, thread_id, turn_id)
        if not turn:
            raise NotFoundError("Turn not found.")
        return self._turn_response(owner_id, turn)

    def steer_turn(self, owner_id: str, thread_id: str, turn_id: str, body: dict[str, Any]) -> dict[str, Any]:
        owner_hash = self.auth.hash_owner(owner_id)
        input_items = body.get("input")
        if not isinstance(input_items, list) or not input_items:
            raise ValueError("input must be a non-empty array.")
        active = self._active_context(owner_hash, thread_id)
        if not active or active.turn_id != turn_id:
            raise ActiveTurnError("active_turn_not_found")
        if active.allow_continuation:
            raise ConflictError("An OpenAI tool conversation cannot be steered through the native API.")
        _send_steer(active, input_items)
        self.state.append_event(
            owner_hash,
            thread_id,
            turn_id,
            "message.delta",
            {"steered": True, "input": input_items},
            product_correlation_id=active.product_correlation_id,
            codex_thread_id=active.codex_thread_id,
            codex_turn_id=active.codex_turn_id,
        )
        return self.get_turn(owner_id, thread_id, turn_id)

    def cancel_by_key(self, owner_id: str, thread_id: str, body: dict[str, Any]) -> dict[str, Any]:
        key = self._turn_key(body)
        owner_hash = self.auth.hash_owner(owner_id)
        with self._gates_lock:
            if self.state.deletion_for_thread(owner_hash, thread_id):
                raise ConflictError("thread_deleted")
            if not self.state.get_thread(owner_hash, thread_id):
                raise NotFoundError("Thread not found.")
            turn = self.state.find_turn_by_idempotency(owner_hash, thread_id, key)
            if turn is None:
                if self.state.blocked_key(owner_hash, thread_id, key) == "idempotency_expired":
                    raise ConflictError("idempotency_expired")
                self.state.cancel_unsubmitted(owner_hash, thread_id, key)
                return {
                    "threadId": thread_id, "turnId": None, "status": "cancelled_before_create",
                    "terminal": True, "cancellationRequested": True, "cancellationOutcome": "prevented",
                }
            if "productCorrelationId" in body and turn["product_correlation_id"] != body["productCorrelationId"]:
                raise ConflictError("correlation_mismatch")
        return self.interrupt_turn(owner_id, thread_id, turn["turn_id"])

    def interrupt_turn(self, owner_id: str, thread_id: str, turn_id: str) -> dict[str, Any]:
        owner_hash = self.auth.hash_owner(owner_id)
        with self._gates_lock:
            turn = self.state.request_cancellation(owner_hash, thread_id, turn_id)
            if not turn:
                raise ActiveTurnError("active_turn_not_found")
            if turn["completed_at"]:
                return self._turn_response(owner_id, turn)
            gate = self._gate_locked(owner_hash, thread_id)
            if not turn["dispatch_started"]:
                for work in list(gate.pending()):
                    if work.turn_id == turn_id:
                        gate.pending().remove(work)
                        self._outstanding_turns -= 1
                        self._metric("queued_turns", -1)
                        break
                self._finalize_interrupted(owner_hash, thread_id, turn_id, "Cancelled before dispatch.",
                                           reason="cancelled_before_dispatch")
                self._cancel_waiting_head(owner_hash, thread_id, turn_id)
                return self.get_turn(owner_id, thread_id, turn_id)
            active = gate.active_context
        if active and active.turn_id == turn_id:
            self._send_cancellation(active)
        return self.get_turn(owner_id, thread_id, turn_id)

    def _send_cancellation(self, context: BrokerTurnContext) -> None:
        # Either the HTTP handler or the worker receiving turn/start may win.
        # Do not hold the scheduler or context lock across an RPC.
        with context._lock:
            client = context.client
            if (context.interrupt_sent or context.completed_event.is_set() or not client
                    or not context.codex_thread_id or not context.codex_turn_id):
                return
            context.interrupt_sent = True
            params = {"threadId": context.codex_thread_id, "turnId": context.codex_turn_id}
        try:
            client.request("turn/interrupt", params, timeout=5)
        except AppServerError:
            with context._lock:
                context.interrupt_sent = False
        finally:
            client.cancel_turn_interactions(context)
        # A successful RPC acknowledges a request only. Terminal state comes
        # from the matching notification or ordinary timeout/restart recovery.

    def list_interactions(
        self,
        owner_id: str,
        thread_id: str,
        *,
        turn_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return scheduler_interactions.list_interactions(self, owner_id, thread_id, turn_id=turn_id, status=status, limit=limit)

    def get_interaction(self, owner_id: str, thread_id: str, turn_id: str, interaction_id: str) -> dict[str, Any]:
        return scheduler_interactions.get_interaction(self, owner_id, thread_id, turn_id, interaction_id)

    def resolve_interaction(
        self,
        owner_id: str,
        thread_id: str,
        turn_id: str,
        interaction_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        return scheduler_interactions.resolve_interaction(self, owner_id, thread_id, turn_id, interaction_id, body)

    def metrics(self) -> dict[str, int | float]:
        with self._metrics_lock:
            metrics = dict(self._metrics)
        with self.continuations.lock:
            metrics["openai_tool_retained_turns"] = len(self.continuations.records)
            metrics["openai_tool_waiting_turns"] = sum(not r.claimed for r in self.continuations.records.values())
        metrics.update(self.pool.metrics())
        metrics.update(self.state.lifecycle_counts())
        metrics.update(self.deletions.metrics())
        metrics.update(self.ephemeral.metrics())
        metrics["secret_replacements_total"] = self.sanitizer.replacement_count
        audit_counts = self.state.count_audit_actions()
        metrics["auth_starts"] = (
            audit_counts.get("auth.device.start", 0)
            + audit_counts.get("auth.api_key.start", 0)
            + audit_counts.get("auth.probe.start", 0)
        )
        metrics["auth_successes"] = (
            audit_counts.get("auth.device.success", 0)
            + audit_counts.get("auth.api_key.success", 0)
            + audit_counts.get("auth.probe.success", 0)
        )
        metrics["auth_failures"] = (
            audit_counts.get("auth.device.failure", 0)
            + audit_counts.get("auth.api_key.failure", 0)
            + audit_counts.get("auth.probe.failure", 0)
        )
        for action, count in audit_counts.items():
            metrics[f"audit_{metric_key(action)}"] = count
        if self.sandbox_probe:
            probe = self.sandbox_probe.result()
            if probe:
                metrics[f"sandbox_preflight_status_{metric_key(probe.status)}"] = 1
                metrics["sandbox_preflight_duration_seconds"] = probe.duration_seconds
        return metrics

    def note_recovered_turns(self, count: int) -> None:
        if count > 0:
            self._metric("turns_recovered", count)
            self._metric("turns_failed", count)

    def note_pruned_raw_events(self, count: int) -> None:
        if count > 0:
            self._metric("raw_events_pruned", count)

    def note_http_request(self, endpoint: str, status: int, elapsed_seconds: float) -> None:
        key = metric_key(endpoint) or "root"
        self._metric("http_requests_total", 1)
        self._metric(f"http_requests_{key}_status_{status}", 1)
        self._metric("http_request_duration_seconds_count", 1)
        self._metric("http_request_duration_seconds_sum", elapsed_seconds)
        self._metric(f"http_request_duration_seconds_count_{key}", 1)
        self._metric(f"http_request_duration_seconds_sum_{key}", elapsed_seconds)

    def note_event_stream_disconnect(self) -> None:
        self._metric("event_stream_disconnects", 1)

    def note_turn_duration(self, host_app: str | None, bundle_id: str | None, elapsed_seconds: float) -> None:
        self._metric("turn_duration_seconds_count", 1)
        self._metric("turn_duration_seconds_sum", elapsed_seconds)
        host_key = metric_key(host_app) if host_app else None
        if host_key:
            self._metric(f"turn_duration_seconds_count_host_app_{host_key}", 1)
            self._metric(f"turn_duration_seconds_sum_host_app_{host_key}", elapsed_seconds)
        if bundle_id:
            bundle_key = metric_key(bundle_id)
            self._metric(f"turn_duration_seconds_count_bundle_{bundle_key}", 1)
            self._metric(f"turn_duration_seconds_sum_bundle_{bundle_key}", elapsed_seconds)
            if host_key:
                self._metric(f"turn_duration_seconds_count_host_app_{host_key}_bundle_{bundle_key}", 1)
                self._metric(f"turn_duration_seconds_sum_host_app_{host_key}_bundle_{bundle_key}", elapsed_seconds)

    def shutdown(self, mode: str = "interrupt", timeout_seconds: float = 30) -> None:
        if mode not in {"interrupt", "drain"}:
            mode = "interrupt"
        with self._gates_lock:
            self._shutdown_mode = mode
            self._shutdown.set()
        if mode == "interrupt":
            self.ephemeral.shutdown()
        self.continuations.shutdown()
        json_log(
            self.config.json_logs,
            "broker.shutdown.start",
            sanitizer=self.sanitizer,
            mode=mode,
            timeoutSeconds=timeout_seconds,
        )
        if mode == "interrupt":
            self._cancel_pending_futures("Broker shutting down.")
            self._cancel_queued_turns("Broker shutting down.")
            self._interrupt_active_contexts("Broker shutting down.")
        self._wait_for_workers(timeout_seconds)
        if mode == "drain" and self._worker_count() > 0:
            with self._gates_lock:
                self._shutdown_mode = "interrupt"
            self.ephemeral.shutdown()
            self._cancel_pending_futures("Broker shutdown drain timed out.")
            self._cancel_queued_turns("Broker shutdown drain timed out.")
            self._interrupt_active_contexts("Broker shutdown drain timed out.")
            self._wait_for_workers(min(timeout_seconds, 5))
        self._executor.shutdown()
        self.continuations.expire(include_claimed=True)
        json_log(
            self.config.json_logs,
            "broker.shutdown.finish",
            sanitizer=self.sanitizer,
            mode=mode,
            remainingWorkers=self._worker_count(),
        )

    def _interrupt_active_contexts(self, message: str) -> None:
        for context in self._active_contexts():
            if context.completed_event.is_set():
                continue
            context.internal_stop = True
            if context.client and context.codex_thread_id and context.codex_turn_id:
                params = {"threadId": context.codex_thread_id, "turnId": context.codex_turn_id}
                try:
                    context.client.request("turn/interrupt", params, timeout=5)
                except AppServerError:
                    pass
            context.finish("interrupted", message, "turn.interrupted")
            if self._persist_context_terminal(
                context,
                audit_action="turn.interrupt",
                audit_payload={"reason": "shutdown"},
            ):
                self._metric("turns_interrupted", 1)

    def _active_contexts(self) -> list[BrokerTurnContext]:
        with self._gates_lock:
            return [gate.active_context for gate in self._gates.values() if gate.active_context is not None]

    def _wait_for_workers(self, timeout_seconds: float) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            with self._workers_lock:
                workers = set(self._workers)
            if not workers:
                return
            wait(workers, timeout=max(deadline - time.monotonic(), 0))

    def _worker_count(self) -> int:
        with self._workers_lock:
            self._workers = {worker for worker in self._workers if not worker.done()}
            return len(self._workers)

    def _check_capacity(self, owner_hash: str) -> None:
        # Caller holds _gates_lock. Replays bypass admission.
        if self._shutdown.is_set():
            raise ConflictError("Broker is shutting down.")
        if self._outstanding_turns >= self._worker_limit + self.config.max_queued_turns:
            raise ConflictError("Turn queue is full.")
        limit = self.config.max_outstanding_turns_per_owner
        if limit:
            count = sum(int(gate.running) + len(gate.queue or ())
                        for (owner, _), gate in self._gates.items() if owner == owner_hash)
            count += sum(owner == owner_hash for owner, _ in self.ephemeral.active)
            if count >= limit:
                raise ConflictError("owner_capacity_exceeded")

    def _submit_work(self, work: QueuedTurn) -> None:
        future = self._executor.submit(work.owner_hash, lambda: self._execute_work(work))
        with self._workers_lock:
            self._workers.add(future)
            self._future_work[future] = work
        future.add_done_callback(self._work_done)

    def _execute_work(self, work: QueuedTurn) -> None:
        try:
            self._run_turn(
                work.owner_hash,
                work.thread_id,
                work.turn_id,
                work.body,
                danger_full_access_authorized=work.danger_full_access_authorized,
            )
        finally:
            self._advance_queue(work.owner_hash, work.thread_id)
            if self.state.deletion_for_thread(work.owner_hash, work.thread_id):
                self.deletions.finish(work.owner_hash, work.thread_id)

    def _work_done(self, future: Future[None]) -> None:
        with self._workers_lock:
            self._workers.discard(future)
            self._future_work.pop(future, None)
        with self._gates_lock:
            self._outstanding_turns = max(0, self._outstanding_turns - 1)

    def _advance_queue(self, owner_hash: str, thread_id: str) -> None:
        with self._gates_lock:
            gate = self._gate_locked(owner_hash, thread_id)
            if self._shutdown.is_set() and self._shutdown_mode == "interrupt":
                gate.running = False
                return
            pending = gate.pending()
            if not pending:
                gate.running = False
                return
            work = pending.popleft()
            self._metric("queued_turns", -1)
            self.state.update_turn(owner_hash, thread_id, work.turn_id, status="starting")
            self._submit_work(work)

    def _cancel_waiting_head(self, owner_hash: str, thread_id: str, turn_id: str | None = None) -> None:
        # Called under _gates_lock. A thread head waiting for worker capacity
        # is no longer in gate.pending(). Its done callback releases admission.
        with self._workers_lock:
            candidates = [(future, work) for future, work in self._future_work.items()
                          if work.owner_hash == owner_hash and work.thread_id == thread_id
                          and (turn_id is None or work.turn_id == turn_id)]
        for future, work in candidates:
            compat = work.body.get("_openaiCompat")
            if isinstance(compat, OpenAICompatTurn) and compat.resume_context is not None:
                # The worker must dispose the retained lease.
                continue
            if future.cancel():
                self._advance_queue(owner_hash, thread_id)
                return

    def _cancel_pending_futures(self, message: str) -> None:
        with self._workers_lock:
            scheduled = list(self._future_work.items())
        for future, work in scheduled:
            if not future.cancel():
                continue
            self._finalize_interrupted(work.owner_hash, work.thread_id, work.turn_id, message)
            with self._gates_lock:
                self._gate_locked(work.owner_hash, work.thread_id).running = False

    def _cancel_queued_turns(self, message: str) -> None:
        cancelled: list[QueuedTurn] = []
        with self._gates_lock:
            for gate in self._gates.values():
                pending = gate.pending()
                while pending:
                    cancelled.append(pending.popleft())
        if cancelled:
            self._metric("queued_turns", -len(cancelled))
        for work in cancelled:
            self._finalize_interrupted(work.owner_hash, work.thread_id, work.turn_id, message)

    def _finalize_interrupted(self, owner_hash: str, thread_id: str, turn_id: str, message: str,
                              *, reason: str = "shutdown") -> None:
        turn = self.state.get_turn(owner_hash, thread_id, turn_id)
        finalized = self.state.finalize_turn(
            owner_hash,
            thread_id,
            turn_id,
            status="interrupted",
            error=message,
            event_type="turn.interrupted",
            event_payload={"message": message},
            auth_principal_hash=turn.get("auth_principal_hash") if turn else owner_hash,
            audit_action="turn.interrupt",
            product_correlation_id=turn.get("product_correlation_id") if turn else None,
            audit_payload={"reason": reason},
        )
        if finalized:
            self._metric("turns_interrupted", 1)

    def _persist_context_terminal(
        self,
        context: BrokerTurnContext,
        *,
        audit_action: str | None = None,
        audit_payload: dict[str, Any] | None = None,
    ) -> bool:
        status = context.final_status or "completed"
        return self.state.finalize_turn(
            context.owner_hash,
            context.thread_id,
            context.turn_id,
            status=status,
            error=context.error_text,
            error_code=context.error_code,
            public_message=context.public_message,
            admin_message=context.admin_message,
            event_type=context.terminal_event_type or ("turn.completed" if status == "completed" else "turn.failed"),
            event_payload=context.terminal_payload or {},
            auth_principal_hash=context.auth_principal_hash,
            product_correlation_id=context.product_correlation_id,
            codex_thread_id=context.codex_thread_id,
            codex_turn_id=context.codex_turn_id,
            raw_method=context.terminal_raw_method,
            raw_params=context.terminal_raw_params,
            ambiguous=context.terminal_ambiguous,
            interrupt_confirmed=context.interrupt_confirmed,
            final_reply=context.final_reply if status == "completed" and not context.tool_stop else None,
            audit_action=audit_action,
            audit_payload=audit_payload,
        )

    def _run_turn(
        self,
        owner_hash: str,
        thread_id: str,
        turn_id: str,
        body: dict[str, Any],
        *,
        danger_full_access_authorized: bool = False,
    ) -> None:
        compat = body.get("_openaiCompat")
        if isinstance(compat, OpenAICompatTurn) and compat.resume_context is not None:
            self._run_tool_continuation(owner_hash, thread_id, turn_id, body, compat)
            return
        gate = self._gate(owner_hash, thread_id)
        active_metric_incremented = False
        overlay: Path | None = None
        context: BrokerTurnContext | None = None
        client: AppServerClient | None = None
        bundle: ResolvedBundle | None = None
        profile: str | None = None
        turn_started_at: float | None = None
        duration_bundle_id: str | None = None
        duration_host_app: str | None = None
        try:
            if self._shutdown.is_set() and self._shutdown_mode == "interrupt":
                self._finalize_interrupted(owner_hash, thread_id, turn_id, "Broker shutting down.")
                return
            self._metric("active_turns", 1)
            active_metric_incremented = True
            self._metric("turns_started", 1)
            turn = self.state.get_turn(owner_hash, thread_id, turn_id)
            thread = self.state.get_thread(owner_hash, thread_id)
            if not turn or not thread:
                raise NotFoundError("Turn or thread not found.")
            if turn["cancel_requested"] or turn["completed_at"]:
                return
            preflight_error = self._sandbox_preflight_error(turn)
            if preflight_error:
                finalized = self.state.finalize_turn(
                    owner_hash,
                    thread_id,
                    turn_id,
                    status="failed",
                    error=preflight_error.public_message,
                    error_code=preflight_error.code,
                    public_message=preflight_error.public_message,
                    admin_message=preflight_error.admin_message,
                    event_type="turn.failed",
                    event_payload=preflight_error.public_payload(),
                    auth_principal_hash=turn.get("auth_principal_hash") or owner_hash,
                    product_correlation_id=turn.get("product_correlation_id"),
                    codex_thread_id=thread.get("codex_thread_id"),
                    codex_turn_id=turn.get("codex_turn_id"),
                )
                self._metric("turns_rejected_sandbox_unavailable", 1)
                if finalized:
                    self._metric("turns_failed", 1)
                return
            turn_started_at = time.monotonic()
            duration_bundle_id = turn.get("bundle_id")
            duration_host_app = turn.get("host_app")
            self.state.append_audit(
                owner_hash,
                "turn.start",
                {
                    "bundleId": turn.get("bundle_id"),
                    "hostApp": turn.get("host_app"),
                    "configProfile": turn.get("config_profile"),
                },
                auth_principal_hash=str(turn["auth_principal_hash"]),
                profile=str(turn["profile"]),
                thread_id=thread_id,
                turn_id=turn_id,
            )
            json_log(
                self.config.json_logs,
                "turn.start",
                sanitizer=self.sanitizer,
                ownerHash=owner_hash,
                authPrincipalHash=turn.get("auth_principal_hash"),
                threadId=thread_id,
                turnId=turn_id,
                bundleId=turn.get("bundle_id"),
                hostApp=turn.get("host_app"),
                configProfile=turn.get("config_profile"),
                productCorrelationId=turn.get("product_correlation_id"),
            )
            config_profile_config = self._config_profile_config(str(turn["config_profile"]))
            try:
                bundle = self.bundles.resolve(turn.get("bundle_id")) if turn.get("bundle_id") else None
                if bundle:
                    self.bundles.validate_environment(bundle)
                    if "expectedBundleDigest" in body:
                        for path in bundle.allowed_paths:
                            self._validate_config_profile_cwd(path, config_profile_config)
                            if not path.exists():
                                raise BundleError("Path unavailable.")
            except (ValueError, TypeError, OSError, RuntimeError, OverflowError) as exc:
                raise BundleError("bundle_unavailable") from exc
            materialized_overlay = (
                self.bundles.materialize_with_provenance(
                    bundle,
                    turn_id,
                    adapter_context={
                        "ownerHash": owner_hash,
                        "authPrincipalHash": turn.get("auth_principal_hash"),
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "hostApp": turn.get("host_app"),
                        "productCorrelationId": turn.get("product_correlation_id"),
                        "configProfile": turn.get("config_profile"),
                        "profile": turn.get("profile"),
                    },
                )
                if bundle
                else None
            )
            overlay = materialized_overlay.path if materialized_overlay else None
            if materialized_overlay and materialized_overlay.effective_digest != turn["bundle_digest"]:
                raise BundleError("bundle_digest_mismatch")
            if materialized_overlay and materialized_overlay.skill_snapshots:
                self.state.append_audit(
                    owner_hash,
                    "security.bundle_skill_snapshot",
                    {
                        "bundleDigest": turn["bundle_digest"],
                        "skills": [
                            snapshot.audit_payload(skill.name)
                            for skill, snapshot in zip(
                                bundle.skills,
                                materialized_overlay.skill_snapshots,
                                strict=True,
                            )
                        ],
                    },
                    auth_principal_hash=str(turn["auth_principal_hash"]),
                    profile=str(turn["profile"]),
                    thread_id=thread_id,
                    turn_id=turn_id,
                )
            cwd = (
                Path(turn["cwd"]).resolve()
                if turn.get("cwd")
                else overlay or self.config.allowed_workspace_roots[0]
            )
            if cwd:
                if overlay and cwd == overlay:
                    self._validate_config_profile_cwd(
                        cwd,
                        config_profile_config,
                        allow_internal_overlay=True,
                    )
                else:
                    self.bundles.validate_cwd(str(cwd), bundle)
                    self._validate_config_profile_cwd(cwd, config_profile_config)
            input_items = self._build_input(turn["input"], bundle, overlay)
            profile = str(turn["profile"])
            auth_principal_hash = str(turn["auth_principal_hash"])
            with self.auth.profile_guard(auth_principal_hash, profile):
                self._validate_execution_auth_binding(thread, turn)
                codex_home = self.auth.profile_home(auth_principal_hash, profile)
                self._validate_execution_auth_binding(thread, turn)
                mcp_servers = self.bundles.mcp_servers_for_bundle(bundle, overlay) if bundle else ()
                self.auth.refresh_profile_secrets(auth_principal_hash, profile)
                self.sanitizer.replace_scope(
                    f"turn:{turn_id}",
                    (
                        os.environ[source]
                        for server in mcp_servers
                        for value in server.env.values()
                        if value.startswith("env:")
                        for source in (value.removeprefix("env:"),)
                        if source in os.environ
                    ),
                )
                codex_config_args = self._codex_process_config_args(body, config_profile_config)
                auth_fingerprint = self.auth.auth_fingerprint(auth_principal_hash, profile)
                client = self.pool.checkout(
                    auth_principal_hash=auth_principal_hash,
                    profile=profile,
                    codex_home=codex_home,
                    runtime_home=self.auth.runtime_home(auth_principal_hash, profile),
                    config_profile=str(turn["config_profile"]),
                    mcp_servers=mcp_servers,
                    tenant_scope_hash=owner_hash,
                    codex_config_args=codex_config_args,
                    auth_fingerprint=auth_fingerprint,
                )
            compat = body.get("_openaiCompat")
            compat_turn = compat if isinstance(compat, OpenAICompatTurn) else None
            context = BrokerTurnContext(
                state=self.state,
                owner_hash=owner_hash,
                auth_principal_hash=auth_principal_hash,
                thread_id=thread_id,
                turn_id=turn_id,
                codex_thread_id=thread.get("codex_thread_id"),
                product_correlation_id=turn.get("product_correlation_id"),
                debug_raw_events=self.config.debug_raw_events,
                sanitizer=self.sanitizer,
                dynamic_tool_names=frozenset(
                    str(tool["name"]) for tool in (compat_turn.dynamic_tools if compat_turn else ())
                ),
            )
            context.client = client
            context.allow_continuation = bool(compat_turn and compat_turn.continuation_key)
            context.auth_profile = profile
            context.auth_profile_instance = str(turn["auth_profile_instance_id"])
            context.auth_profile_fingerprint = (self.state.get_profile(auth_principal_hash, profile) or {}).get("auth_fingerprint")
            with self._gates_lock:
                # A worker may have been in checkout when shutdown scanned
                # active contexts. Publish or stop under the same gate.
                if self._shutdown.is_set() and self._shutdown_mode == "interrupt":
                    self._finalize_interrupted(owner_hash, thread_id, turn_id, "Broker shutting down.")
                    return
                gate.active_context = context
            if self.state.get_turn(owner_hash, thread_id, turn_id)["cancel_requested"]:
                return
            client.register_context(context)
            codex_thread_id = self._ensure_codex_thread(
                client,
                context,
                thread,
                cwd,
                body,
                bundle,
                config_profile_config,
                runtime_read_root=overlay,
                allow_internal_overlay=bool(overlay and cwd == overlay),
                danger_full_access_authorized=danger_full_access_authorized,
                extra_params=scheduler_config.openai_tool_thread_params(
                    compat_turn.dynamic_tools if compat_turn else (),
                    isolate_builtin_tools=bool(compat_turn and compat_turn.isolate_builtin_tools),
                ),
            )
            if compat_turn and compat_turn.history_items:
                client.request(
                    "thread/inject_items",
                    {"threadId": codex_thread_id, "items": scheduler_config.codex_image_items(compat_turn.history_items)},
                )
            params = self._turn_params(
                codex_thread_id,
                input_items,
                body,
                config_profile_config,
                cwd=cwd,
                bundle=bundle,
                runtime_read_root=overlay,
                allow_internal_overlay=bool(overlay and cwd == overlay),
                danger_full_access_authorized=danger_full_access_authorized,
            )
            if compat_turn and compat_turn.isolate_builtin_tools:
                # Turn-level workspace roots would otherwise re-create the default
                # environment and bring shell and file tools back.
                params["environments"] = []
            if not self.state.begin_dispatch(owner_hash, thread_id, turn_id):
                return
            result = client.request("turn/start", params)
            turn_data = result.get("turn") if isinstance(result.get("turn"), dict) else {}
            if turn_data.get("id"):
                client.register_turn_for_context(context, str(turn_data["id"]))
            if self.state.get_turn(owner_hash, thread_id, turn_id)["cancel_requested"]:
                self._send_cancellation(context)
            timeout = self.config.turn_timeout_seconds if self.config.turn_timeout_seconds > 0 else None
            if context.allow_continuation:
                timeout = min(timeout or self.config.openai_tool_max_age_seconds, self.config.openai_tool_max_age_seconds)
            if not context.completed_event.wait(timeout):
                context.internal_stop = True
                try:
                    client.request("turn/interrupt", {"threadId": codex_thread_id, "turnId": context.codex_turn_id})
                except AppServerError:
                    pass
                context.finish("timed_out", "Turn timed out.")
                if self._persist_context_terminal(context):
                    self._metric("turns_failed", 1)
                return
            if context.tool_stop:
                self._return_tool_calls(client, context, codex_thread_id, compat_turn)
            elif context.allow_continuation:
                self._record_segment_usage(context)
            status = context.final_status or "completed"
            finalized = self._persist_context_terminal(
                context, audit_action="turn.interrupt" if status == "interrupted" else None,
            )
            if context.error_code == CODEX_AUTH_REQUIRES_ADMIN:
                self.auth.mark_runtime_auth_failure(
                    owner_hash,
                    auth_principal_hash,
                    profile,
                    code=context.error_code,
                    admin_message=context.admin_message or context.error_text or "",
                )
                self.pool.close_profile(auth_principal_hash, profile)
            if context.error_code == SANDBOX_UNAVAILABLE and self.sandbox_probe:
                self.sandbox_probe.mark_unhealthy(context.admin_message or context.error_text or "")
            if finalized:
                self._metric({"completed": "turns_completed", "interrupted": "turns_interrupted"}.get(status, "turns_failed"), 1)
        except Exception as exc:  # noqa: BLE001 - background worker must persist failure state.
            if context and context.allow_continuation and context.codex_turn_id:
                self._dispose_retained_context(context)
                client = None
            error_info = classify_runtime_exception(exc)
            turn = self.state.get_turn(owner_hash, thread_id, turn_id)
            finalized = self.state.finalize_turn(
                owner_hash,
                thread_id,
                turn_id,
                status="failed",
                error=error_info.public_message,
                error_code=error_info.code,
                public_message=error_info.public_message,
                admin_message=error_info.admin_message,
                event_type="turn.failed",
                event_payload=error_info.public_payload(),
                auth_principal_hash=turn.get("auth_principal_hash") if turn else owner_hash,
                product_correlation_id=turn.get("product_correlation_id") if turn else None,
                codex_thread_id=thread.get("codex_thread_id") if thread else None,
                codex_turn_id=turn.get("codex_turn_id") if turn else None,
            )
            if error_info.code == CODEX_AUTH_REQUIRES_ADMIN and profile:
                auth_principal_hash = str(turn["auth_principal_hash"]) if turn else owner_hash
                self.auth.mark_runtime_auth_failure(
                    owner_hash,
                    auth_principal_hash,
                    profile,
                    code=error_info.code,
                    admin_message=error_info.admin_message,
                )
                self.pool.close_profile(auth_principal_hash, profile)
            if error_info.code == SANDBOX_UNAVAILABLE and self.sandbox_probe:
                self.sandbox_probe.mark_unhealthy(error_info.admin_message)
            if finalized:
                self._metric("turns_failed", 1)
        finally:
            self.sanitizer.remove_scope(f"turn:{turn_id}")
            retained = bool(context and context.retained)
            if context and client and not retained:
                self.continuations.forget(context)
                client.unregister_context(context)
            if client and not retained:
                self.pool.release(client)
            if client and bundle and bundle.hosted_tools:
                self.pool.close_client(client)
            with self._gates_lock:
                if gate.active_context is context and not retained:
                    gate.active_context = None
            if active_metric_incremented:
                self._metric("active_turns", -1)
            if overlay:
                self.bundles.cleanup_overlay(turn_id)
            if turn_started_at is not None:
                elapsed = time.monotonic() - turn_started_at
                self.note_turn_duration(duration_host_app, duration_bundle_id, elapsed)
                final_turn = self.state.get_turn(owner_hash, thread_id, turn_id)
                json_log(
                    self.config.json_logs,
                    "turn.finish",
                    sanitizer=self.sanitizer,
                    ownerHash=owner_hash,
                    authPrincipalHash=final_turn.get("auth_principal_hash") if final_turn else None,
                    threadId=thread_id,
                    turnId=turn_id,
                    status=final_turn.get("status") if final_turn else None,
                    error=final_turn.get("error") if final_turn else None,
                    bundleId=final_turn.get("bundle_id") if final_turn else duration_bundle_id,
                    hostApp=final_turn.get("host_app") if final_turn else duration_host_app,
                    configProfile=final_turn.get("config_profile") if final_turn else None,
                    productCorrelationId=final_turn.get("product_correlation_id") if final_turn else None,
                    durationMs=round(elapsed * 1000, 3),
                )

    def _record_segment_usage(self, context: BrokerTurnContext) -> None:
        if not context.segment_usage and (context.segment_index == 0 or context.segment_generations):
            # Missing raw usage is unknown, not free generation.
            return
        usage = {key: context.segment_usage.get(key, 0) for key in (
            "totalTokens", "inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens"
        )}
        context._append_event("compat.response.usage", {"tokenUsage": {"last": usage}, "modelResponses": context.segment_generations}, "rawResponse/completed", {"usage": usage}, ambiguous=False)

    def _dispose_retained_context(self, context: BrokerTurnContext) -> None:
        """Release the original lease exactly once after completion or abandonment."""
        with context._lock:
            client = context.client
            if client is None:
                return
            context.client = None
        self.continuations.forget(context)
        try:
            if not client.closed and not context.codex_turn_done.is_set():
                client.request("turn/interrupt", {"threadId": context.codex_thread_id, "turnId": context.codex_turn_id}, timeout=5)
                for request_id in context.pending_tool_requests:
                    client.send({"id": request_id, "result": {"contentItems": [], "success": False}})
                if not context.codex_turn_done.wait(5):
                    self.pool.close_client(client)
        except AppServerError:
            self.pool.close_client(client)
        finally:
            client.unregister_context(context)
            self.pool.release(client)
            with self._gates_lock:
                gate = self._gate_locked(context.owner_hash, context.thread_id)
                if gate.active_context is context:
                    gate.active_context = None

    def _run_tool_continuation(self, owner_hash: str, thread_id: str, turn_id: str, body: dict[str, Any], compat: OpenAICompatTurn) -> None:
        context = compat.resume_context
        client = context.client
        started = time.monotonic()
        self._metric("active_turns", 1)
        self._metric("turns_started", 1)
        try:
            turn = self.state.get_turn(owner_hash, thread_id, turn_id)
            thread = self.state.get_thread(owner_hash, thread_id)
            self._validate_execution_auth_binding(thread, turn)
            profile = self.state.get_profile(context.auth_principal_hash, context.auth_profile)
            if not profile or profile.get("auth_status") in {"missing", "failed", "requires_admin"} or profile.get("auth_fingerprint") != context.auth_profile_fingerprint:
                raise ConflictError("The waiting Codex account is no longer available.")
            if self._shutdown.is_set() or client.closed or context.codex_turn_done.is_set():
                raise ConflictError("The waiting Codex turn is no longer available.")
            preflight = self._sandbox_preflight_error(turn)
            if preflight:
                raise ConflictError(preflight.public_message)
            if not self.state.begin_dispatch(owner_hash, thread_id, turn_id):
                self._dispose_retained_context(context)
                return
            replies = []
            with context._lock:
                context.interrupt_sent = False
                context.interrupt_confirmed = False
                context.retained = False
                context.turn_id = turn_id
                context.product_correlation_id = turn.get("product_correlation_id")
                context.completed_event.clear()
                context.final_status = None
                context.final_reply = None
                context._set_error_info(None)
                context.terminal_event_type = None
                context.terminal_payload = None
                context.terminal_raw_method = None
                context.terminal_raw_params = None
                context.tool_stop = False
                context.handoff_sealed = False
                context.segment_usage = {}
                context.segment_index += 1
                context.segment_generations = 0
                context.last_response_usage = None
                context.tool_calls = [c for c in context.tool_calls if c["callId"] not in context.published_call_ids]
                context.published_call_ids.clear()
                for item in compat.tool_outputs:
                    call_id = item["call_id"]
                    if call_id in context.dynamic_requests:
                        request_id = context.dynamic_requests.pop(call_id)
                        context.pending_tool_requests.remove(request_id)
                        replies.append((request_id, item["output"]))
                    else:
                        # Raw calls can be advertised before Codex dispatches them.
                        context.reply_outputs[call_id] = item["output"]
                self.state.update_turn(owner_hash, thread_id, turn_id, status="running", started=True, codex_turn_id=context.codex_turn_id)
                self.state.append_audit(owner_hash, "turn.start", {"continuedUpstreamTurn": True},
                                        auth_principal_hash=context.auth_principal_hash,
                                        profile=context.auth_profile, thread_id=thread_id, turn_id=turn_id)
                if context.tool_calls:
                    context._stop_for_tool_calls(response_completed=True)
            if self.state.get_turn(owner_hash, thread_id, turn_id)["cancel_requested"]:
                self._send_cancellation(context)
            for request_id, output in replies:
                client.send({"id": request_id, "result": {"contentItems": [{"type": "inputText", "text": output}], "success": True}})
            remaining = max(0, self.config.openai_tool_max_age_seconds - (time.monotonic() - context.retention_started))
            timeout = min(self.config.turn_timeout_seconds or remaining, remaining)
            if not context.completed_event.wait(timeout):
                context.fail("Turn timed out.")
                context.final_status = "timed_out"
            if context.tool_stop:
                self._return_tool_calls(client, context, context.codex_thread_id, compat)
            else:
                self._record_segment_usage(context)
            if self._persist_context_terminal(context):
                self._metric("turns_completed" if context.final_status == "completed" else "turns_failed", 1)
        except Exception as exc:
            error = classify_runtime_exception(exc)
            self.state.finalize_turn(owner_hash, thread_id, turn_id, status="failed", error=error.public_message,
                                     error_code=error.code, public_message=error.public_message, admin_message=error.admin_message,
                                     event_type="turn.failed", event_payload=error.public_payload(), auth_principal_hash=context.auth_principal_hash)
            context.retained = False
            self._metric("turns_failed", 1)
        finally:
            if not context.retained:
                self._dispose_retained_context(context)
            self._metric("active_turns", -1)
            elapsed = time.monotonic() - started
            self.note_turn_duration(body.get("hostApp"), None, elapsed)
            final = self.state.get_turn(owner_hash, thread_id, turn_id)
            json_log(self.config.json_logs, "turn.finish", sanitizer=self.sanitizer,
                     ownerHash=owner_hash, threadId=thread_id, turnId=turn_id,
                     status=final.get("status") if final else None,
                     continuedUpstreamTurn=True, durationMs=round(elapsed * 1000, 3))

    def _return_tool_calls(self, client: AppServerClient, context: BrokerTurnContext, codex_thread_id: str, compat: OpenAICompatTurn | None = None) -> None:
        """Hand the model's tool calls to the caller and end the Codex turn that requested them."""
        # A code-mode script can ask for a tool before the model response has ended.
        deadline = time.monotonic() + TOOL_STOP_USAGE_WAIT_SECONDS
        while context.response_in_progress and time.monotonic() < deadline:
            with context._lock:
                if context.responses_completed > context.responses_completed_at_tool_stop:
                    break
                context.response_event.clear()
            context.response_event.wait(max(0.0, deadline - time.monotonic()))
        # Collect callbacks already dispatched by Codex, without speculating about
        # the script. Never wait indefinitely for a call that depends on a result.
        batch_deadline = time.monotonic() + 0.05
        while time.monotonic() < batch_deadline:
            time.sleep(min(0.005, max(0, batch_deadline - time.monotonic())))
        with context._lock:
            context.handoff_sealed = True
            calls = list(context.tool_calls)
            context.published_call_ids = {call["callId"] for call in calls}
            pending = list(context.pending_tool_requests)
            usage = context.last_response_usage
        if context.allow_continuation:
            self._record_segment_usage(context)
        elif usage is not None:
            # thread/tokenUsage/updated would only follow the tool results.
            context._append_event(
                "compat.response.usage",
                {"threadId": codex_thread_id, "turnId": context.codex_turn_id, "tokenUsage": {"last": usage}},
                "rawResponse/completed",
                {"usage": usage},
                ambiguous=False,
            )
        for call in calls:
            context._append_event(TOOL_CALL_EVENT, dict(call), "item/tool/call", dict(call), ambiguous=False)
        if compat and self.continuations.publish(context, compat):
            return
        self.continuations.forget(context)
        params: dict[str, Any] = {"threadId": codex_thread_id}
        if context.codex_turn_id:
            params["turnId"] = context.codex_turn_id
        try:
            client.request("turn/interrupt", params, timeout=TOOL_STOP_INTERRUPT_WAIT_SECONDS)
        except AppServerError:
            pass
        handed_off = {
            "contentItems": [{"type": "inputText", "text": "This tool call was returned to the API client."}],
            "success": False,
        }
        for message_id in pending:
            try:
                client.send({"id": message_id, "result": handed_off})
            except AppServerError:
                break
        context.codex_turn_done.wait(TOOL_STOP_INTERRUPT_WAIT_SECONDS)

    def _sandbox_preflight_error(self, turn: dict[str, Any]) -> RuntimeErrorInfo | None:
        options = turn.get("resolved_options")
        permission_profile = options.get("permissionProfile") if isinstance(options, dict) else None
        if permission_profile not in {"broker-read-only", "broker-workspace-write"}:
            return None
        if self.config.sandbox_preflight_mode != "required":
            return None
        result = self.sandbox_probe.result() if self.sandbox_probe else None
        if result and result.status == "healthy":
            return None
        diagnostic = (
            result.admin_diagnostic
            if result and result.admin_diagnostic
            else "The required managed sandbox preflight is not healthy."
        )
        return RuntimeErrorInfo(
            code=SANDBOX_UNAVAILABLE,
            public_message=SANDBOX_UNAVAILABLE_PUBLIC_MESSAGE,
            admin_message=diagnostic,
        )

    def _validate_execution_auth_binding(
        self,
        thread: dict[str, Any],
        turn: dict[str, Any],
    ) -> None:
        for key in ("auth_principal_hash", "auth_profile_instance_id", "profile"):
            if turn.get(key) != thread.get(key):
                raise ConflictError("Turn authentication binding does not match its broker thread.")
        profile = self.state.get_profile(str(turn["auth_principal_hash"]), str(turn["profile"]))
        if not profile or profile.get("instance_id") != turn.get("auth_profile_instance_id"):
            raise ConflictError("The Codex account for this auth profile was removed or replaced; start a new broker thread.")

    def _ensure_codex_thread(
        self,
        client: AppServerClient,
        context: BrokerTurnContext,
        thread: dict[str, Any],
        cwd: Path | None,
        body: dict[str, Any],
        bundle: ResolvedBundle | None,
        config_profile_config: dict[str, Any],
        *,
        danger_full_access_authorized: bool = False,
        runtime_read_root: Path | None = None,
        allow_internal_overlay: bool = False,
        extra_params: dict[str, Any] | None = None,
    ) -> str:
        params = self._thread_params(
            cwd,
            body,
            bundle,
            config_profile_config,
            danger_full_access_authorized=danger_full_access_authorized,
            runtime_read_root=runtime_read_root,
            allow_internal_overlay=allow_internal_overlay,
        )
        codex_thread_id = thread.get("codex_thread_id")
        if extra_params:
            if codex_thread_id:
                raise ConflictError("Caller-defined tools require a new Codex thread.")
            params.update(extra_params)
        if codex_thread_id:
            result = client.request("thread/resume", {"threadId": codex_thread_id, **params})
            self._record_thread_security_provenance(context, params, result)
            client.register_thread_for_context(context, str(codex_thread_id))
            return str(codex_thread_id)
        self.state.begin_native_start(context.owner_hash, context.thread_id)
        result = client.request("thread/start", params)
        thread_data = result.get("thread") if isinstance(result.get("thread"), dict) else {}
        codex_thread_id = str(thread_data.get("id") or "")
        if not codex_thread_id:
            raise AppServerError("App Server did not return a thread id.")
        client.register_thread_for_context(context, codex_thread_id)
        self._record_thread_security_provenance(context, params, result)
        return codex_thread_id

    def _record_thread_security_provenance(
        self,
        context: BrokerTurnContext,
        params: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        expected_profile = params.get("permissions")
        active_profile = result.get("activePermissionProfile")
        instruction_sources = result.get("instructionSources")
        runtime_roots = result.get("runtimeWorkspaceRoots")
        if expected_profile:
            if not isinstance(active_profile, dict) or active_profile.get("id") != expected_profile:
                raise AppServerError(
                    "Pinned Codex protocol mismatch: thread response did not confirm the selected permission profile."
                )
            if not isinstance(instruction_sources, list) or not isinstance(runtime_roots, list):
                raise AppServerError(
                    "Pinned Codex protocol mismatch: thread response omitted security provenance fields."
                )
        if not isinstance(active_profile, dict):
            return
        self.state.append_audit(
            context.owner_hash,
            "security.runtime.provenance",
            {
                "permissionProfile": active_profile.get("id"),
                "extends": active_profile.get("extends"),
                "instructionSourceCount": len(instruction_sources) if isinstance(instruction_sources, list) else 0,
                "runtimeWorkspaceRootCount": len(runtime_roots) if isinstance(runtime_roots, list) else 0,
            },
            auth_principal_hash=context.auth_principal_hash,
            thread_id=context.thread_id,
            turn_id=context.turn_id,
        )

    def _thread_params(
        self,
        cwd: Path | None,
        body: dict[str, Any],
        bundle: ResolvedBundle | None,
        config_profile_config: dict[str, Any] | None = None,
        *,
        danger_full_access_authorized: bool = False,
        runtime_read_root: Path | None = None,
        allow_internal_overlay: bool = False,
    ) -> dict[str, Any]:
        return scheduler_config.thread_params(
            self,
            cwd,
            body,
            bundle,
            config_profile_config,
            danger_full_access_authorized=danger_full_access_authorized,
            runtime_read_root=runtime_read_root,
            allow_internal_overlay=allow_internal_overlay,
        )

    def _turn_params(
        self,
        codex_thread_id: str,
        input_items: list[dict[str, Any]],
        body: dict[str, Any],
        config_profile_config: dict[str, Any] | None = None,
        *,
        cwd: Path | None = None,
        bundle: ResolvedBundle | None = None,
        danger_full_access_authorized: bool = False,
        runtime_read_root: Path | None = None,
        allow_internal_overlay: bool = False,
    ) -> dict[str, Any]:
        return scheduler_config.turn_params(
            self,
            codex_thread_id,
            input_items,
            body,
            config_profile_config,
            cwd=cwd,
            bundle=bundle,
            danger_full_access_authorized=danger_full_access_authorized,
            runtime_read_root=runtime_read_root,
            allow_internal_overlay=allow_internal_overlay,
        )

    def _build_input(
        self,
        input_items: list[dict[str, Any]],
        bundle: ResolvedBundle | None,
        overlay: Path | None = None,
    ) -> list[dict[str, Any]]:
        return scheduler_config.build_input(input_items, bundle, overlay)

    def _config_profile_config(self, config_profile: str) -> dict[str, Any]:
        return scheduler_config.config_profile_config(self, config_profile)

    def _validate_config_profile_bundle(self, profile_config: dict[str, Any], bundle_id: str | None) -> None:
        scheduler_config.validate_config_profile_bundle(profile_config, bundle_id)

    def _validate_config_profile_cwd(
        self,
        cwd: Path | None,
        profile_config: dict[str, Any],
        *,
        allow_internal_overlay: bool = False,
    ) -> None:
        scheduler_config.validate_config_profile_cwd(
            self,
            cwd,
            profile_config,
            allow_internal_overlay=allow_internal_overlay,
        )

    @staticmethod
    def _request_config_profile(body: dict[str, Any], fallback: Any = "default") -> str:
        return scheduler_config.request_config_profile(body, fallback)

    @staticmethod
    def _request_codex_options(body: dict[str, Any]) -> dict[str, Any]:
        return scheduler_config.request_codex_options(body)

    def _codex_process_config_args(
        self,
        body: dict[str, Any],
        profile_config: dict[str, Any] | None = None,
    ) -> tuple[tuple[str, str], ...]:
        return scheduler_config.codex_process_config_args(self, body, profile_config)

    @staticmethod
    def _codex_option(codex_options: dict[str, Any], profile_config: dict[str, Any], key: str, *aliases: str) -> Any:
        return scheduler_config.codex_option(codex_options, profile_config, key, *aliases)

    @staticmethod
    def _format_codex_config_value(value: Any) -> str:
        return scheduler_config.format_codex_config_value(value)

    def _gate(self, owner_hash: str, thread_id: str) -> ThreadGate:
        with self._gates_lock:
            return self._gate_locked(owner_hash, thread_id)

    def _gate_locked(self, owner_hash: str, thread_id: str) -> ThreadGate:
        key = (owner_hash, thread_id)
        gate = self._gates.get(key)
        if not gate:
            gate = ThreadGate()
            self._gates[key] = gate
        return gate

    def _active_context(self, owner_hash: str, thread_id: str) -> BrokerTurnContext | None:
        # Steering (both routes) and interaction resolutions must stop as
        # soon as the deletion request commits.
        with self._gates_lock:
            if self.state.deletion_for_thread(owner_hash, thread_id):
                return None
            return self._gate_locked(owner_hash, thread_id).active_context

    def _steer_active(self, owner_hash: str, thread_id: str, input_items: list[dict[str, Any]]) -> dict[str, Any] | None:
        active = self._active_context(owner_hash, thread_id)
        if not active or not active.client or not active.codex_thread_id:
            return None
        if active.allow_continuation:
            raise ConflictError("An OpenAI tool conversation cannot be steered through the native API.")
        _send_steer(active, input_items)
        self.state.append_event(
            owner_hash,
            thread_id,
            active.turn_id,
            "message.delta",
            {"steered": True, "input": input_items},
            product_correlation_id=active.product_correlation_id,
            codex_thread_id=active.codex_thread_id,
            codex_turn_id=active.codex_turn_id,
        )
        turn = self.state.get_turn(owner_hash, thread_id, active.turn_id)
        return self._public_turn(turn) if turn else None

    def _metric(self, key: str, delta: int | float) -> None:
        with self._metrics_lock:
            self._metrics[key] = max(0, self._metrics.get(key, 0) + delta)

    def _public_thread(self, thread: dict[str, Any]) -> dict[str, Any]:
        return scheduler_threads.public_thread(thread)

    def _public_turn(self, turn: dict[str, Any]) -> dict[str, Any]:
        usage_event = self.state.get_latest_event(
            str(turn["owner_hash"]),
            str(turn["thread_id"]),
            str(turn["turn_id"]),
            "compat.response.usage",
        )
        payload = usage_event.get("payload") if usage_event else None
        token_usage = payload.get("tokenUsage") if isinstance(payload, dict) else None
        return scheduler_threads.public_turn(turn, usage=normalize_token_usage(token_usage))

    def _stream_url(self, owner_id: str, thread_id: str, turn_id: str) -> str:
        return f"/v1/owners/{quote(owner_id, safe='')}/threads/{quote(thread_id, safe='')}/events?turnId={quote(turn_id, safe='')}"
