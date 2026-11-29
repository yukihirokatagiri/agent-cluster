"""Run a configured Ollama model on the local GPU."""

import argparse
import json
import logging
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from pydantic import UUID4, Field

from agentcluster.client import ClientConfig
from agentcluster.protocol.v1 import InferenceClaim, InferenceRequest, JobResult


class InferenceConfig(ClientConfig):
    node_id: UUID4
    model: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    runtime_model: str = Field(pattern=r"^[a-zA-Z0-9_.-]+:[a-zA-Z0-9_.-]+$")
    port: int = Field(default=11434, ge=1024, le=65535)


def generate(engine: httpx.Client, model: str, request: InferenceRequest) -> str:
    response = (
        engine.post(
            "/api/generate",
            json={
                "model": model,
                "prompt": request.prompt,
                "stream": False,
                "keep_alive": "1m",
                "options": {"num_predict": request.max_tokens, "num_ctx": 4096},
            },
        )
        .raise_for_status()
        .json()
    )
    generated = response.get("response")
    if (
        response.get("done") is not True
        or response.get("model") != model
        or not isinstance(generated, str)
    ):
        raise ValueError("unexpected inference result")
    models = engine.get("/api/ps", timeout=5).raise_for_status().json()["models"]
    vram = next(
        (entry.get("size_vram") for entry in models if entry.get("name") == model), None
    )
    if type(vram) is not int or vram <= 0:
        raise ValueError("GPU usage was not confirmed")
    return json.dumps(
        {"text": generated[:10000], "vram_bytes": vram}, ensure_ascii=False
    )


def run_once(
    client: httpx.Client, engine: httpx.Client, config: InferenceConfig
) -> None:
    base = f"/v1/nodes/{config.node_id}/inference/{config.model}"
    response = client.post(base + "/claim").raise_for_status()
    if response.content == b"null":
        return
    claim = InferenceClaim.model_validate_json(response.content)
    request = claim.request
    output = None
    try:
        if request.model != config.model:
            raise ValueError("model alias does not match this worker")
        output = generate(engine, config.runtime_model, request)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logging.warning("Local inference failed (%s)", type(exc).__name__)
    result = JobResult(protocol_version="1", attempt=claim.attempt, output=output)
    client.post(
        f"{base}/{claim.id}/result", content=result.model_dump_json()
    ).raise_for_status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("worker")
    submit = commands.add_parser("submit")
    submit.add_argument("model")
    submit.add_argument("prompt_file", type=Path)
    submit.add_argument("--max-tokens", type=int, default=96)
    commands.add_parser("status").add_argument("id", type=UUID)
    args = parser.parse_args()
    try:
        data = args.config.read_bytes()
        if args.mode == "worker":
            config = InferenceConfig.model_validate_json(data)
            with (
                config.connect() as client,
                httpx.Client(
                    base_url=f"http://127.0.0.1:{config.port}",
                    timeout=75,
                    trust_env=False,
                ) as engine,
            ):
                while True:
                    try:
                        run_once(client, engine, config)
                    except httpx.HTTPError as exc:
                        logging.warning(
                            "Inference API request failed (%s)", type(exc).__name__
                        )
                    time.sleep(5)
        else:
            with ClientConfig.model_validate_json(data).connect() as client:
                if args.mode == "submit":
                    with args.prompt_file.open("r", encoding="utf-8") as file:
                        prompt = file.read(4097)
                    request = InferenceRequest(
                        protocol_version="1",
                        model=args.model,
                        prompt=prompt,
                        max_tokens=args.max_tokens,
                    )
                    job_id = uuid4()
                    print(job_id, flush=True)
                    client.put(
                        f"/v1/inference/{job_id}", content=request.model_dump_json()
                    ).raise_for_status()
                else:
                    print(
                        client.get(f"/v1/inference/{args.id}").raise_for_status().text
                    )
    except (OSError, ValueError, httpx.HTTPError) as exc:
        parser.exit(1, f"Inference operation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
