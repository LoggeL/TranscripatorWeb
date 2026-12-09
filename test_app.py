"""Tests for TranscripatorWeb pipeline.py and Flask routes in app.py.

All network calls are mocked; no API keys needed.
"""

import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import app as web_app
import pipeline


def _tmp_file(suffix: str, content: bytes = b"dummy audio data") -> str:
    f = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    f.write(content)
    f.close()
    return f.name


def _cleanup(path):
    if path and os.path.exists(path):
        os.unlink(path)


def _mock_response(status_code: int = 200, json_data=None, text: str = "", lines=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    if lines is not None:
        resp.iter_lines.return_value = iter(lines)
    return resp


def _solve_pow(challenge: str, difficulty: int) -> str:
    prefix = "0" * difficulty
    nonce = 0
    while True:
        digest = hashlib.sha256(f"{challenge}{nonce}".encode("utf-8")).hexdigest()
        if digest.startswith(prefix):
            return str(nonce)
        nonce += 1


class TestModelConfig(unittest.TestCase):
    def test_default_fallback_chain(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("OPENROUTER_MODEL", "OPENROUTER_FALLBACK_MODELS")
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                pipeline.get_openrouter_models(),
                [
                    "meta/muse-ember-1.1:free",
                    "meta/muse-ember-1.1",
                    "meta/muse-ember",
                ],
            )

    def test_overrides_and_reasoning_effort(self):
        with patch.dict(
            os.environ,
            {
                "OPENROUTER_MODEL": "meta/muse-ember-1.1",
                "OPENROUTER_FALLBACK_MODELS": "meta/muse-ember",
                "OPENROUTER_REASONING_EFFORT": "low",
            },
            clear=True,
        ):
            self.assertEqual(
                pipeline.get_openrouter_models(),
                ["meta/muse-ember-1.1", "meta/muse-ember"],
            )
            self.assertEqual(pipeline.get_reasoning_effort(), "low")

        with patch.dict(os.environ, {"OPENROUTER_REASONING_EFFORT": "none"}, clear=True):
            self.assertIsNone(pipeline.get_reasoning_effort())


class TestPrepareAudio(unittest.TestCase):
    @patch("pipeline.subprocess.run")
    def test_wav_and_mp3_passthrough(self, mock_run):
        for ext in ("wav", "mp3"):
            path = _tmp_file("." + ext)
            try:
                out, fmt = pipeline.prepare_audio_for_ember(path)
            finally:
                _cleanup(path)
            self.assertEqual((out, fmt), (path, ext))
        mock_run.assert_not_called()

    @patch("pipeline.subprocess.run")
    def test_webm_converted_to_mp3(self, mock_run):
        def fake_run(cmd, **kwargs):
            with open(cmd[-1], "wb") as f:
                f.write(b"mp3 data")

        mock_run.side_effect = fake_run
        path = _tmp_file(".webm")
        try:
            out, fmt = pipeline.prepare_audio_for_ember(path)
        finally:
            _cleanup(path)
        self.assertEqual(fmt, "mp3")
        self.assertTrue(out.endswith("_ember.mp3"))
        self.assertEqual(mock_run.call_args.args[0][0], "ffmpeg")
        _cleanup(out)

    @patch("pipeline.os.path.getsize", return_value=pipeline.EMBER_MAX_AUDIO_BYTES + 1)
    @patch("pipeline._target_mp3_kbps", return_value=24)
    @patch("pipeline.subprocess.run")
    def test_oversized_mp3_recompressed(self, mock_run, mock_kbps, mock_size):
        def fake_run(cmd, **kwargs):
            with open(cmd[-1], "wb") as f:
                f.write(b"smaller mp3")

        mock_run.side_effect = fake_run
        path = _tmp_file(".mp3")
        try:
            out, fmt = pipeline.prepare_audio_for_ember(path)
        finally:
            _cleanup(path)
        self.assertEqual(fmt, "mp3")
        self.assertIn("24k", mock_run.call_args.args[0])
        _cleanup(out)


class TestNonStreamingPipeline(unittest.TestCase):
    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_transcribe_with_ember_payload_and_fallback(self, mock_post):
        mock_post.side_effect = [
            _mock_response(429, text="rate limited"),
            _mock_response(404, text="no endpoints"),
            _mock_response(200, {"output_text": "Hallo Welt"}),
        ]
        raw_bytes = b"RIFFtest"
        path = _tmp_file(".wav", raw_bytes)
        try:
            result = pipeline.transcribe_with_ember(path)
        finally:
            _cleanup(path)

        self.assertEqual(result, "Hallo Welt")
        tried = [c.kwargs["json"]["model"] for c in mock_post.call_args_list]
        self.assertEqual(
            tried,
            ["meta/muse-ember-1.1:free", "meta/muse-ember-1.1", "meta/muse-ember"],
        )
        first_payload = mock_post.call_args_list[0].kwargs["json"]
        self.assertEqual(first_payload["reasoning"], {"effort": "minimal"})
        audio_part = first_payload["input"][0]["content"][1]
        self.assertEqual(audio_part["input_audio"]["format"], "wav")
        self.assertEqual(
            audio_part["input_audio"]["data"],
            base64.b64encode(raw_bytes).decode("utf-8"),
        )

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_auth_error_fails_fast(self, mock_post):
        mock_post.return_value = _mock_response(401, text="unauthorized")
        with self.assertRaises(Exception) as cm:
            pipeline.call_openrouter_text("sys", "user")
        self.assertIn("401", str(cm.exception))
        self.assertEqual(mock_post.call_count, 1)

    @patch("pipeline.transcribe_with_groq", return_value="groq text")
    @patch("pipeline.transcribe_with_ember", side_effect=Exception("ember down"))
    def test_groq_fallback_optional(self, mock_ember, mock_groq):
        with patch.dict(os.environ, {"GROQ_API_KEY": "gkey"}, clear=True):
            self.assertEqual(pipeline.transcribe_audio("a.wav"), "groq text")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(Exception):
                pipeline.transcribe_audio("a.wav")


class TestStreamingPipeline(unittest.TestCase):
    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_stream_responses_deltas_and_comments(self, mock_post):
        sse_lines = [
            b": OPENROUTER PROCESSING",
            b"",
            b'data: {"type":"response.created","response":{"id":"r1"}}',
            'data: {"type":"response.output_text.delta","delta":"Hallo für "}'.encode("utf-8"),
            'data: {"type":"response.output_text.delta","delta":"Ümlaut!"}'.encode("utf-8"),
            'data: {"type":"response.completed","response":{"output_text":"Hallo für Ümlaut!"}}'.encode("utf-8"),
            b"data: [DONE]",
        ]
        mock_post.return_value = _mock_response(200, lines=sse_lines)
        path = _tmp_file(".wav", b"RIFF")
        try:
            tokens = list(pipeline.stream_transcribe_with_ember(path))
        finally:
            _cleanup(path)

        self.assertEqual(tokens, ["Hallo für ", "Ümlaut!"])
        payload = mock_post.call_args.kwargs["json"]
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["model"], "meta/muse-ember-1.1:free")
        self.assertEqual(payload["reasoning"], {"effort": "minimal"})

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_stream_responses_completed_without_deltas(self, mock_post):
        sse_lines = [
            'data: {"type":"response.completed","response":{"output_text":"Only final"}}',
        ]
        mock_post.return_value = _mock_response(200, lines=sse_lines)
        path = _tmp_file(".wav", b"RIFF")
        try:
            tokens = list(pipeline.stream_transcribe_with_ember(path))
        finally:
            _cleanup(path)
        self.assertEqual(tokens, ["Only final"])

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_stream_fallback_across_models_before_first_token(self, mock_post):
        mock_post.side_effect = [
            _mock_response(429, text="rate limit"),
            _mock_response(
                200,
                lines=['data: {"type":"response.failed","error":{"message":"provider down"}}'],
            ),
            _mock_response(
                200,
                lines=['data: {"type":"response.output_text.delta","delta":"ok"}'],
            ),
        ]
        path = _tmp_file(".wav", b"RIFF")
        try:
            tokens = list(pipeline.stream_transcribe_with_ember(path))
        finally:
            _cleanup(path)

        self.assertEqual(tokens, ["ok"])
        tried = [c.kwargs["json"]["model"] for c in mock_post.call_args_list]
        self.assertEqual(
            tried,
            ["meta/muse-ember-1.1:free", "meta/muse-ember-1.1", "meta/muse-ember"],
        )

    @patch.dict(
        os.environ,
        {"OPENROUTER_API_KEY": "fake_key", "GROQ_API_KEY": "groq_key"},
        clear=True,
    )
    @patch("pipeline.transcribe_with_groq", return_value="fallback words here")
    @patch("pipeline.stream_transcribe_with_ember", side_effect=Exception("all down"))
    def test_stream_audio_falls_back_to_groq(self, mock_ember, mock_groq):
        tokens = list(pipeline.stream_transcribe_audio("x.wav"))
        self.assertEqual("".join(tokens), "fallback words here")

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("pipeline.requests.post")
    def test_stream_chat_with_fallback(self, mock_post):
        mock_post.side_effect = [
            _mock_response(503, text="overloaded"),
            _mock_response(
                200,
                lines=[
                    b": OPENROUTER PROCESSING",
                    'data: {"choices":[{"delta":{"content":"Schöner "}}]}'.encode("utf-8"),
                    'data: {"choices":[{"delta":{"content":"Text."}}]}'.encode("utf-8"),
                    b"data: [DONE]",
                ],
            ),
        ]
        tokens = list(pipeline.stream_improve_transcription("raw"))
        self.assertEqual("".join(tokens), "Schöner Text.")
        tried = [c.kwargs["json"]["model"] for c in mock_post.call_args_list]
        self.assertEqual(tried, ["meta/muse-ember-1.1:free", "meta/muse-ember-1.1"])


