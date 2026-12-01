"""100% stdlib headless `agy -p` runner & persistent stream-json session (V4).

Implements Clause 6 (Dec 1, 2026) runtime-ownership compliant invocation of the
unmodified official `agy` CLI binary:
- One-shot `run_agy_headless` / `arun_agy_headless` (`text`, `json`, `stream-json`)
- Persistent multi-turn `HeadlessStreamSession` (`--input-format stream-json --output-format stream-json`)
  with exact per-turn token delta calculation from cumulative `result.usage`
- Anti-recursion guard via `OGY_SUBAGENT_DEPTH` (default max depth 2)
- Real-time SQLite WAL persistence (`sessions`, `turns`, `subagent_runs` with `tier='oauth_headless'`)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from ogy_core.config import OgyConfig, load_config
from ogy_core.pricing import estimate_turn_cost, normalize_model_id
from ogy_core.profile import build_agy_subprocess_env
from ogy_core.storage import connect, upsert_subagent_run, utc_now_iso, write_tx

HEADLESS_TERMINAL_STATUSES = frozenset(
    {"SUCCESS", "ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING", "RUNNING"}
)

# CLI slash commands handled internally by `agy` that break `--input-format stream-json`
UNSUPPORTED_STREAM_SLASH_COMMANDS = frozenset(
    {"/model", "/usage", "/credits", "/effort", "/permissions", "/statusline", "/title", "/changelog", "/voice"}
)


class RecursionLimitError(RuntimeError):
    """Raised when `OGY_SUBAGENT_DEPTH` reaches or exceeds `orchestrator.max_subagent_depth`."""


@dataclass(frozen=True, slots=True)
class HeadlessUsage:
    """Token usage reported by `agy -p` (`json` or `stream-json`)."""

    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "HeadlessUsage":
        if not isinstance(data, dict):
            return cls()
        inp = int(data.get("input_tokens") or 0)
        out = int(data.get("output_tokens") or 0)
        think = int(data.get("thinking_tokens") or 0)
        cache_r = int(data.get("cache_read_tokens") or 0)
        tot = int(data.get("total_tokens") or (inp + out + think))
        return cls(
            input_tokens=inp,
            output_tokens=out,
            thinking_tokens=think,
            cache_read_tokens=cache_r,
            total_tokens=tot,
        )

    def delta_from(self, prev: "HeadlessUsage") -> "HeadlessUsage":
        """Compute non-negative per-turn delta from cumulative session counters."""
        return HeadlessUsage(
            input_tokens=max(0, self.input_tokens - prev.input_tokens),
            output_tokens=max(0, self.output_tokens - prev.output_tokens),
            thinking_tokens=max(0, self.thinking_tokens - prev.thinking_tokens),
            cache_read_tokens=max(0, self.cache_read_tokens - prev.cache_read_tokens),
            total_tokens=max(0, self.total_tokens - prev.total_tokens),
        )


@dataclass(frozen=True, slots=True)
class HeadlessStepEvent:
    """Normalized `step_update` event from `agy -p --output-format stream-json`."""

    event_type: str  # "init" | "step_update" | "result"
    conversation_id: str = ""
    step_index: int = 0
    state: str = ""
    step_type: str = ""
    tool_name: str = ""
    text_delta: str = ""
    duration_seconds: float = 0.0
    usage: HeadlessUsage = field(default_factory=HeadlessUsage)
    tool_info: dict[str, Any] = field(default_factory=dict)
    subagent_info: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class HeadlessResult:
    """Structured result of an `agy -p` headless execution."""

    conversation_id: str = ""
    status: str = "ERROR"
    response: str = ""
    error: str = ""
    exit_code: int = 1
    duration_seconds: float = 0.0
    num_turns: int = 0
    model_id: str = ""
    effort: str = ""
    usage: HeadlessUsage = field(default_factory=HeadlessUsage)
    structured_output: Any = None
    json_schema: Any = None
    tool_calls_count: int = 0
    estimated_cost_usd: float = 0.0
    run_id: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "SUCCESS" and self.exit_code == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "status": self.status,
            "response": self.response,
            "error": self.error,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
            "num_turns": self.num_turns,
            "model_id": self.model_id,
            "effort": self.effort,
            "usage": {
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
                "thinking_tokens": self.usage.thinking_tokens,
                "cache_read_tokens": self.usage.cache_read_tokens,
                "total_tokens": self.usage.total_tokens,
            },
            "structured_output": self.structured_output,
            "tool_calls_count": self.tool_calls_count,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "run_id": self.run_id,
        }


def current_subagent_depth(env: dict[str, str] | None = None) -> int:
    """Return current `OGY_SUBAGENT_DEPTH` integer (0 when top-level)."""
    src = env if env is not None else os.environ
    raw = str(src.get("OGY_SUBAGENT_DEPTH", "0")).strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def check_recursion_guard(cfg: OgyConfig, env: dict[str, str] | None = None) -> int:
    """Verify `OGY_SUBAGENT_DEPTH < cfg.orchestrator_max_subagent_depth` and return next depth."""
    depth = current_subagent_depth(env)
    limit = max(1, int(cfg.orchestrator_max_subagent_depth))
    if depth >= limit:
        raise RecursionLimitError(
            f"OGY_SUBAGENT_DEPTH={depth} reached max_subagent_depth={limit}. "
            "Refusing to spawn nested `agy -p` subagent to prevent infinite recursion."
        )
    return depth + 1


def build_headless_args(
    *,
    prompt: str | None = None,
    output_format: str = "stream-json",
    input_format: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    mode: str | None = None,
    agent: str | None = None,
    sandbox: bool = False,
    json_schema: str | dict[str, Any] | None = None,
    print_timeout: str | None = None,
    continue_last: bool = False,
    conversation_id: str | None = None,
    settings_path: Path | str | None = None,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build official `agy` headless CLI arguments (never `--dangerously-skip-permissions`)."""
    args: list[str] = []
    if settings_path:
        args.extend(["--settings", str(settings_path)])
    if model:
        args.extend(["--model", model])
    if effort and (not model or model.lower() != "orchestrator"):
        args.extend(["--effort", effort])
    if mode:
        args.extend(["--mode", mode])
    if agent:
        args.extend(["--agent", agent])
    if sandbox:
        args.append("--sandbox")
    if print_timeout:
        args.extend(["--print-timeout", str(print_timeout)])
    if continue_last:
        args.append("--continue")
    elif conversation_id:
        args.extend(["--conversation", conversation_id])
    if json_schema is not None:
        schema_str = json.dumps(json_schema, separators=(",", ":")) if isinstance(json_schema, dict) else str(json_schema)
        args.extend(["--json-schema", schema_str])

    effective_out = output_format
    if input_format == "stream-json":
        args.extend(["--input-format", "stream-json"])
        effective_out = "stream-json"
    if effective_out:
        args.extend(["--output-format", effective_out])

    args.extend(extra_args)

    # Per official docs: `-p` must NOT be passed when `--input-format stream-json` is active
    if prompt is not None and input_format != "stream-json":
        args.extend(["-p", prompt])

    return args


