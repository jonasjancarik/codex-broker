"""Offline acceptance with real Codex. Run only as documented in docs/synthetic-acceptance.md."""
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from codex_broker.client import CodexBrokerClient, CodexBrokerClientError
from codex_broker.config import BrokerConfig
from codex_broker.http_api import BrokerHandler
from codex_broker.services import BrokerHTTPServer, BrokerServices


@contextmanager
def serve(handler, server_type=ThreadingHTTPServer):
    failures = []

    class CheckedServer(server_type):
        def handle_error(self, request, client_address):
            failures.append(client_address)
            super().handle_error(request, client_address)

    with CheckedServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()
    assert not failures, "Unexpected HTTP worker failure"


@contextmanager
def broker(config):
    services = BrokerServices.build(config)

    class Handler(BrokerHandler):
        broker = services

    try:
        assert services.sandbox_probe.result().status == "healthy"
        with serve(Handler, BrokerHTTPServer) as url:
            yield CodexBrokerClient(url, config.internal_key, timeout_seconds=40), services
    finally:
        services.scheduler.shutdown()
        services.pool.close_all()
        services.state.close()


def rejected(status, operation, *args):
    try:
        operation(*args)
    except CodexBrokerClientError as error:
        assert str(error).startswith(str(status) + " "), str(error)[:3]
        return
    raise AssertionError(f"Expected {status} for {operation.__name__}")


