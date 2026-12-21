---
read_when: verifying authentication, hosted tools, one-shot isolation, cancellation or restart behavior before releasing Broker.
---

# Authenticated synthetic acceptance

Run from the repository root with a local Broker canary image containing the
Dockerfile's pinned CLI and Python 3.12. This command overlays the checkout's
Python package on that image, including the module launched by Codex for MCP.
It does not build, pull or publish an image. Use the deployment's required
AppArmor profile too on Linux hosts that enforce it.

```sh
docker run --rm -i --pull=never --network none --read-only \
  --security-opt no-new-privileges:true \
  --security-opt "seccomp=$PWD/examples/seccomp/codex-broker.json" \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,uid=1000,gid=1000,mode=1777 \
  --tmpfs /data:rw,nosuid,nodev,uid=1000,gid=1000,mode=0700 \
  --tmpfs /workspaces:rw,nosuid,nodev,uid=1000,gid=1000,mode=0755 \
  --tmpfs /bundles:rw,nosuid,nodev,uid=1000,gid=1000,mode=0755 \
  --mount "type=bind,source=$PWD/src/codex_broker,target=/usr/local/lib/python3.12/site-packages/codex_broker,readonly" \
  codex-broker:sandbox-canary python -u - < scripts/check-synthetic-acceptance.py
```

The check requires a loopback-only container and tmpfs storage. It generates
independent host, provider and tool credentials, logs in through the Broker API
and serves deterministic Responses frames locally. It exercises two owners
sharing one principal, overlapping turns, duplicates, replay, service restart,
follow-up context, a read-only evidence callback and interruption during both
provider and tool requests. It also checks two independent summaries, verifies
their prompts and replies are absent from the disposable data files, and
deletes one thread while checking the sibling and shared credentials.

Expect `PASS: authenticated synthetic acceptance`. A successful check covers
the installed CLI, the current Broker sources and local protocol behavior.
The fixture selects tool calls and answers. It cannot verify upstream login,
model quality, production network policy, account limits, billing or provider
retention. Use the appropriate authorized live checks separately.