def _resolve_agy_cmd(agy_bin: str | Sequence[str] = "agy") -> list[str]:
    if isinstance(agy_bin, (list, tuple)):
        return [str(x) for x in agy_bin]
    exe = shutil.which(agy_bin) or agy_bin
    return [exe]


def _parse_ndjson_line(line: str) -> HeadlessStepEvent | None:
    s = line.strip()
    if not s or not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    ev = str(obj.get("event") or "")
    if ev == "init":
        return HeadlessStepEvent(
            event_type="init",
            conversation_id=str(obj.get("conversation_id") or ""),
            raw=obj,
        )
    if ev == "step_update":
        su = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else {}
        return HeadlessStepEvent(
            event_type="step_update",
            conversation_id=str(su.get("conversation_id") or obj.get("conversation_id") or ""),
            step_index=int(su.get("step_index") or 0),
            state=str(su.get("state") or ""),
            step_type=str(su.get("step_type") or ""),
            tool_name=str(su.get("tool_name") or ""),
            text_delta=str(su.get("text_delta") or ""),
            duration_seconds=float(su.get("duration_seconds") or 0.0),
            usage=HeadlessUsage.from_dict(su.get("usage")),
            tool_info=su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {},
            subagent_info=su.get("subagent_info") if isinstance(su.get("subagent_info"), dict) else {},
            raw=obj,
        )
    if ev == "result":
        res = obj.get("result") if isinstance(obj.get("result"), dict) else {}
        return HeadlessStepEvent(
            event_type="result",
            conversation_id=str(res.get("conversation_id") or obj.get("conversation_id") or ""),
            duration_seconds=float(res.get("duration_seconds") or 0.0),
            usage=HeadlessUsage.from_dict(res.get("usage")),
            raw=obj,
        )
    return None


