"""Transcription pipeline for TranscripatorWeb (Muse Ember 1.1 via OpenRouter).

Primary path: Muse Ember 1.1 transcribes audio directly via OpenRouter's
Responses API (input_audio, base64) and enhances/summarizes via Chat Completions.
No Groq required. If all OpenRouter models fail and GROQ_API_KEY is set, Groq
Whisper is used as fallback for audio transcription.

Models (overridable via env):
- OPENROUTER_MODEL: primary model (or comma-separated list). Defaults to the
  fallback chain: meta/muse-ember-1.1:free -> meta/muse-ember-1.1 -> meta/muse-ember.
- OPENROUTER_FALLBACK_MODELS: optional comma-separated extra fallbacks.
- OPENROUTER_REASONING_EFFORT (default "minimal"): reasoning effort for Ember
  (set to "none" or "" to omit).
- GROQ_MODEL (default "whisper-large-v3"): fallback only.
"""

import base64
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterator

import requests
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_RESPONSES_URL = "https://openrouter.ai/api/v1/responses"
DEFAULT_OPENROUTER_MODELS = (
    "meta/muse-ember-1.1:free",
    "meta/muse-ember-1.1",
    "meta/muse-ember",
)
DEFAULT_REASONING_EFFORT = "minimal"
EMBER_MAX_AUDIO_BYTES = 18 * 1024 * 1024  # keep base64 payload comfortably under API limits

GROQ_API_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = os.getenv("GROQ_MODEL", "whisper-large-v3")
GROQ_MAX_FILE_SIZE = 24 * 1024 * 1024  # 24MB

TRANSCRIBE_PROMPT = (
    "Transcribe this audio exactly as spoken. "
    "Use the same language as the audio. "
    "Return ONLY the transcript, no commentary."
)
IMPROVE_SYSTEM_PROMPT = "You are a helpful assistant that improves transcriptions."
SUMMARY_SYSTEM_PROMPT = "You are a helpful assistant that summarizes transcriptions."


def _parse_model_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def get_openrouter_models() -> list[str]:
    """Return ordered OpenRouter model fallback chain."""
    override = _parse_model_list(os.getenv("OPENROUTER_MODEL"))
    extra_fallbacks = _parse_model_list(os.getenv("OPENROUTER_FALLBACK_MODELS"))
    base = override if override else list(DEFAULT_OPENROUTER_MODELS)
    models: list[str] = []
    for model in base + extra_fallbacks:
        if model not in models:
            models.append(model)
    return models


def get_reasoning_effort() -> str | None:
    """Return OpenRouter reasoning effort, or None when explicitly disabled."""
    raw = os.getenv("OPENROUTER_REASONING_EFFORT")
    effort = DEFAULT_REASONING_EFFORT if raw is None else raw.strip().lower()
    if not effort or effort in ("none", "off", "false", "0"):
        return None
    return effort


OPENROUTER_MODELS = get_openrouter_models()
OPENROUTER_MODEL = OPENROUTER_MODELS[0]
OPENROUTER_REASONING_EFFORT = get_reasoning_effort()


def missing_keys() -> list[str]:
    """Return required API keys that are not set (only OpenRouter is required)."""
    return [k for k in ("OPENROUTER_API_KEY",) if not os.getenv(k)]


def has_groq() -> bool:
    return bool(os.getenv("GROQ_API_KEY"))


def remove_think_tags(text: str) -> str:
    if not text:
        return text
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"\n\s*\n\s*\n", "\n\n", cleaned)
    return cleaned.strip()


def _apply_reasoning(payload: dict) -> dict:
    effort = get_reasoning_effort()
    if effort:
        payload["reasoning"] = {"effort": effort}
    return payload


def _responses_text(data: dict) -> str:
    """Extract transcript text from a Responses API payload."""
    if data.get("output_text"):
        text = remove_think_tags(str(data["output_text"]))
        if text:
            return text
    for item in data.get("output", []):
        for content in item.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                text = remove_think_tags(str(content["text"]))
                if text:
                    return text
    raise Exception(f"OpenRouter Responses API: no text in response: {data!r}")


