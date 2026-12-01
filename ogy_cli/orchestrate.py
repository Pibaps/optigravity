"""V4 Frugal Orchestrator CLI helpers: `ogy delegate`, `ogy pipeline`, `ogy export-skill` (100% stdlib)."""

from __future__ import annotations

import json
import re
import tomllib
import uuid
from pathlib import Path
from typing import Any, Sequence

from ogy_core.config import OgyConfig, load_config
from ogy_core.headless import (
    HeadlessStreamSession,
    build_headless_args,
    run_agy_headless,
)
from ogy_core.ingest import get_latest_quota_snapshots
from ogy_core.router import route_stage1
from ogy_core.storage import connect, write_tx
from ogy_core.subagent_backend import (
    AgyHeadlessBackend,
    SubagentRequest,
    resolve_backend,
)


def parse_timeout_seconds(raw: str | float | int | None, default: float = 120.0) -> float:
    """Parse duration strings like '45s', '5m', '1h', or numeric seconds."""
    if raw is None:
        return default
    if isinstance(raw, (int, float)):
        return max(1.0, float(raw))
    s = str(raw).strip().lower()
    if not s:
        return default
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([smh]?)$", s)
    if not m:
        raise ValueError(f"Invalid timeout duration: '{raw}' (expected e.g. '45s', '5m', '120')")
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "m":
        return max(1.0, val * 60.0)
    if unit == "h":
        return max(1.0, val * 3600.0)
    return max(1.0, val)


def _latest_remaining_quota(cfg: OgyConfig) -> float | None:
    if not cfg.db_path.is_file():
        return None
    try:
        conn = connect(cfg.db_path, init_schema=False)
        try:
            snaps = get_latest_quota_snapshots(conn)
            fracs = [
                float(s["remaining_fraction"])
                for s in snaps.values()
                if s.get("remaining_fraction") is not None and not s.get("is_expired")
            ]
            return min(fracs) if fracs else None
        finally:
            conn.close()
    except Exception:
        return None


