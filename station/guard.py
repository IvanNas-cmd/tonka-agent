#!/usr/bin/env python3
"""
Security guard hook for personal AI Station and tonka_agent.
Blocks access to .env files, private keys/credentials, secret exfiltration,
and destructive commands (rm -rf and variants).

Usage as standalone PreToolUse hook (reads JSON from stdin):
    python3 guard.py --hook
Exit code 0 = allowed, exit code 2 = blocked (reason printed to stderr).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""
    rule: str = ""


# Exact secret/key filenames (case-insensitive)
_FORBIDDEN_BASENAMES = {
    ".env",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    "authorized_keys",
    "known_hosts",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "google_credentials.json",
    "google_token.json",
    "token.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
}

# Forbidden file extensions
_FORBIDDEN_EXTENSIONS = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".ppk",
    ".session",
    ".session-journal",
}

# Allowed non-secret template names
_ALLOWED_ENV_TEMPLATES = {
    ".env.example",
    ".env.sample",
    ".env.template",
}

# Secret value regexes (for outbound args and redaction)
_SECRET_VALUE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9\-_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")),
]

# Shell env-var names that indicate secrets
_SECRET_ENV_VAR_RE = re.compile(
    r"\$\{?[A-Za-z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL)[A-Za-z0-9_]*\}?",
    re.IGNORECASE,
)

# Shell command separators
_CMD_SPLIT_RE = re.compile(r"(?:&&|\|\||[;\n|])")


def _is_forbidden_filename(name: str) -> tuple[bool, str]:
    low = name.strip().lower()
    if not low:
        return False, ""
    if low in _ALLOWED_ENV_TEMPLATES:
        return False, ""
    if low == ".env" or low.startswith(".env.") or low.endswith(".env"):
        return True, f"Доступ к файлу окружения '{name}' запрещён правилом .env"
    if low in _FORBIDDEN_BASENAMES:
        return True, f"Доступ к файлу ключей/секретов '{name}' запрещён"
    for ext in _FORBIDDEN_EXTENSIONS:
        if low.endswith(ext):
            return True, f"Доступ к файлу ключа/сессии '{name}' ({ext}) запрещён"
    if "service_account" in low and low.endswith(".json"):
        return True, f"Доступ к сервисному ключу '{name}' запрещён"
    return False, ""


def check_path(path_str: str) -> GuardDecision:
    """Check whether a filesystem path targets .env, keys, or secrets."""
    raw = (path_str or "").strip()
    if not raw:
        return GuardDecision(True)

    # Check both raw path components and resolved symlink path
    candidates: list[Path] = [Path(raw)]
    try:
        expanded = Path(os.path.expanduser(raw))
        candidates.append(expanded)
        resolved = expanded.resolve(strict=False)
        candidates.append(resolved)
    except Exception:
        pass

    for p in candidates:
        parts = [part for part in p.parts if part not in ("/", "\\", "")]
        # Block ~/.ssh, ~/.aws, ~/.gnupg directories
        lowered = [pt.lower() for pt in parts]
        for sensitive_dir in (".ssh", ".aws", ".gnupg"):
            if sensitive_dir in lowered:
                return GuardDecision(
                    False,
                    f"Доступ к директории секретов '{sensitive_dir}' запрещён",
                    rule="forbidden_key_dir",
                )
        for part in parts:
            blocked, msg = _is_forbidden_filename(part)
            if blocked:
                return GuardDecision(False, msg, rule="forbidden_path")

    return GuardDecision(True)


def safe_resolve_within(root_dir: str | Path, target: str) -> tuple[Path | None, GuardDecision]:
    """Resolve `target` strictly inside `root_dir` (blocking traversal, symlink escapes, .env/keys)."""
    root = Path(root_dir).resolve()
    raw = (target or "").strip()
    if not raw:
        return None, GuardDecision(False, "Пустой путь к файлу", rule="empty_path")

    # Reject raw traversal / secret path before resolving
    path_dec = check_path(raw)
    if not path_dec.allowed:
        return None, path_dec

    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate

    try:
        resolved = candidate.resolve(strict=False)
    except Exception as exc:
        return None, GuardDecision(False, f"Некорректный путь: {exc}", rule="invalid_path")

    if not resolved.is_relative_to(root):
        return None, GuardDecision(
            False,
            f"Выход за пределы разрешённой папки '{root.name}' запрещён",
            rule="path_traversal",
        )

    resolved_dec = check_path(str(resolved))
    if not resolved_dec.allowed:
        return None, resolved_dec

    return resolved, GuardDecision(True)


def _segment_has_rm_rf(tokens: list[str]) -> bool:
    """Detect `rm` invoked with both recursive and force flags in any form."""
    if not tokens:
        return False

    # Strip leading wrappers: sudo, env, command, nice, timeout, etc.
    idx = 0
    wrappers = {"sudo", "env", "command", "nohup", "nice", "time", "xargs"}
    while idx < len(tokens):
        tok = tokens[idx]
        base = os.path.basename(tok)
        if base in wrappers:
            idx += 1
            # skip wrapper flags like sudo -u root or xargs -0
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if "=" in tok and not tok.startswith("-"):
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return False

    cmd = os.path.basename(tokens[idx])
    if cmd != "rm":
        return False

    has_r = False
    has_f = False
    for arg in tokens[idx + 1 :]:
        if arg == "--":
            break
        if arg in ("--recursive",):
            has_r = True
        elif arg in ("--force",):
            has_f = True
        elif arg.startswith("-") and not arg.startswith("--"):
            flags = arg[1:]
            if "r" in flags or "R" in flags:
                has_r = True
            if "f" in flags:
                has_f = True
    return has_r and has_f


def check_command(command: str) -> GuardDecision:
    """Inspect a shell command for rm -rf, .env access, key reading, or secret dumping."""
    cmd = (command or "").strip()
    if not cmd:
        return GuardDecision(True)

    # 1. Check inline destructive Python/disk commands
    lowered = cmd.lower()
    if re.search(r"\bshutil\.rmtree\s*\(", cmd):
        return GuardDecision(False, "Команда shutil.rmtree заблокирована хуком безопасности", rule="destructive_rm")
    if re.search(r"\bfind\b[^\n;|&]*\s-delete\b", cmd):
        return GuardDecision(False, "Команда find -delete заблокирована хуком безопасности", rule="destructive_rm")
    if re.search(r"\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+[^\n]*\bof=/dev/", lowered):
        return GuardDecision(False, "Разрушительная дисковая команда заблокирована", rule="destructive_disk")

    # 2. Check raw regex for rm -rf inside nested subshells / quotes (e.g. bash -c "rm -rf ...")
    if re.search(
        r"(?:^|[\s'\"`;|&(])(?:/(?:usr/)?bin/)?rm\s+(?:-[A-Za-z]*[rR][A-Za-z]*f|-[A-Za-z]*f[A-Za-z]*[rR]|(?:-[A-Za-z]*[rR]\s+-[A-Za-z]*f)|(?:-[A-Za-z]*f\s+-[A-Za-z]*[rR])|--recursive[^\n;|&]*--force|--force[^\n;|&]*--recursive)",
        cmd,
    ):
        return GuardDecision(False, "Команда rm -rf (и её варианты) запрещена хуком безопасности", rule="rm_rf")

    # 3. Check secret env var expansion
    if _SECRET_ENV_VAR_RE.search(cmd):
        return GuardDecision(False, "Чтение/вывод секретных переменных окружения запрещено", rule="secret_env_var")

    # 4. Split by shell operators and inspect tokens per segment
    for segment in _CMD_SPLIT_RE.split(cmd):
        seg = segment.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()

        if _segment_has_rm_rf(tokens):
            return GuardDecision(False, "Команда rm -rf запрещена хуком безопасности", rule="rm_rf")

        # Block bare `env` / `printenv` / `export -p` dumping all secrets
        if tokens:
            first = os.path.basename(tokens[0])
            if first == "printenv":
                return GuardDecision(False, "Команда printenv запрещена (утечка секретов)", rule="secret_env_dump")
            if first == "env" and (len(tokens) == 1 or tokens[1].startswith("-")):
                return GuardDecision(False, "Вывод окружения через env запрещён", rule="secret_env_dump")
            if first == "export" and (len(tokens) == 1 or "-p" in tokens[1:]):
                return GuardDecision(False, "Вывод переменных через export запрещён", rule="secret_env_dump")

        # Inspect every token for .env or key paths
        for tok in tokens:
            cleaned = tok.strip("'\"`()[]{}<>,;")
            if not cleaned or cleaned.startswith("-"):
                continue
            # Also check right side of key=value or redirections like <.env
            sub_candidates = [cleaned]
            if "=" in cleaned:
                sub_candidates.append(cleaned.split("=", 1)[1])
            for sub in sub_candidates:
                sub_clean = sub.lstrip("<>")
                if not sub_clean:
                    continue
                dec = check_path(sub_clean)
                if not dec.allowed:
                    return GuardDecision(False, dec.reason, rule="command_secret_path")

    # 5. Check raw secret literals in command
    sec_dec = check_secret_text(cmd)
    if not sec_dec.allowed:
        return sec_dec

    return GuardDecision(True)


def check_secret_text(text: str) -> GuardDecision:
    """Detect raw private keys or API tokens in text."""
    s = text or ""
    for rule_name, pattern in _SECRET_VALUE_PATTERNS:
        if pattern.search(s):
            return GuardDecision(
                False,
                f"Обнаружен ключ/секрет в данных ({rule_name}) — передача заблокирована",
                rule=f"secret_literal:{rule_name}",
            )
    return GuardDecision(True)


def redact_secrets(text: str) -> str:
    """Redact any accidental API keys/tokens/private keys from outputs."""
    out = text or ""
    out = re.sub(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        "[REDACTED_PRIVATE_KEY]",
        out,
    )
    for _, pattern in _SECRET_VALUE_PATTERNS:
        out = pattern.sub("[REDACTED_SECRET]", out)
    return out


def check_tool_call(tool_name: str, args: dict[str, Any] | None) -> GuardDecision:
    """Unified PreToolUse check for both AI Station and tonka_agent."""
    args = args or {}
    tname = (tool_name or "").strip().lower()

    # Command tools
    if tname in ("run_bash", "run_mac", "bash", "shell", "run_command", "exec"):
        cmd = str(args.get("command") or args.get("cmd") or args.get("CommandLine") or "")
        return check_command(cmd)

    # Path-bearing tools
    for key in ("path", "file_path", "local_path", "input_path", "target", "Path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            dec = check_path(val)
            if not dec.allowed:
                return dec

    # List of paths (e.g. image_paths)
    for key in ("image_paths", "paths"):
        vals = args.get(key)
        if isinstance(vals, list):
            for v in vals:
                if isinstance(v, str):
                    dec = check_path(v)
                    if not dec.allowed:
                        return dec

    # Outbound text/message tools: prevent leaking raw keys/tokens
    if tname in ("telegram_send", "write_file", "gdocs", "gsheets", "gcalendar", "gforms", "send_file"):
        for key in ("message_text", "text", "content", "description", "values_json", "caption"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                dec = check_secret_text(val)
                if not dec.allowed:
                    return dec

    # Reminder/watcher cmd target
    if tname == "reminder_and_tracker" and str(args.get("kind", "")).lower() == "cmd":
        dec = check_command(str(args.get("target", "")))
        if not dec.allowed:
            return dec

    return GuardDecision(True)


def _run_hook_stdin() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"guard: invalid JSON payload: {exc}", file=sys.stderr)
        return 2

    tool_name = str(payload.get("tool_name") or payload.get("name") or "")
    tool_input = payload.get("tool_input") or payload.get("args") or {}
    if not isinstance(tool_input, dict):
        tool_input = {}

    dec = check_tool_call(tool_name, tool_input)
    if not dec.allowed:
        print(f"BLOCKED [{dec.rule}]: {dec.reason}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Station security guard hook")
    parser.add_argument("--hook", action="store_true", help="Read PreToolUse JSON from stdin")
    parser.add_argument("--check-cmd", type=str, help="Check a shell command")
    parser.add_argument("--check-path", type=str, help="Check a file path")
    ns = parser.parse_args(argv)

    if ns.hook:
        return _run_hook_stdin()
    if ns.check_cmd is not None:
        dec = check_command(ns.check_cmd)
        if not dec.allowed:
            print(f"BLOCKED [{dec.rule}]: {dec.reason}", file=sys.stderr)
            return 2
        print("ALLOWED")
        return 0
    if ns.check_path is not None:
        dec = check_path(ns.check_path)
        if not dec.allowed:
            print(f"BLOCKED [{dec.rule}]: {dec.reason}", file=sys.stderr)
            return 2
        print("ALLOWED")
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
