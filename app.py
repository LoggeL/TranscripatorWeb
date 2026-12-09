import hashlib
import json
import mimetypes
import os
import secrets
import tempfile
import time
import uuid

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request
from werkzeug.utils import secure_filename

from pipeline import (
    GROQ_MODEL,
    get_openrouter_models,
    get_reasoning_effort,
    has_groq,
    improve_transcription,
    missing_keys,
    prepare_audio_for_ember,
    remove_think_tags,
    stream_improve_transcription,
    stream_summarize_transcription,
    stream_transcribe_audio,
    summarize_transcription,
    transcribe_audio,
)

load_dotenv()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100MB max
app.config["UPLOAD_FOLDER"] = tempfile.gettempdir()
app.config["JSON_AS_ASCII"] = False
app.json.ensure_ascii = False  # Preserve unicode (umlauts etc.)

# In-memory stores
job_store = {}
pow_store = {}

# Config
PORT = int(os.getenv("PORT", "5000"))
DEBUG = os.getenv("FLASK_ENV", "development") == "development"

# Proof-of-Work config
POW_EXPIRES_SECONDS = 300
POW_DIFFICULTY = 4

# Constants
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
SUPPORTED_EXTENSIONS = {
    "mp3", "wav", "ogg", "m4a", "mp4", "aac", "webm", "wma", "aiff", "flac", "mov", "mkv",
}
SUPPORTED_MIMETYPES = {
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/wave", "audio/ogg",
    "audio/x-m4a", "audio/mp4", "audio/aac", "audio/x-wav", "audio/webm",
    "audio/x-ms-wma", "audio/x-aiff", "audio/flac",
    "video/webm", "video/mp4", "video/quicktime", "video/x-matroska",
}


# --- Helpers ---

def generate_job_id():
    return str(uuid.uuid4())


def generate_pow_id():
    return str(uuid.uuid4())


def generate_challenge():
    return secrets.token_hex(16)


def verify_pow(challenge, nonce, difficulty):
    hash_input = f"{challenge}{nonce}".encode("utf-8")
    hash_result = hashlib.sha256(hash_input).hexdigest()
    return hash_result.startswith("0" * difficulty)


def cleanup_expired_pow():
    current_time = time.time()
    expired = [pid for pid, d in pow_store.items() if d["expires"] > 0 and d["expires"] < current_time]
    for pid in expired:
        del pow_store[pid]


def save_job_data(job_id, key, value):
    job_store.setdefault(job_id, {})[key] = value


def get_job_data(job_id, key):
    return job_store.get(job_id, {}).get(key)


def cleanup_job(job_id):
    data = job_store.pop(job_id, {})
    for k in ["file_path", "converted_path", "compressed_path"]:
        p = data.get(k)
        if p and os.path.exists(p):
            os.unlink(p)


def allowed_file(filename, content_type=None):
    ext = os.path.splitext(filename or "")[1].lower().lstrip(".")
    if ext in SUPPORTED_EXTENSIONS:
        return True
    norm_ct = (content_type or "").split(";")[0].strip().lower()
    if norm_ct in SUPPORTED_MIMETYPES:
        return True
    mime, _ = mimetypes.guess_type(filename or "")
    return mime in SUPPORTED_MIMETYPES


# --- Routes ---

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/health")
def health():
    models = get_openrouter_models()
    return jsonify({
        "ok": True,
        "missing_keys": missing_keys(),
        "models": {
            "openrouter": models[0] if models else None,
            "openrouter_fallbacks": models[1:],
            "reasoning_effort": get_reasoning_effort(),
            "groq_fallback": GROQ_MODEL if has_groq() else None,
        },
    })


@app.route("/generate-pow", methods=["POST"])
def generate_pow():
    try:
        cleanup_expired_pow()
        challenge = generate_challenge()
        pow_id = generate_pow_id()
        pow_store[pow_id] = {
            "challenge": challenge,
            "difficulty": POW_DIFFICULTY,
            "expires": time.time() + POW_EXPIRES_SECONDS,
            "solved": False,
        }
        return jsonify({"success": True, "pow_id": pow_id, "challenge": challenge, "difficulty": POW_DIFFICULTY})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/validate-pow", methods=["POST"])
