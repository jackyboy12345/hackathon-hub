"""
Gemini wrapper. One place to swap models, configure timeouts, and handle JSON parsing.

Uses the official `google-genai` SDK (the current one — `google.generativeai`
is deprecated).

The retry loop is the key bit: LLMs occasionally return malformed JSON.
We catch it, ask the model to fix it, and only fail loudly if it still can't.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from google import genai
from google.genai import types

log = logging.getLogger(__name__)

MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
API_KEY = os.environ.get("GEMINI_API_KEY", "")

_client: genai.Client | None = None


def _get_client() -> genai.Client:
    global _client
    if _client is not None:
        return _client
    if not API_KEY:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Add it to your .env or environment."
        )
    _client = genai.Client(api_key=API_KEY)
    return _client


def call_json(
    prompt: str,
    system_instruction: str | None = None,
    retries: int = 1,
) -> dict[str, Any]:
    """
    Call Gemini and return parsed JSON.

    On parse failure, retry once asking the model to return valid JSON.
    Raises ValueError if it still can't produce parseable output.
    """
    client = _get_client()

    config = types.GenerateContentConfig(
        temperature=0.1,
        response_mime_type="application/json",
        system_instruction=system_instruction,
    )

    last_text = ""
    last_error: Exception | None = None

    for attempt in range(retries + 1):
        if attempt == 0:
            full_prompt = prompt
        else:
            full_prompt = (
                f"Your previous response was not valid JSON.\n"
                f"Previous response:\n{last_text}\n\n"
                f"Error: {last_error}\n\n"
                f"Return ONLY valid JSON matching the requested schema. "
                f"No markdown fences, no commentary."
            )

        resp = client.models.generate_content(
            model=MODEL_NAME,
            contents=full_prompt,
            config=config,
        )
        last_text = (resp.text or "").strip()
        # Strip stray fences just in case
        if last_text.startswith("```"):
            last_text = last_text.strip("`")
            if last_text.startswith("json"):
                last_text = last_text[4:]
            last_text = last_text.strip()

        try:
            return json.loads(last_text)
        except json.JSONDecodeError as e:
            last_error = e
            log.warning("Gemini returned invalid JSON (attempt %d): %s", attempt, e)
            continue

    raise ValueError(
        f"Gemini failed to return valid JSON after {retries+1} attempts. "
        f"Last text: {last_text[:300]}"
    )
