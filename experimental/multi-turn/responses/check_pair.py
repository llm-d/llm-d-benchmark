"""Check a serial pair of eight-turn, deterministic, text-only Responses smoke reports."""

import argparse
import json
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def message(item):
    text = item["content"]
    if isinstance(text, list):
        require(
            all(part["type"] in ("input_text", "output_text", "text") for part in text),
            "not text",
        )
        text = "".join(part["text"] for part in text)
    require(isinstance(text, str) and text, "empty message")
    return item["role"], text


def completion(stream):
    events = []
    done = False
    for line in stream.splitlines():
        if line.startswith("data:"):
            require(not done, "data after DONE")
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
            else:
                events.append(json.loads(payload))
    types = [e["type"] for e in events]
    require(
        types
        and types[0] == "response.created"
        and types[-1] == "response.completed"
        and types.count("response.created") == types.count("response.completed") == 1
        and not set(types).intersection(
            {"response.failed", "response.incomplete", "error"}
        ),
        "invalid stream terminal",
    )
    final = events[-1]["response"]
    require(
        final["status"] == "completed"
        and not final.get("error")
        and final["id"]
        and final["id"] == events[0]["response"]["id"],
        "response identity or status",
    )
    require(len(final["output"]) == 1, "expected a single answer")
    item = final["output"][0]
    require(
        item["type"] == "message"
        and item["role"] == "assistant"
        and item["status"] == "completed",
        "answer status",
    )
    chunks = [e for e in events if e["type"] == "response.output_text.delta"]
    require(
        chunks
        and all(
            e["item_id"] == item["id"] and e["output_index"] == e["content_index"] == 0
            for e in chunks
        ),
        "delta identity",
    )
    text = "".join(e["delta"] for e in chunks)
    require(text == message(item)[1], "delta differs from final answer")
    return final, text


def read_turns(folder, stored):
    rows = json.loads((folder / "per_request_lifecycle_metrics.json").read_text())
    stage = json.loads((folder / "stage_0_lifecycle_metrics.json").read_text())
    require(
        stage["load_summary"]["count"] == len(rows) == stage["successes"]["count"] == 8
        and stage["failures"]["count"] == 0,
        "eight successes required",
    )
    result = []
    previous = None
    history = []
    ids = set()
    for turn, row in enumerate(rows, 1):
        require(row["error"] is None, "client error")
        extra = row["info"]["extra_info"]
        require(
            extra["user_session"] == rows[0]["info"]["extra_info"]["user_session"]
            and extra["chat_round"] == turn,
            "session order",
        )
        body = json.loads(row["request"])
        require(body.pop("store") is stored and body["stream"] is True, "wrong mode")
        require(
            body.pop("previous_response_id", None) == previous, "broken parent chain"
        )
        sent = [message(m) for m in body.pop("input")]
        require(
            sent and sent[-1][0] == "user" and sent[:-1] == ([] if stored else history),
            "history reset or drift",
        )
        history.append(sent[-1])
        doc, text = completion(row["response"])
        require(
            doc["id"] not in ids and text == extra["output_text"],
            "duplicate response or client text drift",
        )
        ids.add(doc["id"])
        previous = doc["id"] if stored else None
        usage = doc["usage"]
        metrics = row["info"]["response_metrics"]
        require(
            row["info"]["request_metrics"]["text"]["input_tokens"]
            == usage["input_tokens"],
            "reported input count",
        )
        require(
            metrics["finish_reason"] == "completed"
            and all(
                usage[k] == metrics["server_usage"][k] > 0
                for k in ("input_tokens", "output_tokens")
            ),
            "server token accounting",
        )
        result.append(
            dict(
                options=body,
                history=history.copy(),
                text=text,
                input_tokens=usage["input_tokens"],
                output_tokens=usage["output_tokens"],
            )
        )
        history.append(("assistant", text))
    return result


def check_pair(stateless, stateful):
    left = read_turns(stateless, False)
    right = read_turns(stateful, True)
    for i, (a, b) in enumerate(zip(left, right, strict=True), 1):
        require(a == b, f"options, conversation or usage differ at turn {i}")
    for folder in (stateless, stateful):
        v = json.loads((folder / "validation.json").read_text())
        expected = {
            "summary_lifecycle_metrics.json",
            "stage_0_lifecycle_metrics.json",
            "per_request_lifecycle_metrics.json",
        }
        require(expected.issubset(v["reports"]), "missing lifecycle validation")
        require(
            all(
                not r["errors"] and not r["warnings"]
                for r in [v["global"], *v["reports"].values()]
            ),
            "unresolved validation report",
        )
    return left


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stateless", type=Path)
    parser.add_argument("stateful", type=Path)
    args = parser.parse_args()
    try:
        check_pair(args.stateless, args.stateful)
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
    ) as exc:
        parser.exit(1, f"Incomparable pair: {exc}\n")
    print("All eight client turns matched")