class Fixture(BaseHTTPRequestHandler):
    """Emit deterministic Responses frames. Do not select or execute arbitrary tools."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        data = json.loads(raw)
        if self.path == "/tool":
            if self.headers.get("X-Test-Key") != tool_key:
                return self.send_error(403)
            ctx = data["context"]["broker"]
            job = ctx["productCorrelationId"]
            owner = jobs[job]
            turn = client.lookup_turn(owner, "same", job)
            assert ctx["ownerHash"] == owners[owner] and ctx["turnId"] == turn["turnId"]
            assert ctx["threadId"] == "same" and turn["status"] == "running"
            assert turn["execution"]["bundleDigest"] == digest
            assert data["tool"] == "lookup" and data["arguments"] == {}
            callbacks.append(job)
            if job == "stop-tool":
                tool_started.set()
                assert release.wait(25)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(json.dumps({"evidence": "fact-" + job}).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path != "/v1/responses" or self.headers.get("Authorization") != "Bearer " + provider_key:
            return self.send_error(401)
        assert tool_key.encode() not in raw and host_key.encode() not in raw
        inputs = data["input"]
        user = next(x for x in reversed(inputs) if x.get("role") == "user")
        job = next(k for k in jobs if prompts[k] in str(user))
        assert not any(prompts[k] in str(inputs) for k in jobs if jobs[k] != jobs[job])
        calls.append(job)
        if job in ("left", "right"):
            overlap.wait(15)
        if job == "resume":
            assert prompts["left"] in str(inputs) and "answer-left" in str(inputs)
        if job.startswith("summary"):
            assert data["model"] == "gpt-6-luna"
            assert not data.get("tools") and "mcp__broker_hosted_" not in str(inputs)
            assert not any(prompts[k] in str(inputs) for k in jobs if k != job)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def emit(kind, **fields):
            frame = json.dumps({"type": kind, **fields})
            self.wfile.write(f"event: {kind}\ndata: {frame}\n\n".encode())
            self.wfile.flush()

        rid = "resp_" + uuid.uuid4().hex
        emit("response.created", response={"id": rid, "status": "in_progress"})
        if job == "stop-model":
            model_started.set()
            assert release.wait(25)
            return
        if job in ("evidence", "stop-tool") and calls.count(job) == 1:
            namespace = re.search(r"mcp__broker_hosted_[a-f0-9]{12}", str(inputs))[0]
            item = {"type": "custom_tool_call", "name": "exec", "call_id": "call_" + job,
                    "id": "ctc_" + job, "input": "text(await tools." + namespace + "__lookup({}))"}
            emit("response.output_item.added", output_index=0, item={**item, "input": ""})
        else:
            if job == "evidence":
                assert "fact-evidence" in str(inputs)
            answer = "answer-" + job
            item = {"type": "message", "id": "msg_" + job, "role": "assistant", "phase": "final_answer",
                    "content": [{"type": "output_text", "text": answer}]}
            emit("response.output_item.added", output_index=0, item={**item, "content": []})
            emit("response.output_text.delta", output_index=0, content_index=0, item_id=item["id"], delta=answer)
        emit("response.output_item.done", output_index=0, item=item)
        emit("response.completed", response={"id": rid, "status": "completed", "output": [item],
             "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                       "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}})


def submit(job):
    body = {"input": [{"type": "text", "text": prompts[job]}], "mode": "reject",
            "expectedBundleDigest": digest, "idempotencyKey": job, "productCorrelationId": job,
            "codexOptions": {"model": "gpt-6.3-astra", "effort": "low", "sandbox": "read-only",
                "approvalPolicy": "never", "approvalsReviewer": "user", "webSearch": "disabled",
                "imageGeneration": False, "features": {"shell_tool": False, "unified_exec": False,
                    "multi_agent": False, "multi_agent_v2.disable_native_tools": True, "apps": False,
                    "plugins": False, "goals": False, "code_mode": False}}}
    return client.start_turn(jobs[job], "same", body)


def verify(job, expected="completed"):
    services.scheduler._wait_for_workers(40)
    turn = client.lookup_turn(jobs[job], "same", job)
    print(job, turn["status"], turn["cancellationOutcome"])
    assert turn["status"] == expected, turn["errorCode"]
    assert turn["finalReply"] == ("answer-" + job if expected == "completed" else None)
    if expected == "interrupted":
        assert turn["cancellationOutcome"] == "interrupted"
    return turn


def check():
    global client, services, owners, digest
    with serve(Fixture) as base:
        provider = 'model_providers.fixture={name="fixture",base_url="' + base + '/v1",wire_api="responses",requires_openai_auth=true,supports_websockets=false}'
        config = replace(BrokerConfig.from_env(), codex_command=("codex", "-c", 'model_provider="fixture"', "-c", provider),
                         auth_principal_mappings={"alpha": "shared", "beta": "shared"}, require_owner_mapping=True,
                         max_active_turns=2, max_pooled_app_servers=2, request_timeout_seconds=15, turn_timeout_seconds=30,
                         json_logs=False, allowed_hosted_tool_url_prefixes=(base + "/tool",))
        manifest = {"id": "research", "tools": [{"name": "lookup", "description": "Retrieve synthetic evidence",
                    "annotations": {"readOnlyHint": True}, "policy": {"approval": "never"},
                    "inputSchema": {"type": "object", "properties": {}},
                    "http": {"url": base + "/tool", "headers": {"X-Test-Key": "env:SYNTHETIC_TOOL_TOKEN"}}}]}
        (config.allowed_bundle_roots[0] / "research.json").write_text(json.dumps(manifest))
        with broker(config) as (client, services):
            rejected(401, CodexBrokerClient(client.base_url, "incorrect").auth_status, "alpha")
            rejected(403, client.auth_status, "unmapped")
            assert client.login_api_key("alpha", provider_key)["state"] == "authenticated"
            auth = [client.auth_status(owner) for owner in ("alpha", "beta")]
            assert all(a["state"] == "authenticated" for a in auth)
            assert auth[0]["authPrincipalHash"] == auth[1]["authPrincipalHash"]
            owners = dict(zip(("alpha", "beta"), (a["ownerHash"] for a in auth)))
            assert len(set(owners.values())) == 2
            models = client.list_models("alpha")["models"]
            assert {"gpt-6.3-astra", "gpt-6-luna"} <= {model["model"] for model in models}
            print("Authenticated shared principal, catalog entries", len(models))
            ready = client.bundle_readiness("alpha", "research")
            assert ready["ready"]
            digest = ready["digest"]
            for owner in owners:
                client.create_thread(owner, {"threadId": "same", "bundleId": "research"})
            with ThreadPoolExecutor(2) as pool:
                submissions = list(pool.map(submit, ("left", "right")))
            for job, result in zip(("left", "right"), submissions):
                final = verify(job)
                assert submit(job)["turnId"] == result["turnId"] == final["turnId"]
                assert calls.count(job) == 1
            rejected(404, client.lookup_turn, "beta", "same", "left")
            with closing(client.stream_events("alpha", "same", turn_id=submissions[0]["turnId"])) as stream:
                cursor = next(stream)["id"]
            with closing(client.stream_events("alpha", "same", after=cursor, turn_id=submissions[0]["turnId"])) as stream:
                for event in stream:
                    assert event["id"] > cursor and event["productCorrelationId"] == "left"
                    cursor = event["id"]
                    if event["type"] == "turn.completed":
                        assert not event["ambiguous"]
                        break
                else:
                    raise AssertionError("Missing replay terminal")
            print("Concurrent owners, duplicate recovery and SSE reconnect passed")
        with broker(config) as (client, services):
            assert client.auth_status("alpha")["state"] == "authenticated"
            verify("left")
            submit("resume")
            verify("resume")
            submit("evidence")
            verify("evidence")
            assert callbacks == ["evidence"]
            print("Restart, follow-up and authenticated evidence callback passed")
            for job in ("summary-one", "summary-two"):
                result = client.run_ephemeral("beta", {"input": prompts[job], "model": "gpt-6-luna",
                    "effort": "low", "modelVerbosity": "low", "idempotencyKey": job})
                print(job, result["status"], result["cleanup"])
                assert result["cleanup"] == "completed" and result["finalReply"] == "answer-" + job
                assert "finalReply" not in client.lookup_ephemeral("beta", job)
                for file in config.data_dir.rglob("*"):
                    if file.is_file() and not file.is_symlink():
                        content = file.read_bytes()
                        assert prompts[job].encode() not in content, file.name
                        assert ("answer-" + job).encode() not in content, file.name
            for job, started in (("stop-model", model_started), ("stop-tool", tool_started)):
                release.clear()
                try:
                    submit(job)
                    assert started.wait(20), job
                    client.cancel_by_key(jobs[job], "same", job)
                    verify(job, "interrupted")
                finally:
                    release.set()
            assert callbacks == ["evidence", "stop-tool"]
            receipt = client.delete_thread("alpha", "same")
            assert receipt["status"] == "completed", receipt
            assert client.delete_thread("alpha", "same") == receipt
            rejected(404, client.get_thread, "alpha", "same")
            assert client.lookup_turn("beta", "same", "right")["finalReply"] == "answer-right"
            assert client.auth_status("beta")["state"] == "authenticated"
            assert not list(config.overlay_root.iterdir())
            persisted = "\n".join(services.state._conn.iterdump())
            assert not any(key in persisted for key in (tool_key, host_key, provider_key))
            print("Selective deletion, sibling credentials and credential redaction passed")


if __name__ == "__main__":
    if not __debug__ or not Path("/.dockerenv").exists() or set(os.listdir("/sys/class/net")) != {"lo"}:
        raise SystemExit("Run in a disposable Docker container with --network none and assertions enabled.")
    if not all(any(line.split()[1:3] == [path, "tmpfs"] for line in Path("/proc/mounts").read_text().splitlines())
               for path in ("/data", "/workspaces", "/bundles")):
        raise SystemExit("Fresh tmpfs mounts required.")
    with tempfile.TemporaryDirectory(dir="/data") as root, tempfile.TemporaryDirectory(dir="/bundles") as bundles:
        provider_key, host_key, tool_key = ("sk-test-" + secrets.token_hex(24) for _ in range(3))
        path = os.environ["PATH"]
        os.environ.clear()
        os.environ.update(PATH=path, HOME=root, CODEX_BROKER_DATA_DIR=root, CODEX_BROKER_INTERNAL_KEY=host_key,
                          CODEX_BROKER_ALLOWED_BUNDLE_ROOTS=bundles, CODEX_BROKER_ALLOWED_WORKSPACE_ROOTS="/workspaces",
                          CODEX_BROKER_SANDBOX_PREFLIGHT="required", SYNTHETIC_TOOL_TOKEN=tool_key)
        print(subprocess.check_output(["codex", "--version"], text=True).strip())
        jobs = {"left": "alpha", "right": "beta", "resume": "alpha", "evidence": "alpha",
                "summary-one": "beta", "summary-two": "beta", "stop-model": "alpha", "stop-tool": "beta"}
        prompts = {job: uuid.uuid4().hex for job in jobs}
        callbacks, calls = [], []
        overlap = threading.Barrier(2)
        tool_started, model_started, release = threading.Event(), threading.Event(), threading.Event()
        check()
        print("PASS: authenticated synthetic acceptance")
