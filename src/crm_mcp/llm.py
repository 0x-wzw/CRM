"""OpenRouter LLM client for CRM extraction pipeline."""
import os, json, httpx
from typing import Optional

API_URL = "https://openrouter.ai/api/v1/chat/completions"
EXTRACTION_MODEL = "tencent/hy4-flash"


def _get_api_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY not set in environment")
    return key


async def chat_completion(
    messages: list[dict],
    tools: list[dict] = None,
    tool_choice: str = "auto",
    temperature: float = 0.1,
    max_tokens: int = 4096,
    response_format: dict = None,
) -> dict:
    """Call OpenRouter Chat Completions API."""
    payload = {
        "model": EXTRACTION_MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice
    if response_format:
        payload["response_format"] = response_format

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            API_URL,
            headers={
                "Authorization": f"Bearer {_get_api_key()}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def structured_extraction(
    system_prompt: str,
    user_content: str,
    schema: dict,
    temperature: float = 0.1,
) -> dict:
    """
    Extract structured data using response_format (JSON Schema).
    Returns parsed JSON from the model's response.
    """
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    resp = await chat_completion(
        messages=messages,
        response_format={"type": "json_schema", "json_schema": schema},
        temperature=temperature,
    )
    content = resp["choices"][0]["message"]["content"]
    return json.loads(content)


async def tool_extraction(
    system_prompt: str,
    user_content: str,
    tools: list[dict],
    temperature: float = 0.1,
) -> dict:
    """
    Extract structured data via tool calling.
    Returns the tool call arguments from the model's response.
    """
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    resp = await chat_completion(
        messages=messages,
        tools=tools,
        tool_choice="required",
        temperature=temperature,
    )
    msg = resp["choices"][0]["message"]
    if msg.get("tool_calls"):
        return json.loads(msg["tool_calls"][0]["function"]["arguments"])
    # Fallback: try parsing content as JSON
    return json.loads(msg["content"])