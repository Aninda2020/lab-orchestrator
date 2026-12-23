#!/usr/bin/env python3
"""
Production-grade, zero-timeout, multi-week 4-tier scientific multi-agent orchestrator.

Designed for detached execution on Linux workstations inside
named tmux sessions (`lab_<job_id>`), with atomic checkpointing, unlimited exponential-
backoff retries for transient LLM quota/network errors, seamless checkpoint resume,
and clean cross-model collaboration between Antigravity/Gemini (`agy`), Claude (`claude_cli`),
native long-running compute (`shell`), and companion desktop apps (`external_handoff`).

Python standard library only (Python 3.10+). Zero external dependencies.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl  # type: ignore[attr-defined]
except ImportError:
    fcntl = None  # Windows

try:
    import msvcrt  # type: ignore[attr-defined]
except ImportError:
    msvcrt = None  # POSIX


ORCHESTRATOR_HOME = Path(
    os.environ.get("LAB_ORCH_HOME", str(Path.home() / ".lab-orchestrator"))
).expanduser()
JOBS_INDEX_PATH = ORCHESTRATOR_HOME / "jobs_index.json"

STAGES_ORDER = ("01_plan", "02_scientists", "03_qc", "04_final")

DEFAULT_AGY_MODELS = {
    "01_plan": "gemini-4-neon-high",
    "02_scientists": "gemini-4-neon-high",
    "03_qc": "gemini-4-neon-xhigh",
    "04_final": "gemini-4-neon-high",
}


def resolve_agy_model(stage: str, task: Dict[str, Any], spec: Dict[str, Any]) -> str:
    """Resolve default Gemini model for an `agy` task and block `claude-*` unless explicitly allowed."""
    model = str(task.get("model") or DEFAULT_AGY_MODELS.get(stage, "gemini-4-neon-high")).strip()
    allow_partner = bool(
        task.get("allow_non_gemini_on_agy")
        or spec.get("allow_non_gemini_on_agy")
        or os.environ.get("LAB_ORCH_ALLOW_PARTNER_MODELS") == "1"
    )
    if not allow_partner and model.lower().startswith("claude"):
        raise ValueError(
            f"Refusing Claude model '{model}' on backend 'agy' (task '{task.get('task_id')}'). "
            "Keep Gemini models on 'agy' and route Claude tasks via 'external_handoff' (Claude Science) "
            "or 'claude_cli' (or set allow_non_gemini_on_agy=true to override)."
        )
    return model


_CLAUDE_WORD_RE = re.compile(r"(?<![a-z])(?:opus|sonnet|haiku|fable)(?![a-z])", re.IGNORECASE)
_GEMINI_WORD_RE = re.compile(r"(?<![a-z])(?:neon|carbon|hydrogen|helium)-(?:low|medium|high|xhigh)(?![a-z])", re.IGNORECASE)


def _normalize_family(value: Any, default: str = "external") -> str:
    """Map a free-text family label (e.g. 'ClaudeScience', 'Opus 5', 'GeminiCLI') to 'claude' or 'gemini'."""
    if not isinstance(value, str):
        return default
    s = value.strip().lower()
    if not s:
        return default
    is_claude = ("claude" in s) or ("anthropic" in s) or bool(_CLAUDE_WORD_RE.search(s))
    is_gemini = ("gemini" in s) or ("antigravity" in s) or bool(_GEMINI_WORD_RE.search(s))
    if is_claude and is_gemini:
        return default
    if is_claude:
        return "claude"
    if is_gemini:
        return "gemini"
    return s


def _infer_model_family(stage: str, task: Dict[str, Any], spec: Dict[str, Any]) -> str:
    """Infer the model family ('gemini', 'claude', 'shell', 'external') for cross-model QC checks.

    `agy` and `claude_cli` tasks are always classified from the backend and model, so a spec cannot
    relabel them. `model_family` is honoured only for `shell` and `external_handoff` tasks.
    Any unrecognized `target_app` on `external_handoff` counts as `'external'`.
    """
    backend = task.get("backend")
    if backend == "agy":
        model = str(task.get("model") or DEFAULT_AGY_MODELS.get(stage, "gemini-4-neon-high")).strip().lower()
        if model.startswith("claude"):
            return "claude"
        return "gemini"
    if backend == "claude_cli":
        return "claude"
    explicit = task.get("model_family")
    if backend == "shell":
        return _normalize_family(explicit, "shell")
    if backend == "external_handoff":
        if isinstance(explicit, str) and explicit.strip():
            return _normalize_family(explicit, "external")
        norm_target = _normalize_family(task.get("target_app"), "external")
        return norm_target if norm_target in ("claude", "gemini") else "external"
    return "unknown"


class _QuotaPausedError(Exception):
    """Raised when continuous transient retry wait reaches max_retry_minutes."""


def _unwrap_qc_json(data: Any) -> Any:
    """Extract QC JSON payload from direct dict or agy/claude wrapper (`response` or `result`).

    If a wrapper response contains multiple distinct QC JSON blocks (for example a draft pass
    block followed by a final fail block), return an ambiguous sentinel so Stage 3 QC blocks.
    """
    if not isinstance(data, dict):
        return data
    if isinstance(data.get("claims"), list):
        return data

    def _is_qc_dict(obj: Any) -> bool:
        return isinstance(obj, dict) and (
            isinstance(obj.get("claims"), list) or "overall_status" in obj
        )

    for key in ("response", "result"):
        raw = data.get(key)
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if len(re.findall(r'"overall_status"\s*:', text, flags=re.IGNORECASE)) > 1:
            return {
                "overall_status": "ambiguous",
                "claims": [],
                "error": "Multiple overall_status blocks detected in response.",
            }
        # 1. Direct JSON object with no surrounding prose
        try:
            direct = json.loads(text)
            if isinstance(direct, dict):
                return direct
        except Exception:
            pass

        # 2. Scan all fenced JSON blocks
        found_qc: List[Dict[str, Any]] = []
        seen_serialized: set[str] = set()
        for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE):
            try:
                inner = json.loads(m.group(1).strip())
                if _is_qc_dict(inner):
                    sig = json.dumps(inner, sort_keys=True)
                    if sig not in seen_serialized:
                        seen_serialized.add(sig)
                        found_qc.append(inner)
            except Exception:
                pass

        if len(found_qc) > 1:
            return {
                "overall_status": "ambiguous",
                "claims": [],
                "error": f"Multiple ({len(found_qc)}) distinct QC JSON blocks found in response.",
            }
        if len(found_qc) == 1:
            return found_qc[0]

        # 3. Fallback: scan top-level JSON objects embedded in prose
        decoder = json.JSONDecoder()
        pos = 0
        while pos < len(text):
            brace_idx = text.find("{", pos)
            if brace_idx == -1:
                break
            try:
                inner, end_pos = decoder.raw_decode(text, brace_idx)
                pos = max(end_pos, brace_idx + 1)
                if _is_qc_dict(inner):
                    sig = json.dumps(inner, sort_keys=True)
                    if sig not in seen_serialized:
                        seen_serialized.add(sig)
                        found_qc.append(inner)
            except Exception:
                pos = brace_idx + 1

        if len(found_qc) > 1:
            return {
                "overall_status": "ambiguous",
                "claims": [],
                "error": f"Multiple ({len(found_qc)}) distinct QC JSON blocks found in response.",
            }
        if len(found_qc) == 1:
            return found_qc[0]
    return data

DEFAULT_BACKOFF_SCHEDULE = [30, 60, 300, 900, 1800]  # 30s -> 1m -> 5m -> 15m -> 30m cap
HEARTBEAT_INTERVAL_SEC = 15
# Windows: how long a status-changing state.json write waits for a transient lock (antivirus, OneDrive, indexers)
STATE_SAVE_WIN_RETRY_SEC = 300.0
# Windows: heartbeats are best-effort and must not stall the worker loop
HEARTBEAT_WIN_RETRY_SEC = 2.0
# Windows: once a stop is requested, all intermediate saves together may wait this long, and the final save as long again
STOP_SAVE_WIN_RETRY_SEC = 2.0
DEFAULT_EXTERNAL_POLL_SEC = 30

# Patterns indicating transient API/network/quota failures eligible for unlimited retry
TRANSIENT_ERROR_PATTERNS = [
    r"\b429\b",
    r'"code"\s*:\s*(?:429|50[0234]|529)\b',
    r"rate[\s_-]*limit",
    r"too many requests",
    r"(?:api|usage|token|request|billing|current|individual)[\s_-]*quota",
    r"(?<!disk\s)(?<!filesystem\s)(?<!storage\s)\bquota[\s_-]*(?:exceeded|reached|limit|exhausted)",
    r"exceeded\s+your\s+(?:current\s+)?quota",
    r"resource[\s_-]*exhausted",
    r"(?:^|[\n\r])\s*(?:529\s+)?overloaded\s*[.!]?\s*(?:$|[\n\r])",
    r"(?:server|model|api|service|system|backend)[\s_-]+(?:is\s+)?overloaded|overloaded_error",
    r"\b529\s+overloaded\b",
    r"(?:http(?:/[0-9.]+)?|api\s+error|error\s+code|status(?:\s+code)?|response)[\s:=_-]*529\b",
    r"no\s+capacity\s+available|(?:server|model|api|service)[\s_-]*(?:is\s+)?at\s+capacity",
    r"\b50[0234]\s+(?:internal\s+server\s+error|bad\s+gateway|service\s+unavailable|unavailable|gateway\s+timeout)\b",
    r"(?:http(?:/[0-9.]+)?|api\s+error|error\s+code|status(?:\s+code)?|response)[\s:=_-]*50[0234]\b",
    r"\berror[\s:=_-]+50[0234]\s*(?:$|[.!?\n]|internal|bad|service|unavailable|gateway)",
    r"service unavailable",
    r"bad gateway",
    r"gateway timeout",
    r"temporarily unavailable",
    r"connection reset",
    r"connection refused",
    r"connection timed out",
    r"read timed out",
    r"request timed out",
    r"operation timed out",
    r"context deadline exceeded",
    r"network is unreachable",
    r"temporary failure in name resolution",
    r"econnreset",
    r"etimedout",
    r"try again",
]

# Patterns indicating non-retryable local setup/auth errors (surface immediately)
FATAL_ERROR_PATTERNS = [
    r"not signed in",
    r"please run ['\"]?agy login",
    r"authentication required",
    r"invalid api key",
    r"unknown flag",
    r"flag provided but not defined",
    r"no such file or directory.*(agy|claude)",
]


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    try:
        return dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def human_age(ts: Optional[str]) -> str:
    parsed = parse_iso(ts)
    if not parsed:
        return "-"
    delta = max(0, int((dt.datetime.now(dt.timezone.utc) - parsed).total_seconds()))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m{delta % 60:02d}s"
    if delta < 86400:
        return f"{delta // 3600}h{(delta % 3600) // 60:02d}m"
    return f"{delta // 86400}d{(delta % 86400) // 3600:02d}h"


def human_duration(start_ts: Optional[str], end_ts: Optional[str]) -> str:
    s = parse_iso(start_ts)
    if not s:
        return "-"
    e = parse_iso(end_ts) or dt.datetime.now(dt.timezone.utc)
    delta = max(0, int((e - s).total_seconds()))
    if delta < 60:
        return f"{delta}s"
    if delta < 3600:
        return f"{delta // 60}m{delta % 60:02d}s"
    if delta < 86400:
        return f"{delta // 3600}h{(delta % 3600) // 60:02d}m"
    return f"{delta // 86400}d{(delta % 86400) // 3600:02d}h"


def atomic_write_text(
    path: Path,
    content: str,
    win_retry_sec: float = 5.0,
    stop_deadline: Optional[Callable[[], Optional[float]]] = None,
    on_wait: Optional[Callable[[], None]] = None,
) -> None:
    """Write `content` atomically. On Windows, retry a locked destination for up to `win_retry_sec`.

    `stop_deadline()` returns None normally, or a `time.monotonic()` deadline once a stop was requested (Ctrl+C
    or `cancel`). The wait then ends at that deadline, so a long file lock never holds up a stop request.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except PermissionError:
        if os.name == "nt":
            replaced = False
            if on_wait is not None:
                try:
                    on_wait()
                except Exception:
                    pass
            deadline = time.monotonic() + max(0.2, float(win_retry_sec))
            attempt = 0
            while time.monotonic() < deadline:
                attempt += 1
                time.sleep(min(0.15, 0.02 * attempt))
                if stop_deadline is not None:
                    stop_at = stop_deadline()
                    if stop_at is not None:
                        deadline = min(deadline, stop_at)
                try:
                    os.replace(tmp_name, path)
                    replaced = True
                    break
                except PermissionError:
                    continue
            if replaced:
                return
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any, win_retry_sec: float = 5.0) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False) + "\n", win_retry_sec=win_retry_sec)


def _read_text_auto_encoding(path: Path) -> str:
    """Read a text file handling UTF-8, UTF-8 with BOM, and UTF-16 LE/BE (e.g. Windows PowerShell `>`)."""
    if os.name == "nt":
        deadline = time.monotonic() + 3.0
        attempt = 0
        while True:
            try:
                raw = path.read_bytes()
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                attempt += 1
                time.sleep(min(0.1, 0.02 * attempt))
    else:
        raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    return raw.decode("utf-8")


def read_json(path: Path) -> Any:
    return json.loads(_read_text_auto_encoding(path))


def _configure_stdio_utf8() -> None:
    """Ensure stdout/stderr use UTF-8 on Windows redirected pipes so Unicode logs never crash with charmap errors."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def safe_substitute(template: str, variables: Dict[str, str]) -> str:
    """Substitute only known {key} placeholders without touching JSON braces."""
    out = template
    for k, v in variables.items():
        out = out.replace("{" + k + "}", v)
    return out


def safe_shell_substitute(template: str, variables: Dict[str, str]) -> str:
    """Substitute {key} placeholders in a shell command string safely according to quote context."""
    if not variables:
        return template
    pattern = re.compile("|".join(re.escape("{" + k + "}") for k in variables))

    def _quote_state_at(pos: int) -> str:
        # Stack entries: "single", "double", "cmdsub"
        stack: List[str] = []
        pending_heredocs: List[Tuple[str, bool]] = []
        i = 0
        escaped = False
        in_comment = False
        while i < pos:
            ch = template[i]
            if in_comment:
                if ch == "\n":
                    in_comment = False
                    # If heredocs were queued on this line, consume their bodies now
                    i += 1
                    while pending_heredocs and i < pos:
                        delim, strip_tabs = pending_heredocs.pop(0)
                        while i < pos:
                            nl = template.find("\n", i)
                            line_end = nl if nl != -1 else len(template)
                            line_txt = template[i:line_end].rstrip("\r")
                            check_txt = line_txt.lstrip("\t") if strip_tabs else line_txt
                            i = line_end + 1 if nl != -1 else len(template)
                            if check_txt == delim:
                                break
                    continue
                i += 1
                continue
            top = stack[-1] if stack else "none"
            if top == "single":
                if ch == "'":
                    stack.pop()
                i += 1
                continue
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if top == "double":
                if ch == '"':
                    stack.pop()
                    i += 1
                    continue
                if ch == "$" and i + 1 < pos and template[i + 1] == "(":
                    stack.append("cmdsub")
                    i += 2
                    continue
                i += 1
                continue
            # Top is "none" or "cmdsub" (unquoted shell context)
            if ch == "\n" and pending_heredocs:
                i += 1
                while pending_heredocs and i < pos:
                    delim, strip_tabs = pending_heredocs.pop(0)
                    while i < pos:
                        nl = template.find("\n", i)
                        line_end = nl if nl != -1 else len(template)
                        line_txt = template[i:line_end].rstrip("\r")
                        check_txt = line_txt.lstrip("\t") if strip_tabs else line_txt
                        i = line_end + 1 if nl != -1 else len(template)
                        if check_txt == delim:
                            break
                continue
            if ch == "#" and (i == 0 or template[i - 1] in (" ", "\t", "\n", ";")):
                in_comment = True
                i += 1
                continue
            # Detect bash heredoc operator `<<` or `<<-` (not `<<<` here-string)
            if ch == "<" and i + 1 < pos and template[i + 1] == "<" and not (i + 2 < len(template) and template[i + 2] == "<"):
                j = i + 2
                strip_tabs = False
                if j < len(template) and template[j] == "-":
                    strip_tabs = True
                    j += 1
                while j < len(template) and template[j] in (" ", "\t"):
                    j += 1
                m_del = re.match(r"""(?:'([^']+)'|"([^"]+)"|\\?([A-Za-z0-9_.-]+))""", template[j:])
                if m_del:
                    delim = m_del.group(1) or m_del.group(2) or m_del.group(3)
                    pending_heredocs.append((delim, strip_tabs))
                    i = j + m_del.end()
                    continue
            if ch == "'":
                stack.append("single")
                i += 1
                continue
            if ch == '"':
                stack.append("double")
                i += 1
                continue
            if ch == "$" and i + 1 < pos and template[i + 1] == "(":
                stack.append("cmdsub")
                i += 2
                continue
            if ch == ")" and top == "cmdsub":
                stack.pop()
                i += 1
                continue
            i += 1
        top = stack[-1] if stack else "none"
        return top if top in ("single", "double") else "none"

    def _repl(match: re.Match) -> str:
        token = match.group(0)
        val = variables[token[1:-1]]
        state = _quote_state_at(match.start())
        if state == "single":
            return val.replace("'", "'\\''")
        if state == "double":
            return (
                val.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("$", "\\$")
                .replace("`", "\\`")
            )
        return shlex.quote(val)

    return pattern.sub(_repl, template)


_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")
_PS_DOUBLE_QUOTES = ('"', "\u201c", "\u201d", "\u201e")
# Characters that end an unquoted PowerShell word (argument or expression token)
_PS_WORD_SEPS = set(" \t\r\n;|&<>(),{}") | set(_PS_SINGLE_QUOTES) | set(_PS_DOUBLE_QUOTES)
# Characters after which `#` starts a line comment
_PS_COMMENT_PRECEDERS = set(" \t\r\n;(){|&,")


def _ps_escape_single(val: str) -> str:
    out = val
    for q in _PS_SINGLE_QUOTES:
        out = out.replace(q, q + q)
    return out


def _ps_escape_double(val: str) -> str:
    out = val.replace("`", "``").replace("$", "`$")
    for q in _PS_DOUBLE_QUOTES:
        out = out.replace(q, "`" + q)
    return out


def safe_powershell_substitute(template: str, variables: Dict[str, str]) -> str:
    """Substitute {key} placeholders in a PowerShell command string safely according to parse context.

    - Inside '...' or @'...'@ strings, values are inserted literally (smart quotes doubled where needed).
    - Inside "..." or @"..."@ strings, values are escaped so `$`, backticks, and quotes stay literal.
      Placeholders inside `$( ... )` sub-expressions are treated as code.
    - In an unquoted word, any text before the first placeholder stays bare and the remainder of the
      word is quoted as one string, so `$out={output_file}`, `--out={output_file}`, `-Path:{output_file}`,
      `{run_dir}/x.json`, and `{output_file}.bak` each remain a single correct token. Words end at
      whitespace and at `; | & < > ( ) , { }` and quotes, so arrays and script blocks are preserved.
    - `${name}` is a PowerShell braced variable, not a placeholder. Comments are left untouched.
    """
    if not variables:
        return template
    n = len(template)

    def ph_at(i: int) -> Optional[Tuple[str, int]]:
        if template[i] != "{" or (i > 0 and template[i - 1] == "$"):
            return None
        j = template.find("}", i + 1)
        if j == -1:
            return None
        key = template[i + 1 : j]
        if key in variables:
            return key, j + 1
        return None

    def braced_var_end(i: int) -> int:
        # template[i] == "$" and template[i + 1] == "{"; return index just past the closing brace
        j = i + 2
        while j < n:
            if template[j] == "`" and j + 1 < n:
                j += 2
                continue
            if template[j] == "}":
                return j + 1
            j += 1
        return n

    def at_line_start(i: int) -> bool:
        return i == 0 or template[i - 1] == "\n"

    def is_here_start(i: int) -> bool:
        # `@'` or `@"` followed only by spaces/tabs before the end of the line
        if template[i] != "@" or i + 1 >= n:
            return False
        if template[i + 1] not in _PS_SINGLE_QUOTES and template[i + 1] not in _PS_DOUBLE_QUOTES:
            return False
        k = i + 2
        while k < n and template[k] in (" ", "\t", "\r"):
            k += 1
        return k < n and template[k] == "\n"

    def unescape_sq_inner(text: str) -> str:
        out_c: List[str] = []
        k = 0
        while k < len(text):
            if text[k] in _PS_SINGLE_QUOTES and k + 1 < len(text) and text[k + 1] in _PS_SINGLE_QUOTES:
                out_c.append(text[k])
                k += 2
                continue
            out_c.append(text[k])
            k += 1
        return "".join(out_c)

    def parse_here(i: int) -> Tuple[str, int]:
        # template[i] == "@" followed by a quote char, optional spaces/tabs, then a newline
        q = template[i + 1]
        expandable = q in _PS_DOUBLE_QUOTES
        nl = template.find("\n", i)
        out = [template[i : nl + 1]]
        j = nl + 1
        while j < n:
            if at_line_start(j) and j + 1 < n and template[j] in (_PS_DOUBLE_QUOTES if expandable else _PS_SINGLE_QUOTES) and template[j + 1] == "@":
                out.append(template[j : j + 2])
                return "".join(out), j + 2
            ch = template[j]
            if expandable:
                if ch == "`" and j + 1 < n:
                    out.append(template[j : j + 2])
                    j += 2
                    continue
                if ch == "$" and j + 1 < n and template[j + 1] == "(":
                    inner, k = parse_code(j + 2, True)
                    out.append("$(" + inner + (")" if k < n else ""))
                    j = k + 1
                    continue
                if ch == "$" and j + 1 < n and template[j + 1] == "{":
                    k = braced_var_end(j)
                    out.append(template[j:k])
                    j = k
                    continue
            ph = ph_at(j)
            if ph:
                val = variables[ph[0]]
                out.append(_ps_escape_double(val) if expandable else val)
                j = ph[1]
                continue
            out.append(ch)
            j += 1
        return "".join(out), n

    def parse_sq(i: int) -> Tuple[str, int]:
        out = [template[i]]
        j = i + 1
        while j < n:
            ch = template[j]
            if ch in _PS_SINGLE_QUOTES:
                if j + 1 < n and template[j + 1] in _PS_SINGLE_QUOTES:
                    out.append(template[j : j + 2])
                    j += 2
                    continue
                out.append(ch)
                return "".join(out), j + 1
            ph = ph_at(j)
            if ph:
                out.append(_ps_escape_single(variables[ph[0]]))
                j = ph[1]
                continue
            out.append(ch)
            j += 1
        return "".join(out), n

    def parse_dq(i: int) -> Tuple[str, int]:
        out = [template[i]]
        j = i + 1
        while j < n:
            ch = template[j]
            if ch == "`" and j + 1 < n:
                out.append(template[j : j + 2])
                j += 2
                continue
            if ch in _PS_DOUBLE_QUOTES:
                if j + 1 < n and template[j + 1] in _PS_DOUBLE_QUOTES:
                    out.append(template[j : j + 2])
                    j += 2
                    continue
                out.append(ch)
                return "".join(out), j + 1
            if ch == "$" and j + 1 < n and template[j + 1] == "(":
                inner, k = parse_code(j + 2, True)
                out.append("$(" + inner + (")" if k < n else ""))
                j = k + 1
                continue
            if ch == "$" and j + 1 < n and template[j + 1] == "{":
                k = braced_var_end(j)
                out.append(template[j:k])
                j = k
                continue
            ph = ph_at(j)
            if ph:
                out.append(_ps_escape_double(variables[ph[0]]))
                j = ph[1]
                continue
            out.append(ch)
            j += 1
        return "".join(out), n

    def parse_word(i: int) -> Tuple[str, int]:
        # Segments: ("lit", text) bare source chars, ("ph", key) placeholder, ("sub", text) $(...) / ${...},
        # ("sqtext", text) literal text of an adjacent '...' string, ("dqraw", text) inner source of an adjacent "..." string
        segs: List[Tuple[str, str]] = []
        j = i
        while j < n:
            ch = template[j]
            if is_here_start(j):
                break
            if ch == "{":
                ph = ph_at(j)
                if not ph:
                    break
                segs.append(("ph", ph[0]))
                j = ph[1]
                continue
            if ch in _PS_SINGLE_QUOTES or ch in _PS_DOUBLE_QUOTES:
                # A quoted string glued to a word that holds a placeholder is part of the same argument
                # (e.g. {run_dir}'/my file'). Keep `{x}+'y'` as expression-mode concatenation instead.
                if not any(s[0] == "ph" for s in segs) or (segs and segs[-1] == ("lit", "+")):
                    break
                if ch in _PS_SINGLE_QUOTES:
                    raw, k = parse_sq(j)
                    closed = len(raw) > 1 and raw[-1] in _PS_SINGLE_QUOTES
                    segs.append(("sqtext", unescape_sq_inner(raw[1:-1] if closed else raw[1:])))
                else:
                    raw, k = parse_dq(j)
                    closed = len(raw) > 1 and raw[-1] in _PS_DOUBLE_QUOTES
                    segs.append(("dqraw", raw[1:-1] if closed else raw[1:]))
                j = k
                continue
            if ch in _PS_WORD_SEPS:
                break
            if ch == "`":
                if j + 1 < n and template[j + 1] in ("\r", "\n"):
                    break  # line continuation ends the word
                segs.append(("lit", template[j : j + 2]))
                j += 2
                continue
            if ch == "$" and j + 1 < n and template[j + 1] == "(":
                inner, k = parse_code(j + 2, True)
                segs.append(("sub", "$(" + inner + (")" if k < n else "")))
                j = k + 1
                continue
            if ch == "$" and j + 1 < n and template[j + 1] == "{":
                k = braced_var_end(j)
                segs.append(("sub", template[j:k]))
                j = k
                continue
            segs.append(("lit", ch))
            j += 1

        first_ph = next((idx for idx, s in enumerate(segs) if s[0] == "ph"), None)
        if first_ph is None:
            return "".join(s[1] for s in segs), j
        prefix = "".join(s[1] for s in segs[:first_ph])
        rest = segs[first_ph:]
        # Keep a trailing `+` outside the quotes when the word is immediately followed by a string or
        # sub-expression, so expression-mode concatenation such as {run_dir}+'/x' keeps working.
        trailing = ""
        if (
            j < n
            and (template[j] in _PS_SINGLE_QUOTES or template[j] in _PS_DOUBLE_QUOTES or template[j] == "(")
            and rest
            and rest[-1] == ("lit", "+")
        ):
            trailing = "+"
            rest = rest[:-1]
        needs_expansion = any(
            kind in ("sub", "dqraw") or (kind == "lit" and ("$" in text or "`" in text)) for kind, text in rest
        )
        # Never let our quotes fuse with a string that closes right before this word ('a''b' or "a""b").
        prev = template[i - 1] if (i > 0 and not prefix) else ""
        use_double = needs_expansion or prev in _PS_SINGLE_QUOTES
        if use_double:
            parts: List[str] = []
            for kind, text in rest:
                if kind == "ph":
                    parts.append(_ps_escape_double(variables[text]))
                elif kind == "sqtext":
                    parts.append(_ps_escape_double(text))
                else:
                    parts.append(text)
            return prefix + '"' + "".join(parts) + '"' + trailing, j
        body = "".join(_ps_escape_single(variables[t] if k == "ph" else t) for k, t in rest)
        return prefix + "'" + body + "'" + trailing, j

    def parse_code(i: int, until_paren: bool) -> Tuple[str, int]:
        out: List[str] = []
        depth = 0
        j = i
        while j < n:
            ch = template[j]
            if until_paren and ch == ")" and depth == 0:
                return "".join(out), j
            # Here-strings @' ... '@ and @" ... "@
            if is_here_start(j):
                seg, j = parse_here(j)
                out.append(seg)
                continue
            # Block comment <# ... #>
            if ch == "<" and j + 1 < n and template[j + 1] == "#":
                end_blk = template.find("#>", j + 2)
                if end_blk == -1:
                    out.append(template[j:])
                    return "".join(out), n
                out.append(template[j : end_blk + 2])
                j = end_blk + 2
                continue
            # Line comment # ...
            if ch == "#" and (j == 0 or template[j - 1] in _PS_COMMENT_PRECEDERS):
                nl = template.find("\n", j)
                if nl == -1:
                    out.append(template[j:])
                    return "".join(out), n
                out.append(template[j:nl])
                j = nl
                continue
            if ch in _PS_SINGLE_QUOTES:
                seg, j = parse_sq(j)
                out.append(seg)
                continue
            if ch in _PS_DOUBLE_QUOTES:
                seg, j = parse_dq(j)
                out.append(seg)
                continue
            if ch == "(":
                depth += 1
                out.append(ch)
                j += 1
                continue
            if ch == ")":
                depth = max(0, depth - 1)
                out.append(ch)
                j += 1
                continue
            if ch == "{" and not ph_at(j):
                out.append(ch)
                j += 1
                continue
            if ch in _PS_WORD_SEPS and ch != "{":
                out.append(ch)
                j += 1
                continue
            seg, k = parse_word(j)
            if k == j:  # defensive: never stall
                out.append(ch)
                k = j + 1
            out.append(seg)
            j = k
        return "".join(out), n

    result, _ = parse_code(0, False)
    return result


