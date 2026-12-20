from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .util import json_dumps


CODEX_AUTH_REQUIRES_ADMIN = "codex_auth_requires_admin"
CODEX_AUTH_REQUIRES_ADMIN_PUBLIC_MESSAGE = (
    "Codex authentication needs administrator attention. Please wait until an "
    "administrator refreshes the shared Codex session."
)
SESSION_NOT_RESUMABLE = "session_not_resumable"
SESSION_NOT_RESUMABLE_PUBLIC_MESSAGE = (
    "The previous Codex session could not be resumed. Start a new session from the current workspace state."
)
SANDBOX_UNAVAILABLE = "sandbox_unavailable"
SANDBOX_UNAVAILABLE_PUBLIC_MESSAGE = (
    "The managed execution sandbox is unavailable. Please contact an administrator."
)
BUNDLE_SKILL_UNAVAILABLE = "bundle_skill_unavailable"
BUNDLE_SKILL_UNAVAILABLE_PUBLIC_MESSAGE = (
    "This task cannot start because a required skill or its instructions are unavailable. "
    "Ask an administrator to check the task bundle."
)


@dataclass(frozen=True)
class RuntimeErrorInfo:
    code: str
    public_message: str
    admin_message: str

    def public_payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.public_message,
            "publicMessage": self.public_message,
            "adminMessage": self.admin_message,
        }


def render_app_server_error(error: Any) -> str | None:
    if error is None:
        return None
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        parts = [str(error.get("message") or "").strip()]
        details = str(error.get("additionalDetails") or "").strip()
        if details:
            parts.append(details)
        rendered = "\n\n".join(part for part in parts if part)
        return rendered or json_dumps(error)
    return str(error)


def classify_runtime_error(message: str) -> RuntimeErrorInfo:
    normalized = " ".join(message.lower().split())
    if "no rollout found for thread id" in normalized:
        return RuntimeErrorInfo(
            code=SESSION_NOT_RESUMABLE,
            public_message=SESSION_NOT_RESUMABLE_PUBLIC_MESSAGE,
            admin_message=message,
        )
    if is_auth_refresh_failure(normalized):
        return RuntimeErrorInfo(
            code=CODEX_AUTH_REQUIRES_ADMIN,
            public_message=CODEX_AUTH_REQUIRES_ADMIN_PUBLIC_MESSAGE,
            admin_message=message,
        )
    if is_sandbox_unavailable(normalized):
        return RuntimeErrorInfo(
            code=SANDBOX_UNAVAILABLE,
            public_message=SANDBOX_UNAVAILABLE_PUBLIC_MESSAGE,
            admin_message=message,
        )
    return RuntimeErrorInfo(code="codex_runtime_error", public_message=message, admin_message=message)


def classify_runtime_exception(error: Exception) -> RuntimeErrorInfo:
    """Classify broker preparation errors without interpreting model-provided prose."""
    from .bundles import BundleError, BundleSkillUnavailableError

    if isinstance(error, BundleSkillUnavailableError):
        return RuntimeErrorInfo(
            code=BUNDLE_SKILL_UNAVAILABLE,
            public_message=BUNDLE_SKILL_UNAVAILABLE_PUBLIC_MESSAGE,
            admin_message=str(error),
        )
    if isinstance(error, BundleError) and str(error) in {"bundle_unavailable", "bundle_digest_mismatch"}:
        code = "bundle_digest_mismatch" if str(error) == "bundle_digest_mismatch" else "bundle_unavailable"
        message = "The selected bundle changed or is unavailable."
        return RuntimeErrorInfo(code=code, public_message=message, admin_message=message)
    return classify_runtime_error(str(error))


def is_auth_refresh_failure(message: str) -> bool:
    normalized = " ".join(message.lower().split())
    if "access token could not be refreshed" in normalized and "refresh token was already used" in normalized:
        return True
    if "token_invalidated" in normalized or "refresh_token_invalidated" in normalized:
        return True
    if "authentication token has been invalidated" in normalized:
        return True
    if "refresh token" in normalized and "please log out and sign in again" in normalized:
        return True
    return False


def is_sandbox_unavailable(message: str) -> bool:
    """Recognize only actionable Bubblewrap setup failures, not generic errors.

    Codex can mention a sandbox while reporting an unrelated command failure.
    Requiring both the backend and a namespace/permission marker avoids turning
    those errors into a misleading availability diagnosis.
    """
    normalized = " ".join(message.lower().split())
    backend = "bubblewrap" in normalized or "bwrap" in normalized
    namespace_or_permission = any(
        marker in normalized
        for marker in (
            "user namespace",
            "user namespaces",
            "unshare",
            "operation not permitted",
            "permission denied",
            "not permitted",
        )
    )
    return backend and namespace_or_permission


def classify_app_server_error(error: Any) -> RuntimeErrorInfo | None:
    message = render_app_server_error(error)
    if not message:
        return None
    info = classify_runtime_error(message)
    if info.code == "codex_runtime_error" and isinstance(error, dict):
        # Diagnostics may contain account data or other internal state. Keep
        # them available to administrators, but publish only the message field.
        public_message = error.get("message")
        return RuntimeErrorInfo(
            code=info.code,
            public_message=public_message.strip() if isinstance(public_message, str) else "",
            admin_message=info.admin_message,
        )
    return info
