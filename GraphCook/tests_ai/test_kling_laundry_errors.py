"""Exercise the saved Kling operator without media processing or API calls."""

import ast
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import quote

import pytest
import requests


DOCUMENT = (
    Path(__file__).resolve().parents[2]
    / "examples"
    / "staged_kling_laundry_v7.cook.json"
)


def response(status: int, body: dict[str, Any]) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode("utf-8")
    return result


@pytest.fixture
def operator(monkeypatch: pytest.MonkeyPatch) -> Any:
    script = json.loads(DOCUMENT.read_text(encoding="utf-8"))["init"]
    parsed = ast.parse(script)
    classes = [
        node for node in parsed.body
        if isinstance(node, ast.ClassDef)
        and node.name in {"_KlingAPIError", "KlingOmni3API"}
    ]
    assert len(classes) == 2
    module = ast.parse("from __future__ import annotations\n")
    module.body.extend(classes)
    namespace: dict[str, Any] = {
        "__name__": "_kling_test_script",
        "BaseOperator": object,
        "Inlet": Mock(return_value=None),
        "Path": Path,
        "requests": requests,
        "json": json,
        "os": os,
        "tempfile": tempfile,
        "time": time,
        "uuid": uuid,
        "quote": quote,
    }
    exec(compile(module, str(DOCUMENT), "exec"), namespace)
    operator_class = namespace["KlingOmni3API"]
    instance = operator_class.__new__(operator_class)
    instance._image_list = Mock(return_value=[])
    instance._write_source = Mock()
    instance._upload = Mock(return_value="https://example.invalid/source.mp4")

    monkeypatch.setenv("KLING_API_KEY", "test-key")
    monkeypatch.setattr(
        requests, "post", Mock(side_effect=AssertionError("Unexpected POST")),
    )
    monkeypatch.setattr(
        requests, "get", Mock(side_effect=AssertionError("Unexpected GET")),
    )
    return instance


def generate(operator: Any, output_path: Path) -> bool:
    return operator._generate(
        output_path=output_path,
        base=Mock(),
        refs=Mock(),
        prompt="test",
        first=1,
        last=100,
    )


def test_error_preserves_server_message_and_request_id(operator: Any) -> None:
    rejected = response(429, {
        "code": 1102,
        "message": "Resource pack exhausted",
        "request_id": "request-123",
    })

    with pytest.raises(RuntimeError, match="Resource pack exhausted") as caught:
        operator._response_data(rejected)

    error = caught.value
    assert type(error).__name__ == "_KlingAPIError"
    assert getattr(error, "http_status") == 429
    assert getattr(error, "code") == 1102
    assert "request-123" in str(error)


def test_successful_response_returns_task_data(operator: Any) -> None:
    data = {"task_id": "task-123"}
    assert operator._response_data(response(200, {"code": 0, "data": data})) == data


def test_invalid_json_preserves_original_exception(operator: Any) -> None:
    invalid = response(502, {})
    invalid._content = b"not JSON"

    with pytest.raises(RuntimeError, match="invalid JSON") as caught:
        operator._response_data(invalid)

    assert isinstance(caught.value.__cause__, ValueError)


def test_quota_rejection_clears_reservation(
    operator: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = Mock(return_value=response(429, {
        "code": 1102,
        "message": "Resource pack exhausted",
    }))
    monkeypatch.setattr(requests, "post", post)
    output_path = tmp_path / "generated.mp4"

    with pytest.raises(RuntimeError, match="Local reservation cleared") as caught:
        generate(operator, output_path)

    assert not output_path.with_suffix(".kling-task").exists()
    assert "Resource pack exhausted" in str(caught.value)
    assert type(caught.value.__cause__).__name__ == "_KlingAPIError"
    post.assert_called_once()


@pytest.mark.parametrize("outcome", [
    requests.Timeout("Submission timed out"),
    response(500, {"code": 5000, "message": "Internal error"}),
    response(200, {"code": 0, "data": {}}),
])
def test_uncertain_submission_retains_reservation(
    operator: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: requests.Response | Exception,
) -> None:
    post = (
        Mock(side_effect=outcome)
        if isinstance(outcome, Exception)
        else Mock(return_value=outcome)
    )
    monkeypatch.setattr(requests, "post", post)
    output_path = tmp_path / "generated.mp4"

    with pytest.raises(RuntimeError, match="Reservation retained"):
        generate(operator, output_path)

    job = json.loads(output_path.with_suffix(".kling-task").read_text())
    assert job["task_id"] is None
    assert uuid.UUID(hex=job["external_id"]).hex == job["external_id"]
    post.assert_called_once()


def test_polling_error_keeps_an_accepted_task(
    operator: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(requests, "post", Mock(return_value=response(200, {
        "code": 0,
        "data": {"task_id": "accepted-task"},
    })))
    monkeypatch.setattr(requests, "get", Mock(return_value=response(429, {
        "code": 1102,
        "message": "Resource pack exhausted",
    })))
    output_path = tmp_path / "generated.mp4"

    with pytest.raises(RuntimeError, match="Resource pack exhausted"):
        generate(operator, output_path)

    job = json.loads(output_path.with_suffix(".kling-task").read_text())
    assert job["task_id"] == "accepted-task"
