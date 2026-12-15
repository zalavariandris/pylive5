"""CLI operator tests; no remote generation or real uploads."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from graphcook.engine.staged_observable_engine4 import NodeId, _execute_script
from graphcook.operators import kling_omni_cli as cli


@pytest.fixture
def operator(monkeypatch: pytest.MonkeyPatch) -> cli.KlingOmniCLIOperator:
    instance = cli.KlingOmniCLIOperator(Mock(), NodeId("kling"))
    monkeypatch.setattr(instance, "_cli_command", Mock(return_value=["node", "kling.js"]))
    monkeypatch.setattr(instance, "_check_model", Mock())
    monkeypatch.setattr(instance, "_write_source", Mock())
    monkeypatch.setattr(instance, "_download_video", Mock())
    monkeypatch.setattr(instance, "POLL_INTERVAL", 0)
    monkeypatch.setattr(cli.subprocess, "run", Mock(side_effect=AssertionError("Unexpected process")))
    monkeypatch.setattr(cli.requests, "get", Mock(side_effect=AssertionError("Unexpected network call")))
    return instance


def generation(
    operator: cli.KlingOmniCLIOperator, path: Path, prompt: str = "Laundry",
) -> list[str]:
    image = np.zeros((2, 2, 4), dtype=np.float32)
    return list(operator._generate(
        base=Mock(), refs=lambda frame: image, prompt=prompt,
        output_path=path, first=1, last=90,
    ))


def test_script_subclass_is_discovered() -> None:
    exports = _execute_script('''
from graphcook.operators.kling_omni_cli import KlingOmniCLIOperator
class KlingOmniCLI(KlingOmniCLIOperator):
    pass
''', name="_test_cli_registration")
    assert set(exports) == {"KlingOmniCLI"}
    signature = exports["KlingOmniCLI"].signature()
    assert signature.inlets["last"].default == 90
    assert set(signature.actions) == {"generate", "check_cli", "clear_generated"}


def test_windows_npm_shim_runs_node_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shim = tmp_path / "kling.cmd"
    shim.write_text('node "%dp0%\\node_modules\\@klingai\\cli-global\\dist\\cli.js" %*')
    package = tmp_path / "node_modules" / "@klingai" / "cli-global"
    entry = package / "dist" / "cli.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// mock entry")
    (package / "package.json").write_text(json.dumps({"bin": {"kling": "dist/cli.js"}}))
    monkeypatch.setattr(cli.shutil, "which", lambda name: str(shim) if name == "kling" else "node.exe")
    assert cli.KlingOmniCLIOperator._cli_command("kling") == ["node.exe", str(entry.resolve())]


def test_process_receives_literal_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = '--prompt=quotes " & echo injected | %PATH% $(test)'
    run = Mock(return_value=subprocess.CompletedProcess(
        [], 0, json.dumps({"ok": True, "body": {"generationId": "id"}}), "",
    ))
    monkeypatch.setattr(cli.subprocess, "run", run)
    result = cli.KlingOmniCLIOperator._run_cli(["node", "kling.js"], ["omni_ref_video", prompt])
    assert result == {"generationId": "id"}
    assert run.call_args.args[0] == ["node", "kling.js", "omni_ref_video", prompt, "--quiet"]
    assert run.call_args.kwargs["shell"] is False
    assert run.call_args.kwargs["stdin"] == subprocess.DEVNULL


def test_cli_error_retains_explanation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.subprocess, "run", Mock(return_value=subprocess.CompletedProcess(
        [], 1, json.dumps({"ok": False, "body": {"code": "TASK.PointNotEnough"}}), "Insufficient credits",
    )))
    with pytest.raises(cli._CLIError, match="Insufficient credits") as caught:
        cli.KlingOmniCLIOperator._run_cli(["kling"], ["omni_ref_video"])
    assert caught.value.rejected


@pytest.mark.parametrize("models", [
    [{"model": cli.DEFAULT_MODEL}],
    {"models": [{"model": cli.DEFAULT_MODEL}], "defaultModel": cli.DEFAULT_MODEL},
])
def test_model_is_checked_without_switching(
    models: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance = cli.KlingOmniCLIOperator(Mock(), NodeId("kling"))
    monkeypatch.setattr(instance, "_run_cli", Mock(return_value={
        "availableModels": {"omni_ref_video": models},
    }))
    instance._check_model(["kling"], cli.DEFAULT_MODEL)
    with pytest.raises(ValueError, match="not available"):
        instance._check_model(["kling"], "different-model")


def test_submission_polling_and_refresh(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(side_effect=[
        {"generationId": "task-1"},
        {"generationId": "task-1", "status": "RUNNING"},
        {"generationId": "task-1", "status": "COMPLETED", "works": [
            {"contentType": "video", "url": "https://example.invalid/video.mp4"},
        ]},
    ])
    monkeypatch.setattr(operator, "_run_cli", run)
    output = tmp_path / "video.mp4"
    messages = generation(operator, output, '--literal " & %PATH%')
    submit_args = run.call_args_list[0].args[1]
    assert '--prompt=--literal " & %PATH%' in submit_args
    assert "--poll=0" in submit_args
    assert "Kling: running" in messages
    assert not operator._job_path(output).exists()
    operator._download_video.assert_called_once_with("https://example.invalid/video.mp4", output)
    operator.session.set_attribute.assert_called_once_with(operator.node, "output_path", output)


@pytest.mark.parametrize("rejected", [True, False])
def test_rejection_vs_uncertain_submission(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, rejected: bool,
) -> None:
    monkeypatch.setattr(operator, "_run_cli", Mock(side_effect=cli._CLIError("failure", rejected=rejected)))
    output = tmp_path / "video.mp4"
    with pytest.raises(RuntimeError, match="cleared" if rejected else "retained"):
        generation(operator, output)
    assert operator._job_path(output).exists() is not rejected


def test_pending_submission_cannot_be_submitted_again(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "video.mp4"
    operator._write_job(operator._job_path(output), {"version": 1, "generation_id": None})
    run = Mock(side_effect=AssertionError("Must not submit again"))
    monkeypatch.setattr(operator, "_run_cli", run)
    with pytest.raises(RuntimeError, match="reconcile"):
        list(operator._resume(output_path=output))
    run.assert_not_called()


def test_resume_needs_no_upstream_inputs(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "video.mp4"
    operator._write_job(operator._job_path(output), {"version": 1, "generation_id": "existing"})
    run = Mock(return_value={"status": "completed", "works": [
        {"contentType": "video", "url": "https://example.invalid/video.mp4"},
    ]})
    monkeypatch.setattr(operator, "_run_cli", run)
    list(operator._resume(output_path=output))
    assert run.call_args.args[1] == ["query_tasks", "existing"]
    operator._write_source.assert_not_called()


def test_download_failure_keeps_task_for_resume(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "video.mp4"
    operator._write_job(operator._job_path(output), {"version": 1, "generation_id": "existing"})
    monkeypatch.setattr(operator, "_run_cli", Mock(return_value={"status": "completed", "works": [
        {"contentType": "video", "url": "https://example.invalid/video.mp4"},
    ]}))
    operator._download_video.side_effect = OSError("Download failed")
    with pytest.raises(OSError, match="Download failed"):
        list(operator._resume(output_path=output))
    assert operator._read_job(operator._job_path(output))["generation_id"] == "existing"


def test_short_video_is_rejected_before_submission(
    operator: cli.KlingOmniCLIOperator, tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="at least 90 frames"):
        list(operator._generate(base=Mock(), refs=Mock(), prompt="test",
                                output_path=tmp_path / "video.mp4", first=1, last=23))
    operator._check_model.assert_not_called()


def test_preview_uses_base_without_generating(operator: cli.KlingOmniCLIOperator, tmp_path: Path) -> None:
    image = np.zeros((2, 2, 4), dtype=np.float32)
    base = Mock(return_value=image)
    render = operator(base, "test", tmp_path / "missing.mp4", Mock())
    assert render(12) is image
    base.assert_called_once_with(12)
