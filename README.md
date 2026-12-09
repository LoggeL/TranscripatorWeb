# TranscripatorWeb — AI Audio Transcription & Enhancement

Web app for uploading or recording audio and getting live-streamed transcription, enhancement, and bullet-point summary — powered end-to-end by **Muse Ember 1.1** via OpenRouter.

Live: [transcripator.logge.top](https://transcripator.logge.top/)

## Models (Dec 2026)

| Step | Default | Env override | Notes |
|---|---|---|---|
| Transcription, improve, summary | `meta/muse-ember-1.1:free` → `meta/muse-ember-1.1` → `meta/muse-ember` | `OPENROUTER_MODEL`, `OPENROUTER_FALLBACK_MODELS` | Direct audio via OpenRouter Responses API (`input_audio`, streaming SSE) and text polish/summary via Chat Completions. Automatic fallback chain uses the free 1.1 promo while active and survives rate limits and post-promo cutover. |
| Reasoning effort | `minimal` | `OPENROUTER_REASONING_EFFORT` | Keeps Muse Ember fast and low-cost (Ember defaults to `max` if omitted). Set `none` to omit. |
| Fallback only (Groq) | `whisper-large-v3` | `GROQ_MODEL`, `GROQ_API_KEY` | Optional; only used when all Ember audio calls fail. |

Required key: `OPENROUTER_API_KEY` (see `.env.example`). No Groq key needed.

## Features

- **Direct Audio + Streaming (SSE)**: Streams transcription, enhanced text, and summary progressively via `/stream/<job_id>`
- **Upload or Record**: Drag-and-drop uploads up to 100 MB (audio & video) or record directly in the browser with pause/resume and waveform visualizer
- **Automatic Audio Preprocessing**: `ffmpeg` converts video/unsupported formats and oversized files to compact 16 kHz mono MP3
- **Invisible Proof-of-Work**: SHA-256 PoW in a Web Worker (`static/pow-worker.js`) protects the API without CAPTCHAs or logins
- **Health Endpoint**: `GET /health` reports missing keys, active model fallback chain, reasoning effort, and optional Groq fallback

## Setup

Requires Python 3.12+ and `ffmpeg`/`ffprobe`.

```sh
git clone https://github.com/LoggeL/TranscripatorWeb.git
cd TranscripatorWeb
cp .env.example .env   # fill in OPENROUTER_API_KEY
uv sync                # or: pip install -r requirements.txt
python app.py          # http://localhost:5000
```

## Configuration

| Variable | Description | Default |
|---|---|---|
| `OPENROUTER_API_KEY` | OpenRouter API key (**required**) | — |
| `OPENROUTER_MODEL` | Primary model ID (or comma-separated chain) | `meta/muse-ember-1.1:free,meta/muse-ember-1.1,meta/muse-ember` |
| `OPENROUTER_FALLBACK_MODELS` | Optional extra comma-separated fallback models | — |
| `OPENROUTER_REASONING_EFFORT` | Reasoning effort (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`, or `none`) | `minimal` |
| `GROQ_API_KEY` | Optional Groq API key for Whisper fallback | — |
| `GROQ_MODEL` | Groq fallback model | `whisper-large-v3` |
| `FLASK_ENV` | `development` or `production` | `development` |
| `PORT` | Server port | `5000` |

## Docker (Dokploy etc.)

```sh
docker build -t transcripator-web .
docker run -p 5000:5000 -e OPENROUTER_API_KEY=... transcripator-web
```

Runs Gunicorn (`--workers 1 --threads 4 --timeout 300`, keeping in-memory PoW and job state in a single process).

## Tests

All network calls are mocked; no API keys needed:

```sh
python -m unittest -v
```

## Proof of Work (Anti-Abuse)

1. The browser requests a challenge from `POST /generate-pow` (default difficulty: 4 leading zeros in SHA-256).
2. `static/pow-worker.js` solves it in a background thread and verifies it via `POST /validate-pow`.
3. `POST /process-audio` consumes the solved token before accepting the upload.

## License

MIT License.
