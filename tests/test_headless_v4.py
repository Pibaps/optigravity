"""V4 tests — Headless `agy -p` engine, HeadlessStreamSession deltas, recursion guard, W9, 3-source stats & backends."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ogy_cli.config_cmd import cmd_config
from ogy_cli.main import main as ogy_main
from ogy_cli.stats_render import render_stats_report, render_waste_report
from ogy_cli.wrapper import build_agy_args
from ogy_core.config import load_config
from ogy_core.headless import (
    HeadlessStreamSession,
    HeadlessUsage,
    RecursionLimitError,
    arun_agy_headless,
    build_headless_args,
    run_agy_headless,
)
from ogy_core.router import RouteDecision
from ogy_core.storage import connect, detect_waste, upsert_subagent_run, write_tx
from ogy_core.subagent_backend import (
    AgyHeadlessBackend,
    GeminiApiBackend,
    SubagentBackend,
    SubagentRequest,
    resolve_backend,
)
from ogy_frontends.acp_tui.orchestrator import SessionOrchestrator, SessionTelemetryState


FAKE_HEADLESS_SCRIPT = r'''
import json, os, sys

args = sys.argv[1:]
out_fmt = "text"
in_fmt = "text"
prompt = ""
model = "gemini-4-hydrogen-medium"
json_schema = None

i = 0
while i < len(args):
    a = args[i]
    if a == "--output-format" and i + 1 < len(args):
        out_fmt = args[i + 1]; i += 2; continue
    if a == "--input-format" and i + 1 < len(args):
        in_fmt = args[i + 1]; i += 2; continue
    if a == "--model" and i + 1 < len(args):
        model = args[i + 1]; i += 2; continue
    if a == "--json-schema" and i + 1 < len(args):
        json_schema = args[i + 1]; i += 2; continue
    if a == "-p" and i + 1 < len(args):
        prompt = args[i + 1]; i += 2; continue
    i += 1

if in_fmt == "stream-json":
    cid = "conv-stream-001"
    print(json.dumps({"event": "init", "conversation_id": cid, "init": {"cwd": os.getcwd(), "model": model}}), flush=True)
    cum_in, cum_out, cum_cache, turn = 0, 0, 0, 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        content = msg["message"]["content"]
        turn += 1
        d_in = 1000 if turn == 1 else 200
        d_cache = 0 if turn == 1 else 900
        d_out = 50
        cum_in += d_in
        cum_cache += d_cache
        cum_out += d_out
        reply = f"turn-{turn}:{content}"
        print(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": cid, "step_index": turn * 2,
                "state": "DONE", "step_type": "agent_response",
                "text_delta": reply,
            }
        }), flush=True)
        print(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": cid, "status": "SUCCESS", "response": reply,
                "duration_seconds": 0.5 * turn, "num_turns": turn,
                "usage": {
                    "input_tokens": cum_in, "output_tokens": cum_out,
                    "thinking_tokens": 10 * turn, "cache_read_tokens": cum_cache,
                    "total_tokens": cum_in + cum_out,
                },
            }
        }), flush=True)
    sys.exit(0)

if "FAIL_ME" in prompt:
    if out_fmt == "stream-json":
        print(json.dumps({"event": "result", "result": {"conversation_id": "conv-err", "status": "ERROR", "response": "", "error": "forced failure", "num_turns": 1, "usage": {}}}))
    else:
        print("forced failure", file=sys.stderr)
    sys.exit(1)

if "EDIT_FILE" in prompt:
    with open("hello_wt.txt", "w", encoding="utf-8") as fh:
        fh.write("created by fake agy -p in worktree\n")

structured = {"ok": True, "summary": prompt[:20]} if json_schema else None
resp_text = json.dumps(structured) if structured else f"OK:{prompt}"

if out_fmt == "stream-json":
    cid = "conv-oneshot-001"
    print(json.dumps({"event": "init", "conversation_id": cid, "init": {"cwd": os.getcwd(), "model": model}}))
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid, "step_index": 1, "state": "DONE",
            "step_type": "tool", "tool_name": "rg_search",
            "tool_info": {"name": "rg_search", "parameters": {"query": "foo"}, "output": "match"},
        }
    }))
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid, "step_index": 2, "state": "DONE",
            "step_type": "agent_response", "text_delta": resp_text,
        }
    }))
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": cid, "status": "SUCCESS", "response": resp_text,
            "duration_seconds": 0.42, "num_turns": 1,
            "structured_output": structured,
            "usage": {"input_tokens": 1200, "output_tokens": 80, "thinking_tokens": 40, "cache_read_tokens": 600, "total_tokens": 1320},
        }
    }))
elif out_fmt == "json":
    print(json.dumps({
        "conversation_id": "conv-json-001", "status": "SUCCESS", "response": resp_text,
        "duration_seconds": 0.25, "num_turns": 1, "structured_output": structured,
        "usage": {"input_tokens": 500, "output_tokens": 40, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 540},
    }))
else:
    print(resp_text)
'''


@pytest.fixture()
def fake_agy_headless(tmp_path: Path) -> list[str]:
    script = tmp_path / "fake_agy_headless.py"
    script.write_text(FAKE_HEADLESS_SCRIPT, encoding="utf-8")
    return [sys.executable, str(script)]


def test_build_headless_args_flags_and_stream_contract() -> None:
    args = build_headless_args(
        prompt="hello",
        output_format="json",
        model="gemini-4-neon",
        effort="high",
        mode="plan",
        sandbox=True,
        json_schema={"type": "object"},
        print_timeout="5m",
        continue_last=True,
    )
    assert "--model" in args and "gemini-4-neon" in args
    assert "--effort" in args and "high" in args
    assert "--mode" in args and "plan" in args
    assert "--sandbox" in args
    assert "--json-schema" in args
    assert "--print-timeout" in args and "5m" in args
    assert "--continue" in args
    assert "--dangerously-skip-permissions" not in args
    assert "-p" in args and "hello" in args

    # Stream input mode MUST omit `-p` and force `--output-format stream-json`
    s_args = build_headless_args(prompt="ignored", input_format="stream-json", output_format="text")
    assert "--input-format" in s_args and "stream-json" in s_args
    assert "--output-format" in s_args and "stream-json" in s_args
    assert "-p" not in s_args


def test_run_agy_headless_stream_json_and_wal_persistence(tmp_path: Path, fake_agy_headless: list[str]) -> None:
    cfg = load_config()
    events: list[str] = []
    res = run_agy_headless(
        "Audit auth module",
        cfg=cfg,
        cwd=tmp_path,
        model="gemini-4-neon",
        effort="high",
        mode="plan",
        sandbox=True,
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        agy_bin=fake_agy_headless,
        on_event=lambda ev: events.append(ev.event_type),
    )
    assert res.ok
    assert res.conversation_id == "conv-oneshot-001"
    assert res.tool_calls_count == 1
    assert res.structured_output == {"ok": True, "summary": "Audit auth module"}
    assert "init" in events and "step_update" in events and "result" in events

    # Verify WAL persistence
    conn = connect(cfg.db_path, init_schema=False)
    try:
        sess = conn.execute("SELECT surface, status FROM sessions WHERE session_id = ?", (res.conversation_id,)).fetchone()
        assert sess is not None and sess["surface"] == "cli_headless" and sess["status"] == "completed"
        sr = conn.execute("SELECT tier, status, input_tokens FROM subagent_runs WHERE run_id = ?", (res.run_id,)).fetchone()
        assert sr is not None and sr["tier"] == "oauth_headless" and sr["input_tokens"] == 1200
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_arun_agy_headless_async(tmp_path: Path, fake_agy_headless: list[str]) -> None:
    cfg = load_config()
    res = await arun_agy_headless(
        "Quick async check",
        cfg=cfg,
        cwd=tmp_path,
        output_format="json",
        agy_bin=fake_agy_headless,
    )
    assert res.ok
    assert res.conversation_id == "conv-json-001"
    assert res.response == "OK:Quick async check"
    assert res.usage.input_tokens == 500


def test_headless_stream_session_computes_exact_per_turn_deltas(tmp_path: Path, fake_agy_headless: list[str]) -> None:
    cfg = load_config()
    with HeadlessStreamSession(cfg=cfg, cwd=tmp_path, model="gemini-4-hydrogen", agy_bin=fake_agy_headless) as sess:
        r1 = sess.ask("first")
        assert r1.ok and r1.response == "turn-1:first"
        assert r1.usage == HeadlessUsage(input_tokens=1000, output_tokens=50, thinking_tokens=10, cache_read_tokens=0, total_tokens=1050)

        r2 = sess.ask("second")
        assert r2.ok and r2.response == "turn-2:second"
        # Turn 2 must report DELTA (200 input, 900 cache_read, 50 output), NOT cumulative (1200/900/100)
        assert r2.usage.input_tokens == 200
        assert r2.usage.cache_read_tokens == 900
        assert r2.usage.output_tokens == 50
        assert r2.usage.thinking_tokens == 10

        with pytest.raises(ValueError, match="not supported"):
            sess.ask("/model gemini-4-neon")


def test_recursion_guard_blocks_excessive_depth(monkeypatch: pytest.MonkeyPatch, fake_agy_headless: list[str]) -> None:
    monkeypatch.setenv("OGY_SUBAGENT_DEPTH", "2")
    with pytest.raises(RecursionLimitError):
        run_agy_headless("nested call", agy_bin=fake_agy_headless)


def test_subagent_backend_protocol_and_auto_resolution(tmp_path: Path, fake_agy_headless: list[str]) -> None:
    agy_b = AgyHeadlessBackend(agy_bin=fake_agy_headless)
    api_b = GeminiApiBackend()
    assert isinstance(agy_b, SubagentBackend)
    assert isinstance(api_b, SubagentBackend)

    outcome = agy_b.run(SubagentRequest(prompt="hello backend", cwd=tmp_path))
    assert outcome.ok and outcome.backend == "agy-p" and outcome.billing_source == "oauth_headless"

    # Without API key, `auto` resolves to `agy-p`
    chosen = resolve_backend("auto", read_only=True, remaining_quota_fraction=0.10, agy_bin=fake_agy_headless)
    assert chosen.name == "agy-p"


def test_w9_detector_and_three_source_stats_render() -> None:
    cfg = load_config()
    conn = connect(cfg.db_path, init_schema=True)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO sessions (session_id, root_session_id, surface, workspace_path, initial_model, status, started_at) "
                "VALUES ('s-main', 's-main', 'cli_acp', '/tmp/demo', 'gemini-4-hydrogen', 'completed', '2026-12-01T10:00:00.000Z')"
            )
            conn.execute(
                "INSERT INTO turns (session_id, step_index, model_id, input_tokens, cache_read_tokens, output_tokens, estimated_cost_usd, created_at) "
                "VALUES ('s-main', 1, 'gemini-4-hydrogen', 5000, 4000, 500, 0.01, '2026-12-01T10:00:01.000Z')"
            )
        upsert_subagent_run(
            conn,
            run_id="agy-p-short-1",
            parent_session_id="s-main",
            tool_name="ogy_delegate",
            model_id="gemini-4-neon",
            tier="oauth_headless",
            step=1,
            max_steps=1,
            status="done",
            input_tokens=2000,
            output_tokens=200,
            thought_tokens=100,
            cost_usd=0.005,
        )
        findings = detect_waste(conn)
        w9 = [f for f in findings if f["waste_id"] == 9]
        assert len(w9) == 1 and w9[0]["kind"] == "subagent_backend_mismatch"
        waste_txt = render_waste_report(findings)
        assert "W9" in waste_txt and "ogy delegate --backend api" in waste_txt

        from ogy_cli.stats_render import query_filtered_stats

        stats_txt = render_stats_report(conn, query_filtered_stats(conn))
        assert "Subagents Headless (OAuth agy -p)" in stats_txt
    finally:
        conn.close()


def test_wrapper_headless_flags_and_doctor_clause6_and_config(capsys: pytest.CaptureFixture[str]) -> None:
    dec = RouteDecision("gemini-4-neon", "high", "auto", "bugfix_complex", "stage1", {})
    args = build_agy_args(
        dec,
        prompt="check",
        headless=True,
        sandbox=True,
        output_format="json",
        json_schema='{"type":"object"}',
        print_timeout="3m",
        continue_last=True,
        agent="reviewer",
    )
    assert "--output-format" in args and "json" in args
    assert "--json-schema" in args
    assert "--print-timeout" in args and "3m" in args
    assert "--continue" in args
    assert "--agent" in args and "reviewer" in args

    assert ogy_main(["doctor", "--json"]) == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["checks"]["clause6_v4"]["status"] == "ok"

    assert cmd_config("set", key="orchestrator.auto_rotate_red_zone", value="true") == 0
    assert cmd_config("set", key="orchestrator.max_subagent_depth", value="3") == 0
    cfg = load_config()
    assert cfg.orchestrator_auto_rotate_red_zone is True
    assert cfg.orchestrator_max_subagent_depth == 3

    orch = SessionOrchestrator(ogy_config=cfg)
    st = SessionTelemetryState(session_id="s1", context_tokens=130_000, turn_count=20)
    assert orch.should_auto_rotate(st) is True


def test_run_agy_headless_text_and_error_exit(tmp_path: Path, fake_agy_headless: list[str]) -> None:
    cfg = load_config()
    ok_res = run_agy_headless(
        "plain text ping",
        cfg=cfg,
        cwd=tmp_path,
        output_format="text",
        agy_bin=fake_agy_headless,
        persist=False,
    )
    assert ok_res.ok and ok_res.response.strip() == "OK:plain text ping"

    err_res = run_agy_headless(
        "FAIL_ME now",
        cfg=cfg,
        cwd=tmp_path,
        output_format="stream-json",
        agy_bin=fake_agy_headless,
        persist=False,
    )
    assert not err_res.ok
    assert err_res.status == "ERROR"
    assert err_res.exit_code == 1
    assert "forced failure" in err_res.error


def test_run_agy_headless_timeout_and_missing_binary(tmp_path: Path) -> None:
    cfg = load_config()
    slow_script = tmp_path / "slow_agy.py"
    slow_script.write_text("import time; time.sleep(10)\n", encoding="utf-8")

    t_res = run_agy_headless(
        "slow",
        cfg=cfg,
        cwd=tmp_path,
        output_format="text",
        timeout_s=0.3,
        agy_bin=[sys.executable, str(slow_script)],
        persist=False,
    )
    assert not t_res.ok and t_res.status == "INTERRUPTED" and t_res.exit_code == 124

    m_res = run_agy_headless(
        "missing",
        cfg=cfg,
        cwd=tmp_path,
        agy_bin=str(tmp_path / "does_not_exist_agy_bin"),
        persist=False,
    )
    assert not m_res.ok and m_res.status == "ERROR" and "Failed to launch" in m_res.error


@pytest.mark.asyncio
async def test_arun_agy_headless_timeout_and_cancellation(tmp_path: Path) -> None:
    import asyncio

    cfg = load_config()
    slow_script = tmp_path / "slow_async_agy.py"
    slow_script.write_text("import time; time.sleep(10)\n", encoding="utf-8")

    t_res = await arun_agy_headless(
        "slow",
        cfg=cfg,
        cwd=tmp_path,
        output_format="stream-json",
        timeout_s=0.3,
        agy_bin=[sys.executable, str(slow_script)],
        persist=False,
    )
    assert not t_res.ok and t_res.status == "INTERRUPTED" and t_res.exit_code == 124

    task = asyncio.create_task(
        arun_agy_headless(
            "cancel me",
            cfg=cfg,
            cwd=tmp_path,
            output_format="stream-json",
            timeout_s=10.0,
            agy_bin=[sys.executable, str(slow_script)],
            persist=False,
        )
    )
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_headless_usage_delta_clamps_negative_and_handles_none() -> None:
    empty = HeadlessUsage.from_dict(None)
    assert empty == HeadlessUsage(0, 0, 0, 0, 0)
    prev = HeadlessUsage(input_tokens=500, output_tokens=100, thinking_tokens=50, cache_read_tokens=200, total_tokens=650)
    smaller = HeadlessUsage(input_tokens=100, output_tokens=20, thinking_tokens=0, cache_read_tokens=50, total_tokens=120)
    assert smaller.delta_from(prev) == HeadlessUsage(0, 0, 0, 0, 0)


def test_build_headless_args_isolated_settings_and_orchestrator_effort() -> None:
    args = build_headless_args(
        prompt="hi",
        model="orchestrator",
        effort="high",
        conversation_id="conv-xyz",
        settings_path="/tmp/iso/settings.json",
    )
    assert "--settings" in args and "/tmp/iso/settings.json" in args
    assert "--conversation" in args and "conv-xyz" in args
    assert "--continue" not in args
    assert "--effort" not in args  # orchestrator omits --effort


def test_recursion_guard_invalid_env_and_custom_limit(
    monkeypatch: pytest.MonkeyPatch, fake_agy_headless: list[str]
) -> None:
    from ogy_core.headless import check_recursion_guard, current_subagent_depth

    monkeypatch.setenv("OGY_SUBAGENT_DEPTH", "not-an-int")
    assert current_subagent_depth() == 0

    cfg = load_config()
    cfg.orchestrator_max_subagent_depth = 1
    monkeypatch.setenv("OGY_SUBAGENT_DEPTH", "1")
    with pytest.raises(RecursionLimitError):
        check_recursion_guard(cfg)


def test_resolve_backend_auto_prefers_api_when_quota_low_and_key_present(
    monkeypatch: pytest.MonkeyPatch, fake_agy_headless: list[str]
) -> None:
    monkeypatch.setattr(GeminiApiBackend, "is_available", lambda self, cfg=None: True)

    low_q = resolve_backend("auto", read_only=True, remaining_quota_fraction=0.10, agy_bin=fake_agy_headless)
    assert low_q.name == "api"

    high_q = resolve_backend("auto", read_only=True, remaining_quota_fraction=0.80, agy_bin=fake_agy_headless)
    assert high_q.name == "agy-p"

    edit_task = resolve_backend("auto", read_only=False, remaining_quota_fraction=0.05, agy_bin=fake_agy_headless)
    assert edit_task.name == "agy-p"

    forced_api = resolve_backend("api", read_only=True, agy_bin=fake_agy_headless)
    assert forced_api.name == "api"


def test_w9_ignores_heavy_or_failed_headless_runs_and_filters_by_session() -> None:
    cfg = load_config()
    conn = connect(cfg.db_path, init_schema=True)
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO sessions (session_id, root_session_id, surface, workspace_path, initial_model, status, started_at) "
                "VALUES ('s-a', 's-a', 'cli_acp', '/tmp/a', 'gemini-4-hydrogen', 'completed', '2026-12-01T10:00:00.000Z')"
            )
            conn.execute(
                "INSERT INTO sessions (session_id, root_session_id, surface, workspace_path, initial_model, status, started_at) "
                "VALUES ('s-b', 's-b', 'cli_acp', '/tmp/b', 'gemini-4-hydrogen', 'completed', '2026-12-01T10:00:00.000Z')"
            )
        # Heavy multi-step run -> must NOT trigger W9
        upsert_subagent_run(
            conn, run_id="heavy-1", parent_session_id="s-a", tool_name="ogy_delegate",
            model_id="gemini-4-neon", tier="oauth_headless", step=5, max_steps=5,
            status="done", input_tokens=40_000, output_tokens=5_000,
        )
        # Failed short run -> must NOT trigger W9
        upsert_subagent_run(
            conn, run_id="err-1", parent_session_id="s-a", tool_name="ogy_delegate",
            model_id="gemini-4-neon", tier="oauth_headless", step=1, max_steps=1,
            status="error", input_tokens=1_000, output_tokens=100,
        )
        # Short successful run on s-b -> triggers W9 only when unfiltered or filtered to s-b
        upsert_subagent_run(
            conn, run_id="short-b", parent_session_id="s-b", tool_name="ogy_delegate",
            model_id="gemini-4-neon", tier="oauth_headless", step=1, max_steps=1,
            status="done", input_tokens=1_500, output_tokens=150,
        )
        assert [f for f in detect_waste(conn, session_id="s-a") if f["waste_id"] == 9] == []
        w9_b = [f for f in detect_waste(conn, session_id="s-b") if f["waste_id"] == 9]
        assert len(w9_b) == 1 and "short-b" in w9_b[0]["detail"]
    finally:
        conn.close()