def run_delegate(
    task: str,
    *,
    backend: str = "auto",
    model: str | None = None,
    effort: str | None = None,
    mode: str | None = None,
    sandbox: bool = True,
    worktree: bool = False,
    json_schema: str | dict[str, Any] | None = None,
    timeout: str | float = "5m",
    cwd: Path | str | None = None,
    dry_run: bool = False,
    cfg: OgyConfig | None = None,
    agy_bin: str | Sequence[str] = "agy",
    parent_session_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Execute a single delegated subagent task via `agy -p` (OAuth) or `ogy-subagents` (API)."""
    resolved = cfg or load_config()
    work_dir = Path(cwd).resolve() if cwd else Path.cwd()
    timeout_s = parse_timeout_seconds(timeout, default=300.0)
    remaining_q = _latest_remaining_quota(resolved)

    decision = route_stage1(
        task,
        remaining_quota_fraction=remaining_q,
        override_model=model,
        override_effort=effort,
        override_mode=mode or ("auto" if worktree else "plan"),
    )

    read_only = not worktree and decision.mode == "plan"
    chosen = resolve_backend(
        "agy-p" if worktree else backend,
        cfg=resolved,
        read_only=read_only,
        remaining_quota_fraction=remaining_q,
        agy_bin=agy_bin,
    )

    if dry_run:
        settings_path = (resolved.agy_cli_dir / "settings.json") if resolved.profile_mode == "isolated" else None
        args = build_headless_args(
            prompt=task,
            output_format="stream-json",
            model=decision.model_id,
            effort=decision.effort,
            mode=decision.mode,
            sandbox=sandbox,
            json_schema=json_schema,
            settings_path=settings_path,
        )
        return {
            "dry_run": True,
            "backend": chosen.name,
            "billing_source": chosen.billing_source,
            "worktree": worktree,
            "model": decision.model_id,
            "effort": decision.effort,
            "mode": decision.mode,
            "category": decision.category,
            "command": ["agy", *args] if chosen.name == "agy-p" else ["ogy-subagents", "ogy_research_repo"],
        }

    if worktree:
        from ogy_subagents.worktree import run_isolated_worktree_edit

        headless_box: dict[str, Any] = {}

        def _wt_runner(wt_path: Path) -> str:
            res = run_agy_headless(
                task,
                cfg=resolved,
                cwd=wt_path,
                model=decision.model_id,
                effort=decision.effort,
                mode=mode or "auto",
                sandbox=sandbox,
                json_schema=json_schema,
                timeout_s=timeout_s,
                task_id=task_id,
                parent_session_id=parent_session_id,
                tool_name="ogy_delegate_worktree",
                agy_bin=agy_bin,
            )
            headless_box["result"] = res
            if not res.ok:
                raise RuntimeError(res.error or f"agy -p failed with status {res.status}")
            return res.response

        contract = run_isolated_worktree_edit(
            work_dir,
            _wt_runner,
            cfg=resolved,
            opt_in=True,
        )
        res_obj = headless_box.get("result")
        return {
            "ok": True,
            "backend": "agy-p",
            "billing_source": "oauth_headless",
            "worktree": True,
            "contract": {
                "files_touched": contract.files_touched,
                "git_diff_stat": contract.git_diff_stat,
                "patch_path": contract.patch_path,
                "base_commit": contract.base_commit,
                "summary": contract.summary,
                "requires_human_approval": contract.requires_human_approval,
            },
            "headless": res_obj.to_dict() if res_obj is not None else {},
        }

    req = SubagentRequest(
        prompt=task,
        cwd=work_dir,
        model=decision.model_id,
        effort=decision.effort,
        mode=decision.mode,
        sandbox=sandbox,
        json_schema=json_schema,
        timeout_s=timeout_s,
        task_id=task_id,
        parent_session_id=parent_session_id,
        tool_name="ogy_delegate",
    )
    outcome = chosen.run(req, cfg=resolved)
    return outcome.to_dict()


def load_pipeline_spec(spec_path: Path | str) -> dict[str, Any]:
    """Load and validate a declarative TOML pipeline specification."""
    p = Path(spec_path)
    if not p.is_file():
        raise FileNotFoundError(f"Pipeline spec not found: {p}")
    with p.open("rb") as fh:
        data = tomllib.load(fh)
    if not isinstance(data, dict):
        raise ValueError("Pipeline spec must be a TOML table")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("Pipeline spec must define at least one [[steps]] entry")
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step #{idx + 1} must be a table")
        if not str(step.get("prompt") or "").strip():
            raise ValueError(f"Step #{idx + 1} ('{step.get('name', idx + 1)}') is missing a non-empty 'prompt'")
    return data


def _render_step_prompt(template: str, prev_outputs: dict[str, str], last_output: str) -> str:
    rendered = template.replace("{{prev}}", last_output)
    for k, v in prev_outputs.items():
        rendered = rendered.replace(f"{{{{{k}}}}}", v)
    return rendered


def run_pipeline(
    spec_path: Path | str,
    *,
    cwd: Path | str | None = None,
    dry_run: bool = False,
    force_worktree: bool = False,
    cfg: OgyConfig | None = None,
    agy_bin: str | Sequence[str] = "agy",
) -> dict[str, Any]:
    """Execute a multi-step declarative TOML pipeline with context isolation and WAL rollup."""
    resolved = cfg or load_config()
    work_dir = Path(cwd).resolve() if cwd else Path.cwd()
    spec = load_pipeline_spec(spec_path)
    pipeline_name = str(spec.get("name") or Path(spec_path).stem)
    steps: list[dict[str, Any]] = spec["steps"]
    task_id = f"pipe-{uuid.uuid4().hex[:10]}"

    if not dry_run:
        try:
            conn = connect(resolved.db_path, init_schema=True)
            try:
                with write_tx(conn):
                    conn.execute(
                        "INSERT INTO tasks (task_id, repo_root, title, category) VALUES (?, ?, ?, ?)",
                        (task_id, str(work_dir), f"pipeline:{pipeline_name}"[:120], "pipeline"),
                    )
            finally:
                conn.close()
        except Exception:
            pass

    step_results: list[dict[str, Any]] = []
    outputs_by_name: dict[str, str] = {}
    last_output = ""
    active_stream: HeadlessStreamSession | None = None
    active_stream_key: tuple[str | None, str | None, str | None] | None = None

    try:
        for idx, step in enumerate(steps):
            name = str(step.get("name") or f"step_{idx + 1}")
            prompt_tpl = str(step["prompt"])
            prompt = _render_step_prompt(prompt_tpl, outputs_by_name, last_output)
            backend = str(step.get("backend") or "agy-p").strip().lower()
            model = step.get("model")
            effort = step.get("effort")
            mode = step.get("mode")
            sandbox = bool(step.get("sandbox", True))
            use_wt = bool(force_worktree or step.get("worktree", False))
            reuse_session = bool(step.get("reuse_session", False))
            json_schema = step.get("json_schema")
            timeout = step.get("timeout", "5m")

            if dry_run:
                plan = run_delegate(
                    prompt,
                    backend=backend,
                    model=model,
                    effort=effort,
                    mode=mode,
                    sandbox=sandbox,
                    worktree=use_wt,
                    json_schema=json_schema,
                    timeout=timeout,
                    cwd=work_dir,
                    dry_run=True,
                    cfg=resolved,
                    agy_bin=agy_bin,
                )
                plan["step"] = name
                plan["reuse_session"] = reuse_session
                step_results.append(plan)
                continue

            # Persistent warm-cache stream session for consecutive steps sharing the same model/effort/mode
            stream_key = (model, effort, mode)
            if reuse_session and backend == "agy-p" and not use_wt and json_schema is None:
                if active_stream is None or active_stream_key != stream_key:
                    if active_stream is not None:
                        active_stream.close()
                    active_stream = HeadlessStreamSession(
                        cfg=resolved,
                        cwd=work_dir,
                        model=model,
                        effort=effort,
                        mode=mode,
                        sandbox=sandbox,
                        task_id=task_id,
                        agy_bin=agy_bin,
                    )
                    active_stream_key = stream_key
                hres = active_stream.ask(prompt)
                res_dict = hres.to_dict()
                res_dict["ok"] = hres.ok
                res_dict["backend"] = "agy-p-stream"
            else:
                if active_stream is not None:
                    active_stream.close()
                    active_stream = None
                    active_stream_key = None
                res_dict = run_delegate(
                    prompt,
                    backend=backend,
                    model=model,
                    effort=effort,
                    mode=mode,
                    sandbox=sandbox,
                    worktree=use_wt,
                    json_schema=json_schema,
                    timeout=timeout,
                    cwd=work_dir,
                    dry_run=False,
                    cfg=resolved,
                    agy_bin=agy_bin,
                    task_id=task_id,
                )

            res_dict["step"] = name
            step_results.append(res_dict)

            if not res_dict.get("ok"):
                return {
                    "ok": False,
                    "pipeline": pipeline_name,
                    "task_id": task_id,
                    "failed_step": name,
                    "error": str(res_dict.get("error") or f"Step '{name}' failed"),
                    "steps": step_results,
                }

            step_text = str(
                res_dict.get("response")
                or (res_dict.get("contract") or {}).get("summary")
                or json.dumps(res_dict.get("structured_output"))
                or ""
            )
            outputs_by_name[name] = step_text
            last_output = step_text
    finally:
        if active_stream is not None:
            active_stream.close()

    return {
        "ok": True,
        "dry_run": dry_run,
        "pipeline": pipeline_name,
        "task_id": task_id,
        "steps": step_results,
    }


def render_harness_skill(target: str) -> str:
    """Generate a ready-to-use Clause 6 compliant SKILL.md for calling `ogy run -p` / `ogy delegate`."""
    t = target.strip().lower()
    if t not in ("claude-code", "codex", "generic"):
        raise ValueError(f"Unsupported harness target: '{target}'. Expected one of: claude-code, codex, generic.")

    harness_label = {"claude-code": "Claude Code", "codex": "OpenAI Codex", "generic": "External Orchestrator"}[t]
    return (
        "---\n"
        f"name: antigravity-optigravity-{t}\n"
        f"description: Invoke Google Antigravity (`agy -p`) via Optigravity (`ogy`) as a Clause 6 compliant subagent from {harness_label}.\n"
        "---\n\n"
        f"# Antigravity Subagent via Optigravity (`ogy`) — {harness_label}\n\n"
        "Use Optigravity (`ogy`) to delegate focused coding, research, or review sub-tasks to the unmodified official\n"
        "`agy` CLI in headless mode (`agy -p`), preserving Google Antigravity Terms of Service **Clause 6 (Dec 1, 2026)**\n"
        "(*runtime ownership*: Antigravity runs its own agent loop and authentication).\n\n"
        "## Recommended Commands\n\n"
        "1. **Frugal routed one-shot subagent (JSON envelope + telemetry + firebreaks):**\n"
        "   ```bash\n"
        "   ogy run -p \"Review src/auth.py for edge cases\" --output-format json --print-timeout 5m --sandbox\n"
        "   ```\n\n"
        "2. **Structured output with JSON Schema:**\n"
        "   ```bash\n"
        "   ogy delegate \"List security risks in src/\" --backend auto --json-schema '{\"type\":\"object\",\"properties\":{\"risks\":{\"type\":\"array\",\"items\":{\"type\":\"string\"}}},\"required\":[\"risks\"]}'\n"
        "   ```\n\n"
        "3. **Isolated edit in a temporary `git worktree` (returns a `.patch` for human review, never touches main tree):**\n"
        "   ```bash\n"
        "   ogy delegate \"Fix failing unit test in tests/test_auth.py\" --worktree --timeout 5m\n"
        "   ```\n\n"
        "## Clause 6 Compliance Rules\n"
        "- Always invoke the unmodified `agy` binary via `ogy run -p` or `ogy delegate`.\n"
        "- Never extract or proxy Antigravity OAuth tokens (`6(a)`), never use `agy` as a raw model proxy (`6(b)`), and never pool/rotate multiple accounts (`6(c)`).\n"
        "- Always set a timeout (`--print-timeout` / `--timeout`) and prefer `--sandbox` + `--mode plan` for read-only tasks.\n"
    )
