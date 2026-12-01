"""Extensible 100% stdlib SubagentBackend abstraction (V4, Lot 4.7).

Decouples Optigravity's orchestration (`ogy delegate`, `ogy pipeline`, `ogy tui [D]`)
from the concrete subagent transport:
- `AgyHeadlessBackend`: official unmodified `agy -p` (OAuth Pro/Ultra, 0 API key)
- `GeminiApiBackend`: lazy-loaded `ogy_subagents` (`GEMINI_API_KEY` Flash-Lite)
- Ready for future official backends without breaking callers.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from ogy_core.config import OgyConfig, load_config
from ogy_core.headless import (
    HeadlessResult,
    HeadlessStepEvent,
    arun_agy_headless,
    run_agy_headless,
)


@dataclass(slots=True)
class SubagentRequest:
    """Normalized request dispatched to any `SubagentBackend`."""

    prompt: str
    cwd: Path | str = "."
    model: str | None = None
    effort: str | None = None
    mode: str | None = "plan"
    sandbox: bool = True
    scope_paths: list[str] = field(default_factory=list)
    json_schema: str | dict[str, Any] | None = None
    timeout_s: float = 120.0
    task_id: str | None = None
    parent_session_id: str | None = None
    tool_name: str = "ogy_delegate"


@dataclass(slots=True)
class SubagentOutcome:
    """Normalized outcome returned by any `SubagentBackend`."""

    backend: str
    billing_source: str  # "oauth_headless" | "gemini_api_free" | "gemini_api_tier1"
    ok: bool
    response: str = ""
    error: str = ""
    model_id: str = ""
    duration_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cache_read_tokens: int = 0
    estimated_cost_usd: float = 0.0
    structured_output: Any = None
    conversation_id: str = ""
    run_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "billing_source": self.billing_source,
            "ok": self.ok,
            "response": self.response,
            "error": self.error,
            "model_id": self.model_id,
            "duration_seconds": round(self.duration_seconds, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "thinking_tokens": self.thinking_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "structured_output": self.structured_output,
            "conversation_id": self.conversation_id,
            "run_id": self.run_id,
        }


@runtime_checkable
class SubagentBackend(Protocol):
    """Protocol implemented by all Optigravity subagent execution backends."""

    name: str
    billing_source: str

    def is_available(self, cfg: OgyConfig | None = None) -> bool: ...

    def run(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], None] | None = None,
    ) -> SubagentOutcome: ...

    async def arun(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], Any] | None = None,
    ) -> SubagentOutcome: ...


def _from_headless(res: HeadlessResult) -> SubagentOutcome:
    return SubagentOutcome(
        backend="agy-p",
        billing_source="oauth_headless",
        ok=res.ok,
        response=res.response,
        error=res.error,
        model_id=res.model_id,
        duration_seconds=res.duration_seconds,
        input_tokens=res.usage.input_tokens,
        output_tokens=res.usage.output_tokens,
        thinking_tokens=res.usage.thinking_tokens,
        cache_read_tokens=res.usage.cache_read_tokens,
        estimated_cost_usd=res.estimated_cost_usd,
        structured_output=res.structured_output,
        conversation_id=res.conversation_id,
        run_id=res.run_id,
        raw=res.to_dict(),
    )


class AgyHeadlessBackend:
    """Subagent backend backed by official unmodified `agy -p` (OAuth Pro/Ultra)."""

    name = "agy-p"
    billing_source = "oauth_headless"

    def __init__(self, agy_bin: str | Sequence[str] = "agy") -> None:
        self.agy_bin = agy_bin

    def is_available(self, cfg: OgyConfig | None = None) -> bool:
        if isinstance(self.agy_bin, (list, tuple)):
            return bool(self.agy_bin)
        return bool(shutil.which(self.agy_bin) or Path(self.agy_bin).is_file())

    def run(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], None] | None = None,
    ) -> SubagentOutcome:
        prompt = req.prompt
        if req.scope_paths:
            prompt = f"{prompt}\n\nFocus paths: {', '.join(req.scope_paths)}"
        res = run_agy_headless(
            prompt,
            cfg=cfg,
            cwd=req.cwd,
            model=req.model,
            effort=req.effort,
            mode=req.mode,
            sandbox=req.sandbox,
            json_schema=req.json_schema,
            timeout_s=req.timeout_s,
            task_id=req.task_id,
            parent_session_id=req.parent_session_id,
            tool_name=req.tool_name,
            agy_bin=self.agy_bin,
            on_event=on_event,
        )
        return _from_headless(res)

    async def arun(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], Any] | None = None,
    ) -> SubagentOutcome:
        prompt = req.prompt
        if req.scope_paths:
            prompt = f"{prompt}\n\nFocus paths: {', '.join(req.scope_paths)}"
        res = await arun_agy_headless(
            prompt,
            cfg=cfg,
            cwd=req.cwd,
            model=req.model,
            effort=req.effort,
            mode=req.mode,
            sandbox=req.sandbox,
            json_schema=req.json_schema,
            timeout_s=req.timeout_s,
            task_id=req.task_id,
            parent_session_id=req.parent_session_id,
            tool_name=req.tool_name,
            agy_bin=self.agy_bin,
            on_event=on_event,
        )
        return _from_headless(res)


class GeminiApiBackend:
    """Subagent backend backed by lazy-loaded `ogy_subagents` (`GEMINI_API_KEY`)."""

    name = "api"
    billing_source = "gemini_api_tier1"

    def is_available(self, cfg: OgyConfig | None = None) -> bool:
        resolved = cfg or load_config()
        if resolved.subagents_privacy_mode == "disabled":
            return False
        try:
            from ogy_subagents.secrets import resolve_api_key
        except ImportError:
            return False
        if resolved.subagents_privacy_mode == "free_first":
            return bool(resolve_api_key("free").key or resolve_api_key("tier1").key)
        return bool(resolve_api_key("tier1").key)

    async def arun(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], Any] | None = None,
    ) -> SubagentOutcome:
        resolved = cfg or load_config()
        try:
            from ogy_subagents.server import research_repo_impl
        except ImportError as exc:
            return SubagentOutcome(
                backend=self.name,
                billing_source=self.billing_source,
                ok=False,
                error=f"Optional `[subagents]` extra not installed: {exc}",
            )
        try:
            out = await research_repo_impl(
                question=req.prompt,
                scope_paths=req.scope_paths or None,
                workspace_path=str(req.cwd),
                parent_session_id=req.parent_session_id,
                cfg=resolved,
            )
            tier = str(out.get("tier") or "tier1")
            return SubagentOutcome(
                backend=self.name,
                billing_source="gemini_api_free" if tier == "free" else "gemini_api_tier1",
                ok=bool(out.get("ok", True)),
                response=str(out.get("report") or out.get("summary") or ""),
                error=str(out.get("error") or ""),
                model_id=str(out.get("model") or resolved.subagents_default_model),
                input_tokens=int(out.get("input_tokens") or 0),
                output_tokens=int(out.get("output_tokens") or 0),
                thinking_tokens=int(out.get("thought_tokens") or 0),
                estimated_cost_usd=float(out.get("cost_usd") or 0.0),
                run_id=str(out.get("run_id") or ""),
                raw=dict(out),
            )
        except Exception as exc:
            return SubagentOutcome(
                backend=self.name,
                billing_source=self.billing_source,
                ok=False,
                error=str(exc),
            )

    def run(
        self,
        req: SubagentRequest,
        *,
        cfg: OgyConfig | None = None,
        on_event: Callable[[HeadlessStepEvent], None] | None = None,
    ) -> SubagentOutcome:
        return asyncio.run(self.arun(req, cfg=cfg, on_event=on_event))


def resolve_backend(
    preference: str = "auto",
    *,
    cfg: OgyConfig | None = None,
    read_only: bool = True,
    remaining_quota_fraction: float | None = None,
    agy_bin: str | Sequence[str] = "agy",
) -> SubagentBackend:
    """Select the optimal `SubagentBackend` according to preference, availability, and OAuth quota."""
    resolved = cfg or load_config()
    pref = (preference or resolved.orchestrator_default_delegate_backend or "auto").strip().lower()
    agy_backend = AgyHeadlessBackend(agy_bin=agy_bin)
    api_backend = GeminiApiBackend()

    if pref == "agy-p":
        return agy_backend
    if pref == "api":
        return api_backend

    # `auto` heuristic:
    # - Editing tasks always require `agy-p` (worktree / full toolset)
    # - Read-only tasks prefer `api` (Flash-Lite) when an API key is configured and OAuth quota is low (< 30%)
    if read_only and api_backend.is_available(resolved):
        if remaining_quota_fraction is not None and remaining_quota_fraction < 0.30:
            return api_backend
        if not agy_backend.is_available(resolved):
            return api_backend
    return agy_backend