def validate_pow():
    try:
        data = request.get_json()
        pow_id = data.get("pow_id")
        nonce = data.get("nonce")

        if not pow_id or nonce is None:
            return jsonify({"success": False, "error": "Missing pow_id or nonce"}), 400

        cleanup_expired_pow()

        if pow_id not in pow_store:
            return jsonify({"success": False, "error": "Invalid or expired PoW challenge"}), 400

        pow_data = pow_store[pow_id]

        if pow_data["expires"] > 0 and time.time() > pow_data["expires"]:
            del pow_store[pow_id]
            return jsonify({"success": False, "error": "PoW challenge has expired"}), 400

        if pow_data.get("solved", False):
            return jsonify({"success": True, "valid": True})

        nonce = str(nonce)
        if verify_pow(pow_data["challenge"], nonce, pow_data["difficulty"]):
            pow_store[pow_id]["solved"] = True
            pow_store[pow_id]["expires"] = 0
            pow_store[pow_id]["validated_at"] = time.time()
            return jsonify({"success": True, "valid": True})
        else:
            return jsonify({"success": True, "valid": False})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/process-audio", methods=["POST"])
def process_audio():
    # PoW validation
    pow_id = request.form.get("pow_id")
    if not pow_id:
        return jsonify({"error": "Proof-of-work validation required"}), 400

    cleanup_expired_pow()

    if pow_id not in pow_store:
        return jsonify({"error": "Invalid or expired PoW challenge"}), 400

    pow_data = pow_store[pow_id]
    if pow_data["expires"] != 0 or not pow_data.get("solved", False):
        return jsonify({"error": "PoW challenge not solved"}), 400

    validated_at = pow_data.get("validated_at", 0)
    if time.time() - validated_at > 300:
        del pow_store[pow_id]
        return jsonify({"error": "PoW validation expired"}), 400

    del pow_store[pow_id]

    if "audio" not in request.files:
        return jsonify({"error": "No audio file provided"}), 400

    file = request.files["audio"]
    if file.filename == "":
        return jsonify({"error": "No selected file"}), 400

    if not allowed_file(file.filename, file.content_type):
        return jsonify({"error": "Unsupported audio format"}), 400

    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)

    if file_size > MAX_FILE_SIZE:
        return jsonify({"error": "File too large. Maximum size is 100MB."}), 400

    job_id = generate_job_id()
    filename = secure_filename(file.filename)
    upload_dir = app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)

    original_file_path = os.path.join(upload_dir, f"{job_id}_{filename}")
    file.save(original_file_path)

    save_job_data(job_id, "original_filename", filename)
    save_job_data(job_id, "file_path", original_file_path)

    try:
        processed_file_path, _ = prepare_audio_for_ember(original_file_path)
        if processed_file_path != original_file_path:
            save_job_data(job_id, "converted_path", processed_file_path)

        save_job_data(job_id, "processed_file_path", processed_file_path)

        return jsonify({
            "message": "File uploaded and preprocessed successfully.",
            "job_id": job_id,
            "filename": filename,
        }), 200
    except Exception as e:
        cleanup_job(job_id)
        return jsonify({"error": str(e)}), 500


@app.route("/transcribe", methods=["POST"])
def transcribe_endpoint():
    missing = missing_keys()
    if missing:
        return jsonify({"error": f"Server misconfigured: missing {', '.join(missing)}"}), 500

    data = request.get_json() or {}
    job_id = data.get("job_id")

    if not job_id:
        return jsonify({"error": "Job ID is required"}), 400

    file_path = get_job_data(job_id, "processed_file_path")
    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "File not found. Please upload again."}), 404

    try:
        transcription = transcribe_audio(file_path)
        save_job_data(job_id, "original_transcription", transcription)
        return jsonify({"job_id": job_id, "original_transcription": transcription}), 200
    except Exception as e:
        return jsonify({"error": f"Transcription failed: {str(e)}"}), 500