def wrap_powershell_command(body: str) -> str:
    """Wrap a PowerShell task so that it exits with its last native program's code and prints UTF-8.

    Windows PowerShell 5.1 sets `$?` to False when a native program that exited 0 wrote to a redirected stderr
    (`2>`, `2>&1`). That counts as success, while a failed cmdlet or `throw` still exits 1.
    """
    return (
        "try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch { $Error.Clear() }\n"
        "$global:LASTEXITCODE = 0\n"
        f"{body}\n"
        "$__lo_ok = $?\n"
        "$__lo_lec = $LASTEXITCODE\n"
        "if (-not $__lo_ok) {\n"
        "  if ($__lo_lec -is [int] -and $__lo_lec -ne 0) { exit $__lo_lec }\n"
        "  if ($__lo_lec -eq 0 -and $Error.Count -gt 0 -and \"$($Error[0].FullyQualifiedErrorId)\" -like 'NativeCommandError*') { exit 0 }\n"
        "  exit 1\n"
        "}\n"
        "exit 0"
    )


def _resolve_windows_cmd_shim(exe_path: str) -> Optional[List[str]]:
    """Unwrap a Windows .cmd/.bat launcher into a direct argv that bypasses cmd.exe argument parsing.

    Supports a sibling `.exe`, and standard npm-generated `.cmd` shims whose launch line (the line that
    forwards `%*`) references `%dp0%\\...` or `%~dp0\\...` targets ending in `.exe`, `.js`, `.mjs`, or `.cjs`.
    `.exe` targets run directly. Script targets run through `node.exe`. Returns None if the launcher cannot
    be unwrapped safely.
    """
    p = Path(exe_path)
    if p.suffix.lower() not in (".cmd", ".bat"):
        return [exe_path]
    sibling_exe = p.with_suffix(".exe")
    if sibling_exe.is_file():
        return [str(sibling_exe)]
    try:
        if not p.is_file() or p.stat().st_size > 65536:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # Accept only the two launch-line shapes that npm's cmd-shim writes:
    #   "%dp0%\path\tool.exe"   %*
    #   [endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & [set PATHEXT=%PATHEXT:;.JS;=;% & ]]
    #       "%_prog%"|"%dp0%\node.exe"|node  "%dp0%\path\cli.js" %*
    dp0 = r'%(?:dp0%|~dp0)[\\/]'
    exe_line_re = re.compile(
        r'^\s*@?"' + dp0 + r'([^"\r\n]+?\.exe)"\s+%\*\s*$',
        flags=re.IGNORECASE,
    )
    node_line_re = re.compile(
        r'^\s*(?:endLocal\s*&\s*goto\s+#_undefined_#\s+2>NUL\s*\|\|\s*title\s+%COMSPEC%\s*&\s*'
        r'(?:set\s+PATHEXT=%PATHEXT:;\.JS;=;%\s*&\s*)?)?@?'
        r'(?:"%_prog%"|"' + dp0 + r'node\.exe"|node)\s+"' + dp0 + r'([^"\r\n]+?\.(?:js|mjs|cjs))"\s+%\*\s*$',
        flags=re.IGNORECASE,
    )
    comment_re = re.compile(r"^\s*@?(?:rem(?:\s|$)|::)", flags=re.IGNORECASE)
    candidates: List[str] = []
    for line in text.splitlines():
        if "%*" not in line or comment_re.match(line):
            continue
        m_line = exe_line_re.match(line) or node_line_re.match(line)
        if not m_line:
            return None  # an unrecognised launch line: refuse rather than guess
        rel_raw = m_line.group(1)
        if Path(rel_raw.replace("\\", "/")).name.lower() == "node.exe":
            return None
        candidates.append(rel_raw)
    if len(set(candidates)) != 1:
        return None
    rel = candidates[0].replace("\\", os.sep).replace("/", os.sep)
    parent_resolved = p.parent.resolve()
    try:
        target_path = (parent_resolved / rel).resolve()
        target_path.relative_to(parent_resolved)
    except (OSError, ValueError):
        return None
    if not target_path.is_file():
        return None
    if target_path.suffix.lower() == ".exe":
        return [str(target_path)]
    local_node = parent_resolved / "node.exe"
    if local_node.is_file():
        return [str(local_node), str(target_path)]
    node_which = shutil.which("node.exe") or shutil.which("node")
    if node_which and Path(node_which).suffix.lower() == ".exe" and Path(node_which).is_file():
        return [node_which, str(target_path)]
    return None


def _resolve_llm_executable(name: str, exe_path: str) -> List[str]:
    """Return a safe argv prefix for `agy` or `claude`, rejecting raw Windows .cmd/.bat shims."""
    if os.name == "nt" and Path(exe_path).suffix.lower() in (".cmd", ".bat"):
        unwrapped = _resolve_windows_cmd_shim(exe_path)
        if unwrapped is not None:
            return unwrapped
        raise RuntimeError(
            f"Refusing to run `{name}` through Windows batch launcher '{exe_path}' because cmd.exe "
            "parses metacharacters (`&`, `\"`, `%VAR%`) inside prompts. Install a native `.exe` binary "
            "or a standard npm Node.js shim (with `node.exe` available on PATH)."
        )
    return [exe_path]


def _find_native_windows_bash() -> Optional[str]:
    """Find a native Windows bash (Git Bash / MSYS2), excluding the Windows System32 WSL stub."""
    if os.name != "nt":
        return shutil.which("bash")
    which_bash = shutil.which("bash")
    if which_bash:
        low = str(Path(which_bash).resolve()).lower()
        if "\\windows\\system32\\" not in low and "\\windows\\syswow64\\" not in low and "\\windowsapps\\" not in low:
            return which_bash
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "bash.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "bin" / "bash.exe",
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.extend([
            Path(local_app) / "Programs" / "Git" / "bin" / "bash.exe",
            Path(local_app) / "Programs" / "Git" / "usr" / "bin" / "bash.exe",
        ])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def _resolve_windows_shell(preferred: str = "auto") -> Optional[Tuple[str, str]]:
    """Return (kind, executable) for string-form shell commands on Windows ('bash' or 'powershell')."""
    pref = (preferred or "auto").strip().lower()
    if pref not in ("auto", "bash", "powershell"):
        return None
    if pref in ("auto", "bash"):
        gb = _find_native_windows_bash()
        if gb:
            return ("bash", gb)
        if pref == "bash":
            return None
    ps = shutil.which("pwsh") or shutil.which("powershell") or shutil.which("powershell.exe")
    if ps:
        return ("powershell", ps)
    return None


def _get_kernel32() -> Any:
    """Return a cached kernel32 WinDLL with 64-bit-safe argtypes/restype signatures."""
    if os.name != "nt":
        return None
    cached = getattr(_get_kernel32, "_dll", None)
    if cached is not None:
        return cached
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL

    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL

    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE

    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL

    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL

    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL

    k32.GlobalMemoryStatusEx.argtypes = [wintypes.LPVOID]
    k32.GlobalMemoryStatusEx.restype = wintypes.BOOL

    _get_kernel32._dll = k32
    return k32


