#!/usr/bin/env python3
"""Proxy that translates Anthropic Messages API to OpenAI Chat Completions API.

Usage:
    python3 anthropic-proxy.py --port 18888 --target https://dashscope.aliyuncs.com/compatible-mode/v1 --api-key sk-xxx
"""

import json
import argparse
import logging
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse
import httpx

app = FastAPI()
target_base_url: str = ""
api_key: str = ""

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("anthropic-proxy")


def anthropic_to_openai(body: dict) -> dict:
    openai_body = {
        "model": body.get("model", ""),
        "messages": [],
        "stream": body.get("stream", False),
    }

    system = body.get("system")
    if system:
        if isinstance(system, str):
            openai_body["messages"].append({"role": "system", "content": system})
        elif isinstance(system, list):
            for block in system:
                if isinstance(block, dict) and block.get("type") == "text":
                    openai_body["messages"].append({"role": "system", "content": block["text"]})

    for msg in body.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if isinstance(content, str):
            openai_body["messages"].append({"role": role, "content": content})
        elif isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    t = block.get("type")
                    if t == "text":
                        parts.append(block["text"])
                    elif t == "tool_use":
                        parts.append(f'<tool_use name="{block.get("name","")}">{json.dumps(block.get("input",{}))}</tool_use>')
                    elif t == "tool_result":
                        tc = block.get("content", "")
                        if isinstance(tc, list):
                            tc = " ".join(p.get("text","") for p in tc if isinstance(p, dict) and p.get("type")=="text")
                        parts.append(f"<tool_result>{tc}</tool_result>")
                    elif t == "image":
                        parts.append("[Image]")
            openai_body["messages"].append({"role": role, "content": "\n".join(parts)})

    if "max_tokens" in body:
        openai_body["max_tokens"] = body["max_tokens"]
    if "temperature" in body:
        openai_body["temperature"] = body["temperature"]
    if "top_p" in body:
        openai_body["top_p"] = body["top_p"]
    if "stop_sequences" in body:
        openai_body["stop"] = body["stop_sequences"]
    if "top_k" in body:
        openai_body["top_k"] = body["top_k"]

    tools = body.get("tools")
    if tools:
        openai_tools = []
        for tool in tools:
            openai_tools.append({
                "type": "function",
                "function": {
                    "name": tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {}),
                }
            })
        if openai_tools:
            openai_body["tools"] = openai_tools

    tool_choice = body.get("tool_choice")
    if tool_choice:
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "any":
            openai_body["tool_choice"] = "required"
        elif isinstance(tool_choice, dict) and tool_choice.get("type") == "tool":
            openai_body["tool_choice"] = {"type": "function", "function": {"name": tool_choice.get("name", "")}}

    return openai_body