def _persist_headless_run(
    cfg: OgyConfig,
    result: HeadlessResult,
    *,
    prompt: str,
    cwd: Path,
    task_id: str | None = None,
    parent_session_id: str | None = None,
    tool_name: str = "agy_headless",
    turn_usage: HeadlessUsage | None = None,
    step_index: int = 1,
) -> None:
    """Persist headless session, turn, and subagent_runs row into SQLite WAL (fail-open)."""
    try:
        conn = connect(cfg.db_path, init_schema=True)
        try:
            sid = result.conversation_id or f"headless-{result.run_id}"
            model_norm = normalize_model_id(result.model_id or "gemini-4-hydrogen")
            u = turn_usage or result.usage
            cost = estimate_turn_cost(
                model_norm,
                input_tokens=u.input_tokens,
                cache_read_tokens=u.cache_read_tokens,
                output_tokens=u.output_tokens,
                thinking_tokens=u.thinking_tokens,
                enterprise=cfg.enterprise_cache_pricing,
            )
            result.estimated_cost_usd = cost
            now = utc_now_iso()
            with write_tx(conn):
                conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, parent_session_id, root_session_id, nesting_depth,
                        task_id, surface, workspace_path, plan_tier,
                        initial_prompt, initial_model, initial_effort,
                        status, total_cost_usd, started_at, ended_at, wall_duration_ms
                    ) VALUES (?, ?, ?, ?, ?, 'cli_headless', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        status = excluded.status,
                        total_cost_usd = sessions.total_cost_usd + excluded.total_cost_usd,
                        ended_at = excluded.ended_at,
                        wall_duration_ms = excluded.wall_duration_ms
                    """,
                    (
                        sid,
                        parent_session_id,
                        parent_session_id or sid,
                        1 if parent_session_id else 0,
                        task_id,
                        str(cwd),
                        cfg.default_plan_tier,
                        prompt[:200],
                        model_norm,
                        result.effort or "medium",
                        "completed" if result.ok else "error",
                        cost,
                        now,
                        now,
                        int(result.duration_seconds * 1000),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO turns (
                        session_id, task_id, step_index, invocation_num,
                        model_id, effort_level, input_tokens, cache_read_tokens,
                        output_tokens, thinking_tokens, context_window_used,
                        duration_ms, estimated_cost_usd, data_source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'stream_json', ?)
                    ON CONFLICT(session_id, step_index) DO UPDATE SET
                        input_tokens = excluded.input_tokens,
                        cache_read_tokens = excluded.cache_read_tokens,
                        output_tokens = excluded.output_tokens,
                        thinking_tokens = excluded.thinking_tokens,
                        estimated_cost_usd = excluded.estimated_cost_usd
                    """,
                    (
                        sid,
                        task_id,
                        step_index,
                        step_index,
                        model_norm,
                        result.effort or "medium",
                        u.input_tokens,
                        u.cache_read_tokens,
                        u.output_tokens,
                        u.thinking_tokens,
                        u.input_tokens + u.cache_read_tokens,
                        int(result.duration_seconds * 1000),
                        cost,
                        now,
                    ),
                )
            upsert_subagent_run(
                conn,
                run_id=result.run_id,
                parent_session_id=parent_session_id,
                tool_name=tool_name,
                model_id=model_norm,
                tier="oauth_headless",
                step=max(1, result.tool_calls_count),
                max_steps=max(1, result.tool_calls_count),
                status="done" if result.ok else "error",
                input_tokens=u.input_tokens,
                output_tokens=u.output_tokens,
                thought_tokens=u.thinking_tokens,
                cost_usd=cost,
                ended_at=now,
            )
        finally:
            conn.close()
    except Exception:
        pass