class _WindowsJobObject:
    """Win32 Job Object configured with KILL_ON_JOB_CLOSE to bound a worker's full process tree."""

    def __init__(self) -> None:
        self.handle: Optional[int] = None
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = _get_kernel32()
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(
            handle,
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            k32.CloseHandle(handle)
            return
        self.handle = handle

    def assign(self, proc_handle: int) -> bool:
        if not self.handle or os.name != "nt":
            return False
        k32 = _get_kernel32()
        return bool(k32.AssignProcessToJobObject(self.handle, int(proc_handle)))

    def terminate(self, exit_code: int = 1) -> bool:
        if not self.handle or os.name != "nt":
            return False
        k32 = _get_kernel32()
        return bool(k32.TerminateJobObject(self.handle, int(exit_code)))

    def close(self) -> None:
        if self.handle and os.name == "nt":
            try:
                _get_kernel32().CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None


_WIN_CREATE_SUSPENDED = 0x00000004


def _win_resume_process(proc_handle: int, pid: int) -> bool:
    """Resume every thread of a process created with CREATE_SUSPENDED.

    Uses ntdll!NtResumeProcess, falling back to a Toolhelp thread walk with ResumeThread.
    Returns True when the process is running (or has already exited).
    """
    if os.name != "nt":
        return True
    import ctypes
    from ctypes import wintypes

    try:
        ntdll = ctypes.WinDLL("ntdll")
        nt_resume = ntdll.NtResumeProcess
        nt_resume.argtypes = [wintypes.HANDLE]
        nt_resume.restype = ctypes.c_long
        if nt_resume(wintypes.HANDLE(proc_handle)) == 0:
            return True
    except Exception:
        pass

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    k32.Thread32First.restype = wintypes.BOOL
    k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    k32.Thread32Next.restype = wintypes.BOOL
    k32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenThread.restype = wintypes.HANDLE
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snap or snap == INVALID_HANDLE:
        return not is_pid_alive(pid)
    resumed_any = False
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = k32.Thread32First(snap, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                th = k32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if th:
                    try:
                        if k32.ResumeThread(th) != 0xFFFFFFFF:
                            resumed_any = True
                    finally:
                        k32.CloseHandle(th)
            ok = k32.Thread32Next(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return resumed_any or not is_pid_alive(pid)


def _win_terminate_pid(pid: int, exit_code: int = 1) -> bool:
    if os.name != "nt" or pid <= 0:
        return False
    k32 = _get_kernel32()
    PROCESS_TERMINATE = 0x0001
    handle = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return False
    try:
        return bool(k32.TerminateProcess(handle, int(exit_code)))
    finally:
        k32.CloseHandle(handle)


def _win_terminate_tree(pid: int) -> None:
    if os.name != "nt" or pid <= 0:
        return
    tk = shutil.which("taskkill")
    if tk:
        try:
            res = subprocess.run(
                [tk, "/PID", str(int(pid)), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                return
        except Exception:
            pass
    _win_terminate_pid(pid)


def _is_checkpoint_filename(path: Path) -> bool:
    """Return True if the filename contains a checkpoint marker such as .ckp, .ckpt, or .checkpoint."""
    low = path.name.lower()
    return any(marker in low for marker in (".ckp", ".ckpt", ".checkpoint"))


def _get_boot_id() -> Optional[str]:
    """Return Linux boot_id or macOS kern.boottime to prevent cross-reboot PID/PGID reuse kills."""
    boot_path = Path("/proc/sys/kernel/random/boot_id")
    if boot_path.exists():
        try:
            return boot_path.read_text(encoding="utf-8", errors="replace").strip() or None
        except Exception:
            return None
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
    return None


def _pgid_matches_token(pgid: int, proc_token: str) -> bool:
    """Return True iff at least one live process in `pgid` carries `LAB_ORCH_TASK_TOKEN=<proc_token>`."""
    if not proc_token or not Path("/proc").is_dir():
        return False
    needle = f"LAB_ORCH_TASK_TOKEN={proc_token}".encode("utf-8")
    pgid_str = str(pgid)
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                stat_raw = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
                rparen = stat_raw.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_raw[rparen + 2 :].split()
                if len(fields) > 2 and fields[2] == pgid_str:
                    env_bytes = Path(entry.path, "environ").read_bytes()
                    if needle in env_bytes:
                        return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _file_fingerprint(path: Path) -> Optional[Tuple[int, int, int, int, str]]:
    """Return (ino, mtime_ns, ctime_ns, size, sha256_hex) to detect whether a pre-existing file actually changed."""
    if not path.exists() or not path.is_file():
        return None
    try:
        st = path.stat()
        h = hashlib.sha256()
        max_full = 16 * 1024 * 1024
        with open(path, "rb") as fh:
            if st.st_size <= max_full:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            else:
                h.update(fh.read(1024 * 1024))
                fh.seek(max(0, st.st_size - 1024 * 1024))
                h.update(fh.read(1024 * 1024))
                h.update(str(st.st_size).encode("ascii"))
        return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size, h.hexdigest())
    except OSError:
        return None


def _backup_file_copy(path: Path, stage_dir: Path) -> Optional[Path]:
    """Copy a pre-existing file into `<stage_dir>/.stale/` before overwriting it."""
    if not path.exists() or not path.is_file():
        return None
    stale_dir = stage_dir / ".stale"
    stale_dir.mkdir(parents=True, exist_ok=True)
    dest = stale_dir / f"{path.name}.{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"
    try:
        shutil.copy2(str(path), str(dest))
        return dest
    except Exception:
        return None


def _archive_file(path: Path, stage_dir: Path) -> Optional[Path]:
    """Move an obsolete/planted file into `<stage_dir>/.stale/` instead of deleting it."""
    if not path.exists() or not path.is_file():
        return None
    stale_dir = stage_dir / ".stale"
    stale_dir.mkdir(parents=True, exist_ok=True)
    dest = stale_dir / f"{path.name}.{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"
    try:
        path.replace(dest)
        return dest
    except OSError:
        try:
            shutil.move(str(path), str(dest))
            return dest
        except Exception:
            return None


def _get_pid_starttime(pid: Optional[int]) -> Optional[str]:
    """Return process start-time token: Linux /proc/<pid>/stat field 22, POSIX `ps -o lstart=`, or Win32 GetProcessTimes."""
    if not pid or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = _get_kernel32()
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return f"{creation.dwHighDateTime}:{creation.dwLowDateTime}"
            return None
        finally:
            k32.CloseHandle(handle)
    if os.name != "posix":
        return None
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen == -1:
                return None
            fields = raw[rparen + 2 :].split()
            return fields[19] if len(fields) > 19 else None
        except Exception:
            return None
    if Path("/proc").is_dir():
        return None
    ps_bin = shutil.which("ps")
    if not ps_bin:
        return None
    try:
        proc = subprocess.run(
            [ps_bin, "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except Exception:
        pass
    return None


def _terminate_verified_pgid(
    pid: Optional[int],
    expected_starttime: Optional[str],
    grace_sec: float = 2.0,
    pgid: Optional[int] = None,
    expected_boot_id: Optional[str] = None,
    proc_token: Optional[str] = None,
) -> None:
    """Terminate a process group/tree only when verified by PID starttime, boot_id, and (Linux) proc_token."""
    if os.name == "nt":
        if not pid or pid <= 0 or not is_pid_alive(pid):
            return
        cur_start = _get_pid_starttime(pid)
        if not expected_starttime or not cur_start or cur_start != expected_starttime:
            return
        _win_terminate_tree(pid)
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if not is_pid_alive(pid):
                return
            time.sleep(0.1)
        if _get_pid_starttime(pid) == expected_starttime:
            _win_terminate_pid(pid)
        return

    cur_boot = _get_boot_id()
    if cur_boot and expected_boot_id and expected_boot_id != cur_boot:
        return

    target_pgid: Optional[int] = None
    if pid and pid > 0 and is_pid_alive(pid):
        if os.name == "posix":
            cur_start = _get_pid_starttime(pid)
            if not expected_starttime or not cur_start or cur_start != expected_starttime:
                return
        try:
            target_pgid = pgid or os.getpgid(pid)
        except Exception:
            target_pgid = pgid
    elif pgid and pgid > 0 and _pgid_alive(pgid):
        # Session leader already exited: only kill surviving process group when /proc token check succeeds
        if not Path("/proc").is_dir():
            return
        if not cur_boot or expected_boot_id != cur_boot or not proc_token:
            return
        if not _pgid_matches_token(pgid, proc_token):
            return
        target_pgid = pgid
    else:
        return

    if target_pgid is not None:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except Exception:
            if pid and is_pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    return
            else:
                return
    elif pid and is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            return

    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if target_pgid is not None:
            if not _pgid_alive(target_pgid):
                return
        elif not is_pid_alive(pid):
            return
        time.sleep(0.1)

    if target_pgid is not None and _pgid_alive(target_pgid):
        try:
            os.killpg(target_pgid, signal.SIGKILL)
        except Exception:
            pass
    elif pid and is_pid_alive(pid):
        if os.name == "posix" and (not expected_starttime or _get_pid_starttime(pid) != expected_starttime):
            return
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


def _pid_is_zombie(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return raw[raw.rfind(")") + 2 :].split()[0] == "Z"
    except Exception:
        return False


def _terminate_verified_pid(
    pid: Optional[int],
    expected_starttime: Optional[str],
    grace_sec: float = 8.0,
    expected_boot_id: Optional[str] = None,
    send_term: bool = True,
) -> None:
    """Terminate ONE verified process with SIGTERM -> SIGKILL, never its process group.

    Used for the orchestrator runner. A foreground runner shares its process group with whatever
    started it (a batch script, SLURM job, or CI step), so signalling the group would stop the
    caller too. Workers run in their own sessions and are stopped separately. Pass
    `send_term=False` when SIGTERM was already sent, so a second signal cannot land while the
    runner is shutting down.
    """
    if not pid or pid <= 0 or not is_pid_alive(pid):
        return
    if os.name == "nt":
        cur_start = _get_pid_starttime(pid)
        if not expected_starttime or not cur_start or cur_start != expected_starttime:
            return
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if not is_pid_alive(pid):
                return
            time.sleep(0.1)
        if _get_pid_starttime(pid) != expected_starttime:
            return
        _win_terminate_pid(pid)
        return
    cur_boot = _get_boot_id()
    if cur_boot and expected_boot_id and expected_boot_id != cur_boot:
        return
    if os.name == "posix":
        cur_start = _get_pid_starttime(pid)
        if not expected_starttime or not cur_start or cur_start != expected_starttime:
            return
    if send_term:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        if not is_pid_alive(pid) or _pid_is_zombie(pid):
            return
        time.sleep(0.1)
    if os.name == "posix" and _get_pid_starttime(pid) != expected_starttime:
        return
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except Exception:
        pass


def _is_verified_pid_alive(
    pid: Optional[int],
    expected_starttime: Optional[str],
    expected_boot_id: Optional[str] = None,
) -> bool:
    """Return True iff `pid` is alive and matches its recorded boot_id and start time."""
    if not pid or pid <= 0 or not is_pid_alive(pid):
        return False
    cur_boot = _get_boot_id()
    if cur_boot and expected_boot_id and expected_boot_id != cur_boot:
        return False
    if os.name in ("posix", "nt"):
        if not expected_starttime:
            return False
        cur_start = _get_pid_starttime(pid)
        if not cur_start or cur_start != expected_starttime:
            return False
    return True


def _tmux_target(session_name: str) -> str:
    """Return exact tmux target name (`=name`) to prevent prefix matching."""
    return session_name if session_name.startswith("=") else f"={session_name}"


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = _get_kernel32()
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def tmux_session_exists(session_name: str) -> bool:
    if not shutil.which("tmux"):
        return False
    try:
        res = subprocess.run(
            ["tmux", "has-session", "-t", _tmux_target(session_name)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    except FileNotFoundError:
        return False


def _default_cli_paths(name: str) -> List[str]:
    local_bin = Path.home() / ".local" / "bin"
    if os.name != "nt":
        return [str(local_bin / name)]
    paths = [str(local_bin / f"{name}{ext}") for ext in (".exe", ".cmd", ".bat", "")]
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.extend([
            str(Path(appdata) / "npm" / f"{name}.cmd"),
            str(Path(appdata) / "npm" / f"{name}.exe"),
        ])
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        paths.extend([
            # Default folder of the official Antigravity CLI installer, which is not always added to PATH
            str(Path(local_app) / name / "bin" / f"{name}.exe"),
            str(Path(local_app) / "Programs" / name / f"{name}.exe"),
            str(Path(local_app) / "Programs" / name / f"{name}.cmd"),
        ])
    return paths


def resolve_binary(name: str, extra_paths: Optional[List[str]] = None) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths or []:
        if os.path.isfile(candidate) and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return candidate
    return None


@contextmanager
def _jobs_index_lock(exclusive: bool = True) -> Iterator[None]:
    ORCHESTRATOR_HOME.mkdir(parents=True, exist_ok=True)
    lock_path = JOBS_INDEX_PATH.with_suffix(".lock")
    fh = open(lock_path, "a+b")
    win_locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        elif msvcrt is not None:
            deadline = time.monotonic() + 30.0
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    win_locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock on {lock_path}")
                    time.sleep(0.02)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        elif msvcrt is not None and win_locked:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        fh.close()


def _read_jobs_index_unlocked(backup_on_corrupt: bool = False) -> Dict[str, Any]:
    if not JOBS_INDEX_PATH.exists():
        return {}
    try:
        data = read_json(JOBS_INDEX_PATH)
        if not isinstance(data, dict):
            raise ValueError("jobs_index.json root is not a JSON object")
        return data
    except Exception as exc:
        if backup_on_corrupt:
            backup = JOBS_INDEX_PATH.with_name(f"jobs_index.corrupt.{int(time.time())}.json")
            try:
                shutil.copy2(JOBS_INDEX_PATH, backup)
                print(
                    f"WARNING: Corrupt jobs index backed up to '{backup}' ({exc}).",
                    file=sys.stderr,
                )
            except Exception:
                pass
        return {}


def load_jobs_index() -> Dict[str, Any]:
    if not JOBS_INDEX_PATH.exists():
        return {}
    with _jobs_index_lock(exclusive=False):
        return _read_jobs_index_unlocked(backup_on_corrupt=False)


def register_job(job_id: str, project_dir: Path, run_dir: Path, tmux_session: str, campaign_name: str) -> None:
    ORCHESTRATOR_HOME.mkdir(parents=True, exist_ok=True)
    with _jobs_index_lock(exclusive=True):
        idx = _read_jobs_index_unlocked(backup_on_corrupt=True)
        idx[job_id] = {
            "job_id": job_id,
            "campaign_name": campaign_name,
            "project_dir": str(project_dir.resolve()),
            "run_dir": str(run_dir.resolve()),
            "tmux_session": tmux_session,
            "registered_at": utc_now_iso(),
        }
        atomic_write_json(JOBS_INDEX_PATH, idx)


def locate_run_dir(job_id: str, project_dir: Optional[str] = None) -> Path:
    if project_dir:
        cand = Path(project_dir).expanduser().resolve() / "_orchestration" / job_id
        if cand.exists():
            return cand
    idx = load_jobs_index()
    if job_id in idx:
        cand = Path(idx[job_id]["run_dir"])
        if cand.exists():
            return cand
    cwd_cand = Path.cwd().resolve() / "_orchestration" / job_id
    if cwd_cand.exists():
        return cwd_cand
    raise FileNotFoundError(
        f"Could not locate job '{job_id}'. Pass --project-dir <dir> or check `lab-orchestrator list`."
    )


def get_system_telemetry() -> Dict[str, Any]:
    telemetry: Dict[str, Any] = {}
    try:
        l1, l5, l15 = os.getloadavg()
        telemetry["cpu_loadavg"] = f"{l1:.2f}, {l5:.2f}, {l15:.2f} (cpus={os.cpu_count() or '?'})"
    except Exception:
        if os.name == "nt":
            telemetry["cpu_loadavg"] = f"cpus={os.cpu_count() or '?'} (loadavg n/a on Windows)"
        else:
            telemetry["cpu_loadavg"] = "unavailable"

    try:
        meminfo: Dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1])
        total_gb = meminfo.get("MemTotal", 0) / (1024 * 1024)
        avail_gb = meminfo.get("MemAvailable", 0) / (1024 * 1024)
        used_gb = max(0.0, total_gb - avail_gb)
        telemetry["ram"] = f"{used_gb:.1f}/{total_gb:.1f} GiB used ({avail_gb:.1f} GiB avail)"
    except Exception:
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                class _MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", wintypes.DWORD),
                        ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_uint64),
                        ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64),
                        ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64),
                        ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64),
                    ]

                ms = _MEMORYSTATUSEX()
                ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                if _get_kernel32().GlobalMemoryStatusEx(ctypes.byref(ms)) and ms.ullTotalPhys > 0:
                    total_gb = ms.ullTotalPhys / (1024 ** 3)
                    avail_gb = ms.ullAvailPhys / (1024 ** 3)
                    used_gb = max(0.0, total_gb - avail_gb)
                    telemetry["ram"] = f"{used_gb:.1f}/{total_gb:.1f} GiB used ({avail_gb:.1f} GiB avail)"
                else:
                    telemetry["ram"] = "unavailable"
            except Exception:
                telemetry["ram"] = "unavailable"
        elif sys.platform == "darwin":
            try:
                proc_mem = subprocess.run(
                    ["sysctl", "-n", "hw.memsize"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if proc_mem.returncode == 0 and proc_mem.stdout.strip().isdigit():
                    total_gb = int(proc_mem.stdout.strip()) / (1024 ** 3)
                    telemetry["ram"] = f"{total_gb:.1f} GiB total"
                else:
                    telemetry["ram"] = "unavailable"
            except Exception:
                telemetry["ram"] = "unavailable"
        else:
            telemetry["ram"] = "unavailable"

    nvsmi = shutil.which("nvidia-smi")
    if not nvsmi:
        telemetry["gpu"] = "nvidia-smi not found"
    else:
        try:
            proc = subprocess.run(
                [
                    nvsmi,
                    "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                telemetry["gpu"] = " | ".join(line.strip() for line in proc.stdout.strip().splitlines())
            else:
                err = (proc.stderr or proc.stdout or "").strip().splitlines()
                telemetry["gpu"] = f"unavailable ({err[0] if err else f'exit {proc.returncode}'})"
        except Exception as exc:
            telemetry["gpu"] = f"unavailable ({exc})"
    return telemetry


def tail_lines(path: Path, n: int = 15) -> List[str]:
    if n <= 0 or not path.exists():
        return []
    try:
        chunk_size = 65536
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            while pos > 0 and buf.count(b"\n") <= n:
                read_len = min(chunk_size, pos)
                pos -= read_len
                fh.seek(pos)
                buf = fh.read(read_len) + buf
        text = buf.decode("utf-8", errors="replace")
        return [ln.rstrip("\r\n") for ln in text.splitlines()[-n:]]
    except Exception:
        return []


def classify_error(text: str, returncode: int, retry_exit_codes: Optional[List[int]] = None) -> str:
    """Return 'fatal', 'transient', or 'error'."""
    low = text.lower()
    for pat in FATAL_ERROR_PATTERNS:
        if re.search(pat, low):
            return "fatal"
    if retry_exit_codes and returncode in retry_exit_codes:
        return "transient"
    for pat in TRANSIENT_ERROR_PATTERNS:
        if re.search(pat, low):
            return "transient"
    return "error"


TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_positive_int(name: str, val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"spec.json '{name}' must be an integer >= 1 (got {val!r}).")
    return val


def normalize_spec(raw_spec: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize a 4-tier campaign spec."""
    if not isinstance(raw_spec, dict):
        raise ValueError("spec.json root must be a JSON object.")
    if "project_dir" not in raw_spec or not isinstance(raw_spec["project_dir"], str) or not raw_spec["project_dir"].strip():
        raise ValueError("spec.json must define 'project_dir' as a non-empty string.")
    project_dir = str(Path(raw_spec["project_dir"]).expanduser().resolve())

    stages_in = raw_spec.get("stages")
    if not isinstance(stages_in, dict):
        raise ValueError("spec.json must contain a 'stages' object with keys from: 01_plan, 02_scientists, 03_qc, 04_final.")

    unknown_stages = sorted(set(stages_in.keys()) - set(STAGES_ORDER))
    if unknown_stages:
        raise ValueError(
            f"spec.json contains unknown stage key(s): {unknown_stages}. Allowed stages: {list(STAGES_ORDER)}."
        )

    raw_data_paths = raw_spec.get("raw_data_paths", [])
    if raw_data_paths is None:
        raw_data_paths = []
    if not isinstance(raw_data_paths, list) or not all(isinstance(p, str) for p in raw_data_paths):
        raise ValueError("spec.json 'raw_data_paths' must be a list of path strings.")

    max_parallel_sci = _validate_positive_int(
        "max_parallel_scientists", raw_spec.get("max_parallel_scientists", 4)
    )
    max_parallel_qc = _validate_positive_int(
        "max_parallel_qc", raw_spec.get("max_parallel_qc", 2)
    )
    ext_poll = _validate_positive_int(
        "external_poll_seconds", raw_spec.get("external_poll_seconds", DEFAULT_EXTERNAL_POLL_SEC)
    )

    backoff_in = raw_spec.get("backoff_schedule", DEFAULT_BACKOFF_SCHEDULE)
    if not isinstance(backoff_in, list) or len(backoff_in) == 0:
        raise ValueError("spec.json 'backoff_schedule' must be a non-empty list of positive numbers.")
    backoff_schedule: List[float] = []
    for item in backoff_in:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item)) or float(item) <= 0:
            raise ValueError(f"spec.json 'backoff_schedule' entries must be positive finite numbers (got {item!r}).")
        backoff_schedule.append(float(item))

    max_iterations = _validate_positive_int("max_iterations", raw_spec.get("max_iterations", 1))
    if max_iterations > 10:
        raise ValueError(f"spec.json 'max_iterations' must be between 1 and 10 (got {max_iterations}).")

    enforce_cross_model_qc = raw_spec.get("enforce_cross_model_qc", True)
    if not isinstance(enforce_cross_model_qc, bool):
        raise ValueError("spec.json 'enforce_cross_model_qc' must be a boolean.")

    max_retry_minutes_in = raw_spec.get("max_retry_minutes")
    if max_retry_minutes_in is not None:
        if isinstance(max_retry_minutes_in, bool) or not isinstance(max_retry_minutes_in, (int, float)) or not math.isfinite(float(max_retry_minutes_in)) or float(max_retry_minutes_in) <= 0:
            raise ValueError(f"spec.json 'max_retry_minutes' must be a positive finite number or null (got {max_retry_minutes_in!r}).")
        max_retry_minutes: Optional[float] = float(max_retry_minutes_in)
    else:
        max_retry_minutes = None

    def _validate_str_list(field_name: str, pattern: Optional[str] = None, reject_chars: str = "") -> List[str]:
        val = raw_spec.get(field_name, [])
        if val is None:
            return []
        if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
            raise ValueError(f"spec.json '{field_name}' must be a list of non-empty strings.")
        out_list: List[str] = []
        for x in val:
            s = x.strip()
            if s.startswith("-"):
                raise ValueError(f"spec.json '{field_name}' entry {s!r} cannot start with '-'.")
            if reject_chars and any(ch in s for ch in reject_chars):
                raise ValueError(f"spec.json '{field_name}' entry {s!r} contains disallowed character(s).")
            if pattern and not re.fullmatch(pattern, s):
                raise ValueError(f"spec.json '{field_name}' entry {s!r} has invalid format.")
            out_list.append(s)
        return out_list

    required_tools = _validate_str_list("required_tools", reject_chars="\t\n\r;|&$`<>")
    for tool in required_tools:
        if " " in tool and "/" not in tool and "\\" not in tool:
            raise ValueError(
                f"spec.json 'required_tools' entry {tool!r} contains a space; "
                "give the full path for an executable in a folder whose name has spaces."
            )
    pip_packages = _validate_str_list("pip_packages", pattern=r"[A-Za-z0-9][A-Za-z0-9._\-\[\],<>=!~*]*")
    conda_packages = _validate_str_list("conda_packages", pattern=r"[A-Za-z0-9][A-Za-z0-9._\-<>=!~*]*")

    normalized_stages: Dict[str, List[Dict[str, Any]]] = {}
    seen_ids: Dict[str, int] = {}
    valid_backends = {"agy", "claude_cli", "shell", "external_handoff"}

    for stage_idx, stage_name in enumerate(STAGES_ORDER):
        raw_tasks = stages_in.get(stage_name, [])
        if raw_tasks is None:
            raw_tasks = []
        if not isinstance(raw_tasks, list):
            raise ValueError(f"Stage '{stage_name}' must be a list of task objects.")
        norm_tasks = []
        stage_declared_outputs: Dict[str, str] = {}
        for idx, t in enumerate(raw_tasks):
            if not isinstance(t, dict):
                raise ValueError(f"Task #{idx} in stage '{stage_name}' must be a JSON object.")
            tid = str(t.get("task_id") or f"{stage_name}_task_{idx + 1}")
            if ".." in tid or not TASK_ID_RE.fullmatch(tid):
                raise ValueError(
                    f"Invalid task_id '{tid}'. Must match {TASK_ID_RE.pattern} and cannot contain '..'."
                )
            if tid in seen_ids:
                raise ValueError(f"Duplicate task_id '{tid}' in spec.")
            seen_ids[tid] = stage_idx
            backend = t.get("backend")
            if backend not in valid_backends:
                raise ValueError(f"Task '{tid}' has unsupported backend '{backend}'. Expected one of {sorted(valid_backends)}.")
            deps = t.get("depends_on", [])
            if deps is None:
                deps = []
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                raise ValueError(f"Task '{tid}' field 'depends_on' must be a list of task_id strings.")
            # Guard against two parallel tasks in the same stage declaring the same output path
            decl_outs: List[str] = []
            if t.get("output_file"):
                decl_outs.append(str(t["output_file"]))
            for of in t.get("output_files", []) or []:
                decl_outs.append(str(of))
            for of_str in decl_outs:
                if of_str in stage_declared_outputs and stage_declared_outputs[of_str] != tid:
                    raise ValueError(
                        f"Tasks '{stage_declared_outputs[of_str]}' and '{tid}' in stage '{stage_name}' share output '{of_str}'."
                    )
                stage_declared_outputs[of_str] = tid
            nt = dict(t)
            nt["task_id"] = tid
            nt["stage"] = stage_name
            nt["depends_on"] = list(deps)
            if "max_retry_minutes" in nt and nt["max_retry_minutes"] is not None:
                mrm = nt["max_retry_minutes"]
                if isinstance(mrm, bool) or not isinstance(mrm, (int, float)) or not math.isfinite(float(mrm)) or float(mrm) <= 0:
                    raise ValueError(f"Task '{tid}' field 'max_retry_minutes' must be a positive finite number or null (got {mrm!r}).")
                nt["max_retry_minutes"] = float(mrm)
            if "poll_interval_seconds" in nt and nt["poll_interval_seconds"] is not None:
                nt["poll_interval_seconds"] = _validate_positive_int(f"task '{tid}' poll_interval_seconds", nt["poll_interval_seconds"])
            if "max_non_transient_retries" in nt and nt["max_non_transient_retries"] is not None:
                mnt = nt["max_non_transient_retries"]
                if isinstance(mnt, bool) or not isinstance(mnt, int) or mnt < 0:
                    raise ValueError(f"Task '{tid}' field 'max_non_transient_retries' must be an integer >= 0 (got {mnt!r}).")
            if "max_retries" in nt and nt["max_retries"] is not None:
                mr = nt["max_retries"]
                if isinstance(mr, bool) or not isinstance(mr, int) or mr < 0:
                    raise ValueError(f"Task '{tid}' field 'max_retries' must be an integer >= 0 or null (got {mr!r}).")
            if "model_family" in nt and nt["model_family"] is not None:
                if not isinstance(nt["model_family"], str) or not nt["model_family"].strip():
                    raise ValueError(f"Task '{tid}' field 'model_family' must be a non-empty string.")
                if backend in ("agy", "claude_cli"):
                    raise ValueError(
                        f"Task '{tid}' field 'model_family' is only allowed for 'shell' and 'external_handoff' tasks; "
                        f"the family of '{backend}' tasks is set by the backend and model."
                    )
            if "shell" in nt and nt["shell"] is not None:
                if not isinstance(nt["shell"], str) or nt["shell"].strip().lower() not in ("auto", "bash", "powershell"):
                    raise ValueError(
                        f"Task '{tid}' field 'shell' must be one of 'auto', 'bash', or 'powershell' (got {nt['shell']!r})."
                    )
                nt["shell"] = nt["shell"].strip().lower()
            norm_tasks.append(nt)
        normalized_stages[stage_name] = norm_tasks

    if not seen_ids:
        raise ValueError("spec.json contains zero tasks across all 4 stages.")

    # Validate all depends_on references exist and do not point to a later stage or self
    for stage_idx, stage_name in enumerate(STAGES_ORDER):
        for t in normalized_stages[stage_name]:
            tid = t["task_id"]
            for dep in t["depends_on"]:
                if dep == tid:
                    raise ValueError(f"Task '{tid}' cannot depend on itself.")
                if dep not in seen_ids:
                    raise ValueError(f"Task '{tid}' references unknown depends_on task_id '{dep}'.")
                if seen_ids[dep] > stage_idx:
                    raise ValueError(
                        f"Task '{tid}' in stage '{stage_name}' cannot depend on later-stage task '{dep}'."
                    )

    spec = dict(raw_spec)
    spec["project_dir"] = project_dir
    spec["campaign_name"] = str(raw_spec.get("campaign_name") or Path(project_dir).name)
    spec["stages"] = normalized_stages
    spec["max_parallel_scientists"] = max_parallel_sci
    spec["max_parallel_qc"] = max_parallel_qc
    spec["backoff_schedule"] = backoff_schedule
    spec["external_poll_seconds"] = ext_poll
    spec["raw_data_paths"] = list(raw_data_paths)
    spec["max_iterations"] = max_iterations
    spec["enforce_cross_model_qc"] = enforce_cross_model_qc
    spec["max_retry_minutes"] = max_retry_minutes
    spec["required_tools"] = required_tools
    spec["pip_packages"] = pip_packages
    spec["conda_packages"] = conda_packages
    return spec


def _make_task_state(spec: Dict[str, Any], run_dir: Path, stage_name: str, t: Dict[str, Any]) -> Dict[str, Any]:
    tid = t["task_id"]
    return {
        "task_id": tid,
        "stage": stage_name,
        "backend": t["backend"],
        "author_family": _infer_model_family(stage_name, t, spec),
        "executed_backend": None,
        "executed_family": None,
        "role": t.get("role", ""),
        "status": "pending",
        "pid": None,
        "pgid": None,
        "pid_starttime": None,
        "boot_id": None,
        "proc_token": None,
        "stashed_outputs": {},
        "started_at": None,
        "ended_at": None,
        "heartbeat_at": None,
        "retries": 0,
        "last_error": None,
        "output_files": [],
        "log_file": str(run_dir / "logs" / f"{tid}.log"),
    }


def _sync_spec_tasks_to_state(spec: Dict[str, Any], state: Dict[str, Any], run_dir: Path) -> bool:
    """Normalize newly added spec tasks (stage/depends_on) and register them in state['tasks'] as pending."""
    changed = False
    tasks_map = state.setdefault("tasks", {})
    for stage_name in STAGES_ORDER:
        for t in spec.get("stages", {}).get(stage_name, []):
            t.setdefault("stage", stage_name)
            t.setdefault("depends_on", [])
            tid = t["task_id"]
            if tid not in tasks_map:
                tasks_map[tid] = _make_task_state(spec, run_dir, stage_name, t)
                changed = True
    return changed


def make_initial_state(spec: Dict[str, Any], job_id: str, run_dir: Path, tmux_session: str) -> Dict[str, Any]:
    now = utc_now_iso()
    tasks_state: Dict[str, Any] = {}
    for stage_name in STAGES_ORDER:
        for t in spec["stages"][stage_name]:
            tasks_state[t["task_id"]] = _make_task_state(spec, run_dir, stage_name, t)
    return {
        "job_id": job_id,
        "campaign_name": spec["campaign_name"],
        "project_dir": spec["project_dir"],
        "run_dir": str(run_dir),
        "tmux_session": tmux_session,
        "orchestrator_pid": None,
        "orchestrator_pid_starttime": None,
        "status": "pending",
        "current_stage": None,
        "iteration": 1,
        "iteration_history": [],
        "latest_qc_feedback": None,
        "created_at": now,
        "updated_at": now,
        "heartbeat_at": now,
        "tasks": tasks_state,
    }


def tier_instruction_prefix(stage: str, task: Dict[str, Any], ctx: Dict[str, str]) -> str:
    """Enforce the 4-tier scientific protocol when auto-wrapping LLM prompts."""
    if not task.get("auto_wrap_tier_instructions", True):
        return ""
    raw_paths = [safe_substitute(str(p), ctx) for p in (task.get("raw_inputs") or [])]
    raw_block = "\n".join(f"  - {p}" for p in raw_paths) if raw_paths else f"  - {ctx['raw_files']}"

    if stage == "01_plan":
        return (
            "ROLE: Stage 1 Head Scientist / Router.\n"
            f"Read the research goal and verify the raw data paths on disk:\n{raw_block}\n"
            f"Write a structured JSON plan into {ctx['output_file']} containing task routing, "
            "explicit raw-file inputs per scientist worker, statistical controls/null hypotheses, "
            "and objective verification criteria.\n\n"
        )
    if stage == "02_scientists":
        feedback_line = ""
        if ctx.get("qc_feedback_file"):
            feedback_line = (
                f"REVISION ROUND {ctx.get('iteration', '1')}: Read the Stage 3 QC feedback file at "
                f"{ctx['qc_feedback_file']} and address every flagged issue directly from the raw data. "
                "Note that well-supported negative or null findings are valid 'supported' scientific outcomes; "
                "never fabricate support for an unsupported claim.\n"
            )
        return (
            "ROLE: Stage 2 Parallel Scientist Worker.\n"
            f"Ground every computation, statistic, and claim directly in the raw files on disk:\n{raw_block}\n"
            "Never rely solely on another agent's summary. Cite exact file paths, sample sizes, "
            "effect sizes, test statistics, and null controls.\n"
            f"{feedback_line}"
            f"Save your structured output to {ctx['output_file']}.\n\n"
        )
    if stage == "03_qc":
        return (
            "ROLE: Stage 3 Quality-Check Head Scientist (Adversarial Auditor).\n"
            f"Audit the Stage 2 outputs directly against the raw files on disk:\n{raw_block}\n"
            "Verify every number, statistical test, control/null distribution, and logical claim.\n"
            f"Write strict JSON to {ctx['output_file']} with top-level keys:\n"
            '  {"audited_tasks": ["<stage2_task_id>", ...], "overall_status": "pass|revise|fail", '
            '"claims": [{"claim": "...", "verdict": "supported|needs_rewording|unsupported", '
            '"evidence_file": "...", "evidence_lines": "...", "notes": "..."}]}\n\n'
        )
    if stage == "04_final":
        return (
            "ROLE: Stage 4 Final Presenter.\n"
            f"Read the QC summary ({ctx['qc_dir']}/qc_summary.json) and Stage 3 audit verdicts in {ctx['qc_dir']}.\n"
            "Synthesize ONLY QC-verified ('supported') results into the final deliverable.\n"
            "Formatting rules: formal PhD-level scientific prose, sans-serif figures (Calibri for slides), "
            "NO em dashes, and NO semicolons.\n"
            f"Save final deliverable(s) in {ctx['final_dir']}.\n\n"
        )
    return ""


class CampaignRunner:
    def __init__(self, run_dir: Path, resume: bool = False):
        self.run_dir = run_dir.resolve()
        self.spec_path = self.run_dir / "spec.json"
        self.state_path = self.run_dir / "state.json"
        self.orch_log = self.run_dir / "logs" / "_orchestrator.log"
        self.spec: Dict[str, Any] = normalize_spec(read_json(self.spec_path))
        self.state: Dict[str, Any] = read_json(self.state_path)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self._stop_save_deadline: Optional[float] = None
        self.active_procs: Dict[str, subprocess.Popen] = {}
        self.resume = resume
        if _sync_spec_tasks_to_state(self.spec, self.state, self.run_dir):
            self.save_state()

    def log(self, msg: str) -> None:
        line = f"[{utc_now_iso()}] {msg}\n"
        with self.lock:
            self.orch_log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.orch_log, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

    def _persist_state_locked(self, win_retry_sec: float) -> bool:
        """Write state.json (caller holds self.lock) and return True, waiting out transient Windows file locks.

        Once a stop (Ctrl+C, SIGTERM, or `cancel`) is requested, all saves share one short time budget, and a save
        that still finds the file locked returns False instead of raising: progress stays in memory for the final save.
        """

        def _note(msg: str) -> None:
            # Caller already holds self.lock, so append to the log directly (self.log would deadlock).
            try:
                self.orch_log.parent.mkdir(parents=True, exist_ok=True)
                with open(self.orch_log, "a", encoding="utf-8") as fh:
                    fh.write(f"[{utc_now_iso()}] WARNING: {msg}\n")
            except OSError:
                pass

        def _note_wait() -> None:
            if win_retry_sec > HEARTBEAT_WIN_RETRY_SEC and not self._stop_requested():
                _note(
                    "state.json is locked by another program; "
                    f"waiting up to {int(win_retry_sec)} s to save progress."
                )

        try:
            atomic_write_text(
                self.state_path,
                json.dumps(self.state, indent=2, sort_keys=False) + "\n",
                win_retry_sec=win_retry_sec,
                stop_deadline=self._stop_deadline,
                on_wait=_note_wait,
            )
            return True
        except PermissionError:
            if not self._stop_requested():
                raise
            _note("state.json is still locked by another program while stopping; progress was not saved yet.")
            return False

    def _stop_requested(self) -> bool:
        return self.stop_event.is_set() or (self.run_dir / ".cancelling").exists()

    def _stop_deadline(self) -> Optional[float]:
        """Shared deadline for state.json waits after a stop request, or None while the campaign is running."""
        if not self._stop_requested():
            return None
        if self._stop_save_deadline is None:
            self._stop_save_deadline = time.monotonic() + STOP_SAVE_WIN_RETRY_SEC
        return self._stop_save_deadline

    def save_state(self) -> bool:
        with self.lock:
            now = utc_now_iso()
            self.state["updated_at"] = now
            self.state["heartbeat_at"] = now
            return self._persist_state_locked(STATE_SAVE_WIN_RETRY_SEC)

    def _save_final_state(self) -> bool:
        """Save the campaign's last status, with a fresh short wait if a stop was requested. Log it if that fails."""
        self._stop_save_deadline = None
        if self.save_state():
            return True
        self.log(
            "WARNING: Campaign stopped, but its final status could not be saved because state.json is locked. "
            f"Close the program using it, then run `lab-orchestrator resume {self.state['job_id']}`."
        )
        return False

    def update_task(self, task_id: str, **fields: Any) -> None:
        with self.lock:
            now = utc_now_iso()
            t = self.state["tasks"][task_id]
            t.update(fields)
            t["heartbeat_at"] = now
            self.state["updated_at"] = now
            self.state["heartbeat_at"] = now
            self._persist_state_locked(STATE_SAVE_WIN_RETRY_SEC)

    def _heartbeat_task(self, task_id: str) -> None:
        """Best-effort heartbeat that never blocks a worker for long and never kills it on a transient file lock.

        In-memory state stays authoritative, so the next successful write (heartbeat or status change)
        persists everything that a skipped heartbeat would have written.
        """
        try:
            with self.lock:
                now = utc_now_iso()
                self.state["tasks"][task_id]["heartbeat_at"] = now
                self.state["updated_at"] = now
                self.state["heartbeat_at"] = now
                self._persist_state_locked(HEARTBEAT_WIN_RETRY_SEC)
        except PermissionError as exc:
            self.log(f"[{task_id}] WARNING: transient state.json lock during heartbeat ({exc}); continuing.")

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        # Lock-free, signal-safe: never acquire self.lock or do file I/O here.
        self.stop_event.set()

    def expected_output_paths(self, task: Dict[str, Any]) -> List[Path]:
        stage_dir = self.run_dir / task["stage"]
        outs: List[Path] = []
        if task.get("output_file"):
            p = Path(safe_substitute(str(task["output_file"]), self._base_vars(task)))
            outs.append(p if p.is_absolute() else (self.run_dir / p))
        for item in task.get("output_files", []):
            p = Path(safe_substitute(str(item), self._base_vars(task)))
            outs.append(p if p.is_absolute() else (self.run_dir / p))
        if not outs:
            default_ext = "json" if task["backend"] in ("agy", "claude_cli") else "done"
            if task["backend"] == "external_handoff":
                outs.append(stage_dir / f"{task['task_id']}_DONE.json")
            else:
                outs.append(stage_dir / f"{task['task_id']}_output.{default_ext}")
        return outs

    def _base_vars(self, task: Dict[str, Any]) -> Dict[str, str]:
        stage_dir = self.run_dir / task["stage"]
        base = {
            "project_dir": self.spec["project_dir"],
            "run_dir": str(self.run_dir),
            "job_id": self.state["job_id"],
            "campaign_name": self.spec["campaign_name"],
            "stage": task["stage"],
            "stage_dir": str(stage_dir),
            "task_id": task["task_id"],
            "plan_dir": str(self.run_dir / "01_plan"),
            "scientists_dir": str(self.run_dir / "02_scientists"),
            "qc_dir": str(self.run_dir / "03_qc"),
            "final_dir": str(self.run_dir / "04_final"),
            "logs_dir": str(self.run_dir / "logs"),
            "iteration": str(self.state.get("iteration", 1)),
            "qc_feedback_file": str(self.state.get("latest_qc_feedback") or ""),
            "python": sys.executable or "python3",
        }
        raw_list = [safe_substitute(str(p), base) for p in (task.get("raw_inputs") or self.spec.get("raw_data_paths") or [])]
        base["raw_files"] = ", ".join(raw_list)
        return base

    def _task_outputs_valid(self, task: Dict[str, Any]) -> bool:
        tstate = self.state["tasks"][task["task_id"]]
        exec_backend = tstate.get("executed_backend")
        if exec_backend and exec_backend != task["backend"]:
            return False
        exec_family = tstate.get("executed_family")
        if exec_family and exec_family != _infer_model_family(task["stage"], task, self.spec):
            return False
        paths = [Path(p) for p in tstate.get("output_files", [])]
        if not paths:
            paths = self.expected_output_paths(task)
        if not paths:
            return False
        for p in paths:
            if not p.exists():
                return False
            if p.is_file() and p.stat().st_size == 0:
                return False
        return True

    def _sleep_interruptible(self, seconds: float, task_id: str) -> bool:
        """Sleep up to `seconds`, waking promptly on stop_event or .cancelling and emitting heartbeats every 15s."""
        deadline = time.monotonic() + seconds
        last_hb = time.monotonic()
        poll_tick = 0.25 if os.name == "nt" else HEARTBEAT_INTERVAL_SEC
        while time.monotonic() < deadline:
            if self._is_cancelling():
                return False
            chunk = min(poll_tick, max(0.05, deadline - time.monotonic()))
            if self.stop_event.wait(chunk):
                return False
            if self._is_cancelling():
                return False
            now_m = time.monotonic()
            if now_m - last_hb >= HEARTBEAT_INTERVAL_SEC or now_m >= deadline:
                self._heartbeat_task(task_id)
                last_hb = now_m
        return not self._is_cancelling()

    def _compute_backoff(self, attempt_idx: int) -> float:
        sched = self.spec.get("backoff_schedule") or DEFAULT_BACKOFF_SCHEDULE
        base = float(sched[min(attempt_idx, len(sched) - 1)])
        jitter = random.uniform(0.0, max(1.0, base * 0.2))
        return base + jitter

    def _is_cancelling(self) -> bool:
        if self.stop_event.is_set():
            return True
        if (self.run_dir / ".cancelling").exists():
            self.stop_event.set()
            return True
        return False

    def _classify_protected_outputs(
        self, task: Dict[str, Any], outputs: List[Path]
    ) -> Tuple[set[Path], Dict[Path, Tuple[int, int, int, int, str]]]:
        """Return (protected_paths, external_preexisting_fingerprints).

        - Checkpoints (`.ckp`/`.ckpt`/`.checkpoint`) and `resume_files` (outside `03_qc`) are
          protected from stashing/deletion and NOT required to change.
        - Pre-existing project files outside `run_dir` (outside `03_qc`) are also kept in place
          (protected from stashing/deletion), but their pre-run fingerprint is recorded so the
          task must actually update them (or emit stdout for LLM primary_output) to pass.
        """
        if task["stage"] == "03_qc":
            return set(), {}
        base_vars = self._base_vars(task)
        checkpoint_exempt: set[Path] = set()
        for rf in task.get("resume_files", []) or []:
            p = Path(safe_substitute(str(rf), base_vars))
            checkpoint_exempt.add((p if p.is_absolute() else (self.run_dir / p)).resolve())
        run_root = self.run_dir.resolve()
        external_fps: Dict[Path, Tuple[int, int, int, int, str]] = {}
        for p in outputs:
            rp = p.resolve()
            if _is_checkpoint_filename(p):
                checkpoint_exempt.add(rp)
                continue
            if rp in checkpoint_exempt:
                continue
            if p.exists() and p.is_file():
                try:
                    rp.relative_to(run_root)
                except ValueError:
                    fp = _file_fingerprint(p)
                    if fp is not None:
                        external_fps[p] = fp
        protected = checkpoint_exempt | {p.resolve() for p in external_fps}
        return protected, external_fps

    def _protected_outputs(self, task: Dict[str, Any], outputs: List[Path]) -> set[Path]:
        """Return resolved paths that must never be stashed or deleted by retries/cleanup."""
        protected, _ = self._classify_protected_outputs(task, outputs)
        return protected

    def _stash_declared_outputs(
        self, task: Dict[str, Any], outputs: List[Path], protected: set[Path]
    ) -> Dict[Path, Path]:
        """Move non-protected pre-existing outputs inside run_dir to `<stage_dir>/.stale/` and record in state."""
        stage_dir = self.run_dir / task["stage"]
        stashed: Dict[Path, Path] = {}
        for p in outputs:
            if not p.exists() or not p.is_file():
                continue
            if p.resolve() in protected:
                continue
            archived = _archive_file(p, stage_dir)
            if archived is not None:
                stashed[p] = archived
        if stashed:
            self.update_task(
                task["task_id"],
                stashed_outputs={str(k): str(v) for k, v in stashed.items()},
            )
        return stashed

    def _restore_stashed_outputs(self, task_id: str, stashed: Dict[Path, Path], stage_name: str) -> None:
        """Restore stashed pre-existing outputs on failure (never restoring quarantined 03_qc files)."""
        if stage_name != "03_qc" and stashed:
            for orig_path, archived_path in stashed.items():
                if not orig_path.exists() and archived_path.exists():
                    try:
                        orig_path.parent.mkdir(parents=True, exist_ok=True)
                        archived_path.replace(orig_path)
                    except OSError:
                        try:
                            shutil.move(str(archived_path), str(orig_path))
                        except Exception:
                            pass
        if stashed:
            self.update_task(task_id, stashed_outputs={})

    def _run_subprocess_streaming(
        self,
        task_id: str,
        cmd: List[str],
        cwd: str,
        log_path: Path,
        env_extra: Optional[Dict[str, str]] = None,
        capture_stdout_file: Optional[Path] = None,
        capture_overwrite_if_fp: Optional[Tuple[int, int, int, int, str]] = None,
        backup_stage_dir: Optional[Path] = None,
    ) -> Tuple[int, str]:
        """Run a subprocess with timeout=None, live log streaming, and periodic heartbeats."""
        env = os.environ.copy()
        local_bin = str(Path.home() / ".local" / "bin")
        cur_path = env.get("PATH", "")
        path_parts = cur_path.split(os.pathsep) if cur_path else []
        if local_bin not in path_parts:
            env["PATH"] = f"{local_bin}{os.pathsep}{cur_path}" if cur_path else local_bin
        if env_extra:
            env.update({k: str(v) for k, v in env_extra.items()})
        proc_token = f"{self.state['job_id']}:{task_id}:{uuid.uuid4().hex[:8]}"
        env["LAB_ORCH_TASK_TOKEN"] = proc_token
        if os.name == "nt":
            # Task logs are read as UTF-8, but Python on Windows writes piped output in the legacy code page
            # and crashes on characters such as Greek letters. A value set by the user is kept.
            env.setdefault("PYTHONIOENCODING", "utf-8")

        log_path.parent.mkdir(parents=True, exist_ok=True)
        captured_stdout_chunks: List[str] = []
        recent_tail: List[str] = []

        if self._is_cancelling():
            return 130, ""

        with open(log_path, "a", encoding="utf-8") as log_fh:
            log_fh.write(f"\n=== [{utc_now_iso()}] EXEC: {' '.join(shlex.quote(c) for c in cmd)} ===\n")
            log_fh.flush()

            popen_kwargs: Dict[str, Any] = {
                "cwd": cwd,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
            }
            if os.name == "nt":
                # Start suspended so the worker cannot spawn children before it joins its Job Object
                popen_kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | _WIN_CREATE_SUSPENDED
                )
            else:
                popen_kwargs["start_new_session"] = True

            win_job: Optional[_WindowsJobObject] = None
            win_job_assigned = False
            proc = subprocess.Popen(cmd, **popen_kwargs)
            if os.name == "nt":
                try:
                    win_job = _WindowsJobObject()
                    if win_job.handle:
                        win_job_assigned = win_job.assign(int(proc._handle))  # type: ignore[attr-defined]
                        if not win_job_assigned:
                            win_job.close()
                            win_job = None
                except Exception:
                    if win_job is not None:
                        win_job.close()
                        win_job = None
                finally:
                    resumed = False
                    try:
                        resumed = _win_resume_process(int(proc._handle), proc.pid)  # type: ignore[attr-defined]
                    except Exception:
                        resumed = False
                    if not resumed:
                        try:
                            proc.kill()
                            proc.wait(timeout=10)
                        except Exception:
                            pass
                        if win_job is not None:
                            win_job.close()
                        raise RuntimeError(
                            f"Could not resume suspended worker process for task '{task_id}' (PID {proc.pid})."
                        )

            try:
                with self.lock:
                    self.active_procs[task_id] = proc
                proc_pgid: Optional[int] = None
                if os.name == "posix":
                    try:
                        proc_pgid = os.getpgid(proc.pid)
                    except Exception:
                        proc_pgid = proc.pid
                else:
                    proc_pgid = proc.pid
                self.update_task(
                    task_id,
                    pid=proc.pid,
                    pgid=proc_pgid,
                    pid_starttime=_get_pid_starttime(proc.pid),
                    boot_id=_get_boot_id(),
                    proc_token=proc_token,
                    status="running",
                )

                io_lock = threading.Lock()

                def pump(stream: Any, prefix: str, record_stdout: bool) -> None:
                    try:
                        for line in iter(stream.readline, ""):
                            with io_lock:
                                log_fh.write(f"{prefix}{line}" if prefix else line)
                                log_fh.flush()
                                recent_tail.append(line)
                                if len(recent_tail) > 120:
                                    del recent_tail[:60]
                                if record_stdout:
                                    captured_stdout_chunks.append(line)
                    finally:
                        try:
                            stream.close()
                        except Exception:
                            pass

                t_out = threading.Thread(target=pump, args=(proc.stdout, "", capture_stdout_file is not None), daemon=True)
                t_err = threading.Thread(target=pump, args=(proc.stderr, "[stderr] ", False), daemon=True)
                t_out.start()
                t_err.start()

                # Zero timeout wait loop with periodic heartbeats
                hb_interval = min(HEARTBEAT_INTERVAL_SEC, 2.0)
                poll_sleep = 0.25 if os.name == "nt" else hb_interval
                last_hb = time.monotonic()
                while proc.poll() is None:
                    if self._is_cancelling():
                        self.stop_event.set()
                        if os.name == "nt":
                            # Stop direct tree first (catches any child spawned before Job assignment),
                            # then TerminateJobObject (catches all in-job descendants including orphans).
                            _win_terminate_tree(proc.pid)
                            if win_job is not None and win_job_assigned:
                                win_job.terminate(1)
                            kill_deadline = time.monotonic() + 2.0
                            while time.monotonic() < kill_deadline and proc.poll() is None:
                                time.sleep(0.1)
                            if proc.poll() is None:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                        else:
                            pgid: Optional[int] = None
                            try:
                                pgid = os.getpgid(proc.pid)
                                os.killpg(pgid, signal.SIGTERM)
                            except Exception:
                                proc.terminate()
                            kill_deadline = time.monotonic() + 2.0
                            while time.monotonic() < kill_deadline:
                                if pgid is not None:
                                    if not _pgid_alive(pgid):
                                        break
                                elif proc.poll() is not None:
                                    break
                                time.sleep(0.1)
                            if pgid is not None and _pgid_alive(pgid):
                                try:
                                    os.killpg(pgid, signal.SIGKILL)
                                except Exception:
                                    pass
                            elif proc.poll() is None:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                        break
                    time.sleep(poll_sleep)
                    now_m = time.monotonic()
                    if now_m - last_hb >= hb_interval:
                        self._heartbeat_task(task_id)
                        last_hb = now_m

                rc = proc.wait()
                t_out.join(timeout=10)
                t_err.join(timeout=10)
            finally:
                if win_job is not None:
                    win_job.close()
                with self.lock:
                    self.active_procs.pop(task_id, None)

            log_fh.write(f"=== [{utc_now_iso()}] EXIT CODE: {rc} ===\n")
            log_fh.flush()

        if capture_stdout_file is not None and rc == 0:
            unchanged_preexisting = (
                capture_overwrite_if_fp is not None
                and _file_fingerprint(capture_stdout_file) == capture_overwrite_if_fp
            )
            if (not capture_stdout_file.exists() or capture_stdout_file.stat().st_size == 0) or unchanged_preexisting:
                raw_out = "".join(captured_stdout_chunks).strip()
                if raw_out:
                    text_to_write = raw_out
                    if capture_stdout_file.suffix.lower() != ".json":
                        try:
                            parsed = json.loads(raw_out)
                            if isinstance(parsed, dict):
                                for k in ("response", "result"):
                                    if isinstance(parsed.get(k), str):
                                        text_to_write = parsed[k]
                                        break
                        except Exception:
                            pass
                    if text_to_write.strip():
                        if unchanged_preexisting and backup_stage_dir is not None:
                            _backup_file_copy(capture_stdout_file, backup_stage_dir)
                        atomic_write_text(capture_stdout_file, text_to_write + "\n")

        return rc, "".join(recent_tail[-60:])

    def _run_llm_backend(self, task: Dict[str, Any], backend: str) -> None:
        task_id = task["task_id"]
        stage = task["stage"]
        log_path = self.run_dir / "logs" / f"{task_id}.log"
        outputs = self.expected_output_paths(task)
        primary_output = outputs[0]

        base_vars = self._base_vars(task)
        base_vars["output_file"] = str(primary_output)
        prompt_body = safe_substitute(str(task.get("prompt", "")), base_vars)
        full_prompt = tier_instruction_prefix(stage, task, base_vars) + prompt_body

        # Avoid OS ARG_MAX / E2BIG failures on very large prompts
        cli_prompt = full_prompt
        if len(full_prompt.encode("utf-8")) > 65536:
            prompt_file = self.run_dir / "logs" / f"{task_id}_prompt.txt"
            atomic_write_text(prompt_file, full_prompt)
            cli_prompt = (
                f"Read and execute the complete task instructions stored in {prompt_file}. "
                f"Write your output to {primary_output}."
            )

        output_format = str(task.get("output_format", "json"))
        cwd = safe_substitute(str(task.get("cwd") or self.spec["project_dir"]), base_vars)

        if backend == "agy":
            exe = resolve_binary("agy", _default_cli_paths("agy"))
            if not exe:
                raise RuntimeError("`agy` binary not found in PATH or its default install folder.")
            exe_prefix = _resolve_llm_executable("agy", exe)
            resolved_model = resolve_agy_model(stage, task, self.spec)
            cmd = [*exe_prefix, "-p", cli_prompt, "--output-format", output_format, "--print-timeout", "0"]
            cmd += ["--model", resolved_model]
            if task.get("effort"):
                cmd += ["--effort", str(task["effort"])]
            if task.get("mode"):
                cmd += ["--mode", str(task["mode"])]
            if task.get("json_schema"):
                cmd += ["--json-schema", safe_substitute(str(task["json_schema"]), base_vars)]
            for add_dir in task.get("add_dirs", []):
                cmd += ["--add-dir", safe_substitute(str(add_dir), base_vars)]
            if task.get("sandbox"):
                cmd.append("--sandbox")
            if task.get("dangerously_skip_permissions"):
                cmd.append("--dangerously-skip-permissions")
        else:
            exe = resolve_binary("claude", _default_cli_paths("claude"))
            if not exe:
                raise RuntimeError("`claude` CLI binary not found in PATH or ~/.local/bin.")
            exe_prefix = _resolve_llm_executable("claude", exe)
            cmd = [*exe_prefix, "-p", cli_prompt, "--output-format", output_format]
            if task.get("model"):
                cmd += ["--model", str(task["model"])]
            if task.get("permission_mode"):
                cmd += ["--permission-mode", str(task["permission_mode"])]
            for add_dir in task.get("add_dirs", []):
                cmd += ["--add-dir", safe_substitute(str(add_dir), base_vars)]

        retry_attempt = self.state["tasks"][task_id].get("retries", 0)
        max_non_transient = int(task.get("max_non_transient_retries", 2))
        max_retry_min = task.get("max_retry_minutes")
        if max_retry_min is None:
            max_retry_min = self.spec.get("max_retry_minutes")
        waited_sec = 0.0
        non_transient_count = 0
        strict_outputs = bool(task.get("strict_outputs", True))
        protected, external_fps = self._classify_protected_outputs(task, outputs)
        stashed = self._stash_declared_outputs(task, outputs, protected) if strict_outputs else {}

        try:
            while not self._is_cancelling():
                attempt_fps = {p: _file_fingerprint(p) for p in external_fps}
                rc, tail = self._run_subprocess_streaming(
                    task_id=task_id,
                    cmd=cmd,
                    cwd=cwd,
                    log_path=log_path,
                    env_extra=task.get("env"),
                    capture_stdout_file=primary_output,
                    capture_overwrite_if_fp=attempt_fps.get(primary_output),
                    backup_stage_dir=self.run_dir / stage,
                )
                if self._is_cancelling():
                    self._restore_stashed_outputs(task_id, stashed, stage)
                    return

                if rc == 0:
                    missing = [str(p) for p in outputs if not p.exists() or p.stat().st_size == 0]
                    if missing and strict_outputs:
                        raise RuntimeError(
                            f"{backend} task '{task_id}' exited 0 but expected output(s) missing/empty: {missing}"
                        )
                    unchanged = [
                        str(p) for p, pre_fp in attempt_fps.items()
                        if pre_fp is not None and _file_fingerprint(p) == pre_fp
                    ]
                    if unchanged and strict_outputs:
                        raise RuntimeError(
                            f"{backend} task '{task_id}' exited 0 but pre-existing output(s) were not updated: {unchanged}"
                        )
                    self.update_task(
                        task_id,
                        status="done",
                        executed_backend=backend,
                        executed_family=_infer_model_family(stage, task, self.spec),
                        pid=None,
                        pgid=None,
                        pid_starttime=None,
                        boot_id=None,
                        proc_token=None,
                        stashed_outputs={},
                        ended_at=utc_now_iso(),
                        last_error=None,
                        output_files=[str(p) for p in outputs if p.exists()],
                    )
                    return

                # Clean up only non-protected partial files created by this failed attempt before retry
                if strict_outputs:
                    for p in outputs:
                        if p.resolve() not in protected and p.exists() and p.is_file():
                            try:
                                p.unlink()
                            except OSError:
                                pass

                err_kind = classify_error(tail, rc, task.get("retry_exit_codes"))
                if err_kind == "fatal":
                    raise RuntimeError(f"{backend} fatal error (exit {rc}): {tail.strip()[-400:]}")

                if err_kind == "transient" or task.get("retry_all_errors", True):
                    if err_kind != "transient":
                        non_transient_count += 1
                        if non_transient_count > max_non_transient:
                            raise RuntimeError(f"{backend} failed after {non_transient_count} non-transient attempts (exit {rc}): {tail.strip()[-400:]}")
                    sleep_s = self._compute_backoff(retry_attempt)
                    if err_kind == "transient" and max_retry_min is not None:
                        if waited_sec + sleep_s >= float(max_retry_min) * 60.0:
                            raise _QuotaPausedError(
                                f"{backend} task '{task_id}' paused after reaching max_retry_minutes={max_retry_min} "
                                f"(last exit {rc}). Run `lab-orchestrator resume {self.state['job_id']}` to continue."
                            )
                    retry_attempt += 1
                    err_msg = f"{err_kind} error (exit {rc}); sleeping {sleep_s:.1f}s before retry #{retry_attempt}"
                    self.log(f"[{task_id}] {err_msg}")
                    with open(log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"=== [{utc_now_iso()}] RETRY WAIT: {err_msg} ===\n")
                    self.update_task(task_id, status="waiting_retry", pid=None, pgid=None, pid_starttime=None, boot_id=None, proc_token=None, retries=retry_attempt, last_error=err_msg)
                    if not self._sleep_interruptible(sleep_s, task_id):
                        self._restore_stashed_outputs(task_id, stashed, stage)
                        return
                    if err_kind == "transient":
                        waited_sec += sleep_s
                else:
                    raise RuntimeError(f"{backend} exited with code {rc}: {tail.strip()[-400:]}")
        except Exception:
            self._restore_stashed_outputs(task_id, stashed, stage)
            raise

    def _run_shell_backend(self, task: Dict[str, Any]) -> None:
        task_id = task["task_id"]
        log_path = self.run_dir / "logs" / f"{task_id}.log"
        outputs = self.expected_output_paths(task)
        base_vars = self._base_vars(task)
        base_vars["output_file"] = str(outputs[0])

        cwd = safe_substitute(str(task.get("cwd") or self.spec["project_dir"]), base_vars)
        raw_cmd = task.get("command")
        if not raw_cmd:
            raise ValueError(f"Shell task '{task_id}' requires a 'command' field.")
        if isinstance(raw_cmd, list):
            cmd = [safe_substitute(str(c), base_vars) for c in raw_cmd]
            if os.name == "nt" and cmd and not Path(cmd[0]).is_file():
                which_hit = shutil.which(cmd[0])
                if which_hit:
                    if Path(which_hit).suffix.lower() in (".cmd", ".bat"):
                        unwrapped = _resolve_windows_cmd_shim(which_hit)
                        if unwrapped is not None:
                            cmd = [*unwrapped, *cmd[1:]]
                        else:
                            cmd[0] = which_hit
                    else:
                        cmd[0] = which_hit
        elif os.name == "nt":
            shell_pref = str(task.get("shell") or "auto").lower().strip()
            resolved_sh = _resolve_windows_shell(shell_pref)
            if not resolved_sh:
                raise RuntimeError(
                    f"Shell task '{task_id}' requires a Windows shell (requested '{shell_pref}'), "
                    "but neither Git Bash nor PowerShell was found. Use a list-form 'command' or install Git for Windows."
                )
            sh_kind, sh_exe = resolved_sh
            if sh_kind == "bash":
                cmd = [sh_exe, "-lc", safe_shell_substitute(str(raw_cmd), base_vars)]
            else:
                ps_body = safe_powershell_substitute(str(raw_cmd), base_vars)
                cmd = [sh_exe, "-NoProfile", "-NonInteractive", "-Command", wrap_powershell_command(ps_body)]
        else:
            cmd = ["bash", "-lc", safe_shell_substitute(str(raw_cmd), base_vars)]

        retry_exit_codes = task.get("retry_exit_codes", [75, 124])
        retry_on_failure = bool(task.get("retry_on_failure", False))
        max_retries = task.get("max_retries")  # None means unlimited for transient errors
        max_retry_min = task.get("max_retry_minutes")
        if max_retry_min is None:
            max_retry_min = self.spec.get("max_retry_minutes")
        waited_sec = 0.0
        retry_attempt = self.state["tasks"][task_id].get("retries", 0)
        strict_outputs = bool(task.get("strict_outputs", True))
        has_declared_outputs = bool(task.get("output_file") or task.get("output_files"))
        protected, external_fps = self._classify_protected_outputs(task, outputs)
        stashed = self._stash_declared_outputs(task, outputs, protected) if (strict_outputs and has_declared_outputs) else {}

        try:
            while not self._is_cancelling():
                attempt_fps = {p: _file_fingerprint(p) for p in external_fps}
                rc, tail = self._run_subprocess_streaming(
                    task_id=task_id,
                    cmd=cmd,
                    cwd=cwd,
                    log_path=log_path,
                    env_extra=task.get("env"),
                )
                if self._is_cancelling():
                    self._restore_stashed_outputs(task_id, stashed, task["stage"])
                    return

                if rc == 0:
                    missing = [str(p) for p in outputs if not p.exists() or p.stat().st_size == 0]
                    if missing and strict_outputs and has_declared_outputs:
                        raise RuntimeError(f"Shell task '{task_id}' exited 0 but expected outputs missing/empty: {missing}")
                    unchanged = [
                        str(p) for p, pre_fp in attempt_fps.items()
                        if pre_fp is not None and _file_fingerprint(p) == pre_fp
                    ]
                    if unchanged and strict_outputs and has_declared_outputs:
                        raise RuntimeError(
                            f"Shell task '{task_id}' exited 0 but pre-existing output(s) were not updated: {unchanged}"
                        )
                    if not has_declared_outputs:
                        atomic_write_json(outputs[0], {"task_id": task_id, "status": "done", "ended_at": utc_now_iso()})
                    self.update_task(
                        task_id,
                        status="done",
                        executed_backend="shell",
                        executed_family=_infer_model_family(task["stage"], task, self.spec),
                        pid=None,
                        pgid=None,
                        pid_starttime=None,
                        boot_id=None,
                        proc_token=None,
                        stashed_outputs={},
                        ended_at=utc_now_iso(),
                        last_error=None,
                        output_files=[str(p) for p in outputs if p.exists()],
                    )
                    return

                # Shell tasks retry only on retry_exit_codes (or explicit retry_on_failure / retry_on_text_patterns)
                if retry_exit_codes and rc in retry_exit_codes:
                    err_kind = "transient"
                elif task.get("retry_on_text_patterns", False):
                    err_kind = classify_error(tail, rc, retry_exit_codes)
                else:
                    err_kind = "error"
                should_retry = (err_kind == "transient") or retry_on_failure
                if should_retry and (max_retries is None or retry_attempt < int(max_retries)):
                    sleep_s = self._compute_backoff(retry_attempt)
                    if err_kind == "transient" and max_retry_min is not None:
                        if waited_sec + sleep_s >= float(max_retry_min) * 60.0:
                            raise _QuotaPausedError(
                                f"Shell task '{task_id}' paused after reaching max_retry_minutes={max_retry_min} "
                                f"(last exit {rc}). Run `lab-orchestrator resume {self.state['job_id']}` to continue."
                            )
                    retry_attempt += 1
                    err_msg = f"shell exit {rc} ({err_kind}); sleeping {sleep_s:.1f}s before retry #{retry_attempt}"
                    self.log(f"[{task_id}] {err_msg}")
                    with open(log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"=== [{utc_now_iso()}] RETRY WAIT: {err_msg} ===\n")
                    self.update_task(task_id, status="waiting_retry", pid=None, pgid=None, pid_starttime=None, boot_id=None, proc_token=None, retries=retry_attempt, last_error=err_msg)
                    if not self._sleep_interruptible(sleep_s, task_id):
                        self._restore_stashed_outputs(task_id, stashed, task["stage"])
                        return
                    if err_kind == "transient":
                        waited_sec += sleep_s
                else:
                    raise RuntimeError(f"Shell task '{task_id}' failed (exit {rc}): {tail.strip()[-400:]}")
        except Exception:
            self._restore_stashed_outputs(task_id, stashed, task["stage"])
            raise

    def _run_external_handoff(self, task: Dict[str, Any]) -> None:
        task_id = task["task_id"]
        stage_dir = self.run_dir / task["stage"]
        log_path = self.run_dir / "logs" / f"{task_id}.log"
        base_vars = self._base_vars(task)

        req_path = stage_dir / f"{task_id}_REQUEST.md"
        done_path = stage_dir / f"{task_id}_DONE.json"
        base_vars["request_file"] = str(req_path)
        base_vars["done_file"] = str(done_path)

        expected_artifacts = [
            safe_substitute(str(p), base_vars)
            for p in (task.get("expected_outputs") or task.get("output_files") or [])
        ]
        raw_inputs = [
            safe_substitute(str(p), base_vars)
            for p in (task.get("raw_inputs") or self.spec.get("raw_data_paths") or [])
        ]
        instructions = safe_substitute(str(task.get("instructions") or task.get("prompt") or ""), base_vars)

        # On resume, archive any stale non-done/invalid DONE.json so the task waits for a fresh handoff
        if self.resume and done_path.exists():
            should_archive = False
            try:
                old_payload = read_json(done_path)
                if not isinstance(old_payload, dict):
                    should_archive = True
                elif "task_id" in old_payload and str(old_payload["task_id"]) != task_id:
                    should_archive = True
                elif str(old_payload.get("status", "")).lower().strip() != "done":
                    should_archive = True
            except Exception:
                should_archive = True
            if should_archive:
                archived = _archive_file(done_path, stage_dir)
                if archived is not None:
                    self.log(f"[{task_id}] Archived stale/invalid DONE marker to {archived.name} on resume.")

        qc_req_block = ""
        if task["stage"] == "03_qc":
            sci_ids = [t["task_id"] for t in self.spec["stages"].get("02_scientists", [])]
            qc_req_block = (
                "\n\n## Stage 3 QC Verdict Requirements\n"
                "Every QC JSON file must be a JSON object with:\n"
                f"- `\"audited_tasks\"`: list covering the audited Stage 2 task IDs (stage 2 tasks in this campaign: `{json.dumps(sci_ids)}`)\n"
                "- `\"overall_status\"`: one of `\"pass\"`, `\"revise\"`, or `\"fail\"`\n"
                "- `\"claims\"`: non-empty list of objects where each `\"verdict\"` is one of `\"supported\"`, `\"needs_rewording\"`, or `\"unsupported\"`\n"
            )

        rev_block = ""
        if task["stage"] == "02_scientists" and self.state.get("latest_qc_feedback"):
            rev_block = (
                f"\n\n## Revision Round Feedback (Round {self.state.get('iteration', 1)})\n"
                f"Read the Stage 3 QC feedback file at `{self.state['latest_qc_feedback']}` and address "
                "every flagged issue directly from the raw data on disk. Note that well-supported negative "
                "or null findings are valid `'supported'` scientific outcomes; never fabricate support for "
                "an unsupported claim.\n"
            )

        req_md = (
            f"# External Handoff Request: `{task_id}`\n\n"
            f"- **Job ID:** `{self.state['job_id']}`\n"
            f"- **Campaign:** {self.spec['campaign_name']}\n"
            f"- **Stage:** `{task['stage']}`\n"
            f"- **Target App / Endpoint:** {task.get('target_app', 'Claude Science Desktop / Managed Bio-Model Endpoint')}\n"
            f"- **Project Directory:** `{self.spec['project_dir']}`\n"
            f"- **Created (UTC):** {utc_now_iso()}\n\n"
            f"## Raw File Inputs\n"
            + ("\n".join(f"- `{p}`" for p in raw_inputs) if raw_inputs else "- *(see project directory)*")
            + "\n\n## Task Instructions\n"
            + instructions
            + rev_block
            + qc_req_block
            + "\n\n## Expected Output Artifacts\n"
            + ("\n".join(f"- `{p}`" for p in expected_artifacts) if expected_artifacts else "- *(list produced paths in DONE.json)*")
            + "\n\n## Completion Signal (Write Atomically When Finished)\n"
            f"Write valid JSON to `{done_path}`:\n"
            "```json\n"
            "{\n"
            f'  "task_id": "{task_id}",\n'
            '  "status": "done",\n'
            '  "completed_at": "YYYY-MM-DDTHH:MM:SSZ",\n'
            '  "output_files": ["/abs/path/to/result1", "/abs/path/to/result2"],\n'
            '  "summary": "Brief factual summary of computed results"\n'
            "}\n"
            "```\n"
        )
        atomic_write_text(req_path, req_md)
        poll_sec = int(task.get("poll_interval_seconds", self.spec.get("external_poll_seconds", DEFAULT_EXTERNAL_POLL_SEC)))

        self.log(f"[{task_id}] External handoff written to {req_path}; polling for {done_path} every {poll_sec}s (no timeout).")
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{utc_now_iso()}] Wrote request: {req_path}\n")
            fh.write(f"[{utc_now_iso()}] Waiting for completion marker: {done_path} (poll={poll_sec}s, timeout=None)\n")
        self.update_task(task_id, status="awaiting_external", pid=None, output_files=[str(done_path)])

        while not self.stop_event.is_set():
            if done_path.exists() and done_path.stat().st_size > 0:
                try:
                    payload = read_json(done_path)
                except json.JSONDecodeError:
                    # Might be mid-write by external app; wait one poll cycle
                    payload = None
                if payload is not None:
                    if not isinstance(payload, dict):
                        raise RuntimeError(f"External handoff '{task_id}' DONE.json must be a JSON object.")
                    if "task_id" in payload and str(payload["task_id"]) != task_id:
                        raise RuntimeError(
                            f"External handoff '{task_id}' DONE.json task_id mismatch: got '{payload['task_id']}'."
                        )
                    st = str(payload.get("status", "")).lower().strip()
                    if st == "failed":
                        raise RuntimeError(f"External handoff '{task_id}' reported failure: {payload.get('error', payload)}")
                    if st != "done":
                        raise RuntimeError(
                            f"External handoff '{task_id}' DONE.json has invalid status '{st}'; expected 'done' or 'failed'."
                        )
                    reported = [str(p) for p in payload.get("output_files", [])]
                    required_paths = list(dict.fromkeys(expected_artifacts + reported))
                    missing = [
                        p for p in required_paths
                        if not Path(p).exists() or (Path(p).is_file() and Path(p).stat().st_size == 0)
                    ]
                    if missing:
                        with open(log_path, "a", encoding="utf-8") as fh:
                            fh.write(f"[{utc_now_iso()}] DONE.json present but waiting for expected/reported outputs: {missing}\n")
                    else:
                        all_outs = [str(done_path)] + [p for p in required_paths if p != str(done_path)]
                        with open(log_path, "a", encoding="utf-8") as fh:
                            fh.write(f"[{utc_now_iso()}] External handoff completed: {all_outs}\n")
                        self.update_task(
                            task_id,
                            status="done",
                            executed_backend="external_handoff",
                            executed_family=_infer_model_family(task["stage"], task, self.spec),
                            ended_at=utc_now_iso(),
                            last_error=None,
                            output_files=all_outs,
                        )
                        return
            if not self._sleep_interruptible(poll_sec, task_id):
                return

    def execute_task(self, task: Dict[str, Any]) -> bool:
        if self._is_cancelling():
            return False
        task_id = task["task_id"]
        tstate = self.state["tasks"][task_id]

        # Skip verified done steps on resume
        if tstate.get("status") == "done" and self._task_outputs_valid(task):
            self.log(f"[{task_id}] Already done with verified outputs on disk; skipping.")
            return True

        self.log(f"[{task_id}] Starting (stage={task['stage']}, backend={task['backend']}).")
        self.update_task(
            task_id,
            status="running",
            started_at=tstate.get("started_at") or utc_now_iso(),
            ended_at=None,
            last_error=None,
        )
        try:
            backend = task["backend"]
            if backend in ("agy", "claude_cli"):
                self._run_llm_backend(task, backend)
            elif backend == "shell":
                self._run_shell_backend(task)
            elif backend == "external_handoff":
                self._run_external_handoff(task)
            else:
                raise ValueError(f"Unknown backend: {backend}")

            if self._is_cancelling():
                return False
            self.log(f"[{task_id}] Completed successfully.")
            return True
        except _QuotaPausedError as exc:
            err_str = str(exc)
            self.log(f"[{task_id}] QUOTA PAUSED: {err_str}")
            with self.lock:
                self._quota_paused = True
            self.update_task(
                task_id,
                status="quota_paused",
                pid=None,
                pgid=None,
                pid_starttime=None,
                boot_id=None,
                proc_token=None,
                last_error=err_str,
            )
            return False
        except Exception as exc:
            err_str = str(exc)
            self.log(f"[{task_id}] FAILED: {err_str}")
            self.update_task(task_id, status="failed", pid=None, ended_at=utc_now_iso(), last_error=err_str)
            return False

    def _run_stage_dag(self, stage_name: str, tasks: List[Dict[str, Any]], max_workers: int) -> bool:
        """Execute tasks within a stage respecting optional intra-stage depends_on."""
        if not tasks:
            return True

        remaining = {t["task_id"]: t for t in tasks}
        completed_ok: set[str] = set()
        failed_ids: set[str] = set()
        blocked_ids: set[str] = set()

        # Identify tasks that must run, then propagate dirty status to same-stage dependents
        dirty_ids: set[str] = set()
        for tid, t in remaining.items():
            if not (self.state["tasks"][tid].get("status") == "done" and self._task_outputs_valid(t)):
                dirty_ids.add(tid)

        changed = True
        while changed:
            changed = False
            for tid, t in remaining.items():
                if tid in dirty_ids:
                    continue
                intra_deps = [
                    d for d in t.get("depends_on", [])
                    if d in self.state["tasks"] and self.state["tasks"][d]["stage"] == stage_name
                ]
                if any(d in dirty_ids for d in intra_deps):
                    dirty_ids.add(tid)
                    changed = True

        if dirty_ids:
            dirty_prev_outputs: Dict[str, List[str]] = {}
            with self.lock:
                for tid in dirty_ids:
                    ts = self.state["tasks"][tid]
                    if ts.get("status") == "done":
                        dirty_prev_outputs[tid] = list(ts.get("output_files") or [])
                        ts["status"] = "pending"
                        ts["ended_at"] = None
                        ts["last_error"] = None
                        ts["output_files"] = []
            self.save_state()
            for tid, prev_outs in dirty_prev_outputs.items():
                if stage_name == "03_qc":
                    self._archive_qc_artifacts(remaining[tid], prev_outs)
                elif remaining[tid]["backend"] == "external_handoff":
                    _archive_file(self.run_dir / stage_name / f"{tid}_DONE.json", self.run_dir / stage_name)

        # Pre-check already-done tasks (excluding dirty tasks and their dependents)
        self._last_stage_ran_any = False
        for tid, t in list(remaining.items()):
            if tid not in dirty_ids and self.state["tasks"][tid].get("status") == "done" and self._task_outputs_valid(t):
                self.log(f"[{tid}] Verified checkpoint on disk; skipping.")
                completed_ok.add(tid)
                del remaining[tid]

        if remaining:
            self._last_stage_ran_any = True
            # Persist downstream invalidation immediately so a crash/kill after this stage still forces downstream reruns
            if stage_name in STAGES_ORDER:
                downstream = list(STAGES_ORDER[STAGES_ORDER.index(stage_name) + 1 :])
                if downstream:
                    with self.lock:
                        cur_inv = list(self.state.get("invalidate_stages") or [])
                        for ds in downstream:
                            if ds not in cur_inv:
                                cur_inv.append(ds)
                        self.state["invalidate_stages"] = cur_inv
                    self.save_state()

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            in_flight: Dict[concurrent.futures.Future, str] = {}

            while (remaining or in_flight) and not self._is_cancelling():
                # Submit ready tasks (re-checking cancel flag before every single submission)
                for tid in list(remaining.keys()):
                    if self._is_cancelling():
                        break
                    deps = remaining[tid].get("depends_on", [])
                    # Dependencies from earlier stages are already satisfied; check intra-stage deps
                    intra_deps = [d for d in deps if d in self.state["tasks"] and self.state["tasks"][d]["stage"] == stage_name]
                    bad_deps = [d for d in intra_deps if d in failed_ids or d in blocked_ids]
                    if bad_deps:
                        really_failed = [
                            d for d in bad_deps
                            if d not in blocked_ids and self.state["tasks"][d]["status"] != "quota_paused"
                        ]
                        if really_failed:
                            self.update_task(tid, status="failed", last_error=f"Upstream dependency failed: {really_failed}")
                            failed_ids.add(tid)
                        else:
                            # Waiting on a quota-paused task is not a failure; resume runs this task later
                            self.update_task(tid, status="pending", last_error=f"Waiting on quota-paused dependency: {bad_deps}")
                            blocked_ids.add(tid)
                        del remaining[tid]
                        continue
                    if all(d in completed_ok for d in intra_deps):
                        t = remaining.pop(tid)
                        fut = pool.submit(self.execute_task, t)
                        in_flight[fut] = tid

                if not in_flight:
                    if remaining:
                        # Deadlock / cyclic dependency
                        for tid in list(remaining.keys()):
                            self.update_task(tid, status="failed", last_error="Unresolvable depends_on cycle in stage.")
                            failed_ids.add(tid)
                        break
                    break

                done_futs, _ = concurrent.futures.wait(
                    in_flight.keys(), timeout=2.0, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done_futs:
                    tid = in_flight.pop(fut)
                    ok = False
                    try:
                        ok = fut.result()
                    except Exception as exc:
                        self.log(f"[{tid}] Unhandled worker exception: {exc}")
                        self.update_task(tid, status="failed", last_error=str(exc))
                    if ok:
                        completed_ok.add(tid)
                    else:
                        failed_ids.add(tid)

        return (len(failed_ids) == 0) and (not blocked_ids) and (not self._is_cancelling())

    def _declared_artifact_paths(self, task: Dict[str, Any]) -> List[Path]:
        """All declared output paths of a task, including `expected_outputs` of `external_handoff` tasks."""
        paths = list(self.expected_output_paths(task))
        if task["backend"] == "external_handoff":
            bvars = self._base_vars(task)
            for item in task.get("expected_outputs") or []:
                p = Path(safe_substitute(str(item), bvars))
                paths.append(p if p.is_absolute() else (self.run_dir / p))
        return list(dict.fromkeys(paths))

    def _archive_qc_artifacts(self, qc_task: Dict[str, Any], previous_outputs: List[str]) -> None:
        """Move a QC task's old DONE marker and audit files to 03_qc/.stale/.

        Inside 03_qc/, archives both declared outputs and previously reported outputs.
        Outside 03_qc/, archives ONLY files explicitly declared on the QC task in spec.json,
        and NEVER moves anything inside raw_data_paths/raw_inputs or any Stage 1/2 output.
        """
        qc_dir = self.run_dir / "03_qc"
        qc_root = qc_dir.resolve()
        proj_root = Path(self.spec["project_dir"]).resolve()
        proj_vars = {"project_dir": self.spec["project_dir"]}

        raw_protected: List[Path] = []
        raw_sources: List[str] = list(self.spec.get("raw_data_paths") or [])
        for st_name in STAGES_ORDER:
            for t in self.spec.get("stages", {}).get(st_name, []):
                raw_sources.extend(str(x) for x in (t.get("raw_inputs") or []))
        for rp in raw_sources:
            rp_sub = safe_substitute(str(rp), proj_vars)
            if "{" in rp_sub:
                continue
            p_raw = Path(rp_sub).expanduser()
            if not p_raw.is_absolute():
                p_raw = proj_root / p_raw
            try:
                raw_protected.append(p_raw.resolve())
            except OSError:
                pass

        upstream_protected: set[Path] = set()
        for up_stage in ("01_plan", "02_scientists"):
            for ut in self.spec.get("stages", {}).get(up_stage, []):
                for p_up in self._declared_artifact_paths(ut):
                    try:
                        upstream_protected.add(p_up.resolve())
                    except OSError:
                        pass
                for p_s in self.state.get("tasks", {}).get(ut["task_id"], {}).get("output_files", []):
                    try:
                        upstream_protected.add(Path(p_s).resolve())
                    except OSError:
                        pass

        def _is_protected(cand: Path) -> bool:
            try:
                rp = cand.resolve()
            except OSError:
                return False
            if rp in upstream_protected:
                return True
            for raw_p in raw_protected:
                if rp == raw_p or raw_p in rp.parents:
                    return True
            return False

        _archive_file(qc_dir / f"{qc_task['task_id']}_DONE.json", qc_dir)
        declared_paths = self._declared_artifact_paths(qc_task)
        declared_resolved = set()
        for p in declared_paths:
            try:
                declared_resolved.add(p.resolve())
            except OSError:
                pass

        candidates = declared_paths + [Path(x) for x in previous_outputs]
        for p in dict.fromkeys(candidates):
            if p.name == "qc_summary.json" or p.name.startswith("qc_feedback_round_"):
                continue
            try:
                rp = p.resolve()
            except OSError:
                continue
            try:
                rp.relative_to(qc_root)
                in_qc_dir = True
            except ValueError:
                in_qc_dir = False
            if not in_qc_dir and (rp not in declared_resolved or _is_protected(rp)):
                continue
            _archive_file(p, qc_dir)

    def _aggregate_qc_summary(self) -> None:
        """Aggregate Stage 3 QC JSON verdicts into 03_qc/qc_summary.json."""
        qc_tasks = self.spec["stages"].get("03_qc", [])
        counts = {"supported": 0, "needs_rewording": 0, "unsupported": 0}
        audits = []
        blocking: List[Dict[str, str]] = []
        covered_sci_ids: set[str] = set()
        auditor_families_by_sci: Dict[str, set[str]] = {}

        def _collect_audited_ids(val: Any, target: set[str]) -> None:
            if isinstance(val, str) and val.strip():
                target.add(val.strip())
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        target.add(item.strip())

        for t in qc_tasks:
            tid = t["task_id"]
            tstate = self.state["tasks"].get(tid, {})
            qc_recorded_backend = tstate.get("executed_backend") or t["backend"]
            qc_recorded_family = tstate.get("executed_family") or _infer_model_family("03_qc", t, self.spec)
            claims_seen = 0
            outs = tstate.get("output_files", [])
            for p_str in outs:
                p = Path(p_str)
                if p.name.endswith("_DONE.json"):
                    continue
                if p.suffix.lower() == ".json" and p.exists():
                    try:
                        data = _unwrap_qc_json(read_json(p))
                        if not isinstance(data, dict):
                            raise ValueError("QC JSON root is not an object")
                        file_covered: set[str] = set()
                        _collect_audited_ids(data.get("audited_task"), file_covered)
                        _collect_audited_ids(data.get("audited_tasks"), file_covered)
                        if qc_recorded_backend == "external_handoff" and qc_recorded_family not in ("gemini", "claude"):
                            declared = _normalize_family(data.get("auditor_family"), "")
                            file_auditor_family = declared if declared else qc_recorded_family
                        else:
                            file_auditor_family = qc_recorded_family
                        claims = data.get("claims")
                        overall = str(data.get("overall_status", "unknown")).lower().strip()
                        task_counts = {"supported": 0, "needs_rewording": 0, "unsupported": 0}
                        if overall != "pass":
                            blocking.append({
                                "task_id": tid,
                                "reason": f"overall_status={overall} ({p.name})",
                                "claim": "",
                            })
                        if isinstance(claims, list) and len(claims) > 0:
                            for c in claims:
                                claims_seen += 1
                                c = c if isinstance(c, dict) else {}
                                _collect_audited_ids(c.get("audited_task"), file_covered)
                                _collect_audited_ids(c.get("task_id"), file_covered)
                                v = str(c.get("verdict", "")).lower().strip()
                                if v in counts:
                                    counts[v] += 1
                                    task_counts[v] += 1
                                if v != "supported":
                                    blocking.append({
                                        "task_id": tid,
                                        "reason": f"verdict={v or 'missing'}",
                                        "claim": str(c.get("claim", "")),
                                    })
                        else:
                            blocking.append({
                                "task_id": tid,
                                "reason": f"no audited claims in {p.name}",
                                "claim": "",
                            })
                        covered_sci_ids.update(file_covered)
                        for sid in file_covered:
                            auditor_families_by_sci.setdefault(sid, set()).add(file_auditor_family)
                        audits.append({
                            "task_id": tid,
                            "file": str(p),
                            "auditor_family": file_auditor_family,
                            "audited_tasks": sorted(file_covered),
                            "overall_status": overall,
                            "counts": task_counts,
                        })
                    except Exception:
                        audits.append({"task_id": tid, "file": str(p), "overall_status": "unparsed"})
                        blocking.append({
                            "task_id": tid,
                            "reason": f"unreadable QC file {p.name}",
                            "claim": "",
                        })
            if claims_seen == 0 and not any(b["task_id"] == tid for b in blocking):
                blocking.append({"task_id": tid, "reason": "no audited claims found", "claim": ""})

        # Ensure every Stage 2 scientist task was explicitly covered by at least one QC audit
        # and (when enforce_cross_model_qc is enabled) audited by an independent model family
        sci_tasks = self.spec["stages"].get("02_scientists", [])
        if sci_tasks and self.spec.get("require_qc_coverage", True):
            for st_task in sci_tasks:
                sid = st_task["task_id"]
                if sid not in covered_sci_ids:
                    blocking.append({
                        "task_id": "03_qc",
                        "reason": f"missing QC audit coverage for Stage 2 task '{sid}'",
                        "claim": "",
                    })
        if sci_tasks and self.spec.get("enforce_cross_model_qc", True):
            for st_task in sci_tasks:
                sid = st_task["task_id"]
                st_state = self.state["tasks"].get(sid, {})
                author_fam = st_state.get("executed_family") or _infer_model_family("02_scientists", st_task, self.spec)
                if author_fam in ("gemini", "claude"):
                    aud_fams = auditor_families_by_sci.get(sid, set())
                    non_shell_auds = {f for f in aud_fams if f != "shell"}
                    if non_shell_auds and non_shell_auds == {author_fam}:
                        blocking.append({
                            "task_id": "03_qc",
                            "reason": (
                                f"same_model_family_audit: Stage 2 task '{sid}' ({author_fam}) "
                                f"was audited only by {author_fam} (shell checks alone do not satisfy cross-model QC when a same-family LLM auditor is present)"
                            ),
                            "claim": "",
                        })

        summary = {
            "job_id": self.state["job_id"],
            "iteration": int(self.state.get("iteration", 1)),
            "generated_at": utc_now_iso(),
            "totals": counts,
            "audits": audits,
            "blocking": blocking,
        }
        atomic_write_json(self.run_dir / "03_qc" / "qc_summary.json", summary)
        with self.lock:
            self.state["qc_summary"] = summary
            if not blocking:
                self.state.pop("qc_override", None)
        self.save_state()

    @staticmethod
    def _blocking_signature(blocking: List[Dict[str, str]]) -> List[List[str]]:
        return sorted(
            [str(b.get("task_id", "")), str(b.get("reason", "")), str(b.get("claim", ""))]
            for b in blocking
        )

    def _archive_iteration_round(self, round_num: int, blocking: List[Dict[str, str]]) -> Path:
        """Archive Round `round_num` Stage 2/3 artifacts to rounds/round_0k/ and write QC feedback JSON."""
        round_dir = self.run_dir / "rounds" / f"round_{round_num:02d}"
        run_root = self.run_dir.resolve()
        for st_name in ("02_scientists", "03_qc"):
            src_dir = self.run_dir / st_name
            dst_dir = round_dir / st_name
            if src_dir.exists():
                for item in src_dir.rglob("*"):
                    if not item.is_file() or ".stale" in item.parts:
                        continue
                    rel = item.relative_to(src_dir)
                    target = dst_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(item), str(target))
            # Also copy declared/recorded outputs located outside run_dir (e.g. project folder)
            for t in self.spec["stages"].get(st_name, []):
                tid = t["task_id"]
                t_outs = self._declared_artifact_paths(t) + [
                    Path(x) for x in self.state["tasks"].get(tid, {}).get("output_files", [])
                ]
                for p in dict.fromkeys(t_outs):
                    if not p.exists() or not p.is_file():
                        continue
                    try:
                        p.resolve().relative_to(run_root)
                        continue
                    except ValueError:
                        pass
                    try:
                        rel_ext = p.resolve().relative_to(Path(self.spec["project_dir"]).resolve())
                    except ValueError:
                        rel_ext = Path(f"{hashlib.sha256(str(p.resolve()).encode('utf-8')).hexdigest()[:8]}_{p.name}")
                    ext_target = round_dir / "external_outputs" / st_name / tid / rel_ext
                    ext_target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(p), str(ext_target))

        feedback_path = self.run_dir / "03_qc" / f"qc_feedback_round_{round_num:02d}.json"
        feedback_payload = {
            "job_id": self.state["job_id"],
            "round": round_num,
            "generated_at": utc_now_iso(),
            "blocking": blocking,
            "qc_summary": self.state.get("qc_summary"),
            "guidance": (
                "Address every blocking issue directly from the raw data on disk. "
                "Well-supported negative or null findings are valid 'supported' scientific outcomes; "
                "never fabricate support for an unsupported claim."
            ),
        }
        atomic_write_json(feedback_path, feedback_payload)
        return feedback_path

    def _select_flagged_stage2_tasks(self, blocking: List[Dict[str, str]]) -> set[str]:
        """Return Stage 2 task IDs implicated by blocking issues (plus their same-stage dependents)."""
        sci_tasks = self.spec["stages"].get("02_scientists", [])
        all_sci_ids = {t["task_id"] for t in sci_tasks}
        if not all_sci_ids:
            return set()

        flagged: set[str] = set()
        audits = self.state.get("qc_summary", {}).get("audits", [])
        failing_qc_tids = {b.get("task_id", "") for b in blocking}
        for b in blocking:
            blob = f"{b.get('reason', '')} {b.get('claim', '')}"
            for sid in all_sci_ids:
                if re.search(rf"(?<![A-Za-z0-9._-]){re.escape(sid)}(?![A-Za-z0-9._-])", blob):
                    flagged.add(sid)
        for a in audits:
            if a.get("task_id") in failing_qc_tids or a.get("overall_status") != "pass":
                for sid in a.get("audited_tasks", []) or []:
                    if sid in all_sci_ids:
                        flagged.add(sid)

        if not flagged:
            flagged = set(all_sci_ids)

        # Propagate to same-stage dependents
        changed = True
        while changed:
            changed = False
            for t in sci_tasks:
                tid = t["task_id"]
                if tid in flagged:
                    continue
                if any(d in flagged for d in t.get("depends_on", [])):
                    flagged.add(tid)
                    changed = True
        return flagged

    def _qc_gate_blocks(self, finalize_stop: bool = True) -> bool:
        """Stop before Stage 4 unless every audited claim is supported or a person accepted the QC result."""
        blocking = self.state.get("qc_summary", {}).get("blocking", [])
        if not blocking:
            return False
        override = self.state.get("qc_override")
        if override and override.get("accepted") == blocking:
            self.log(f"QC STOP overridden by a person: {override['reason']} ({len(blocking)} unresolved issue(s)).")
            return False
        if not finalize_stop:
            return True
        with self.lock:
            self.state["status"] = "qc_blocked"
            self.state["orchestrator_pid"] = None
        self.save_state()
        self.log(f"QC STOP: {len(blocking)} unresolved issue(s); Stage 4 was not started.")
        for b in blocking:
            self.log(f"  - [{b['task_id']}] {b['reason']} {b['claim']}")
        self.log(
            f"Correct and re-audit, then run `lab-orchestrator resume {self.state['job_id']}`, "
            f"or accept with `lab-orchestrator resume {self.state['job_id']} --accept-qc \"reason\"`."
        )
        return True

    def _run_single_stage(self, stage_name: str, upstream_changed: bool) -> Tuple[bool, bool, Optional[int]]:
        """Execute one stage with invalidation, planting protection, and cancel/quota/failure handling.

        Returns (stage_ok, stage_ran_any, early_exit_code).
        """
        tasks = self.spec["stages"].get(stage_name, [])
        with self.lock:
            self.state["current_stage"] = stage_name
        self.save_state()

        if not tasks:
            self.log(f"Stage {stage_name}: no tasks configured; advancing.")
            return True, False, None

        pending_inv = list(self.state.get("invalidate_stages") or [])
        if upstream_changed or stage_name in pending_inv:
            self.log(f"Upstream stage re-executed; invalidating Stage {stage_name} checkpoints.")
            stage_dir = self.run_dir / stage_name
            prev_outputs = {
                t["task_id"]: list(self.state["tasks"][t["task_id"]].get("output_files") or []) for t in tasks
            }
            with self.lock:
                for t in tasks:
                    ts = self.state["tasks"][t["task_id"]]
                    ts["status"] = "pending"
                    ts["ended_at"] = None
                    ts["last_error"] = None
                    ts["output_files"] = []
                if stage_name == "03_qc":
                    self.state.pop("qc_override", None)
                if stage_name in pending_inv:
                    self.state["invalidate_stages"] = [s for s in pending_inv if s != stage_name]
            self.save_state()
            if self.resume or int(self.state.get("iteration", 1)) > 1:
                for t in tasks:
                    if stage_name == "03_qc":
                        self._archive_qc_artifacts(t, prev_outputs.get(t["task_id"], []))
                    else:
                        _archive_file(stage_dir / f"{t['task_id']}_DONE.json", stage_dir)

        if stage_name == "02_scientists":
            workers = self.spec.get("max_parallel_scientists", 4)
        elif stage_name == "03_qc":
            workers = self.spec.get("max_parallel_qc", 2)
        else:
            workers = 1

        # Snapshot 03_qc/ recursively before Stage 1 or Stage 2 so any verdict/DONE file planted is archived
        qc_pre_snap: Dict[Path, Tuple[int, int]] = {}
        qc_dir = self.run_dir / "03_qc"
        if stage_name in ("01_plan", "02_scientists") and qc_dir.exists():
            for p in qc_dir.rglob("*"):
                if p.is_file() and ".stale" not in p.parts:
                    st_p = p.stat()
                    qc_pre_snap[p.resolve()] = (st_p.st_mtime_ns, st_p.st_size)

        self.log(
            f"--- Entering Stage {stage_name} (round {self.state.get('iteration', 1)}, "
            f"{len(tasks)} task(s), max_workers={workers}) ---"
        )
        ok = self._run_stage_dag(stage_name, tasks, max_workers=workers)
        if stage_name in ("01_plan", "02_scientists") and qc_dir.exists():
            for p in list(qc_dir.rglob("*")):
                if p.is_file() and ".stale" not in p.parts:
                    st_p = p.stat()
                    sig = (st_p.st_mtime_ns, st_p.st_size)
                    if qc_pre_snap.get(p.resolve()) != sig:
                        archived = _archive_file(p, qc_dir)
                        if archived is not None:
                            self.log(f"Archived file planted into 03_qc/ during {stage_name}: {p.name} -> {archived.name}")
        ran_any = bool(getattr(self, "_last_stage_ran_any", False))
        if stage_name == "03_qc":
            self._aggregate_qc_summary()

        if self._is_cancelling():
            with self.lock:
                self.state["status"] = "cancelled"
                self.state["orchestrator_pid"] = None
                self.state["orchestrator_pid_starttime"] = None
                for t in self.state["tasks"].values():
                    if t["status"] in ("running", "waiting_retry", "awaiting_external"):
                        t["status"] = "cancelled"
                        t["pid"] = None
                        t["pgid"] = None
                        t["pid_starttime"] = None
                        t["boot_id"] = None
                        t["proc_token"] = None
            if self._save_final_state():
                self.log("Campaign cancelled cleanly.")
            return False, ran_any, 130

        any_real_fail = any(self.state["tasks"][t["task_id"]]["status"] == "failed" for t in tasks)
        if not ok and getattr(self, "_quota_paused", False) and not any_real_fail:
            with self.lock:
                self.state["status"] = "quota_paused"
                self.state["orchestrator_pid"] = None
                self.state["orchestrator_pid_starttime"] = None
            self.save_state()
            self.log(
                f"Stage {stage_name} paused due to max_retry_minutes quota limit. "
                f"Run `lab-orchestrator resume {self.state['job_id']}` when quota recovers."
            )
            return False, ran_any, 4

        if not ok:
            with self.lock:
                self.state["status"] = "failed"
                self.state["orchestrator_pid"] = None
                self.state["orchestrator_pid_starttime"] = None
            self.save_state()
            self.log(f"Stage {stage_name} failed; stopping campaign. Inspect logs and run `lab-orchestrator resume {self.state['job_id']}` after fixing.")
            return False, ran_any, 1

        return True, ran_any, None

    def _apply_pending_round_cleanup(self) -> None:
        """Complete any interrupted round-transition archiving so stale DONE/audit files cannot be reused."""
        pending = self.state.get("pending_round_cleanup")
        if not isinstance(pending, dict):
            return
        flagged_sci = set(pending.get("stage2_tasks") or [])
        s2_prev = pending.get("stage2_prev_outputs") or {}
        qc_prev = pending.get("qc_prev_outputs") or {}
        sci_dir = self.run_dir / "02_scientists"
        run_root = self.run_dir.resolve()
        for t in self.spec["stages"].get("02_scientists", []):
            tid = t["task_id"]
            if tid in flagged_sci:
                _archive_file(sci_dir / f"{tid}_DONE.json", sci_dir)
                if t["backend"] == "external_handoff":
                    ext_outs = [
                        p for p in dict.fromkeys(
                            self._declared_artifact_paths(t) + [Path(x) for x in (s2_prev.get(tid) or [])]
                        )
                        if not p.name.endswith("_DONE.json")
                    ]
                    protected_ext = self._protected_outputs(t, ext_outs)
                    for p in ext_outs:
                        if p.resolve() in protected_ext:
                            continue
                        try:
                            p.resolve().relative_to(run_root)
                            _archive_file(p, sci_dir)
                        except ValueError:
                            pass
        for qt in self.spec["stages"].get("03_qc", []):
            self._archive_qc_artifacts(qt, qc_prev.get(qt["task_id"]) or [])
        with self.lock:
            self.state.pop("pending_round_cleanup", None)
        self.save_state()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, self._handle_signal)
        if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
            signal.signal(signal.SIGHUP, self._handle_signal)
        self._quota_paused = False

        # Honour an early cancel issued while this runner was still booting
        if (not self.resume and self.state.get("status") == "cancelled") or self._is_cancelling():
            with self.lock:
                self.state["status"] = "cancelled"
                self.state["orchestrator_pid"] = None
                self.state["orchestrator_pid_starttime"] = None
            self.save_state()
            self.log("Campaign cancelled before startup; exiting cleanly.")
            return 130

        with self.lock:
            self.state["orchestrator_pid"] = os.getpid()
            self.state["orchestrator_pid_starttime"] = _get_pid_starttime(os.getpid())
            self.state["orchestrator_boot_id"] = _get_boot_id()
            self.state["status"] = "running"
            self.state.setdefault("iteration", 1)
            self.state.setdefault("iteration_history", [])
            self.state.setdefault("latest_qc_feedback", None)
        self.save_state()
        launcher_pid_file = self.run_dir / ".launcher_pid.json"
        if launcher_pid_file.exists():
            try:
                launcher_pid_file.unlink()
            except OSError:
                pass
        self._apply_pending_round_cleanup()
        self.log(f"=== Campaign '{self.spec['campaign_name']}' ({self.state['job_id']}) {'RESUMED' if self.resume else 'STARTED'} (PID={os.getpid()}) ===")

        try:
            upstream_changed = False
            max_iterations = int(self.spec.get("max_iterations", 1))

            # Stage 1: Planning
            ok, ran_any, exit_code = self._run_single_stage("01_plan", upstream_changed)
            if exit_code is not None:
                return exit_code
            if ran_any:
                upstream_changed = True

            # Stages 2 + 3: Scientists & QC (with optional bounded revision loop when max_iterations > 1)
            while True:
                ok, ran_any, exit_code = self._run_single_stage("02_scientists", upstream_changed)
                if exit_code is not None:
                    return exit_code
                if ran_any:
                    upstream_changed = True

                ok, ran_any, exit_code = self._run_single_stage("03_qc", upstream_changed)
                if exit_code is not None:
                    return exit_code
                if ran_any:
                    upstream_changed = True

                qc_tasks = self.spec["stages"].get("03_qc", [])
                if qc_tasks and self._qc_gate_blocks(finalize_stop=False):
                    blocking = self.state.get("qc_summary", {}).get("blocking", [])
                    current_iter = int(self.state.get("iteration", 1))
                    cur_sig = self._blocking_signature(blocking)
                    history = list(self.state.get("iteration_history") or [])
                    prev_sig = history[-1].get("blocking_signature") if history else None
                    stagnated = (prev_sig is not None) and (prev_sig == cur_sig)
                    structural_block = any("same_model_family_audit" in str(b.get("reason", "")) for b in blocking)

                    if current_iter >= max_iterations or stagnated or structural_block or not self.spec["stages"].get("02_scientists"):
                        if stagnated:
                            self.log(
                                f"QC revision loop stopped early at round {current_iter}: "
                                "blocking issues stagnated (identical to previous round)."
                            )
                        elif structural_block:
                            self.log(
                                f"QC revision loop stopped immediately at round {current_iter}: "
                                "same_model_family_audit is a spec configuration issue that cannot be resolved by retrying Stage 2."
                            )
                        self._qc_gate_blocks(finalize_stop=True)
                        return 3

                    # Archive round artifacts, write QC feedback, reset flagged Stage 2 & all Stage 3 tasks
                    feedback_path = self._archive_iteration_round(current_iter, blocking)
                    flagged_sci = self._select_flagged_stage2_tasks(blocking)
                    self.log(
                        f"QC round {current_iter}/{max_iterations} blocked ({len(blocking)} issue(s)); "
                        f"starting revision round {current_iter + 1} for Stage 2 task(s): {sorted(flagged_sci)}"
                    )
                    prev_outputs = {
                        tid: list(ts.get("output_files") or []) for tid, ts in self.state["tasks"].items()
                    }
                    with self.lock:
                        history.append({
                            "round": current_iter,
                            "ended_at": utc_now_iso(),
                            "blocking_count": len(blocking),
                            "blocking_signature": cur_sig,
                            "flagged_tasks": sorted(flagged_sci),
                            "feedback_file": str(feedback_path),
                        })
                        self.state["iteration_history"] = history
                        self.state["iteration"] = current_iter + 1
                        self.state["latest_qc_feedback"] = str(feedback_path)
                        self.state.pop("qc_override", None)
                        self.state["pending_round_cleanup"] = {
                            "stage2_tasks": sorted(flagged_sci),
                            "stage2_prev_outputs": {sid: prev_outputs.get(sid, []) for sid in flagged_sci},
                            "qc_prev_outputs": {qt["task_id"]: prev_outputs.get(qt["task_id"], []) for qt in qc_tasks},
                        }
                        for sid in flagged_sci:
                            ts = self.state["tasks"][sid]
                            ts["status"] = "pending"
                            ts["ended_at"] = None
                            ts["last_error"] = None
                            ts["output_files"] = []
                        for qt in qc_tasks:
                            ts = self.state["tasks"][qt["task_id"]]
                            ts["status"] = "pending"
                            ts["ended_at"] = None
                            ts["last_error"] = None
                            ts["output_files"] = []
                    self.save_state()
                    self._apply_pending_round_cleanup()
                    upstream_changed = False
                    continue
                break

            # Stage 4: Final Presentation
            ok, ran_any, exit_code = self._run_single_stage("04_final", upstream_changed)
            if exit_code is not None:
                return exit_code

            with self.lock:
                self.state["status"] = "done"
                self.state["current_stage"] = "completed"
                self.state["orchestrator_pid"] = None
                self.state["orchestrator_pid_starttime"] = None
            if not self._save_final_state():
                return 130
            self.log(f"=== Campaign '{self.spec['campaign_name']}' ({self.state['job_id']}) COMPLETED SUCCESSFULLY ===")
            return 0
        except Exception as exc:
            tb = traceback.format_exc()
            self.log(f"FATAL orchestrator exception: {exc}\n{tb}")
            try:
                with self.lock:
                    self.state["status"] = "failed"
                    self.state["orchestrator_pid"] = None
                    self.state["orchestrator_pid_starttime"] = None
                    self.state["last_error"] = str(exc)
                self.save_state()
            except Exception:
                pass
            return 130 if self._stop_requested() else 1


# ------------------------------------------------------------------------------
# CLI Subcommands
# ------------------------------------------------------------------------------

_SENSITIVE_ENV_TOKENS = ("KEY", "SECRET", "TOKEN", "PASS", "AUTH", "CRED", "COOKIE", "PRIVATE")
_SKIP_TMUX_ENV_KEYS = {"TMUX", "TMUX_PANE", "_", "SHLVL", "PWD", "OLDPWD", "LAB_ORCH_ALLOW_PARTNER_MODELS"}


def _is_safe_tmux_env(key: str) -> bool:
    if not key or key in _SKIP_TMUX_ENV_KEYS:
        return False
    up = key.upper()
    return not any(tok in up for tok in _SENSITIVE_ENV_TOKENS)


def spawn_tmux_runner(run_dir: Path, job_id: str, resume: bool = False) -> str:
    if not shutil.which("tmux"):
        raise RuntimeError(
            "`tmux` is not installed or not on PATH. Install tmux (e.g. `sudo apt install tmux` or `brew install tmux`) before running detached campaigns."
        )
    session_name = f"lab_{job_id}"
    if tmux_session_exists(session_name):
        raise RuntimeError(f"tmux session '{session_name}' is already running.")

    py_exe = sys.executable or "/usr/bin/python3"
    # Explicitly enforce submit-time LAB_ORCH_ALLOW_PARTNER_MODELS so a pre-existing tmux server cannot leak it
    env_args: List[str] = ["env"]
    if os.environ.get("LAB_ORCH_ALLOW_PARTNER_MODELS") == "1":
        env_args.append("LAB_ORCH_ALLOW_PARTNER_MODELS=1")
    else:
        env_args += ["-u", "LAB_ORCH_ALLOW_PARTNER_MODELS"]
    for k in ("PYTHONPATH", "LAB_ORCH_HOME"):
        if k in os.environ:
            env_args.append(f"{k}={os.environ[k]}")

    cmd_parts = env_args + [py_exe, "-m", "lab_orchestrator", "_run", "--run-dir", str(run_dir)]
    if resume:
        cmd_parts.append("--resume")
    inner_cmd = " ".join(shlex.quote(p) for p in cmd_parts)

    # Pass non-secret submit-time env vars to tmux via -e (never writing secrets to disk)
    tmux_env_flags: List[str] = []
    skipped_sensitive: List[str] = []
    for k, v in os.environ.items():
        if k in _SKIP_TMUX_ENV_KEYS:
            continue
        if not _is_safe_tmux_env(k):
            skipped_sensitive.append(k)
            continue
        if "\x00" not in v and "\n" not in v and len(v) < 4096:
            tmux_env_flags += ["-e", f"{k}={v}"]
    if skipped_sensitive:
        print(
            f"WARNING: Sensitive environment variable(s) not forwarded via tmux -e: {', '.join(sorted(skipped_sensitive))}. "
            "Configure them in the workstation environment (not in spec.json) if a task requires them.",
            file=sys.stderr,
        )

    res = subprocess.run(
        ["tmux", "new-session", "-d", "-c", str(run_dir), *tmux_env_flags, "-s", session_name, inner_cmd],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0 and tmux_env_flags:
        # Fallback for older tmux (<3.2) without -e support
        res = subprocess.run(
            ["tmux", "new-session", "-d", "-c", str(run_dir), "-s", session_name, inner_cmd],
            capture_output=True,
            text=True,
        )
    if res.returncode != 0:
        raise RuntimeError(f"Failed to launch tmux session '{session_name}': {res.stderr.strip()}")
    return session_name


def _win_background_flags() -> int:
    """Creation flags for the hidden background runner, which keeps running after its terminal closes.

    CREATE_NO_WINDOW gives the runner its own invisible console. DETACHED_PROCESS must not be added: it leaves the
    process without any console, so the `python.exe` launcher of a virtual environment makes Windows open a visible
    console window for the real interpreter, and closing that window would stop the campaign.
    """
    return getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)


def spawn_detached_windows_runner(run_dir: Path, job_id: str, resume: bool = False) -> str:
    """Spawn a detached background orchestrator process on native Windows without tmux."""
    py_exe = sys.executable
    if not py_exe:
        raise RuntimeError("Python executable path could not be determined.")
    cmd = [py_exe, "-m", "lab_orchestrator", "_run", "--run-dir", str(run_dir)]
    if resume:
        cmd.append("--resume")

    env = os.environ.copy()
    env.setdefault("LAB_ORCH_HOME", str(ORCHESTRATOR_HOME))
    pkg_parent = str(Path(__file__).resolve().parents[1])
    if (Path(pkg_parent) / "lab_orchestrator" / "__init__.py").is_file():
        cur_pp = env.get("PYTHONPATH", "")
        if pkg_parent not in (cur_pp.split(os.pathsep) if cur_pp else []):
            env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{cur_pp}" if cur_pp else pkg_parent

    boot_log = run_dir / "logs" / "_orchestrator_boot.log"
    boot_log.parent.mkdir(parents=True, exist_ok=True)
    flags = _win_background_flags()
    breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    with open(boot_log, "a", encoding="utf-8") as boot_fh:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(run_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=boot_fh,
                stderr=boot_fh,
                creationflags=flags | breakaway_flag,
                close_fds=True,
            )
        except OSError:
            print(
                f"WARNING: Current Windows job restricted CREATE_BREAKAWAY_FROM_JOB for '{job_id}'. "
                "Closing this terminal or SSH session may stop the background runner "
                f"(use `lab-orchestrator resume {job_id}` to continue).",
                file=sys.stderr,
            )
            proc = subprocess.Popen(
                cmd,
                cwd=str(run_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=boot_fh,
                stderr=boot_fh,
                creationflags=flags,
                close_fds=True,
            )

    # Record launcher PID out-of-band so an immediate `cancel` before startup finishes can stop it
    try:
        atomic_write_json(
            run_dir / ".launcher_pid.json",
            {"pid": proc.pid, "pid_starttime": _get_pid_starttime(proc.pid)},
        )
    except Exception:
        pass

    state_path = run_dir / "state.json"
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            st = read_json(state_path)
            if st.get("orchestrator_pid") or st.get("status") != "pending":
                return "windows-detached"
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.05)

    if proc.poll() is not None:
        try:
            st = read_json(state_path)
            if st.get("status") != "pending":
                return "windows-detached"
        except Exception:
            pass
        err_txt = tail_lines(boot_log, 10)
        raise RuntimeError(
            f"Detached Windows runner for '{job_id}' exited early (code {proc.returncode}): "
            + (" | ".join(err_txt) if err_txt else "see logs/_orchestrator_boot.log")
        )
    return "windows-detached"


def _parse_pep440_key(ver: str) -> Tuple[Tuple[int, ...], int, int]:
    """Parse a PEP 440-style version into (release_nums, stage_rank, stage_num).

    stage_rank ordering: dev=0 < a/alpha=1 < b/beta=2 < rc/c=3 < final=4 < post=5.
    """
    s = ver.strip().lower().split("+", 1)[0]
    m = re.match(
        r"^(?:(\d+)!)?(\d+(?:\.\d+)*)(?:[._-]?(dev|a|alpha|b|beta|rc|c|post)[._-]?(\d*))?",
        s,
    )
    if not m:
        nums = re.findall(r"\d+", s)
        return (tuple(int(n) for n in nums) if nums else (0,), 4, 0)
    rel = tuple(int(x) for x in m.group(2).split("."))
    tag = m.group(3)
    num = int(m.group(4)) if m.group(4) else 0
    if not tag:
        rank = 4
    elif tag == "dev":
        rank = 0
    elif tag in ("a", "alpha"):
        rank = 1
    elif tag in ("b", "beta"):
        rank = 2
    elif tag in ("rc", "c"):
        rank = 3
    else:
        rank = 5
    return (rel, rank, num)


def _cmp_pep440(a_ver: str, b_ver: str) -> int:
    ar, a_rank, a_num = _parse_pep440_key(a_ver)
    br, b_rank, b_num = _parse_pep440_key(b_ver)
    n = max(len(ar), len(br))
    ka = (ar + (0,) * (n - len(ar)), a_rank, a_num)
    kb = (br + (0,) * (n - len(br)), b_rank, b_num)
    return -1 if ka < kb else (1 if ka > kb else 0)


def _version_satisfies(installed_ver: str, constraint_str: str) -> bool:
    if not constraint_str.strip():
        return True
    iv_rel, _, _ = _parse_pep440_key(installed_ver)
    for clause in constraint_str.split(","):
        clause = clause.strip()
        if not clause:
            continue
        m = re.match(r"^(===|==|!=|>=|<=|>|<|~=)\s*([0-9][0-9A-Za-z._*+-]*)$", clause)
        if not m:
            return False
        op, req_s = m.group(1), m.group(2)
        if op == "===":
            if installed_ver.strip() != req_s:
                return False
            continue
        if req_s.endswith(".*"):
            if op not in ("==", "!="):
                return False
            prefix = tuple(int(x) for x in req_s[:-2].split(".") if x.isdigit())
            matched = len(prefix) > 0 and iv_rel[: len(prefix)] == prefix
            if op == "==" and not matched:
                return False
            if op == "!=" and matched:
                return False
            continue
        cmp_val = _cmp_pep440(installed_ver, req_s)
        if op == "==" and cmp_val != 0:
            return False
        if op == "!=" and cmp_val == 0:
            return False
        if op == ">=" and cmp_val < 0:
            return False
        if op == "<=" and cmp_val > 0:
            return False
        if op == ">" and cmp_val <= 0:
            return False
        if op == "<" and cmp_val >= 0:
            return False
        if op == "~=":
            rv_rel, _, _ = _parse_pep440_key(req_s)
            if cmp_val < 0:
                return False
            if len(rv_rel) >= 2 and iv_rel[: len(rv_rel) - 1] != rv_rel[: len(rv_rel) - 1]:
                return False
    return True


def _check_pip_package(pkg_spec: str) -> bool:
    raw = pkg_spec.strip()
    m_name = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?(.*)$", raw)
    if not m_name:
        return True
    name = m_name.group(1).strip()
    constraints = m_name.group(2).strip()
    try:
        dist = importlib.metadata.distribution(name)
        if constraints:
            return _version_satisfies(dist.version, constraints)
        return True
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:
        pass
    if constraints:
        return False
    mod_name = name.replace("-", "_")
    try:
        return importlib.util.find_spec(mod_name) is not None
    except Exception:
        return False


def _get_conda_installed_names() -> Optional[set[str]]:
    exe = shutil.which("mamba") or shutil.which("conda")
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "list", "--json"], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0 and proc.stdout.strip():
            items = json.loads(proc.stdout)
            if isinstance(items, list):
                return {str(it.get("name", "")).lower() for it in items if isinstance(it, dict)}
    except Exception:
        pass
    return None


def _build_tool_install_cmd(tool: str) -> Tuple[Optional[List[str]], Optional[str]]:
    """Return (auto_cmd, manual_hint) for installing a missing CLI tool safely."""
    if sys.platform == "darwin":
        brew = shutil.which("brew")
        if brew:
            return [brew, "install", tool], None
        return None, f"brew install {tool}"

    # Prefer mamba/conda for bioinformatics/CLI tools other than tmux
    if tool != "tmux":
        conda_exe = shutil.which("mamba") or shutil.which("conda")
        if conda_exe:
            return [conda_exe, "install", "-y", "-c", "conda-forge", "-c", "bioconda", tool], None

    apt = shutil.which("apt-get")
    if apt:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            return [apt, "install", "-y", tool], None
        sudo = shutil.which("sudo")
        if sudo:
            try:
                chk = subprocess.run([sudo, "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
                if chk.returncode == 0:
                    return [sudo, "-n", apt, "install", "-y", tool], None
            except Exception:
                pass
        return None, f"sudo apt-get install -y {tool}"

    return None, f"Install '{tool}' and ensure it is on PATH"


# Official installers of the AI command-line tools: (PowerShell script, POSIX shell script).
# Both install into the user's own folder and need no administrator rights.
_AI_CLI_INSTALLERS: Dict[str, Tuple[str, str]] = {
    "agy": ("https://antigravity.google/cli/install.ps1", "https://antigravity.google/cli/install.sh"),
    "claude": ("https://claude.ai/install.ps1", "https://claude.ai/install.sh"),
}


def _build_ai_cli_install_cmd(name: str) -> Tuple[Optional[List[str]], Optional[str]]:
    """Return (auto_cmd, manual_hint) that runs the official installer of `agy` or `claude`."""
    ps1_url, sh_url = _AI_CLI_INSTALLERS[name]
    if os.name == "nt":
        ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        script = f"irm {ps1_url} | iex"
        if ps_exe:
            return [ps_exe, "-NoProfile", "-NonInteractive", "-Command", f"$ErrorActionPreference = 'Stop'; {script}"], None
        return None, f"Run in PowerShell: {script}"
    script = f"curl -fsSL {sh_url} | bash"
    if shutil.which("bash") and shutil.which("curl"):
        return ["bash", "-c", f"set -o pipefail; {script}"], None
    return None, f"Install `curl` and `bash`, then run: {script}"


def run_preflight(
    spec: Optional[Dict[str, Any]] = None,
    require_tmux: bool = False,
    install_missing: bool = False,
    assume_yes: bool = False,
    check_agy_auth: bool = False,
    require_ai_clis: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    """Run pre-flight environment and campaign checks, optionally installing missing dependencies."""
    checks: List[Dict[str, Any]] = []
    warnings: List[str] = []
    missing_installable: List[Dict[str, str]] = []
    installed: List[Dict[str, Any]] = []
    manual_actions: List[str] = []

    def _add(name: str, status: str, detail: str, blocking: bool = False) -> None:
        checks.append({"name": name, "status": status, "detail": detail, "blocking": blocking})
        if status == "warn":
            warnings.append(f"{name}: {detail}")

    # 1. Python version >= 3.10
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):
        _add("python_version", "ok", py_ver)
    else:
        _add("python_version", "fail", f"{py_ver} (requires >=3.10)", blocking=True)

    # 2. ORCHESTRATOR_HOME writability
    try:
        ORCHESTRATOR_HOME.mkdir(parents=True, exist_ok=True)
        probe = ORCHESTRATOR_HOME / f".doctor_probe_{uuid.uuid4().hex[:6]}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        _add("orch_home", "ok", str(ORCHESTRATOR_HOME))
    except Exception as exc:
        _add("orch_home", "fail", f"{ORCHESTRATOR_HOME} not writable ({exc})", blocking=True)

    # 3. Free disk space
    try:
        disk_target = ORCHESTRATOR_HOME
        if spec:
            cand = Path(spec["project_dir"]).expanduser()
            while not cand.exists() and cand.parent != cand:
                cand = cand.parent
            if cand.exists():
                disk_target = cand
        usage = shutil.disk_usage(str(disk_target))
        free_gib = usage.free / (1024 ** 3)
        if usage.free < 100 * 1024 * 1024:
            _add("disk_space", "fail", f"{free_gib:.2f} GiB free at {disk_target} (< 0.10 GiB)", blocking=True)
        elif free_gib < 1.0:
            _add("disk_space", "warn", f"{free_gib:.2f} GiB free at {disk_target} (< 1.0 GiB)")
        else:
            _add("disk_space", "ok", f"{free_gib:.1f} GiB free at {disk_target}")
    except Exception as exc:
        _add("disk_space", "warn", f"unavailable ({exc})")

    # 4. tmux availability
    tmux_bin = shutil.which("tmux")
    if os.name == "nt":
        if tmux_bin:
            _add("tmux", "ok", tmux_bin)
        else:
            _add("tmux", "info", "not used on native Windows (`submit` uses detached background process)")
    elif tmux_bin:
        _add("tmux", "ok", tmux_bin)
    elif require_tmux:
        _add("tmux", "fail", "tmux not found on PATH (required for detached `submit`; use `run` for foreground mode)", blocking=True)
        missing_installable.append({"kind": "tool", "name": "tmux"})
    else:
        _add("tmux", "warn", "tmux not found on PATH (foreground `run` works; detached `submit` requires tmux)")

    # 5. GPU telemetry (informational)
    nvsmi = shutil.which("nvidia-smi")
    if not nvsmi:
        _add("gpu", "info", "nvidia-smi not found (CPU-only mode)")
    else:
        try:
            gproc = subprocess.run(
                [nvsmi, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if gproc.returncode == 0 and gproc.stdout.strip():
                gpus = [ln.strip() for ln in gproc.stdout.strip().splitlines()]
                _add("gpu", "ok", f"{len(gpus)} GPU(s): {gpus[0]}")
            else:
                err = (gproc.stderr or gproc.stdout or "").strip().splitlines()
                _add("gpu", "warn", f"nvidia-smi failed ({err[0] if err else f'exit {gproc.returncode}'})")
        except Exception as exc:
            _add("gpu", "warn", f"nvidia-smi check error ({exc})")

    # Inspect backends used in spec (if provided)
    all_tasks: List[Tuple[str, Dict[str, Any]]] = []
    if spec:
        for st_name in STAGES_ORDER:
            for t in spec["stages"].get(st_name, []):
                all_tasks.append((st_name, t))
    uses_agy = "agy" in require_ai_clis or any(t["backend"] == "agy" for _, t in all_tasks)
    uses_claude = "claude" in require_ai_clis or any(t["backend"] == "claude_cli" for _, t in all_tasks)

    # 6. agy CLI (+ login status in doctor)
    agy_bin = resolve_binary("agy", _default_cli_paths("agy"))
    if agy_bin:
        agy_prefix: Optional[List[str]] = None
        try:
            agy_prefix = _resolve_llm_executable("agy", agy_bin)
            _add("agy_cli", "ok", agy_bin)
        except RuntimeError as exc:
            if uses_agy:
                _add("agy_cli", "fail", str(exc), blocking=True)
                manual_actions.append("Install a native `.exe` `agy` launcher (or standard npm shim with `node.exe`).")
            else:
                _add("agy_cli", "warn", str(exc))
        if agy_prefix and check_agy_auth:
            try:
                ap = subprocess.run([*agy_prefix, "login", "--status"], capture_output=True, text=True, timeout=10)
                msg = (ap.stdout or ap.stderr or "").strip().splitlines()
                summary_line = msg[0] if msg else f"exit {ap.returncode}"
                if ap.returncode == 0:
                    _add("agy_auth", "ok", summary_line)
                elif spec is not None and uses_agy:
                    _add("agy_auth", "fail", f"not signed in ({summary_line}); run `agy login`", blocking=True)
                    manual_actions.append("Run `agy login` (or `agy login --no-browser` over SSH).")
                else:
                    _add("agy_auth", "warn", f"not signed in ({summary_line}); run `agy login`")
            except Exception as exc:
                _add("agy_auth", "warn", f"could not check login status ({exc})")
    elif uses_agy:
        _add("agy_cli", "fail", "`agy` not found in PATH or its default install folder (the Antigravity desktop app does not include it)", blocking=True)
        missing_installable.append({"kind": "ai_cli", "name": "agy"})
        manual_actions.append("Run `lab-orchestrator setup` to install the Antigravity CLI (`agy`), then sign in with `agy login`.")
    else:
        _add("agy_cli", "info", "not found (optional unless a task uses backend 'agy')")

    # 7. claude CLI
    claude_bin = resolve_binary("claude", _default_cli_paths("claude"))
    if claude_bin:
        try:
            _resolve_llm_executable("claude", claude_bin)
            _add("claude_cli", "ok", claude_bin)
        except RuntimeError as exc:
            if uses_claude:
                _add("claude_cli", "fail", str(exc), blocking=True)
                manual_actions.append("Install a native `.exe` `claude` launcher (or standard npm shim with `node.exe`).")
            else:
                _add("claude_cli", "warn", str(exc))
    elif uses_claude:
        _add("claude_cli", "fail", "`claude` CLI not found in PATH or ~/.local/bin", blocking=True)
        missing_installable.append({"kind": "ai_cli", "name": "claude"})
        manual_actions.append("Run `lab-orchestrator setup --with-claude` to install the Claude Code CLI (`claude`), then start `claude` once to sign in.")
    else:
        _add("claude_cli", "info", "not found (optional unless a task uses backend 'claude_cli')")

    # 8. Spec-specific checks
    if spec is not None:
        proj_vars = {"project_dir": spec["project_dir"]}
        # 8a. raw_data_paths (relative paths resolved against project_dir)
        missing_raw: List[str] = []
        proj_root = Path(spec["project_dir"])
        for rp in spec.get("raw_data_paths", []):
            rp_sub = safe_substitute(str(rp), proj_vars)
            if "{" in rp_sub:
                continue
            p_raw = Path(rp_sub).expanduser()
            exists = p_raw.exists() if p_raw.is_absolute() else ((proj_root / p_raw).exists() or p_raw.exists())
            if not exists:
                missing_raw.append(rp_sub)
        if missing_raw:
            _add("raw_data_paths", "fail", f"missing path(s): {missing_raw}", blocking=True)
        elif spec.get("raw_data_paths"):
            _add("raw_data_paths", "ok", f"{len(spec['raw_data_paths'])} path(s) verified")

        # 8b. Model routing check (strict Gemini-on-agy policy)
        routing_errors: List[str] = []
        for st_name, t in all_tasks:
            if t["backend"] == "agy":
                try:
                    resolve_agy_model(st_name, t, spec)
                except ValueError as exc:
                    routing_errors.append(str(exc))
        if routing_errors:
            _add("model_routing", "fail", "; ".join(routing_errors), blocking=True)
        elif uses_agy:
            _add("model_routing", "ok", "all agy tasks satisfy Gemini routing policy")

        # 8c. Static cross-model QC check
        if spec.get("enforce_cross_model_qc", True):
            sci_tasks = spec["stages"].get("02_scientists", [])
            qc_tasks = spec["stages"].get("03_qc", [])
            if sci_tasks and qc_tasks:
                qc_fams = {_infer_model_family("03_qc", qt, spec) for qt in qc_tasks}
                non_shell_qc_fams = {f for f in qc_fams if f != "shell"}
                same_fam_conflicts: List[str] = []
                for st_task in sci_tasks:
                    af = _infer_model_family("02_scientists", st_task, spec)
                    if af in ("gemini", "claude") and non_shell_qc_fams == {af}:
                        same_fam_conflicts.append(f"{st_task['task_id']} ({af})")
                if same_fam_conflicts:
                    _add(
                        "cross_model_qc",
                        "fail",
                        f"Stage 3 auditor(s) share the exact same model family as Stage 2 task(s): {', '.join(same_fam_conflicts)}",
                        blocking=True,
                    )
                else:
                    _add("cross_model_qc", "ok", "independent Stage 3 auditor family configured")

        # 8d. Required tools + list-form shell command[0] + shell interpreter for string-form shell commands
        str_shell_tasks = [
            t for _, t in all_tasks
            if t["backend"] == "shell" and isinstance(t.get("command"), str)
        ]
        if str_shell_tasks:
            if os.name == "nt":
                needed_modes = sorted({str(t.get("shell") or "auto").lower().strip() for t in str_shell_tasks})
                for mode in needed_modes:
                    resolved_sh = _resolve_windows_shell(mode)
                    if resolved_sh:
                        sh_kind, sh_exe = resolved_sh
                        chk_name = "shell_bash" if mode == "bash" else "shell_win"
                        _add(chk_name, "ok", f"{sh_kind}: {sh_exe}")
                    else:
                        if mode == "bash":
                            _add(
                                "shell_bash",
                                "fail",
                                "Git Bash not found (required by task with shell='bash'; install Git for Windows or use shell='powershell' / list-form command)",
                                blocking=True,
                            )
                            manual_actions.append("Install Git for Windows (Git Bash) or set `\"shell\": \"powershell\"` / use list-form `command`.")
                        else:
                            _add(
                                "shell_win",
                                "fail",
                                f"Windows shell (mode='{mode}') not found (install Git for Windows / PowerShell or use list-form `command`)",
                                blocking=True,
                            )
                            manual_actions.append("Install Git for Windows or PowerShell, or rewrite shell tasks as list-form `command`.")
            else:
                bash_bin = shutil.which("bash")
                if bash_bin:
                    _add("shell_bash", "ok", bash_bin)
                else:
                    _add(
                        "shell_bash",
                        "fail",
                        "`bash` not found on PATH (required for string-form shell commands; install bash or use list-form `command`)",
                        blocking=True,
                    )
                    manual_actions.append("Install `bash` or rewrite shell tasks as list-form `command`.")

        tools_to_check: List[Tuple[str, Path]] = [(tl, proj_root) for tl in spec.get("required_tools", [])]
        seen_tools: set[Tuple[str, str]] = {(tl, str(proj_root)) for tl in spec.get("required_tools", [])}
        for _, t in all_tasks:
            if t["backend"] == "shell" and isinstance(t.get("command"), list) and t["command"]:
                cmd0 = safe_substitute(str(t["command"][0]), {**proj_vars, "python": sys.executable or "python3"})
                if "{" not in cmd0:
                    t_cwd_str = safe_substitute(str(t.get("cwd") or spec["project_dir"]), proj_vars)
                    t_cwd = Path(t_cwd_str).expanduser() if "{" not in t_cwd_str else proj_root
                    key = (cmd0, str(t_cwd))
                    if key not in seen_tools:
                        seen_tools.add(key)
                        tools_to_check.append((cmd0, t_cwd))

        for tool, base_dir in tools_to_check:
            p_tool = Path(tool).expanduser()
            resolved_path: Optional[Path] = None
            if p_tool.is_absolute():
                if p_tool.exists() and p_tool.is_file():
                    resolved_path = p_tool
            elif os.sep in tool or "/" in tool:
                for cand in (base_dir / p_tool, p_tool):
                    if cand.exists() and cand.is_file():
                        resolved_path = cand
                        break
            which_hit = shutil.which(tool)
            found = (resolved_path is not None) or (which_hit is not None)
            if found:
                _add(f"tool:{tool}", "ok", which_hit or str(resolved_path))
            else:
                _add(f"tool:{tool}", "fail", f"required executable '{tool}' not found on PATH", blocking=True)
                if os.sep not in tool and "/" not in tool:
                    missing_installable.append({"kind": "tool", "name": tool})

        # 8e. pip_packages
        for pkg in spec.get("pip_packages", []):
            if _check_pip_package(pkg):
                _add(f"pip:{pkg}", "ok", "installed")
            else:
                _add(f"pip:{pkg}", "fail", f"Python package '{pkg}' not installed", blocking=True)
                missing_installable.append({"kind": "pip", "name": pkg})

        # 8f. conda_packages
        conda_pkgs = spec.get("conda_packages", [])
        if conda_pkgs:
            conda_set = _get_conda_installed_names()
            for pkg in conda_pkgs:
                pkg_name = re.split(r"[<>=!~\s]", pkg, maxsplit=1)[0].strip().lower()
                ok_pkg = (conda_set is not None and pkg_name in conda_set) or _check_pip_package(pkg_name)
                if ok_pkg:
                    _add(f"conda:{pkg}", "ok", "installed")
                else:
                    _add(f"conda:{pkg}", "fail", f"conda package '{pkg}' not installed", blocking=True)
                    missing_installable.append({"kind": "conda", "name": pkg})

    # Optional safe auto-installation
    if install_missing and missing_installable:
        # Actions noted so far describe the state before installation. After it, only the new check's own actions apply.
        actions_before_install = len(manual_actions)
        plan_cmds: List[Tuple[str, List[str], List[Dict[str, str]]]] = []
        pip_items = [m for m in missing_installable if m["kind"] == "pip"]
        conda_items = [m for m in missing_installable if m["kind"] == "conda"]
        tool_items = [m for m in missing_installable if m["kind"] == "tool"]
        cli_items = [m for m in missing_installable if m["kind"] == "ai_cli"]

        if pip_items:
            if importlib.util.find_spec("pip") is not None:
                plan_cmds.append((
                    "pip",
                    [sys.executable, "-m", "pip", "install", *[m["name"] for m in pip_items]],
                    pip_items,
                ))
            else:
                manual_actions.append(
                    f"Install pip for {sys.executable} and run: pip install {' '.join(m['name'] for m in pip_items)}"
                )
        if conda_items:
            conda_exe = shutil.which("mamba") or shutil.which("conda")
            if conda_exe:
                plan_cmds.append((
                    "conda",
                    [conda_exe, "install", "-y", "-c", "conda-forge", "-c", "bioconda", *[m["name"] for m in conda_items]],
                    conda_items,
                ))
            else:
                manual_actions.append(
                    f"Install conda/mamba and run: conda install -y -c conda-forge -c bioconda {' '.join(m['name'] for m in conda_items)}"
                )
        for m in tool_items:
            auto_cmd, manual_hint = _build_tool_install_cmd(m["name"])
            if auto_cmd:
                plan_cmds.append(("tool", auto_cmd, [m]))
            elif manual_hint:
                manual_actions.append(manual_hint)
        for m in cli_items:
            auto_cmd, manual_hint = _build_ai_cli_install_cmd(m["name"])
            if auto_cmd:
                plan_cmds.append(("ai_cli", auto_cmd, [m]))
            elif manual_hint:
                manual_actions.append(manual_hint)

        if plan_cmds:
            approved = assume_yes
            if not approved:
                if sys.stdin.isatty():
                    print("Planned dependency installations:")
                    for _, cmd_list, _ in plan_cmds:
                        print(f"  $ {' '.join(shlex.quote(c) for c in cmd_list)}")
                    try:
                        ans = input("Proceed with installation? [y/N]: ").strip().lower()
                    except EOFError:
                        ans = ""
                    approved = ans in ("y", "yes")
                else:
                    manual_actions.append(
                        "Non-interactive shell: add `--yes` (with `setup` or `--install-missing`) to install missing dependencies."
                    )

            if approved:
                for kind, cmd_list, items in plan_cmds:
                    print(f"Installing {', '.join(it['name'] for it in items)} ...", file=sys.stderr, flush=True)
                    try:
                        res = subprocess.run(
                            cmd_list, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, encoding="utf-8", errors="replace",
                        )
                    except OSError as exc:
                        res = subprocess.CompletedProcess(cmd_list, 1, "", str(exc))
                    installed.append({
                        "kind": kind,
                        "items": [it["name"] for it in items],
                        "command": cmd_list,
                        "returncode": res.returncode,
                    })
                    if res.returncode != 0:
                        err_tail = (res.stderr or res.stdout or "").strip().splitlines()[-3:]
                        manual_actions.append(
                            f"Install failed ({' '.join(cmd_list)}): {' | '.join(err_tail)}"
                        )
                # Re-verify after installation
                recheck = run_preflight(
                    spec=spec,
                    require_tmux=require_tmux,
                    install_missing=False,
                    assume_yes=False,
                    check_agy_auth=check_agy_auth,
                    require_ai_clis=require_ai_clis,
                )
                recheck["installed"] = installed
                recheck["manual_actions"] = list(
                    dict.fromkeys(manual_actions[actions_before_install:] + recheck["manual_actions"])
                )
                return recheck

    ok = not any(c["blocking"] for c in checks)
    return {
        "ok": ok,
        "checks": checks,
        "warnings": warnings,
        "missing_installable": missing_installable,
        "installed": installed,
        "manual_actions": list(dict.fromkeys(manual_actions)),
    }


def _print_preflight_report(report: Dict[str, Any], stream: Any = None) -> None:
    out = stream or sys.stdout
    print(f"Preflight status: {'OK' if report['ok'] else 'FAILED'}", file=out)
    print("-" * 88, file=out)
    print(f"{'CHECK':<26} {'STATUS':<8} {'DETAIL'}", file=out)
    print("-" * 88, file=out)
    for c in report["checks"]:
        print(f"{c['name']:<26} {c['status'].upper():<8} {c['detail']}", file=out)
    print("-" * 88, file=out)
    if report.get("installed"):
        print("Auto-install actions:", file=out)
        for inst in report["installed"]:
            print(f"  - [{inst['kind']}] rc={inst['returncode']} {' '.join(inst['command'])}", file=out)
    if report.get("manual_actions"):
        print("Manual actions required:", file=out)
        for act in report["manual_actions"]:
            print(f"  - {act}", file=out)


def _install_claude_skill() -> Tuple[bool, str]:
    """Copy the bundled skill to the Claude Code skills folder, never replacing a file that differs."""
    dest = Path.home() / ".claude" / "skills" / "lab-orchestrator" / "SKILL.md"
    try:
        content = (Path(__file__).resolve().parent / "assets" / "SKILL.md").read_text(encoding="utf-8")
        if dest.exists():
            if dest.read_text(encoding="utf-8", errors="replace") == content:
                return True, f"Claude skill is up to date: {dest}"
            return False, f"Claude skill kept unchanged (it differs from this version): {dest}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8", newline="\n")
        return True, f"Claude skill installed: {dest}"
    except OSError as exc:
        return False, f"Claude skill not installed ({exc})"


def cmd_setup(args: argparse.Namespace) -> int:
    """Install every missing requirement of this computer, and optionally of one campaign."""
    spec: Optional[Dict[str, Any]] = None
    if args.spec:
        spec_path = Path(args.spec).expanduser().resolve()
        if not spec_path.exists():
            print(f"ERROR: spec file not found: {spec_path}", file=sys.stderr)
            return 1
        spec = normalize_spec(read_json(spec_path))
    clis = tuple(n for n, on in (("agy", not args.no_agy), ("claude", args.with_claude)) if on)
    report = run_preflight(
        spec=spec,
        require_tmux=os.name != "nt",
        install_missing=True,
        assume_yes=args.yes,
        check_agy_auth=True,
        require_ai_clis=clis,
    )
    # A missing sign-in is the one step that only the user can do, so it does not count as a failed setup
    sign_in = [c for c in report["checks"] if c["name"] == "agy_auth" and c["status"] != "ok"]
    failed = [c for c in report["checks"] if c["blocking"] and c["name"] != "agy_auth"]
    report["ok"] = not failed
    if sign_in:
        report["manual_actions"] = [a for a in report["manual_actions"] if "agy login" not in a]
    _print_preflight_report(report)
    if not args.no_skill:
        print(_install_claude_skill()[1])
    if failed:
        print("Setup is incomplete. See the failed checks above.")
        return 1
    if sign_in:
        agy_bin = resolve_binary("agy", _default_cli_paths("agy")) or "agy"
        login = "agy login" if shutil.which("agy") else (f'& "{agy_bin}" login' if os.name == "nt" else f"{shlex.quote(agy_bin)} login")
        print(f"Setup is complete except for sign-in. Run once: {login}")
        return 0
    print("Setup is complete.")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    spec: Optional[Dict[str, Any]] = None
    if args.spec:
        spec_path = Path(args.spec).expanduser().resolve()
        if not spec_path.exists():
            print(f"ERROR: spec file not found: {spec_path}", file=sys.stderr)
            return 1
        spec = normalize_spec(read_json(spec_path))

    report = run_preflight(
        spec=spec,
        require_tmux=False,
        install_missing=args.install_missing,
        assume_yes=args.yes,
        check_agy_auth=True,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_preflight_report(report)
    return 0 if report["ok"] else 1


def _prepare_campaign(
    spec_path: Path, custom_job_id: Optional[str], tmux_session: Optional[str]
) -> Tuple[Dict[str, Any], str, Path, str]:
    if not spec_path.exists():
        raise FileNotFoundError(f"spec file not found: {spec_path}")
    raw_spec = read_json(spec_path)
    spec = normalize_spec(raw_spec)

    if custom_job_id:
        job_id = re.sub(r"[^A-Za-z0-9_-]", "_", custom_job_id)
    else:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", spec["campaign_name"]).strip("_").lower()[:24] or "job"
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
        job_id = f"{slug}_{stamp}_{uuid.uuid4().hex[:4]}"

    project_dir = Path(spec["project_dir"])
    run_dir = project_dir / "_orchestration" / job_id
    if run_dir.exists():
        raise FileExistsError(f"run directory already exists: {run_dir}")

    session = tmux_session if tmux_session is not None else f"lab_{job_id}"
    return spec, job_id, run_dir, session


def _init_campaign_files(spec: Dict[str, Any], job_id: str, run_dir: Path, tmux_session: str) -> None:
    for sub in ("logs", "01_plan", "02_scientists", "03_qc", "04_final"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    atomic_write_json(run_dir / "spec.json", spec)
    init_state = make_initial_state(spec, job_id, run_dir, tmux_session)
    atomic_write_json(run_dir / "state.json", init_state)
    register_job(job_id, Path(spec["project_dir"]), run_dir, tmux_session, spec["campaign_name"])


def cmd_submit(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec).expanduser().resolve()
    default_session = "windows-detached" if os.name == "nt" else None
    spec, job_id, run_dir, tmux_session = _prepare_campaign(spec_path, args.job_id, tmux_session=default_session)

    if not getattr(args, "skip_preflight", False):
        report = run_preflight(
            spec=spec,
            require_tmux=(os.name != "nt"),
            install_missing=getattr(args, "install_missing", False),
            assume_yes=getattr(args, "yes", False),
            check_agy_auth=False,
        )
        if not report["ok"]:
            _print_preflight_report(report, stream=sys.stderr)
            return 1
    elif os.name != "nt" and not shutil.which("tmux"):
        raise RuntimeError(
            "`tmux` is not installed or not on PATH. Install tmux (e.g. `sudo apt install tmux` or `brew install tmux`) before running detached campaigns."
        )

    _init_campaign_files(spec, job_id, run_dir, tmux_session)
    if os.name == "nt":
        spawn_detached_windows_runner(run_dir, job_id, resume=False)
        print(f"Submitted campaign: {spec['campaign_name']}")
        print(f"  job_id:       {job_id}")
        print(f"  run_dir:      {run_dir}")
        print("  mode:         windows-detached")
        print(f"  status:       lab-orchestrator status {job_id}")
        return 0

    spawn_tmux_runner(run_dir, job_id, resume=False)

    print(f"Submitted campaign: {spec['campaign_name']}")
    print(f"  job_id:       {job_id}")
    print(f"  run_dir:      {run_dir}")
    print(f"  tmux_session: {tmux_session}")
    print(f"  attach:       tmux attach -t {tmux_session}")
    print(f"  status:       lab-orchestrator status {job_id}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec).expanduser().resolve()
    spec, job_id, run_dir, session = _prepare_campaign(spec_path, args.job_id, tmux_session="foreground")

    if not getattr(args, "skip_preflight", False):
        report = run_preflight(
            spec=spec,
            require_tmux=False,
            install_missing=getattr(args, "install_missing", False),
            assume_yes=getattr(args, "yes", False),
            check_agy_auth=False,
        )
        if not report["ok"]:
            _print_preflight_report(report, stream=sys.stderr)
            return 1

    _init_campaign_files(spec, job_id, run_dir, session)
    print(f"Running campaign in foreground: {spec['campaign_name']} (job_id={job_id})")
    print(f"  run_dir: {run_dir}")
    runner = CampaignRunner(run_dir, resume=False)
    return runner.run()


def cmd_status(args: argparse.Namespace) -> int:
    run_dir = locate_run_dir(args.job_id, args.project_dir)
    state = read_json(run_dir / "state.json")
    session_mode = state.get("tmux_session")
    is_fg = session_mode == "foreground"
    is_win_bg = session_mode == "windows-detached"
    tmux_alive = False if (is_fg or is_win_bg) else tmux_session_exists(session_mode)
    orch_pid = state.get("orchestrator_pid")
    orch_alive = _is_verified_pid_alive(
        orch_pid,
        state.get("orchestrator_pid_starttime"),
        state.get("orchestrator_boot_id"),
    )
    telemetry = get_system_telemetry()

    # Identify active or most recently modified log file
    tasks = list(state["tasks"].values())
    active_task = next((t for t in tasks if t["status"] in ("running", "waiting_retry", "awaiting_external")), None)
    if active_task:
        tail_target = Path(active_task["log_file"])
    else:
        existing_logs = [Path(t["log_file"]) for t in tasks if Path(t["log_file"]).exists()]
        tail_target = max(existing_logs, key=lambda p: p.stat().st_mtime) if existing_logs else (run_dir / "logs" / "_orchestrator.log")
    recent_lines = tail_lines(tail_target, args.tail)

    if args.json:
        out = {
            "state": state,
            "tmux_alive": tmux_alive,
            "orchestrator_pid_alive": orch_alive,
            "heartbeat_age": human_age(state.get("heartbeat_at")),
            "telemetry": telemetry,
            "tail_file": str(tail_target),
            "tail_lines": recent_lines,
        }
        print(json.dumps(out, indent=2))
        return 0

    done_cnt = sum(1 for t in tasks if t["status"] == "done")
    iter_num = state.get("iteration", 1)
    print(f"Campaign: {state['campaign_name']}  |  Job ID: {state['job_id']}  |  Round: {iter_num}")
    print(f"Status:   {state['status']}  |  Stage: {state.get('current_stage') or '-'}  |  Progress: {done_cnt}/{len(tasks)} tasks done")
    if is_fg:
        print(f"Session:  mode=foreground  |  PID={orch_pid or '-'} ({'ALIVE' if orch_alive else 'DEAD'})  |  Heartbeat age: {human_age(state.get('heartbeat_at'))}")
    elif is_win_bg:
        print(f"Session:  mode=windows-detached  |  PID={orch_pid or '-'} ({'ALIVE' if orch_alive else 'DEAD'})  |  Heartbeat age: {human_age(state.get('heartbeat_at'))}")
    else:
        print(f"Session:  tmux={session_mode} ({'ALIVE' if tmux_alive else 'STOPPED'})  |  PID={orch_pid or '-'} ({'ALIVE' if orch_alive else 'DEAD'})  |  Heartbeat age: {human_age(state.get('heartbeat_at'))}")
    print(f"System:   CPU load: {telemetry['cpu_loadavg']}  |  RAM: {telemetry['ram']}")
    print(f"GPU:      {telemetry['gpu']}")
    if state.get("status") == "qc_blocked":
        blocking = state.get("qc_summary", {}).get("blocking", [])
        print(f"QC STOP:  {len(blocking)} unresolved issue(s); Stage 4 not started")
        for b in blocking:
            print(f"    - [{b['task_id']}] {b['reason']} {b['claim']}")
    if state.get("status") == "quota_paused":
        paused_ids = [t["task_id"] for t in tasks if t["status"] == "quota_paused"]
        print(
            f"QUOTA PAUSED: task(s) {paused_ids} reached max_retry_minutes; "
            f"run `lab-orchestrator resume {state['job_id']}` when quota recovers."
        )
    if state.get("qc_override"):
        print(f"QC override: {state['qc_override']['reason']} ({state['qc_override']['accepted_at']})")
    print("-" * 106)
    print(f"{'STAGE':<14} {'TASK_ID':<24} {'BACKEND':<16} {'STATUS':<18} {'PID':<8} {'RETRY':<6} {'HB_AGE':<8} {'DUR'}")
    print("-" * 106)
    for t in tasks:
        print(
            f"{t['stage']:<14} {t['task_id']:<24} {t['backend']:<16} {t['status']:<18} "
            f"{str(t.get('pid') or '-'):<8} {t.get('retries', 0):<6} "
            f"{human_age(t.get('heartbeat_at')):<8} {human_duration(t.get('started_at'), t.get('ended_at'))}"
        )
        if t.get("last_error"):
            print(f"    last_error: {t['last_error']}")
    print("-" * 106)
    print(f"Last {len(recent_lines)} lines of {tail_target.name}:")
    for ln in recent_lines:
        print(f"  {ln}")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    run_dir = locate_run_dir(args.job_id, args.project_dir)
    spec = normalize_spec(read_json(run_dir / "spec.json"))
    state = read_json(run_dir / "state.json")
    _sync_spec_tasks_to_state(spec, state, run_dir)
    session_name = state["tmux_session"]
    use_foreground = bool(getattr(args, "foreground", False)) or (session_name == "foreground")
    use_win_bg = (not use_foreground) and (os.name == "nt")
    if getattr(args, "accept_qc", None) is not None:
        if not args.accept_qc.strip() or state.get("status") != "qc_blocked":
            print(
                "ERROR: --accept-qc needs a written reason and a campaign that is stopped at QC (qc_blocked).",
                file=sys.stderr,
            )
            return 1
        state["qc_override"] = {
            "reason": args.accept_qc.strip(),
            "accepted_at": utc_now_iso(),
            "accepted": state.get("qc_summary", {}).get("blocking", []),
        }
    orch_pid = state.get("orchestrator_pid")
    orch_start = state.get("orchestrator_pid_starttime")
    orch_boot = state.get("orchestrator_boot_id")
    if session_name in ("foreground", "windows-detached"):
        if _is_verified_pid_alive(orch_pid, orch_start, orch_boot) and not args.force:
            mode_label = "foreground" if session_name == "foreground" else "detached Windows background"
            print(
                f"Campaign '{args.job_id}' is already running in {mode_label} (PID={orch_pid}). "
                "Use `status` or pass --force.",
                file=sys.stderr,
            )
            return 1
    elif tmux_session_exists(session_name):
        if not args.force:
            print(f"Campaign '{args.job_id}' is already running in tmux session '{session_name}'. Use `status` or pass --force.", file=sys.stderr)
            return 1
        subprocess.run(
            ["tmux", "kill-session", "-t", _tmux_target(session_name)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    cancel_flag = run_dir / ".cancelling"
    # On Windows with --force on a live runner, signal via .cancelling first so Job Objects terminate cleanly
    if os.name == "nt" and _is_verified_pid_alive(orch_pid, orch_start, orch_boot):
        atomic_write_text(cancel_flag, utc_now_iso() + "\n")
        wait_deadline = time.monotonic() + 5.0
        while time.monotonic() < wait_deadline and _is_verified_pid_alive(orch_pid, orch_start, orch_boot):
            time.sleep(0.1)

    # Always clean up any orphaned worker and orchestrator process groups/trees
    for t in state["tasks"].values():
        _terminate_verified_pgid(
            t.get("pid"),
            t.get("pid_starttime"),
            pgid=t.get("pgid"),
            expected_boot_id=t.get("boot_id"),
            proc_token=t.get("proc_token"),
        )
        # Restore any stashed non-03_qc outputs left in .stale/ by an abrupt mid-task crash
        if t.get("stage") != "03_qc" and isinstance(t.get("stashed_outputs"), dict):
            for orig_s, arch_s in t["stashed_outputs"].items():
                orig_p, arch_p = Path(orig_s), Path(arch_s)
                if not orig_p.exists() and arch_p.exists():
                    try:
                        orig_p.parent.mkdir(parents=True, exist_ok=True)
                        arch_p.replace(orig_p)
                    except OSError:
                        pass
            t["stashed_outputs"] = {}
    # Stop only the runner process itself: a foreground runner shares its process group with its caller
    _terminate_verified_pid(
        orch_pid,
        orch_start,
        grace_sec=1.0 if os.name == "nt" else 8.0,
        expected_boot_id=orch_boot,
    )

    # Clear any cancel sentinel before starting the resumed runner
    if cancel_flag.exists():
        try:
            cancel_flag.unlink()
        except OSError:
            pass

    # Reset interrupted/failed/cancelled/quota_paused tasks back to pending while keeping verified 'done' tasks intact
    for t in state["tasks"].values():
        if t["status"] in ("running", "waiting_retry", "awaiting_external", "failed", "cancelled", "quota_paused"):
            if t["status"] == "quota_paused":
                t["retries"] = 0
            t["status"] = "pending"
            t["pid"] = None
            t["pgid"] = None
            t["pid_starttime"] = None
            t["boot_id"] = None
            t["proc_token"] = None
            t["last_error"] = None
    if use_foreground:
        state["tmux_session"] = "foreground"
        if session_name != "foreground":
            register_job(
                args.job_id,
                Path(state["project_dir"]),
                run_dir,
                "foreground",
                state.get("campaign_name", args.job_id),
            )
    elif use_win_bg:
        state["tmux_session"] = "windows-detached"
        if session_name != "windows-detached":
            register_job(
                args.job_id,
                Path(state["project_dir"]),
                run_dir,
                "windows-detached",
                state.get("campaign_name", args.job_id),
            )
    elif session_name == "windows-detached":
        # Campaign originally created on native Windows, now resumed in detached mode on POSIX/WSL2
        session_name = f"lab_{args.job_id}"
        state["tmux_session"] = session_name
        register_job(
            args.job_id,
            Path(state["project_dir"]),
            run_dir,
            session_name,
            state.get("campaign_name", args.job_id),
        )
    state["status"] = "pending"
    state["orchestrator_pid"] = None
    state["orchestrator_pid_starttime"] = None
    state["updated_at"] = utc_now_iso()
    atomic_write_json(run_dir / "state.json", state, win_retry_sec=60.0)

    if use_foreground:
        print(f"Resuming campaign '{args.job_id}' in foreground mode.")
        runner = CampaignRunner(run_dir, resume=True)
        return runner.run()

    if use_win_bg:
        spawn_detached_windows_runner(run_dir, args.job_id, resume=True)
        print(f"Resumed campaign '{args.job_id}' in detached Windows background process.")
        print(f"  status: lab-orchestrator status {args.job_id}")
        return 0

    spawn_tmux_runner(run_dir, args.job_id, resume=True)
    print(f"Resumed campaign '{args.job_id}' in detached tmux session '{session_name}'.")
    print(f"  attach: tmux attach -t {session_name}")
    print(f"  status: lab-orchestrator status {args.job_id}")
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    run_dir = locate_run_dir(args.job_id, args.project_dir)
    state = read_json(run_dir / "state.json")
    qc_summary_path = run_dir / "03_qc" / "qc_summary.json"
    qc_summary = read_json(qc_summary_path) if qc_summary_path.exists() else state.get("qc_summary")

    final_files = sorted(
        str(p) for p in (run_dir / "04_final").rglob("*") if p.is_file() and ".stale" not in p.parts
    )
    stage_outputs = {}
    for st in STAGES_ORDER:
        stage_outputs[st] = sorted(
            str(p) for p in (run_dir / st).rglob("*") if p.is_file() and ".stale" not in p.parts
        )

    if args.json:
        print(json.dumps({
            "job_id": state["job_id"],
            "campaign_name": state["campaign_name"],
            "status": state["status"],
            "iteration": state.get("iteration", 1),
            "iteration_history": state.get("iteration_history", []),
            "approved": state.get("status") == "done",
            "qc_summary": qc_summary,
            "final_deliverables": final_files if state.get("status") == "done" else [],
            "unapproved_final_files": [] if state.get("status") == "done" else final_files,
            "stage_outputs": stage_outputs,
        }, indent=2))
        return 0

    iter_suffix = f"  |  Round: {state.get('iteration', 1)}" if state.get("iteration", 1) > 1 else ""
    print(f"Campaign: {state['campaign_name']}  |  Job ID: {state['job_id']}  |  Status: {state['status']}{iter_suffix}")
    print(f"Run Dir:  {run_dir}")
    print("\n=== Stage 3 QC Summary ===")
    if qc_summary:
        totals = qc_summary.get("totals", {})
        print(
            f"  supported={totals.get('supported', 0)}  "
            f"needs_rewording={totals.get('needs_rewording', 0)}  "
            f"unsupported={totals.get('unsupported', 0)}"
        )
        for a in qc_summary.get("audits", []):
            print(f"  - {a.get('task_id')}: overall={a.get('overall_status')} counts={a.get('counts')} ({a.get('file')})")
    else:
        print("  (No QC summary generated yet.)")

    if state.get("qc_override"):
        print(f"  WARNING: QC stop was overridden: {state['qc_override']['reason']}")
    if state.get("status") == "done":
        print("\n=== Stage 4 Approved Final Deliverables (04_final/) ===")
    else:
        print(f"\n=== Stage 4 Files in 04_final/ (NOT APPROVED: status={state.get('status')}) ===")
    if final_files:
        for f in final_files:
            print(f"  - {f}")
    else:
        print("  (No files in 04_final/ yet.)")

    print("\n=== All Stage Artifacts ===")
    for st in STAGES_ORDER:
        print(f"  [{st}] {len(stage_outputs[st])} file(s)")
        for f in stage_outputs[st]:
            print(f"    - {f}")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    run_dir = locate_run_dir(args.job_id, args.project_dir)
    state = read_json(run_dir / "state.json")
    session_name = state["tmux_session"]
    is_fg = session_name == "foreground"
    is_win_bg = session_name == "windows-detached"
    tmux_alive = False if (is_fg or is_win_bg) else tmux_session_exists(session_name)
    orch_pid = state.get("orchestrator_pid")
    orch_start = state.get("orchestrator_pid_starttime")
    orch_boot = state.get("orchestrator_boot_id")
    launcher_pid_file = run_dir / ".launcher_pid.json"
    if not orch_pid and launcher_pid_file.exists():
        try:
            lp = read_json(launcher_pid_file)
            if isinstance(lp, dict) and lp.get("pid"):
                orch_pid = lp.get("pid")
                orch_start = lp.get("pid_starttime")
        except Exception:
            pass
    runner_alive = _is_verified_pid_alive(orch_pid, orch_start, orch_boot) if (is_fg or is_win_bg) else tmux_alive

    if state.get("status") == "done" and not runner_alive:
        print(f"Campaign '{args.job_id}' is already done; nothing to cancel.", file=sys.stderr)
        return 1

    active_tids = {
        tid
        for tid, t in state["tasks"].items()
        if t["status"] in ("pending", "running", "waiting_retry", "awaiting_external", "quota_paused")
    }

    cancel_flag = run_dir / ".cancelling"
    try:
        # Signal runner immediately via sentinel file so no queued tasks start
        atomic_write_text(cancel_flag, utc_now_iso() + "\n")
        if os.name == "nt":
            # Wait briefly for the Windows runner to notice .cancelling, terminate its Job Object trees, and exit 130
            if _is_verified_pid_alive(orch_pid, orch_start, orch_boot):
                wait_deadline = time.monotonic() + 5.0
                while time.monotonic() < wait_deadline and _is_verified_pid_alive(orch_pid, orch_start, orch_boot):
                    time.sleep(0.1)
            try:
                latest_tasks = read_json(run_dir / "state.json").get("tasks", state["tasks"])
            except Exception:
                latest_tasks = state["tasks"]
            for t in latest_tasks.values():
                _terminate_verified_pgid(
                    t.get("pid"),
                    t.get("pid_starttime"),
                    pgid=t.get("pgid"),
                    expected_boot_id=t.get("boot_id"),
                    proc_token=t.get("proc_token"),
                )
            _terminate_verified_pid(orch_pid, orch_start, grace_sec=1.0, expected_boot_id=orch_boot, send_term=False)
        else:
            orch_signalled = False
            if _is_verified_pid_alive(orch_pid, orch_start, orch_boot):
                try:
                    os.kill(orch_pid, signal.SIGTERM)
                    orch_signalled = True
                except Exception:
                    pass

            # Terminate verified worker process groups (with boot_id + proc_token guard), then orchestrator, then tmux
            for t in state["tasks"].values():
                _terminate_verified_pgid(
                    t.get("pid"),
                    t.get("pid_starttime"),
                    pgid=t.get("pgid"),
                    expected_boot_id=t.get("boot_id"),
                    proc_token=t.get("proc_token"),
                )
            # Stop only the runner process itself: a foreground runner shares its process group with its caller
            _terminate_verified_pid(orch_pid, orch_start, expected_boot_id=orch_boot, send_term=not orch_signalled)

            if not is_fg and not is_win_bg and tmux_session_exists(session_name):
                subprocess.run(
                    ["tmux", "kill-session", "-t", _tmux_target(session_name)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

        # Re-read state after processes have exited so we never lose final worker updates or race with runner exit
        state = read_json(run_dir / "state.json")
        now = utc_now_iso()
        state["status"] = "cancelled"
        state["orchestrator_pid"] = None
        state["orchestrator_pid_starttime"] = None
        state["orchestrator_boot_id"] = None
        state["updated_at"] = now
        state["heartbeat_at"] = now
        for tid, t in state["tasks"].items():
            if t.get("stage") != "03_qc" and isinstance(t.get("stashed_outputs"), dict):
                for orig_s, arch_s in t["stashed_outputs"].items():
                    orig_p, arch_p = Path(orig_s), Path(arch_s)
                    if not orig_p.exists() and arch_p.exists():
                        try:
                            orig_p.parent.mkdir(parents=True, exist_ok=True)
                            arch_p.replace(orig_p)
                        except OSError:
                            pass
                t["stashed_outputs"] = {}
            if tid in active_tids or t["status"] in ("pending", "running", "waiting_retry", "awaiting_external", "quota_paused"):
                t["status"] = "cancelled"
                t["pid"] = None
                t["pgid"] = None
                t["pid_starttime"] = None
                t["boot_id"] = None
                t["proc_token"] = None
                t["ended_at"] = now
        atomic_write_json(run_dir / "state.json", state, win_retry_sec=60.0)
    finally:
        for flag_f in (cancel_flag, launcher_pid_file):
            if flag_f.exists():
                try:
                    flag_f.unlink()
                except OSError:
                    pass

    if is_fg:
        print(f"Cancelled campaign '{args.job_id}' (foreground process terminated; state marked cancelled).")
    elif is_win_bg:
        print(f"Cancelled campaign '{args.job_id}' (detached Windows process terminated; state marked cancelled).")
    else:
        print(f"Cancelled campaign '{args.job_id}' (tmux session '{session_name}' terminated; state marked cancelled).")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    idx = load_jobs_index()
    if not idx:
        print("No campaigns registered yet.")
        return 0
    print(f"{'JOB_ID':<38} {'STATUS':<12} {'TMUX':<8} {'STAGE':<14} {'PROJECT_DIR'}")
    print("-" * 110)
    for job_id, meta in sorted(idx.items(), key=lambda kv: kv[1].get("registered_at", ""), reverse=True):
        run_dir = Path(meta["run_dir"])
        st_path = run_dir / "state.json"
        if st_path.exists():
            st = read_json(st_path)
            status = st.get("status", "?")
            stage = st.get("current_stage") or "-"
            orch_pid = st.get("orchestrator_pid")
            orch_start = st.get("orchestrator_pid_starttime")
            orch_boot = st.get("orchestrator_boot_id")
            session_mode = st.get("tmux_session", meta["tmux_session"])
        else:
            status = "missing"
            stage = "-"
            orch_pid = None
            orch_start = None
            orch_boot = None
            session_mode = meta["tmux_session"]
        if session_mode == "foreground":
            alive = "FG-RUN" if _is_verified_pid_alive(orch_pid, orch_start, orch_boot) else "fg"
        elif session_mode == "windows-detached":
            alive = "BG-RUN" if _is_verified_pid_alive(orch_pid, orch_start, orch_boot) else "bg"
        else:
            alive = "ALIVE" if tmux_session_exists(session_mode) else "stopped"
        print(f"{job_id:<38} {status:<12} {alive:<8} {stage:<14} {meta['project_dir']}")
    return 0


def cmd_internal_run(args: argparse.Namespace) -> int:
    runner = CampaignRunner(Path(args.run_dir).resolve(), resume=args.resume)
    return runner.run()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="lab-orchestrator",
        description="Zero-timeout, multi-week 4-tier scientific multi-agent orchestrator.",
    )
    sub = p.add_subparsers(
        dest="subcommand",
        required=True,
        metavar="{submit,run,doctor,status,resume,collect,cancel,list}",
    )

    p_sub = sub.add_parser("submit", help="Submit a new campaign spec in a detached tmux session.")
    p_sub.add_argument("spec", help="Path to campaign spec.json")
    p_sub.add_argument("--job-id", help="Optional custom job ID")
    p_sub.add_argument("--install-missing", action="store_true", help="Install missing spec dependencies before starting")
    p_sub.add_argument("--yes", action="store_true", help="Approve auto-installation without interactive prompt")
    p_sub.add_argument("--skip-preflight", action="store_true", help="Skip preflight dependency checks")
    p_sub.set_defaults(func=cmd_submit)

    p_fg = sub.add_parser("run", help="Run a new campaign spec in the foreground without requiring tmux.")
    p_fg.add_argument("spec", help="Path to campaign spec.json")
    p_fg.add_argument("--job-id", help="Optional custom job ID")
    p_fg.add_argument("--install-missing", action="store_true", help="Install missing spec dependencies before starting")
    p_fg.add_argument("--yes", action="store_true", help="Approve auto-installation without interactive prompt")
    p_fg.add_argument("--skip-preflight", action="store_true", help="Skip preflight dependency checks")
    p_fg.set_defaults(func=cmd_run)

    p_set = sub.add_parser("setup", help="Install all missing requirements, including the Antigravity CLI.")
    p_set.add_argument("--spec", help="Also install the tools and packages declared in this campaign spec.json")
    p_set.add_argument("--with-claude", action="store_true", help="Also install the Claude Code CLI")
    p_set.add_argument("--no-agy", action="store_true", help="Do not install the Antigravity CLI")
    p_set.add_argument("--no-skill", action="store_true", help="Do not install the Claude Code skill")
    p_set.add_argument("--yes", action="store_true", help="Install without an interactive prompt")
    p_set.set_defaults(func=cmd_setup)

    p_doc = sub.add_parser("doctor", help="Run pre-flight environment and optional campaign dependency checks.")
    p_doc.add_argument("--spec", help="Optional campaign spec.json to validate dependencies and routing")
    p_doc.add_argument("--install-missing", action="store_true", help="Install missing tools, pip packages, or conda packages")
    p_doc.add_argument("--yes", action="store_true", help="Approve auto-installation without interactive prompt")
    p_doc.add_argument("--json", action="store_true", help="Print diagnostics as JSON")
    p_doc.set_defaults(func=cmd_doctor)

    p_st = sub.add_parser("status", help="Instant (<1s) status report for a campaign.")
    p_st.add_argument("job_id", help="Campaign job_id")
    p_st.add_argument("--project-dir", help="Optional project directory override")
    p_st.add_argument("--tail", type=int, default=15, help="Number of log lines to display (default: 15)")
    p_st.add_argument("--json", action="store_true", help="Print status as JSON")
    p_st.set_defaults(func=cmd_status)

    p_res = sub.add_parser("resume", help="Resume a stopped/failed/quota_paused campaign from its last verified checkpoint.")
    p_res.add_argument("job_id", help="Campaign job_id")
    p_res.add_argument("--project-dir", help="Optional project directory override")
    p_res.add_argument(
        "--accept-qc",
        metavar="REASON",
        help="Continue past a QC stop; the reason and unresolved claims are recorded. For a person to decide, not a model.",
    )
    p_res.add_argument("--foreground", action="store_true", help="Resume in the foreground without tmux")
    p_res.add_argument("--force", action="store_true", help="Kill existing tmux session if running and restart")
    p_res.set_defaults(func=cmd_resume)

    p_col = sub.add_parser("collect", help="Print QC summary and paths to all approved final deliverables.")
    p_col.add_argument("job_id", help="Campaign job_id")
    p_col.add_argument("--project-dir", help="Optional project directory override")
    p_col.add_argument("--json", action="store_true", help="Print collection manifest as JSON")
    p_col.set_defaults(func=cmd_collect)

    p_can = sub.add_parser("cancel", help="Terminate tmux session and mark campaign cancelled.")
    p_can.add_argument("job_id", help="Campaign job_id")
    p_can.add_argument("--project-dir", help="Optional project directory override")
    p_can.set_defaults(func=cmd_cancel)

    p_ls = sub.add_parser("list", help="List all registered campaigns.")
    p_ls.set_defaults(func=cmd_list)

    p_run = sub.add_parser("_run")
    p_run.add_argument("--run-dir", required=True)
    p_run.add_argument("--resume", action="store_true")
    p_run.set_defaults(func=cmd_internal_run)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