def _chat_text(data: dict) -> str:
    """Extract text from a Chat Completions payload."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise Exception(f"OpenRouter API: no text in response: {data!r}") from e
    if isinstance(content, list):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("text")
        ]
        content = "".join(parts)
    text = remove_think_tags(str(content or ""))
    if not text:
        raise Exception(f"OpenRouter API: empty text in response: {data!r}")
    return text


def _target_mp3_kbps(file_path: str, max_bytes: int) -> int:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        duration = float(result.stdout.strip())
        if duration > 0:
            return max(16, min(64, int((max_bytes * 8 * 0.9) / duration) // 1000))
    except Exception:
        pass
    return 64


def prepare_audio_for_ember(file_path: str) -> tuple[str, str]:
    """Return (path, format) suitable for the Responses API (wav/mp3 only).

    Small wav/mp3 uploads pass through unchanged. Video/other formats or files
    larger than EMBER_MAX_AUDIO_BYTES are converted to 16 kHz mono MP3 via ffmpeg.
    """
    ext = os.path.splitext(file_path)[1].lower().lstrip(".")
    oversized = os.path.getsize(file_path) > EMBER_MAX_AUDIO_BYTES
    if ext in ("wav", "mp3") and not oversized:
        return file_path, ext

    bitrate = _target_mp3_kbps(file_path, EMBER_MAX_AUDIO_BYTES) if oversized else 64
    converted = os.path.splitext(file_path)[0] + "_ember.mp3"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-i",
                file_path,
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-codec:a",
                "libmp3lame",
                "-b:a",
                f"{bitrate}k",
                "-y",
                converted,
            ],
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
        )
    except Exception as e:
        if os.path.exists(converted):
            os.unlink(converted)
        raise ValueError(f"Audio conversion for Ember failed (ffmpeg?): {e}")
    return converted, "mp3"


def _encode_audio_for_ember(file_path: str) -> tuple[str, str]:
    """Prepare and base64-encode audio for Ember, cleaning up temporary conversions."""
    audio_path = file_path
    fmt = "wav"
    try:
        audio_path, fmt = prepare_audio_for_ember(file_path)
        with open(audio_path, "rb") as f:
            audio_b64 = base64.b64encode(f.read()).decode("utf-8")
    finally:
        if audio_path != file_path and os.path.exists(audio_path):
            os.unlink(audio_path)
    return audio_b64, fmt


def _build_ember_audio_payload(model: str, audio_b64: str, fmt: str, stream: bool = False) -> dict:
    payload: dict = {
        "model": model,
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": TRANSCRIBE_PROMPT},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": audio_b64, "format": fmt},
                    },
                ],
            }
        ],
    }
    if stream:
        payload["stream"] = True
    return payload


def _build_chat_payload(
    model: str, system_prompt: str, user_prompt: str, stream: bool = False
) -> dict:
    payload: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if stream:
        payload["stream"] = True
    return payload


def _post_openrouter_with_fallback(
    url: str,
    build_payload: Callable[[str], dict],
    parse_response: Callable[[dict], str],
    timeout: int,
    label: str,
) -> str:
    """Call OpenRouter sequentially across configured models until one succeeds."""
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY is not set")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    models = get_openrouter_models()
    errors: list[str] = []

    for idx, model in enumerate(models):
        payload = _apply_reasoning(build_payload(model))
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        except requests.RequestException as e:
            err = f"{label} ({model}) request error: {e}"
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break

        if response.status_code in (401, 403):
            raise Exception(f"{label} failed ({response.status_code}): {response.text}")

        if response.status_code != 200:
            err = f"{label} failed ({response.status_code}) on {model}: {response.text}"
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break

        try:
            return parse_response(response.json())
        except Exception as e:
            err = (
                str(e)
                if "no text in response" in str(e) or "empty text in response" in str(e)
                else f"{label} bad response on {model}: {e}"
            )
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break

    raise Exception("; ".join(errors) if errors else f"{label} failed: no models configured")


def _decode_sse_line(raw_line) -> str:
    if isinstance(raw_line, bytes):
        return raw_line.decode("utf-8", errors="replace").strip()
    return str(raw_line).strip()


def _iter_responses_sse_tokens(response) -> Iterator[str]:
    """Iterate text deltas from an OpenRouter Responses API SSE stream."""
    yielded_delta = False
    for raw_line in response.iter_lines(decode_unicode=False):
        if not raw_line:
            continue
        line = _decode_sse_line(raw_line)
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            if data_str == "[DONE]":
                break
            continue
        try:
            event = json.loads(data_str)
        except json.JSONDecodeError:
            continue

        if not isinstance(event, dict):
            continue

        event_type = event.get("type")
        if event.get("error") or event_type in ("error", "response.failed"):
            detail = (
                event.get("error")
                or event.get("response", {}).get("error")
                or event
            )
            raise Exception(f"OpenRouter Responses API stream error: {detail}")

        if event_type == "response.output_text.delta":
            delta = event.get("delta")
            if delta:
                yielded_delta = True
                yield str(delta)
        elif event_type == "response.completed" and not yielded_delta:
            resp_obj = event.get("response")
            if isinstance(resp_obj, dict):
                try:
                    full_text = _responses_text(resp_obj)
                except Exception:
                    full_text = ""
                if full_text:
                    yielded_delta = True
                    yield full_text


def _iter_chat_sse_tokens(response) -> Iterator[str]:
    """Iterate text deltas from an OpenRouter Chat Completions SSE stream."""
    for raw_line in response.iter_lines(decode_unicode=False):
        if not raw_line:
            continue
        line = _decode_sse_line(raw_line)
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            if data_str == "[DONE]":
                break
            continue
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue

        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise Exception(f"OpenRouter API stream error: {chunk['error']}")

        choices = chunk.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        token = delta.get("content")
        if token:
            yield str(token)


def _stream_openrouter_with_fallback(
    url: str,
    build_payload: Callable[[str], dict],
    iter_tokens: Callable,
    timeout: int,
    label: str,
) -> Iterator[str]:
    """Stream tokens from OpenRouter, falling back across models before first token."""
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY is not set")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    models = get_openrouter_models()
    errors: list[str] = []

    for idx, model in enumerate(models):
        payload = _apply_reasoning(build_payload(model))
        try:
            response = requests.post(
                url, headers=headers, json=payload, timeout=timeout, stream=True
            )
        except requests.RequestException as e:
            err = f"{label} ({model}) request error: {e}"
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break

        if response.status_code in (401, 403):
            body = response.text
            response.close()
            raise Exception(f"{label} failed ({response.status_code}): {body}")

        if response.status_code != 200:
            body = response.text
            response.close()
            err = f"{label} failed ({response.status_code}) on {model}: {body}"
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break

        yielded_any = False
        try:
            for token in iter_tokens(response):
                yielded_any = True
                yield token
        except Exception as e:
            if yielded_any:
                raise
            err = f"{label} stream failed on {model}: {e}"
            errors.append(err)
            if idx < len(models) - 1:
                logger.warning("%s; trying fallback model.", err)
                continue
            break
        finally:
            response.close()

        if yielded_any:
            return

        err = f"{label} returned empty stream on {model}"
        errors.append(err)
        if idx < len(models) - 1:
            logger.warning("%s; trying fallback model.", err)
            continue

    raise Exception("; ".join(errors) if errors else f"{label} failed: no models configured")


def transcribe_with_ember(file_path: str) -> str:
    """Transcribe audio directly via Muse Ember 1.1 (OpenRouter Responses API)."""
    audio_b64, fmt = _encode_audio_for_ember(file_path)
    return _post_openrouter_with_fallback(
        url=OPENROUTER_RESPONSES_URL,
        build_payload=lambda model: _build_ember_audio_payload(model, audio_b64, fmt),
        parse_response=_responses_text,
        timeout=180,
        label="OpenRouter Responses API",
    )


def stream_transcribe_with_ember(file_path: str) -> Iterator[str]:
    """Stream audio transcription directly via Muse Ember 1.1 (OpenRouter Responses API)."""
    audio_b64, fmt = _encode_audio_for_ember(file_path)
    yield from _stream_openrouter_with_fallback(
        url=OPENROUTER_RESPONSES_URL,
        build_payload=lambda model: _build_ember_audio_payload(
            model, audio_b64, fmt, stream=True
        ),
        iter_tokens=_iter_responses_sse_tokens,
        timeout=180,
        label="OpenRouter Responses API",
    )


def compress_audio_for_groq(file_path: str) -> str:
    """Compress audio to under 24MB for Groq Whisper API."""
    if os.path.getsize(file_path) <= GROQ_MAX_FILE_SIZE:
        return file_path
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        duration = float(result.stdout.strip())
    except Exception as e:
        raise ValueError(f"Failed to get audio duration: {e}")
    target_kbps = max(16, min(128, int((GROQ_MAX_FILE_SIZE * 8) / duration) // 1000))
    output_path = os.path.splitext(file_path)[0] + "_groq.ogg"
    subprocess.run(
        [
            "ffmpeg",
            "-i",
            file_path,
            "-vn",
            "-c:a",
            "libopus",
            "-b:a",
            f"{target_kbps}k",
            "-y",
            output_path,
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=True,
    )
    return output_path


def transcribe_with_groq(file_path: str) -> str:
    """Transcribe audio using Groq Whisper (optional fallback only)."""
    compressed = compress_audio_for_groq(file_path)
    api_key = os.getenv("GROQ_API_KEY")
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        with open(compressed, "rb") as f:
            files = {"file": (os.path.basename(compressed), f, "application/octet-stream")}
            data = {"model": GROQ_MODEL, "response_format": "text", "temperature": 0.0}
            response = requests.post(
                GROQ_API_URL, headers=headers, files=files, data=data, timeout=120
            )
    finally:
        if compressed != file_path and os.path.exists(compressed):
            os.unlink(compressed)
    if response.status_code != 200:
        raise Exception(f"Groq Whisper failed ({response.status_code}): {response.text}")
    return response.text.strip()


def transcribe_audio(file_path: str) -> str:
    """Muse Ember 1.1 primary (with OpenRouter fallbacks), Groq fallback if GROQ_API_KEY is set."""
    try:
        return transcribe_with_ember(file_path)
    except Exception as e:
        if not has_groq():
            raise
        logger.warning("Ember transcription failed (%s); falling back to Groq Whisper.", e)
        return transcribe_with_groq(file_path)


def stream_transcribe_audio(file_path: str) -> Iterator[str]:
    """Stream audio transcription via Muse Ember 1.1, with optional Groq fallback."""
    yielded_any = False
    try:
        for token in stream_transcribe_with_ember(file_path):
            yielded_any = True
            yield token
        return
    except Exception as e:
        if yielded_any or not has_groq():
            raise
        logger.warning(
            "Ember streaming transcription failed (%s); falling back to Groq Whisper.", e
        )

    transcription_text = transcribe_with_groq(file_path)
    words = transcription_text.split(" ")
    for i, word in enumerate(words):
        yield (word + " ") if i < len(words) - 1 else word


def call_openrouter_text(system_prompt: str, user_prompt: str) -> str:
    """Text-only call via OpenRouter Chat Completions (Muse Ember 1.1)."""
    return _post_openrouter_with_fallback(
        url=OPENROUTER_API_URL,
        build_payload=lambda model: _build_chat_payload(model, system_prompt, user_prompt),
        parse_response=_chat_text,
        timeout=60,
        label="OpenRouter API",
    )


def stream_openrouter_text(system_prompt: str, user_prompt: str) -> Iterator[str]:
    """Stream text completion via OpenRouter Chat Completions (Muse Ember 1.1)."""
    yield from _stream_openrouter_with_fallback(
        url=OPENROUTER_API_URL,
        build_payload=lambda model: _build_chat_payload(
            model, system_prompt, user_prompt, stream=True
        ),
        iter_tokens=_iter_chat_sse_tokens,
        timeout=60,
        label="OpenRouter API",
    )


def improve_user_prompt(raw: str) -> str:
    return (
        "Improve this transcription: fix grammar, spelling, punctuation, and "
        "improve readability. Maintain the original meaning and language. "
        f"Return ONLY the improved text.\n\n{raw}"
    )


def summarize_user_prompt(improved: str) -> str:
    return (
        "Summarize the following transcription using bullet points. "
        "Write from the perspective of the transcript. Use the same language. "
        f"ONLY RETURN THE SUMMARY.\n\nTranscription:\n{improved}"
    )


def improve_transcription(raw: str) -> str:
    return call_openrouter_text(IMPROVE_SYSTEM_PROMPT, improve_user_prompt(raw))


def summarize_transcription(improved: str) -> str:
    return call_openrouter_text(SUMMARY_SYSTEM_PROMPT, summarize_user_prompt(improved))


def stream_improve_transcription(raw: str) -> Iterator[str]:
    yield from stream_openrouter_text(IMPROVE_SYSTEM_PROMPT, improve_user_prompt(raw))


def stream_summarize_transcription(improved: str) -> Iterator[str]:
    yield from stream_openrouter_text(SUMMARY_SYSTEM_PROMPT, summarize_user_prompt(improved))