@app.route("/improve", methods=["POST"])
def improve_endpoint():
    missing = missing_keys()
    if missing:
        return jsonify({"error": f"Server misconfigured: missing {', '.join(missing)}"}), 500

    data = request.get_json() or {}
    job_id = data.get("job_id")
    transcription = data.get("transcription") or get_job_data(job_id, "original_transcription")

    if not job_id:
        return jsonify({"error": "Job ID is required"}), 400
    if not transcription:
        return jsonify({"error": "Transcription not found"}), 404

    try:
        improved = improve_transcription(transcription)
        save_job_data(job_id, "improved_transcription", improved)
        return jsonify({"job_id": job_id, "improved_transcription": improved}), 200
    except Exception as e:
        return jsonify({"error": f"Improvement failed: {str(e)}"}), 500


@app.route("/summarize", methods=["POST"])
def summarize_endpoint():
    missing = missing_keys()
    if missing:
        return jsonify({"error": f"Server misconfigured: missing {', '.join(missing)}"}), 500

    data = request.get_json() or {}
    job_id = data.get("job_id")
    transcription = data.get("transcription") or get_job_data(job_id, "improved_transcription")

    if not job_id:
        return jsonify({"error": "Job ID is required"}), 400
    if not transcription:
        return jsonify({"error": "Transcription not found"}), 404

    try:
        summary = summarize_transcription(transcription)
        save_job_data(job_id, "summary", summary)
        return jsonify({"job_id": job_id, "summary": summary}), 200
    except Exception as e:
        return jsonify({"error": f"Summarization failed: {str(e)}"}), 500


@app.route("/stream/<job_id>")
def stream_endpoint(job_id):
    if job_id not in job_store:
        return jsonify({"error": "Job not found"}), 404

    file_path = get_job_data(job_id, "processed_file_path")
    if not file_path or not os.path.exists(file_path):
        return jsonify({"error": "File not found"}), 404

    def generate():
        try:
            missing = missing_keys()
            if missing:
                raise ValueError(f"Server misconfigured: missing {', '.join(missing)}")

            # --- Transcription (Muse Ember 1.1 primary, optional Groq fallback) ---
            full_transcription = []
            for token in stream_transcribe_audio(file_path):
                full_transcription.append(token)
                yield f"data: {json.dumps({'section': 'transcription', 'token': token}, ensure_ascii=False)}\n\n"
            transcription_text = remove_think_tags("".join(full_transcription))
            save_job_data(job_id, "original_transcription", transcription_text)

            # --- Improvement (Muse Ember 1.1) ---
            full_improved = []
            for token in stream_improve_transcription(transcription_text):
                full_improved.append(token)
                yield f"data: {json.dumps({'section': 'improved', 'token': token}, ensure_ascii=False)}\n\n"
            improved_text = remove_think_tags("".join(full_improved))
            save_job_data(job_id, "improved_transcription", improved_text)

            # --- Summary (Muse Ember 1.1) ---
            full_summary = []
            for token in stream_summarize_transcription(improved_text):
                full_summary.append(token)
                yield f"data: {json.dumps({'section': 'summary', 'token': token}, ensure_ascii=False)}\n\n"
            summary_text = remove_think_tags("".join(full_summary))
            save_job_data(job_id, "summary", summary_text)

            yield f"data: {json.dumps({'done': True})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"

    return Response(generate(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.route("/cleanup/<job_id>", methods=["DELETE"])
def cleanup_endpoint(job_id):
    if not job_id or job_id not in job_store:
        return jsonify({"error": "Job ID not found"}), 404
    cleanup_job(job_id)
    return jsonify({"message": f"Cleaned up job {job_id}"}), 200


if __name__ == "__main__":
    missing = missing_keys()
    if missing:
        raise ValueError(f"Missing required keys: {', '.join(missing)}")

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    app.run(debug=DEBUG, port=PORT, host="0.0.0.0")