def run_agy_headless(
    prompt: str,
    *,
    cfg: OgyConfig | None = None,
    cwd: Path | str | None = None,
    model: str | None = None,
    effort: str | None = None,
    mode: str | None = None,
    agent: str | None = None,
    sandbox: bool = False,
    json_schema: str | dict[str, Any] | None = None,
    output_format: str = "stream-json",
    print_timeout: str | None = None,
    continue_last: bool = False,
    conversation_id: str | None = None,
    timeout_s: float | None = 120.0,
    task_id: str | None = None,
    parent_session_id: str | None = None,
    tool_name: str = "agy_headless",
    agy_bin: str | Sequence[str] = "agy",
    on_event: Callable[[HeadlessStepEvent], None] | None = None,
    persist: bool = True,
) -> HeadlessResult:
    """Run `agy -p` synchronously with streaming NDJSON parsing, recursion guard, and WAL telemetry."""
    resolved = cfg or load_config()
    next_depth = check_recursion_guard(resolved)
    work_dir = Path(cwd).resolve() if cwd else Path.cwd()
    run_id = f"agy-p-{uuid.uuid4().hex[:10]}"

    settings_path: Path | None = (
        (resolved.agy_cli_dir / "settings.json") if resolved.profile_mode == "isolated" else None
    )
    args = build_headless_args(
        prompt=prompt,
        output_format=output_format,
        model=model,
        effort=effort,
        mode=mode,
        agent=agent,
        sandbox=sandbox,
        json_schema=json_schema,
        print_timeout=print_timeout,
        continue_last=continue_last,
        conversation_id=conversation_id,
        settings_path=settings_path,
    )
    cmd = [*_resolve_agy_cmd(agy_bin), *args]
    env = build_agy_subprocess_env(
        resolved,
        extra_env={
            "OGY_SUBAGENT_DEPTH": str(next_depth),
            "OGY_PARENT_SESSION_ID": parent_session_id or "",
            "OGY_TASK_ID": task_id or "",
        },
    )

    t0 = time.monotonic()
    result = HeadlessResult(
        model_id=model or "",
        effort=effort or "",
        run_id=run_id,
    )
    text_chunks: list[str] = []
    stderr_lines: list[str] = []

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        result.status = "ERROR"
        result.error = f"Failed to launch agy: {exc}"
        result.duration_seconds = time.monotonic() - t0
        return result

    try:
        assert proc.stdout is not None
        if output_format == "stream-json":
            for raw_line in proc.stdout:
                ev = _parse_ndjson_line(raw_line)
                if ev is None:
                    continue
                if ev.conversation_id and not result.conversation_id:
                    result.conversation_id = ev.conversation_id
                if ev.event_type == "init":
                    init_payload = ev.raw.get("init") if isinstance(ev.raw.get("init"), dict) else {}
                    if init_payload.get("model") and not result.model_id:
                        result.model_id = str(init_payload["model"])
                elif ev.event_type == "step_update":
                    if ev.step_type == "tool" and ev.state == "DONE":
                        result.tool_calls_count += 1
                    if ev.text_delta:
                        text_chunks.append(ev.text_delta)
                elif ev.event_type == "result":
                    rp = ev.raw.get("result") if isinstance(ev.raw.get("result"), dict) else {}
                    result.conversation_id = str(rp.get("conversation_id") or result.conversation_id)
                    result.status = str(rp.get("status") or "SUCCESS")
                    result.response = str(rp.get("response") or "".join(text_chunks))
                    result.error = str(rp.get("error") or "")
                    result.duration_seconds = float(rp.get("duration_seconds") or (time.monotonic() - t0))
                    result.num_turns = int(rp.get("num_turns") or 1)
                    result.usage = HeadlessUsage.from_dict(rp.get("usage"))
                    result.structured_output = rp.get("structured_output")
                    result.json_schema = rp.get("json_schema")
                if on_event is not None:
                    try:
                        on_event(ev)
                    except Exception:
                        pass
            proc.wait(timeout=timeout_s)
        else:
            out_text, err_text = proc.communicate(timeout=timeout_s)
            if err_text:
                stderr_lines.append(err_text)
            if output_format == "json":
                try:
                    rp = json.loads(out_text.strip() or "{}")
                    result.conversation_id = str(rp.get("conversation_id") or "")
                    result.status = str(rp.get("status") or ("SUCCESS" if proc.returncode == 0 else "ERROR"))
                    result.response = str(rp.get("response") or "")
                    result.error = str(rp.get("error") or "")
                    result.duration_seconds = float(rp.get("duration_seconds") or (time.monotonic() - t0))
                    result.num_turns = int(rp.get("num_turns") or 1)
                    result.usage = HeadlessUsage.from_dict(rp.get("usage"))
                    result.structured_output = rp.get("structured_output")
                    result.json_schema = rp.get("json_schema")
                except json.JSONDecodeError as exc:
                    result.status = "ERROR"
                    result.error = f"Invalid JSON output from agy: {exc}"
            else:
                result.response = out_text
                result.status = "SUCCESS" if proc.returncode == 0 else "ERROR"
                result.num_turns = 1
                result.duration_seconds = time.monotonic() - t0

        if proc.stderr is not None and output_format == "stream-json":
            err_rem = proc.stderr.read()
            if err_rem:
                stderr_lines.append(err_rem)

        result.exit_code = int(proc.returncode if proc.returncode is not None else 1)
        result.stderr = "".join(stderr_lines).strip()
        if not result.response and text_chunks:
            result.response = "".join(text_chunks)
        if result.exit_code != 0 and result.status == "SUCCESS":
            result.status = "ERROR"
        if result.exit_code != 0 and not result.error:
            result.error = result.stderr or f"agy exited with code {result.exit_code}"
        if result.duration_seconds <= 0:
            result.duration_seconds = time.monotonic() - t0
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        result.status = "INTERRUPTED"
        result.error = f"agy -p timed out after {timeout_s}s"
        result.exit_code = 124
        result.duration_seconds = time.monotonic() - t0

    if persist:
        _persist_headless_run(
            resolved,
            result,
            prompt=prompt,
            cwd=work_dir,
            task_id=task_id,
            parent_session_id=parent_session_id,
            tool_name=tool_name,
        )
    return result