class TestFlaskRoutes(unittest.TestCase):
    def setUp(self):
        web_app.app.config["TESTING"] = True
        web_app.job_store.clear()
        web_app.pow_store.clear()
        self.client = web_app.app.test_client()

    def tearDown(self):
        for job_id in list(web_app.job_store.keys()):
            web_app.cleanup_job(job_id)
        web_app.pow_store.clear()

    def test_index_and_health(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}, clear=True):
            res = self.client.get("/")
            self.assertEqual(res.status_code, 200)
            self.assertIn(b"Muse Ember 1.1", res.data)

            health = self.client.get("/health").get_json()
            self.assertTrue(health["ok"])
            self.assertEqual(health["missing_keys"], [])
            self.assertEqual(health["models"]["openrouter"], "meta/muse-ember-1.1:free")
            self.assertEqual(
                health["models"]["openrouter_fallbacks"],
                ["meta/muse-ember-1.1", "meta/muse-ember"],
            )
            self.assertEqual(health["models"]["reasoning_effort"], "minimal")
            self.assertIsNone(health["models"]["groq_fallback"])

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("app.stream_summarize_transcription", return_value=iter(["- Punkt 1"]))
    @patch("app.stream_improve_transcription", return_value=iter(["Verbessert für dich."]))
    @patch("app.stream_transcribe_audio", return_value=iter(["Hallo ", "Österreich"]))
    def test_pow_upload_stream_and_cleanup(
        self, mock_transcribe, mock_improve, mock_summary
    ):
        with patch.object(web_app, "POW_DIFFICULTY", 1):
            pow_res = self.client.post("/generate-pow").get_json()
            self.assertTrue(pow_res["success"])
            nonce = _solve_pow(pow_res["challenge"], pow_res["difficulty"])
            val_res = self.client.post(
                "/validate-pow",
                json={"pow_id": pow_res["pow_id"], "nonce": nonce},
            ).get_json()
            self.assertTrue(val_res["valid"])

            upload_res = self.client.post(
                "/process-audio",
                data={
                    "pow_id": pow_res["pow_id"],
                    "audio": (io.BytesIO(b"RIFFfakewav"), "clip.wav"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(upload_res.status_code, 200)
            job_id = upload_res.get_json()["job_id"]
            saved_path = web_app.get_job_data(job_id, "file_path")
            self.assertTrue(os.path.exists(saved_path))

            stream_res = self.client.get(f"/stream/{job_id}")
            self.assertEqual(stream_res.status_code, 200)
            body = stream_res.data.decode("utf-8")
            events = [
                json.loads(line[6:])
                for line in body.splitlines()
                if line.startswith("data: ")
            ]
            self.assertEqual(
                events,
                [
                    {"section": "transcription", "token": "Hallo "},
                    {"section": "transcription", "token": "Österreich"},
                    {"section": "improved", "token": "Verbessert für dich."},
                    {"section": "summary", "token": "- Punkt 1"},
                    {"done": True},
                ],
            )
            self.assertEqual(
                web_app.get_job_data(job_id, "original_transcription"),
                "Hallo Österreich",
            )

            del_res = self.client.delete(f"/cleanup/{job_id}")
            self.assertEqual(del_res.status_code, 200)
            self.assertFalse(os.path.exists(saved_path))

    @patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake_key"}, clear=True)
    @patch("app.summarize_transcription", return_value="- Summary")
    @patch("app.improve_transcription", return_value="Improved")
    @patch("app.transcribe_audio", return_value="Raw text")
    def test_step_by_step_endpoints(self, mock_t, mock_i, mock_s):
        path = _tmp_file(".wav", b"RIFF")
        job_id = "test-job"
        web_app.save_job_data(job_id, "file_path", path)
        web_app.save_job_data(job_id, "processed_file_path", path)

        r1 = self.client.post("/transcribe", json={"job_id": job_id})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["original_transcription"], "Raw text")

        r2 = self.client.post("/improve", json={"job_id": job_id})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["improved_transcription"], "Improved")

        r3 = self.client.post("/summarize", json={"job_id": job_id})
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.get_json()["summary"], "- Summary")


if __name__ == "__main__":
    unittest.main()
