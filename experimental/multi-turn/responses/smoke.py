"""Run both experimental HTTP profiles with a real client, gateway and CPU fixture.
Invoke in the pinned inference-perf environment from the benchmark checkout.
"""

import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tokenizers import Tokenizer, models, pre_tokenizers
from transformers import PreTrainedTokenizerFast

from check_pair import check_pair, message

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from llmdbenchmark.utilities.profile_renderer import render_profile_file  # noqa: E402


def tokenizer(path):
    # No weights or network access. Each synthetic word occupies one token.
    words = ["[UNK]"] + [f"w{i}" for i in range(1024)]
    tok = Tokenizer(
        models.WordLevel({w: i for i, w in enumerate(words)}, unk_token="[UNK]")
    )
    tok.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    PreTrainedTokenizerFast(tokenizer_object=tok, unk_token="[UNK]").save_pretrained(
        path
    )


class Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(
            b'{"object":"list","data":[{"id":"fixture","object":"model"}]}'
        )

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if (
            self.path != "/v1/responses"
            or body.get("previous_response_id")
            or body.get("store")
        ):
            self.send_error(400)
            return
        history = [message(x) for x in body["input"]]
        self.server.histories.append(history)
        n = len(self.server.histories)
        count = sum(len(text.split()) for _, text in history)
        item = dict(type="message", role="assistant", id=f"msg_{n}", status="completed")
        text = f"w{len(history)}"
        done = dict(item, content=[dict(type="output_text", text=text, annotations=[])])
        info = dict(
            id=f"resp_{n}",
            object="response",
            created_at=int(time.time()),
            model="fixture",
            usage=dict(input_tokens=count, output_tokens=1, total_tokens=count + 1),
        )
        frames = [
            dict(
                type="response.created",
                response=dict(info, status="in_progress", output=[]),
            ),
            dict(
                type="response.output_item.added",
                output_index=0,
                item=dict(item, status="in_progress", content=[]),
            ),
            dict(
                type="response.output_text.delta",
                output_index=0,
                content_index=0,
                item_id=item["id"],
                delta=text,
            ),
            dict(type="response.output_item.done", output_index=0, item=done),
            dict(
                type="response.completed",
                response=dict(info, status="completed", output=[done]),
            ),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for index, event in enumerate(frames):
            self.wfile.write(
                (
                    "data: " + json.dumps(event | {"sequence_number": index}) + "\n\n"
                ).encode()
            )
        self.wfile.write(b"data: [DONE]\n\n")


@contextlib.contextmanager
def start(work):
    with ThreadingHTTPServer(("127.0.0.1", 0), Backend) as model:
        model.histories = []
        threading.Thread(target=model.serve_forever, daemon=True).start()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        with subprocess.Popen(
            [
                "agentic-server",
                "--gateway-host",
                "127.0.0.1",
                "--gateway-port",
                str(port),
                "--llm-api-base",
                f"http://127.0.0.1:{model.server_port}",
            ],
            cwd=work,
            env=dict(os.environ, DATABASE_URL=f"sqlite://{work}/history.db"),
        ) as service:
            try:
                for _ in range(100):
                    if service.poll() is not None:
                        raise RuntimeError("gateway exited during startup")
                    try:
                        with urllib.request.urlopen(url + "/health", timeout=1):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise TimeoutError("gateway health check")
                yield url, model.histories
            finally:
                service.terminate()
                model.shutdown()


def run(work, endpoint, histories):
    values = {
        "LLMDBENCH_DEPLOY_CURRENT_MODEL": "fixture",
        "LLMDBENCH_DEPLOY_CURRENT_TOKENIZER": str(work / "tokens"),
        "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL": endpoint,
    }
    for mode in ("stateless", "stateful"):
        file = f"responses_{mode}_smoke.yaml"
        render_profile_file(
            HERE / "profiles" / (file + ".in"),
            work / "profiles/inference-perf" / file,
            values,
        )
        env = dict(
            os.environ,
            **values,
            LLMDBENCH_RUN_WORKSPACE_DIR=str(work),
            LLMDBENCH_RUN_EXPERIMENT_HARNESS_WORKLOAD_NAME=file,
            LLMDBENCH_RUN_EXPERIMENT_RESULTS_DIR=str(work / mode),
            HF_HUB_OFFLINE="1",
            TOKENIZERS_PARALLELISM="false",
        )
        result = subprocess.run(
            [
                "bash",
                str(ROOT / "workload/harnesses/inference-perf-llm-d-benchmark.sh"),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=240,
            text=True,
        )
        # Wait for both stream consumers to close before removing the workspace.
        if result.returncode:
            print(result.stdout[-3000:], file=sys.stderr)
            result.check_returncode()
    turns = check_pair(work / "stateless", work / "stateful")
    for i, (seen, turn) in enumerate(zip(histories, turns * 2, strict=True)):
        if (
            seen != turn["history"]
            or turn["text"] != f"w{len(seen)}"
            or turn["input_tokens"] != sum(len(text.split()) for _, text in seen)
            or turn["output_tokens"] != 1
        ):
            raise ValueError(f"backend history differs on request {i + 1}")
    print("Validated 16 client turns and 16 model-visible histories")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        tokenizer(work / "tokens")
        with start(work) as (url, histories):
            run(work, url, histories)
