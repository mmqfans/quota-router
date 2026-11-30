"""Safe credential resolution by reference only (never stores plaintext secrets in config or logs)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SECRET_PATTERN = re.compile(
    r"("
    r"sk-[A-Za-z0-9_\-]{8,}"
    r"|oc_[A-Za-z0-9_\-]{8,}"
    r"|AIza[A-Za-z0-9_\-]{12,}"
    r"|ghp_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"
    r"|Bearer\s+[A-Za-z0-9_\-\.=]{8,}"
    r"|x-api-key\s*:\s*[A-Za-z0-9_\-\.=]{8,}"
    r"|(?:api[_-]?key|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9_\-\.=]{8,}['\"]?"
    r")",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Mask potential tokens or API keys before writing logs or diagnostics."""
    if not text:
        return text
    return _SECRET_PATTERN.sub("[REDACTED]", text)


def mask_secret(value: str | None) -> str:
    """Return a short non-sensitive presence indicator for diagnostics."""
    if not value:
        return "<missing>"
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-3:]}"


@dataclass(frozen=True)
class CredentialRef:
    """Reference to an API key or token without storing plaintext in config."""

    env: str | None = None
    env_file: str | None = None
    command: str | None = None
    timeout_seconds: float = 5.0

    def is_configured(self) -> bool:
        return bool(self.env or self.command)

    def describe(self) -> str:
        parts: list[str] = []
        if self.env:
            parts.append(f"env:{self.env}")
        if self.env_file:
            parts.append(f"env_file:{self.env_file}")
        if self.command:
            parts.append("command:<configured>")
        return ", ".join(parts) if parts else "none"

    def resolve(self) -> str | None:
        secret, _ = resolve_credential(self)
        return secret


def read_key_from_env_file(env_file: str, var_name: str) -> str | None:
    """Parse a dotenv-style file in memory for a single variable name (supports UTF-8 BOM & export)."""
    path = Path(env_file).expanduser()
    try:
        if not path.is_file():
            return None
        content = path.read_text(encoding="utf-8-sig", errors="ignore")
    except OSError:
        return None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == var_name:
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val or None
    return None


def resolve_credential(ref: CredentialRef | None) -> tuple[str | None, str]:
    """Resolve a credential reference to (secret_or_none, source_description)."""
    if ref is None or not ref.is_configured():
        return None, "unconfigured"

    if ref.env:
        val = os.environ.get(ref.env, "").strip()
        if val:
            return val, f"env:{ref.env}"
        if ref.env_file:
            file_val = read_key_from_env_file(ref.env_file, ref.env)
            if file_val:
                return file_val, f"env_file:{ref.env_file}#{ref.env}"

    if ref.command:
        try:
            argv = shlex.split(ref.command)
            if not argv:
                return None, "command_empty"
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=ref.timeout_seconds,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip(), "command"
            return None, f"command_failed(exit={proc.returncode})"
        except Exception as exc:
            return None, f"command_error({type(exc).__name__})"

    return None, "missing"
