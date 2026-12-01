"""V4 tests — `ogy delegate` (including isolated git worktree), `ogy pipeline`, `ogy export-skill`, and TUI V4 modals."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from textual.widgets import Select

from ogy_cli.main import main as ogy_main
from ogy_cli.orchestrate import render_harness_skill, run_delegate, run_pipeline
from ogy_frontends.acp_tui.screens.modals import DelegationModal, DiffPreviewModal
from ogy_subagents.worktree import apply_approved_patch
from tests.test_headless_v4 import FAKE_HEADLESS_SCRIPT


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


@pytest.fixture()
def fake_agy_script(tmp_path: Path) -> list[str]:
    p = tmp_path / "fake_agy.py"
    p.write_text(FAKE_HEADLESS_SCRIPT, encoding="utf-8")
    return [sys.executable, str(p)]


def test_delegate_dry_run_and_worktree_isolation(tmp_path: Path, fake_agy_script: list[str]) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    dry = run_delegate("Inspect repo", dry_run=True, cwd=repo, agy_bin=fake_agy_script)
    assert dry["dry_run"] is True and dry["backend"] == "agy-p"

    # Worktree edit must NOT mutate the main repo until explicitly applied
    res = run_delegate("EDIT_FILE please", worktree=True, cwd=repo, agy_bin=fake_agy_script)
    assert res["ok"] is True
    assert not (repo / "hello_wt.txt").exists()
    contract = res["contract"]
    assert "hello_wt.txt" in contract["files_touched"]
    assert contract["requires_human_approval"] is True
    patch_path = Path(contract["patch_path"])
    assert patch_path.is_file()

    # Check and apply approved patch
    chk = apply_approved_patch(repo, patch_path, check_only=True)
    assert chk["ok"] is True
    app = apply_approved_patch(repo, patch_path, check_only=False)
    assert app["ok"] is True
    assert (repo / "hello_wt.txt").read_text(encoding="utf-8").strip() == "created by fake agy -p in worktree"


def test_pipeline_multi_step_stream_and_fail_loud(tmp_path: Path, fake_agy_script: list[str]) -> None:
    repo = tmp_path / "pipe_repo"
    _init_git_repo(repo)

    spec = tmp_path / "pipe.toml"
    spec.write_text(
        'name = "demo-v4"\n\n'
        "[[steps]]\n"
        'name = "research"\n'
        'prompt = "analyze"\n'
        'model = "gemini-4-hydrogen"\n'
        "reuse_session = true\n\n"
        "[[steps]]\n"
        'name = "followup"\n'
        'prompt = "refine {{research}}"\n'
        'model = "gemini-4-hydrogen"\n'
        "reuse_session = true\n\n"
        "[[steps]]\n"
        'name = "implement"\n'
        'prompt = "EDIT_FILE based on {{prev}}"\n'
        'model = "gemini-4-neon"\n'
        "worktree = true\n",
        encoding="utf-8",
    )

    dry = run_pipeline(spec, cwd=repo, dry_run=True, agy_bin=fake_agy_script)
    assert dry["ok"] is True and len(dry["steps"]) == 3

    res = run_pipeline(spec, cwd=repo, agy_bin=fake_agy_script)
    assert res["ok"] is True
    assert len(res["steps"]) == 3
    assert res["steps"][0]["backend"] == "agy-p-stream"
    assert res["steps"][1]["backend"] == "agy-p-stream"
    assert "turn-1:analyze" in res["steps"][1]["response"]
    assert res["steps"][2]["worktree"] is True
    assert not (repo / "hello_wt.txt").exists()

    # Fail-loud test
    bad_spec = tmp_path / "bad.toml"
    bad_spec.write_text('name = "fail"\n[[steps]]\nname = "boom"\nprompt = "FAIL_ME"\n', encoding="utf-8")
    bad_res = run_pipeline(bad_spec, cwd=repo, agy_bin=fake_agy_script)
    assert bad_res["ok"] is False and bad_res["failed_step"] == "boom"


def test_export_skill_cli_and_targets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for target in ("claude-code", "codex", "generic"):
        txt = render_harness_skill(target)
        assert "Clause 6" in txt and "ogy run -p" in txt and "ogy delegate" in txt

    out_file = tmp_path / "SKILL.md"
    assert ogy_main(["export-skill", "claude-code", "--out", str(out_file)]) == 0
    assert out_file.is_file() and "Claude Code" in out_file.read_text(encoding="utf-8")
    capsys.readouterr()
    assert ogy_main(["delegate", "ping", "--dry-run"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True


@pytest.mark.asyncio
async def test_tui_delegation_modal_v4_backends_and_patch_modal(tmp_path: Path) -> None:
    from textual.app import App, ComposeResult

    results: list[dict | None] = []

    class _HostApp(App[None]):
        def compose(self) -> ComposeResult:
            yield from ()

    app = _HostApp()
    async with app.run_test(size=(120, 36)) as pilot:
        app.push_screen(DelegationModal("Check auth", lang="en"), callback=results.append)
        await pilot.pause()
        sel = app.screen.query_one("#delegate-backend", Select)
        assert sel.value == "agy-p"
        sel.value = "agy-p-worktree"
        await pilot.pause()
        await pilot.click("#delegate-run-btn")
        await pilot.pause()
        assert results and results[0]["backend"] == "agy-p-worktree" and results[0]["mode"] == "run_parallel"

        # Test DiffPreviewModal with worktree patch buttons
        repo = tmp_path / "wt_ui"
        _init_git_repo(repo)
        patch_file = tmp_path / "demo.patch"
        patch_file.write_text("", encoding="utf-8")
        patch_res: list[dict | None] = []
        app.push_screen(
            DiffPreviewModal(
                "Patch Review",
                "diff --git",
                lang="en",
                patch_path=str(patch_file),
                repo_root=str(repo),
                summary="Fixed bug",
            ),
            callback=patch_res.append,
        )
        await pilot.pause()
        await pilot.click("#diff-insert-summary-btn")
        await pilot.pause()
        assert patch_res and patch_res[0]["action"] == "insert_summary" and patch_res[0]["summary"] == "Fixed bug"


def test_parse_timeout_seconds_units_and_errors() -> None:
    from ogy_cli.orchestrate import parse_timeout_seconds

    assert parse_timeout_seconds("45s") == 45.0
    assert parse_timeout_seconds("5m") == 300.0
    assert parse_timeout_seconds("1h") == 3600.0
    assert parse_timeout_seconds("120") == 120.0
    assert parse_timeout_seconds(None, default=90.0) == 90.0
    with pytest.raises(ValueError, match="Invalid timeout"):
        parse_timeout_seconds("forever")


def test_load_pipeline_spec_validation_errors(tmp_path: Path) -> None:
    from ogy_cli.orchestrate import load_pipeline_spec

    with pytest.raises(FileNotFoundError):
        load_pipeline_spec(tmp_path / "missing.toml")

    empty_steps = tmp_path / "empty.toml"
    empty_steps.write_text('name = "empty"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="at least one"):
        load_pipeline_spec(empty_steps)

    no_prompt = tmp_path / "no_prompt.toml"
    no_prompt.write_text('[[steps]]\nname = "s1"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="prompt"):
        load_pipeline_spec(no_prompt)


def test_pipeline_json_schema_and_stream_model_switch(tmp_path: Path, fake_agy_script: list[str]) -> None:
    repo = tmp_path / "pipe_switch"
    _init_git_repo(repo)
    spec = tmp_path / "switch.toml"
    spec.write_text(
        'name = "switch-models"\n\n'
        "[[steps]]\n"
        'name = "s1"\n'
        'prompt = "step one"\n'
        'model = "gemini-4-hydrogen"\n'
        "reuse_session = true\n\n"
        "[[steps]]\n"
        'name = "s2"\n'
        'prompt = "step two {{s1}}"\n'
        'model = "gemini-4-neon"\n'
        "reuse_session = true\n\n"
        "[[steps]]\n"
        'name = "s3"\n'
        'prompt = "verify {{prev}}"\n'
        'model = "gemini-4-hydrogen"\n'
        'json_schema = \'{"type":"object","properties":{"ok":{"type":"boolean"}}}\'\n',
        encoding="utf-8",
    )
    res = run_pipeline(spec, cwd=repo, agy_bin=fake_agy_script)
    assert res["ok"] is True
    assert len(res["steps"]) == 3
    assert res["steps"][0]["backend"] == "agy-p-stream"
    assert res["steps"][1]["backend"] == "agy-p-stream"
    assert res["steps"][2]["structured_output"]["ok"] is True


def test_pipeline_cli_dry_run_and_invalid_export_skill(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = tmp_path / "cli_pipe.toml"
    spec.write_text('name = "cli-demo"\n[[steps]]\nname = "a"\nprompt = "hello"\n', encoding="utf-8")
    assert ogy_main(["pipeline", str(spec), "--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["dry_run"] is True and payload["pipeline"] == "cli-demo"

    with pytest.raises(ValueError, match="Unsupported harness target"):
        render_harness_skill("unknown-harness")


@pytest.mark.asyncio
async def test_tui_diff_preview_modal_check_and_apply_real_patch(
    tmp_path: Path, fake_agy_script: list[str]
) -> None:
    from textual.app import App
    from textual.widgets import Static

    repo = tmp_path / "real_patch_repo"
    _init_git_repo(repo)
    res = run_delegate("EDIT_FILE patch test", worktree=True, cwd=repo, agy_bin=fake_agy_script)
    patch_path = res["contract"]["patch_path"]
    assert not (repo / "hello_wt.txt").exists()

    outcomes: list[dict | None] = []

    class _HostApp(App[None]):
        def compose(self):
            yield from ()

    app = _HostApp()
    async with app.run_test(size=(120, 36)) as pilot:
        app.push_screen(
            DiffPreviewModal(
                "Real Patch",
                "diff",
                lang="en",
                patch_path=patch_path,
                repo_root=str(repo),
                summary="Added hello_wt.txt",
            ),
            callback=outcomes.append,
        )
        await pilot.pause()
        await pilot.click("#diff-check-patch-btn")
        await pilot.pause()
        status_lbl = app.screen.query_one("#diff-patch-status", Static)
        assert "OK" in str(status_lbl.render())
        await pilot.click("#diff-apply-patch-btn")
        await pilot.pause()
        assert outcomes and outcomes[0]["action"] == "applied"
        assert (repo / "hello_wt.txt").is_file()


@pytest.mark.asyncio
async def test_tui_delegation_modal_insert_instruction_and_escape_cancel() -> None:
    from textual.app import App
    from textual.widgets import Input

    results: list[dict | None] = []

    class _HostApp(App[None]):
        def compose(self):
            yield from ()

    app = _HostApp()
    async with app.run_test(size=(120, 36)) as pilot:
        app.push_screen(DelegationModal("Audit cache", lang="en", default_backend="api"), callback=results.append)
        await pilot.pause()
        app.screen.query_one("#delegate-scope", Input).value = "ogy_core/, ogy_cli/"
        await pilot.click("#delegate-insert-btn")
        await pilot.pause()
        assert results and results[0]["mode"] == "insert_instruction"
        assert results[0]["backend"] == "api"
        assert results[0]["scope_paths"] == ["ogy_core/", "ogy_cli/"]

        cancelled: list[dict | None] = []
        app.push_screen(DelegationModal("Cancel me", lang="fr"), callback=cancelled.append)
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert cancelled == [None]