@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    model = body.get("model", "")
    is_stream = body.get("stream", False)
    logger.info(f"Request: model={model}, stream={is_stream}, msgs={len(body.get('messages',[]))}")

    openai_body = anthropic_to_openai(body)
    # Ensure model name uses DashScope format with provider prefix
    if "/" not in openai_body["model"]:
        pass  # model name is fine as-is from ANTHROPIC_MODEL

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    if is_stream:
        async def stream_response():
            async with httpx.AsyncClient(timeout=600.0) as client:
                async with client.stream(
                    "POST",
                    f"{target_base_url}/chat/completions",
                    json=openai_body,
                    headers=headers,
                ) as response:
                    if response.status_code != 200:
                        error_body = await response.aread()
                        logger.error(f"Upstream error: {response.status_code} {error_body}")
                        err = json.dumps({"error": f"Upstream {response.status_code}"})
                        yield f"event: error\ndata: {err}\n\n"
                        return

                    msg_start = json.dumps({
                        "type": "message_start",
                        "message": {
                            "id": "msg_001", "type": "message", "role": "assistant",
                            "model": model, "content": [],
                            "usage": {"input_tokens": 0, "output_tokens": 0}
                        }
                    })
                    yield f"event: message_start\ndata: {msg_start}\n\n"

                    block_started = False
                    block_type = "text"
                    stopped = False
                    current_tool_id = None

                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data_str = line[6:]
                        if data_str == "[DONE]":
                            if not stopped:
                                if block_started:
                                    bs = json.dumps({"type": "content_block_stop", "index": 0})
                                    yield f"event: content_block_stop\ndata: {bs}\n\n"
                                delta = json.dumps({
                                    "type": "message_delta",
                                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                    "usage": {"output_tokens": 0}
                                })
                                yield f"event: message_delta\ndata: {delta}\n\n"
                                msg_stop = json.dumps({"type": "message_stop"})
                                yield f"event: message_stop\ndata: {msg_stop}\n\n"
                                stopped = True
                            continue

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        choices = chunk.get("choices", [])
                        if not choices:
                            continue

                        choice = choices[0]
                        delta = choice.get("delta", {})
                        content = delta.get("content", "")
                        finish_reason = choice.get("finish_reason")

                        tool_calls = delta.get("tool_calls", [])
                        if tool_calls:
                            for tc in tool_calls:
                                tc_id = tc.get("id")
                                tc_func = tc.get("function", {})
                                tc_name = tc_func.get("name")
                                tc_args = tc_func.get("arguments", "")

                                if tc_id and tc_name and not block_started:
                                    bs = json.dumps({
                                        "type": "content_block_start",
                                        "index": 0,
                                        "content_block": {"type": "tool_use", "id": tc_id, "name": tc_name, "input": {}}
                                    })
                                    yield f"event: content_block_start\ndata: {bs}\n\n"
                                    block_started = True
                                    block_type = "tool_use"
                                    current_tool_id = tc_id

                                if tc_args:
                                    td = json.dumps({
                                        "type": "content_block_delta",
                                        "index": 0,
                                        "delta": {"type": "input_json_delta", "partial_json": tc_args}
                                    })
                                    yield f"event: content_block_delta\ndata: {td}\n\n"

                        if content:
                            if not block_started:
                                bs = json.dumps({
                                    "type": "content_block_start", "index": 0,
                                    "content_block": {"type": "text", "text": ""}
                                })
                                yield f"event: content_block_start\ndata: {bs}\n\n"
                                block_started = True
                                block_type = "text"

                            td = json.dumps({
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {"type": "text_delta", "text": content}
                            })
                            yield f"event: content_block_delta\ndata: {td}\n\n"

                        if finish_reason and not stopped:
                            stop_reason = "end_turn"
                            if finish_reason == "tool_calls":
                                stop_reason = "tool_use"
                            elif finish_reason == "length":
                                stop_reason = "max_tokens"

                            if block_started:
                                bs = json.dumps({"type": "content_block_stop", "index": 0})
                                yield f"event: content_block_stop\ndata: {bs}\n\n"

                            delta_evt = json.dumps({
                                "type": "message_delta",
                                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                "usage": {"output_tokens": 0}
                            })
                            yield f"event: message_delta\ndata: {delta_evt}\n\n"

                            msg_stop = json.dumps({"type": "message_stop"})
                            yield f"event: message_stop\ndata: {msg_stop}\n\n"
                            stopped = True

        return StreamingResponse(stream_response(), media_type="text/event-stream")

    else:
        async with httpx.AsyncClient(timeout=600.0) as client:
            response = await client.post(
                f"{target_base_url}/chat/completions",
                json=openai_body,
                headers=headers,
            )

            if response.status_code != 200:
                logger.error(f"Upstream error: {response.status_code} {response.text}")
                raise HTTPException(status_code=502, detail=f"Upstream error: {response.status_code}")

            openai_resp = response.json()
            choices = openai_resp.get("choices", [])
            if not choices:
                raise HTTPException(status_code=502, detail="No choices in response")

            msg = choices[0].get("message", {})
            content = msg.get("content", "")

            anthropic_resp = {
                "id": openai_resp.get("id", "msg_001"),
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": content}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": openai_resp.get("usage", {}).get("prompt_tokens", 0),
                    "output_tokens": openai_resp.get("usage", {}).get("completion_tokens", 0),
                }
            }
            return anthropic_resp


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18888)
    parser.add_argument("--target", type=str, required=True)
    parser.add_argument("--api-key", type=str, required=True)
    args = parser.parse_args()

    target_base_url = args.target.rstrip("/")
    api_key = args.api_key

    logger.info(f"Starting proxy on 0.0.0.0:{args.port} -> {target_base_url}")
    uvicorn.run(app, host="0.0.0.0", port=args.port, log_level="warning")