async def arun_agy_headless(
    prompt: str,
    *,
    cfg: OgyConfig | None = None,
    cwd: Path | str | None = None,
    model: str | None = None,
    effort: str | None = None,
    mode: str | None = None,
    agent: str | None = None,
    sandbox: bool = False,
    json_schema: str | dict[str, Any] | None = None,
    output_format: str = "stream-json",
    print_timeout: str | None = None,
    continue_last: bool = False,
    conversation_id: str | None = None,
    timeout_s: float | None = 120.0,
    task_id: str | None = None,
    parent_session_id: str | None = None,
    tool_name: str = "agy_headless",
    agy_bin: str | Sequence[str] = "agy",
    on_event: Callable[[HeadlessStepEvent], Any] | None = None,
    persist: bool = True,
) -> HeadlessResult:
    """Async non-blocking `agy -p` runner for `ogy tui` and async pipelines."""
    resolved = cfg or load_config()
    next_depth = check_recursion_guard(resolved)
    work_dir = Path(cwd).resolve() if cwd else Path.cwd()
    run_id = f"agy-p-{uuid.uuid4().hex[:10]}"

    settings_path: Path | None = (
        (resolved.agy_cli_dir / "settings.json") if resolved.profile_mode == "isolated" else None
    )
    args = build_headless_args(
        prompt=prompt,
        output_format=output_format,
        model=model,
        effort=effort,
        mode=mode,
        agent=agent,
        sandbox=sandbox,
        json_schema=json_schema,
        print_timeout=print_timeout,
        continue_last=continue_last,
        conversation_id=conversation_id,
        settings_path=settings_path,
    )
    cmd = [*_resolve_agy_cmd(agy_bin), *args]
    env = build_agy_subprocess_env(
        resolved,
        extra_env={
            "OGY_SUBAGENT_DEPTH": str(next_depth),
            "OGY_PARENT_SESSION_ID": parent_session_id or "",
            "OGY_TASK_ID": task_id or "",
        },
    )

    t0 = time.monotonic()
    result = HeadlessResult(
        model_id=model or "",
        effort=effort or "",
        run_id=run_id,
    )
    text_chunks: list[str] = []

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(work_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        result.status = "ERROR"
        result.error = f"Failed to launch agy: {exc}"
        result.duration_seconds = time.monotonic() - t0
        return result

    async def _terminate_cleanly() -> None:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

    async def _read_stream() -> None:
        assert proc.stdout is not None
        if output_format == "stream-json":
            while True:
                raw_bytes = await proc.stdout.readline()
                if not raw_bytes:
                    break
                ev = _parse_ndjson_line(raw_bytes.decode("utf-8", errors="replace"))
                if ev is None:
                    continue
                if ev.conversation_id and not result.conversation_id:
                    result.conversation_id = ev.conversation_id
                if ev.event_type == "init":
                    init_payload = ev.raw.get("init") if isinstance(ev.raw.get("init"), dict) else {}
                    if init_payload.get("model") and not result.model_id:
                        result.model_id = str(init_payload["model"])
                elif ev.event_type == "step_update":
                    if ev.step_type == "tool" and ev.state == "DONE":
                        result.tool_calls_count += 1
                    if ev.text_delta:
                        text_chunks.append(ev.text_delta)
                elif ev.event_type == "result":
                    rp = ev.raw.get("result") if isinstance(ev.raw.get("result"), dict) else {}
                    result.conversation_id = str(rp.get("conversation_id") or result.conversation_id)
                    result.status = str(rp.get("status") or "SUCCESS")
                    result.response = str(rp.get("response") or "".join(text_chunks))
                    result.error = str(rp.get("error") or "")
                    result.duration_seconds = float(rp.get("duration_seconds") or (time.monotonic() - t0))
                    result.num_turns = int(rp.get("num_turns") or 1)
                    result.usage = HeadlessUsage.from_dict(rp.get("usage"))
                    result.structured_output = rp.get("structured_output")
                    result.json_schema = rp.get("json_schema")
                if on_event is not None:
                    try:
                        maybe = on_event(ev)
                        if asyncio.iscoroutine(maybe):
                            await maybe
                    except Exception:
                        pass
            await proc.wait()
        else:
            out_b, err_b = await proc.communicate()
            out_text = out_b.decode("utf-8", errors="replace")
            result.stderr = err_b.decode("utf-8", errors="replace").strip()
            if output_format == "json":
                try:
                    rp = json.loads(out_text.strip() or "{}")
                    result.conversation_id = str(rp.get("conversation_id") or "")
                    result.status = str(rp.get("status") or ("SUCCESS" if proc.returncode == 0 else "ERROR"))
                    result.response = str(rp.get("response") or "")
                    result.error = str(rp.get("error") or "")
                    result.duration_seconds = float(rp.get("duration_seconds") or (time.monotonic() - t0))
                    result.num_turns = int(rp.get("num_turns") or 1)
                    result.usage = HeadlessUsage.from_dict(rp.get("usage"))
                    result.structured_output = rp.get("structured_output")
                    result.json_schema = rp.get("json_schema")
                except json.JSONDecodeError as exc:
                    result.status = "ERROR"
                    result.error = f"Invalid JSON output from agy: {exc}"
            else:
                result.response = out_text
                result.status = "SUCCESS" if proc.returncode == 0 else "ERROR"
                result.num_turns = 1
                result.duration_seconds = time.monotonic() - t0

    try:
        if timeout_s is not None and timeout_s > 0:
            await asyncio.wait_for(_read_stream(), timeout=timeout_s)
        else:
            await _read_stream()
        if output_format == "stream-json" and proc.stderr is not None:
            err_b = await proc.stderr.read()
            result.stderr = err_b.decode("utf-8", errors="replace").strip()
        result.exit_code = int(proc.returncode if proc.returncode is not None else 1)
        if not result.response and text_chunks:
            result.response = "".join(text_chunks)
        if result.exit_code != 0 and result.status == "SUCCESS":
            result.status = "ERROR"
        if result.exit_code != 0 and not result.error:
            result.error = result.stderr or f"agy exited with code {result.exit_code}"
        if result.duration_seconds <= 0:
            result.duration_seconds = time.monotonic() - t0
    except asyncio.TimeoutError:
        await _terminate_cleanly()
        result.status = "INTERRUPTED"
        result.error = f"agy -p timed out after {timeout_s}s"
        result.exit_code = 124
        result.duration_seconds = time.monotonic() - t0
    except asyncio.CancelledError:
        await _terminate_cleanly()
        raise

    if persist:
        await asyncio.to_thread(
            _persist_headless_run,
            resolved,
            result,
            prompt=prompt,
            cwd=work_dir,
            task_id=task_id,
            parent_session_id=parent_session_id,
            tool_name=tool_name,
        )
    return result


class HeadlessStreamSession:
    """Persistent multi-turn `agy --input-format stream-json --output-format stream-json` session.

    Keeps the process and prompt cache warm across turns and computes exact per-turn
    token deltas from `agy`'s cumulative `result.usage` counters.
    """

    def __init__(
        self,
        *,
        cfg: OgyConfig | None = None,
        cwd: Path | str | None = None,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        agent: str | None = None,
        sandbox: bool = False,
        task_id: str | None = None,
        parent_session_id: str | None = None,
        agy_bin: str | Sequence[str] = "agy",
        persist: bool = True,
    ) -> None:
        self.cfg = cfg or load_config()
        self.cwd = Path(cwd).resolve() if cwd else Path.cwd()
        self.model = model
        self.effort = effort
        self.mode = mode
        self.agent = agent
        self.sandbox = sandbox
        self.task_id = task_id
        self.parent_session_id = parent_session_id
        self.agy_bin = agy_bin
        self.persist = persist
        self._proc: subprocess.Popen[str] | None = None
        self._prev_usage = HeadlessUsage()
        self._turn_index = 0
        self.conversation_id = ""
        self.run_id = f"agy-stream-{uuid.uuid4().hex[:10]}"

    def start(self) -> None:
        if self._proc is not None:
            return
        next_depth = check_recursion_guard(self.cfg)
        settings_path: Path | None = (
            (self.cfg.agy_cli_dir / "settings.json") if self.cfg.profile_mode == "isolated" else None
        )
        args = build_headless_args(
            output_format="stream-json",
            input_format="stream-json",
            model=self.model,
            effort=self.effort,
            mode=self.mode,
            agent=self.agent,
            sandbox=self.sandbox,
            settings_path=settings_path,
        )
        cmd = [*_resolve_agy_cmd(self.agy_bin), *args]
        env = build_agy_subprocess_env(
            self.cfg,
            extra_env={
                "OGY_SUBAGENT_DEPTH": str(next_depth),
                "OGY_PARENT_SESSION_ID": self.parent_session_id or "",
                "OGY_TASK_ID": self.task_id or "",
            },
        )
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

    def ask(
        self,
        prompt: str,
        *,
        on_event: Callable[[HeadlessStepEvent], None] | None = None,
    ) -> HeadlessResult:
        """Send one user turn on `stdin` and read until the turn's `result` event."""
        stripped = prompt.strip()
        first_tok = stripped.split()[0].lower() if stripped else ""
        if first_tok in UNSUPPORTED_STREAM_SLASH_COMMANDS:
            raise ValueError(
                f"Slash command '{first_tok}' is not supported inside `--input-format stream-json`; "
                f"run `agy -p {first_tok}` as a standalone command."
            )
        if self._proc is None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None

        t0 = time.monotonic()
        self._turn_index += 1
        msg = {"event": "user", "message": {"content": prompt}}
        self._proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()

        text_chunks: list[str] = []
        result = HeadlessResult(
            conversation_id=self.conversation_id,
            model_id=self.model or "",
            effort=self.effort or "",
            run_id=f"{self.run_id}-t{self._turn_index}",
        )
        for raw_line in self._proc.stdout:
            ev = _parse_ndjson_line(raw_line)
            if ev is None:
                continue
            if ev.conversation_id and not self.conversation_id:
                self.conversation_id = ev.conversation_id
                result.conversation_id = ev.conversation_id
            if ev.event_type == "step_update":
                if ev.step_type == "tool" and ev.state == "DONE":
                    result.tool_calls_count += 1
                if ev.text_delta:
                    text_chunks.append(ev.text_delta)
            if on_event is not None:
                try:
                    on_event(ev)
                except Exception:
                    pass
            if ev.event_type == "result":
                rp = ev.raw.get("result") if isinstance(ev.raw.get("result"), dict) else {}
                cum_usage = HeadlessUsage.from_dict(rp.get("usage"))
                turn_delta = cum_usage.delta_from(self._prev_usage)
                self._prev_usage = cum_usage

                result.conversation_id = str(rp.get("conversation_id") or self.conversation_id)
                self.conversation_id = result.conversation_id
                result.status = str(rp.get("status") or "SUCCESS")
                result.response = str(rp.get("response") or "".join(text_chunks))
                result.error = str(rp.get("error") or "")
                result.duration_seconds = time.monotonic() - t0
                result.num_turns = int(rp.get("num_turns") or self._turn_index)
                result.usage = turn_delta
                result.exit_code = 0 if result.status == "SUCCESS" else 1
                if self.persist:
                    _persist_headless_run(
                        self.cfg,
                        result,
                        prompt=prompt,
                        cwd=self.cwd,
                        task_id=self.task_id,
                        parent_session_id=self.parent_session_id,
                        tool_name="agy_headless_stream",
                        turn_usage=turn_delta,
                        step_index=self._turn_index,
                    )
                return result

        # EOF before result
        rc = self._proc.wait(timeout=3.0)
        result.status = "ERROR"
        result.exit_code = int(rc if rc is not None else 1)
        result.error = "Stream ended before receiving result event"
        return result

    def close(self) -> int:
        if self._proc is None:
            return 0
        proc = self._proc
        self._proc = None
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            return int(proc.wait(timeout=5.0))
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                return int(proc.wait(timeout=3.0))
            except subprocess.TimeoutExpired:
                proc.kill()
                return int(proc.wait())

    def __enter__(self) -> "HeadlessStreamSession":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()
