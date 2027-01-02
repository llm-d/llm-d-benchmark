"""Regression tests for the paired HTTP Responses smoke profiles."""

import json
import runpy
from pathlib import Path

import pytest
import yaml

from llmdbenchmark.utilities.profile_renderer import render_profile_file

ROOT = Path(__file__).resolve().parents[1] / "experimental/multi-turn/responses"
check_pair = runpy.run_path(str(ROOT / "check_pair.py"))["check_pair"]


def test_render_only_changes_stateful(tmp_path):
    profiles = []
    for state in ("stateless", "stateful"):
        name = f"responses_{state}_smoke.yaml.in"
        dest = tmp_path / name.removesuffix(".in")
        render_profile_file(
            ROOT / "profiles" / name,
            dest,
            {
                "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL": "http://localhost:8000",
                "LLMDBENCH_DEPLOY_CURRENT_MODEL": "fixture",
                "LLMDBENCH_DEPLOY_CURRENT_TOKENIZER": "fixture-tok",
            },
        )
        text = dest.read_text()
        assert "REPLACE_ENV_" not in text
        profile = yaml.safe_load(text)
        assert profile["api"]["responses"].pop("stateful") is (state == "stateful")
        assert profile["api"]["session_id_header_key"] == "x-session-id"
        assert profile["api"]["type"] == "responses" and profile["api"]["streaming"]
        assert profile["load"]["stages"] == [
            {"num_requests": 8, "concurrency_level": 1}
        ]
        assert profile["data"]["shared_prefix"]["enable_multi_turn_chat"]
        profiles.append(profile)
    assert profiles[0] == profiles[1]


def sample(directory, stored, fault=None):
    directory.mkdir()
    rows = []
    history = []
    for turn in range(1, 9):
        user = {"role": "user", "content": f"question {turn}"}
        body = {
            "model": "m",
            "stream": True,
            "store": stored,
            "input": [user] if stored else history + [user],
        }
        if turn > 1 and stored:
            body["previous_response_id"] = f"r{turn - 1}"
        answer = f"answer {turn}"
        item = dict(
            type="message",
            role="assistant",
            status="completed",
            id=f"msg{turn}",
            content=[dict(type="output_text", text=answer)],
        )
        usage = dict(input_tokens=turn * 2, output_tokens=2)
        final = dict(id=f"r{turn}", status="completed", usage=usage, output=[item])
        events = [
            dict(type="response.created", response={"id": final["id"]}),
            dict(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                item_id=item["id"],
                delta=answer,
            ),
            dict(type="response.completed", response=final),
        ]
        if turn == 5 and fault:
            fault(body, events)
        rows.append(
            dict(
                error=None,
                request=json.dumps(body),
                response="".join("data: " + json.dumps(e) + "\n\n" for e in events),
                info=dict(
                    request_metrics={"text": {"input_tokens": turn * 2}},
                    extra_info=dict(
                        user_session="fixture", chat_round=turn, output_text=answer
                    ),
                    response_metrics=dict(
                        server_usage=usage, finish_reason="completed"
                    ),
                ),
            )
        )
        history.extend([user, dict(role="assistant", content=answer)])

    def dump(name, value):
        (directory / (name + ".json")).write_text(json.dumps(value))

    dump("per_request_lifecycle_metrics", rows)
    dump(
        "stage_0_lifecycle_metrics",
        dict(load_summary={"count": 8}, successes={"count": 8}, failures={"count": 0}),
    )
    valid = {"errors": [], "warnings": []}
    dump(
        "validation",
        {
            "global": valid,
            "reports": {
                k: valid
                for k in (
                    "summary_lifecycle_metrics.json",
                    "stage_0_lifecycle_metrics.json",
                    "per_request_lifecycle_metrics.json",
                )
            },
        },
    )


def test_matching_pair(tmp_path):
    sample(tmp_path / "a", False)
    sample(tmp_path / "b", True)
    assert len(check_pair(tmp_path / "a", tmp_path / "b")[-1]["history"]) == 15


@pytest.mark.parametrize(
    "fault,reason",
    [
        (lambda body, e: body.pop("previous_response_id"), "broken parent"),
        (lambda body, e: body.update(previous_response_id="r2"), "broken parent"),
        (
            lambda body, e: e[-1].update(type="response.incomplete"),
            "invalid stream terminal",
        ),
        (lambda body, e: e.pop(), "invalid stream terminal"),
        (
            lambda body, e: e[-1]["response"].update(status="failed"),
            "identity or status",
        ),
        (lambda body, e: e[1].update(item_id="wrong"), "delta identity"),
        (lambda body, e: e[1].update(delta="answer 4"), "delta differs"),
        (
            lambda body, e: body["input"][0].update(content="question 6"),
            "conversation or usage differ",
        ),
    ],
)
def test_detect_drift_with_successful_requests(tmp_path, fault, reason):
    sample(tmp_path / "a", False)
    sample(tmp_path / "b", True, fault)
    with pytest.raises(ValueError, match=reason):
        check_pair(tmp_path / "a", tmp_path / "b")


def test_usage_must_match_the_count_used_for_throughput(tmp_path):
    sample(tmp_path / "a", False)
    sample(tmp_path / "b", True)
    f = tmp_path / "b/per_request_lifecycle_metrics.json"
    rows = json.loads(f.read_text())
    rows[1]["info"]["request_metrics"]["text"]["input_tokens"] = 1
    f.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="reported input count"):
        check_pair(tmp_path / "a", tmp_path / "b")


def test_missing_validation_is_not_a_clean_run(tmp_path):
    sample(tmp_path / "a", False)
    sample(tmp_path / "b", True)
    f = tmp_path / "b/validation.json"
    validation = json.loads(f.read_text())
    validation["reports"].pop("stage_0_lifecycle_metrics.json")
    f.write_text(json.dumps(validation))
    with pytest.raises(ValueError, match="missing lifecycle validation"):
        check_pair(tmp_path / "a", tmp_path / "b")
