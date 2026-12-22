"""Tests for the standalone audio_service and flow-canvas audio generation/editing integration."""
from __future__ import annotations

import asyncio
import io
import json
import math
import struct
import tempfile
import time
import unittest
import wave
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from audio_service.app import create_audio_app
from audio_service.config import AudioSettings, discover_models, load_audio_settings
from audio_service.editor_dsp import normalize_clips, project_track_to_clips
from audio_service.engine import EngineManager, _concat_wav_chunks, split_text_for_voice_lock, target_breath_gap_ms
from server.app import create_app
from server.audio_client import AudioServiceClient
from server.config import Settings
from server.gateway import GatewayClient


def make_sine_wav(duration_s: float = 0.8, sr: int = 24000, freq: float = 220.0) -> bytes:
    n = int(duration_s * sr)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            v = int(0.4 * 32767 * math.sin(2 * math.pi * freq * (i / sr)))
            frames.extend(struct.pack("<h", v))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


class FakeAudioServiceClient(AudioServiceClient):
    """Routes flow-canvas audio_client HTTP calls directly to an in-process audio_service TestClient."""

    def __init__(self, audio_app):
        super().__init__("http://127.0.0.1:8875", auto_start=False)
        self._tc = TestClient(audio_app)
        self._tc.__enter__()

    async def ensure_running(self) -> None:
        return None

    async def models(self) -> dict:
        r = self._tc.get("/v1/models")
        assert r.status_code == 200
        return r.json()

    async def generate(self, payload: dict) -> tuple[bytes, dict]:
        r = self._tc.post("/v1/tts/generate", json=payload)
        assert r.status_code == 200, r.text
        from urllib.parse import unquote

        meta = {
            "seed": int(r.headers.get("X-Audio-Seed") or -1),
            "duration": float(r.headers.get("X-Audio-Duration") or 0.0),
            "sample_rate": int(r.headers.get("X-Audio-Sample-Rate") or 24000),
            "channels": int(r.headers.get("X-Audio-Channels") or 1),
            "model": r.headers.get("X-Audio-Model") or payload["model"],
            "model_name": unquote(r.headers.get("X-Audio-Model-Name") or ""),
        }
        return r.content, meta

    async def edit_create_session(self, raw_bytes: bytes, file_name: str) -> dict:
        r = self._tc.post("/v1/edit/session", content=raw_bytes, headers={"X-File-Name": quote(file_name)})
        assert r.status_code == 200, r.text
        return r.json()

    async def edit_render(self, payload: dict) -> dict:
        r = self._tc.post("/v1/edit/render", json=payload)
        assert r.status_code == 200, r.text
        return r.json()

    async def edit_fetch_audio(self, file_id: str, file_name: str, *, range_header=None):
        headers = {"Range": range_header} if range_header else {}
        return self._tc.get(f"/v1/edit/audio/{file_id}/{file_name}", headers=headers)

    async def close(self) -> None:
        self._tc.__exit__(None, None, None)
        await super().close()


class AudioServiceTests(unittest.TestCase):
    def test_model_discovery_and_config_payload(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            m1 = root / "qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf"
            m2 = root / "breeze-tts-2-q8_0.gguf"
            m1.write_bytes(b"GGUF")
            m2.write_bytes(b"GGUF")

            models = discover_models(root)
            self.assertEqual([m["key"] for m in models], ["breeze-tts-2-q8", "qwen3-tts-voicedesign-q8"])
            self.assertTrue(all(m["installed"] for m in models))

            s = AudioSettings(models_dir=root, runtime_dir=root / "rt", workspace_dir=root / "ws")
            em = EngineManager(s)
            cfg_path = em._write_server_config()
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg["idle_unload_ms"], 300_000)
            self.assertTrue(cfg["lazy_load"])
            self.assertEqual(cfg["max_loaded_models"], 1)
            self.assertEqual({m["id"]: m["task"] for m in cfg["models"]}, {
                "qwen3-tts-voicedesign-q8": "vdes",
                "breeze-tts-2-q8": "tts",
            })

            breeze = em.get_model("breeze-tts-2-q8")
            p1, seed1, _ = em._build_payload(breeze, "测试", "warm voice", -1, {"text_chunk_size": 0})
            p2, seed2, _ = em._build_payload(breeze, "测试", "warm voice", -1, {"text_chunk_size": 160})
            self.assertNotIn("text_chunk_size", p1["options"])
            self.assertEqual(p2["options"]["text_chunk_size"], 160)
            self.assertEqual(p1["options"]["instruct"], "warm voice")
            self.assertNotEqual(seed1, seed2)

            qwen = em.get_model("qwen3-tts-voicedesign-q8")
            pq, _, split_endline = em._build_payload(qwen, "第一行\n第二行", "温柔女声", 20, {"text_chunk_mode": "endline"})
            self.assertTrue(split_endline)
            self.assertEqual(pq["options"]["seed"], 20)
            self.assertEqual(pq["options"]["instruct"], "温柔女声")

    def test_anchor_chunk_voice_locking(self):
        import asyncio
        import base64
        import httpx

        short_chunks = split_text_for_voice_lock("短句不拆分。", anchor_max=85, chunk_max=160)
        self.assertEqual(short_chunks, ["短句不拆分。"])

        long_text = (
            "总有一些瞬间，值得你全速奔赴，去追逐那些转瞬即逝的风景。"
            "翻山越岭，天马行空，赋予灵感无限可能，让人迫不及待想要开启另一场精彩的冒险。"
            "轻装上阵，穿过清晨微凉的雾气与午后柔和的阳光，用脚步丈量远方，倾听风穿过山谷的声音。"
            "当夜幕降临时，回望走过的每一步，所有的坚持和热爱都会闪闪发光，成为心中最珍贵的记忆。"
            "无论前路有多少未知与挑战，只要保持好奇与热情，下一秒就会遇见全新的惊喜与美好。"
            "让我们带着这份热爱继续前行，在每一次出发中发现更加广阔的世界，书写出属于自己的精彩篇章。"
        )
        chunks = split_text_for_voice_lock(long_text, anchor_max=85, chunk_max=160)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertLessEqual(len(chunks[0]), 85)
        self.assertTrue(all(len(c) <= 160 for c in chunks[1:]))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            (root / "breeze-tts-2-q8_0.gguf").write_bytes(b"GGUF")
            (root / "qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf").write_bytes(b"GGUF")
            s = AudioSettings(models_dir=root, runtime_dir=root / "rt", workspace_dir=root / "ws")
            em = EngineManager(s)

            recorded_offline: list[dict] = []
            recorded_stream: list[dict] = []
            fake_wav = make_sine_wav(0.3, 24000, 330.0)
            # Extract 16-bit PCM frames from fake_wav for SSE mock
            with wave.open(io.BytesIO(fake_wav), "rb") as wf:
                pcm_b64 = base64.b64encode(wf.readframes(wf.getnframes())).decode("ascii")

            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                if body.get("stream"):
                    recorded_stream.append(body)
                    # Assert anchor WAV exists on disk when Chunk 1..N are called
                    if len(recorded_stream) > 1:
                        self.assertTrue(Path(body["voice_ref"]).is_file())
                    sse = (
                        f"data: {json.dumps({'sample_rate': 24000, 'channels': 1, 'audio': pcm_b64})}\n\n"
                        f"data: {json.dumps({'type': 'speech.audio.done'})}\n\n"
                    ).encode("utf-8")
                    return httpx.Response(200, content=sse, headers={"Content-Type": "text/event-stream"})
                recorded_offline.append(body)
                if len(recorded_offline) > 1:
                    self.assertTrue(Path(body["voice_ref"]).is_file())
                return httpx.Response(200, content=fake_wav, headers={"Content-Type": "audio/wav"})

            em._client = httpx.AsyncClient(base_url="http://mock.local", transport=httpx.MockTransport(handler))

            async def fake_ensure():
                return None

            em.ensure_engine = fake_ensure  # type: ignore[method-assign]

            async def run_all():
                wav_out, meta = await em.generate(
                    model_id="breeze-tts-2-q8",
                    text=long_text,
                    voice_desc="沉稳青年男声",
                    seed=1234,
                )
                self.assertEqual(meta["seed"], 1234)
                self.assertGreater(meta["duration"], 0.6)
                self.assertFalse(list((root / "rt").glob("voice_anchor_*.wav")))

                evs = []
                async for ev in em.stream_generate(
                    model_id="breeze-tts-2-q8",
                    text=long_text,
                    voice_desc="沉稳青年男声",
                    seed=1234,
                ):
                    evs.append(ev)
                self.assertEqual(evs[-1]["event"], "done")
                self.assertFalse(list((root / "rt").glob("voice_anchor_*.wav")))
                await em._client.aclose()

            asyncio.run(run_all())

            for label_reqs in (recorded_offline, recorded_stream):
                self.assertEqual(len(label_reqs), len(chunks))
                self.assertNotIn("voice_ref", label_reqs[0])
                self.assertNotIn("reference_text", label_reqs[0]["options"])
                for req in label_reqs[1:]:
                    self.assertIn("voice_ref", req)
                    self.assertEqual(req["options"]["reference_text"], chunks[0])
                    self.assertGreaterEqual(req["options"]["text_chunk_size"], 600)
                    self.assertEqual(req["options"]["seed"], 1234)

    def test_pr_trim_clip_projection(self):
        # Untouched full range
        clips_full, untouched = normalize_clips([{"start": 0.0, "end": 10.0}], 10.0)
        self.assertEqual(clips_full, [(0.0, 10.0)])
        self.assertTrue(untouched)

        # Trimmed head/tail + ripple-deleted middle gap
        clips, untouched = normalize_clips(
            [{"start": 1.0, "end": 3.0}, {"start": 6.0, "end": 9.0}],
            10.0,
        )
        self.assertEqual(clips, [(1.0, 3.0), (6.0, 9.0)])
        self.assertFalse(untouched)

        # Project track across clip 1, deleted gap (with second keyframe inside gap), and clip 2:
        # source timeline: seg0 [0..1.5]=100, kf0 [1.5..2.5] -> 150, kf1 [4.5] -> 120, seg2 [4.5..10]=120
        track = {
            "segments": [100, 150, 120],
            "keyframes": [
                {"t": 2.0, "rampLeft": 0.5, "rampRight": 0.5, "ease": "linear"},
                {"t": 4.5, "rampLeft": 0.0, "rampRight": 0.0, "ease": "linear"},
            ],
        }
        proj = project_track_to_clips(track, clips, 100)
        kfs = proj["keyframes"]
        self.assertEqual(len(proj["segments"]), len(kfs) + 1)
        self.assertEqual(proj["segments"], [100.0, 150.0, 120.0])
        self.assertAlmostEqual(kfs[0]["t"], 1.0, places=3)
        self.assertAlmostEqual(kfs[0]["rampLeft"], 0.5, places=3)
        self.assertAlmostEqual(kfs[1]["t"], 2.0, places=3)
        self.assertAlmostEqual(kfs[1]["rampLeft"], 0.0, places=3)

    def test_flow_canvas_audio_jobs_editor_and_zip_roundtrip(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            models_dir = root / "models"
            models_dir.mkdir()
            (models_dir / "qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf").write_bytes(b"GGUF")
            (models_dir / "breeze-tts-2-q8_0.gguf").write_bytes(b"GGUF")

            au_settings = load_audio_settings()
            au_settings.models_dir = models_dir
            au_settings.runtime_dir = root / "au_rt"
            au_settings.workspace_dir = root / "au_ws"
            audio_app = create_audio_app(au_settings)

            # Stub engine.generate on the in-process audio_app so unit test runs without GPU
            import random
            async def fake_generate(*, model_id, text, voice_desc="", seed=-1, options=None):
                used = random.randint(1, 2_147_483_647) if seed < 0 else seed
                wav = make_sine_wav(0.75, 24000, 220.0 + (used % 100))
                return wav, {"model": model_id, "model_name": model_id, "seed": used, "duration": 0.75, "sample_rate": 24000, "channels": 1}

            audio_app.state.engine.generate = fake_generate

            fake_client = FakeAudioServiceClient(audio_app)
            fc_settings = Settings(data_dir=root / "fc_data", gateway_url="")
            app = create_app(fc_settings, GatewayClient("", ""), audio=fake_client)

            with TestClient(app) as client:
                uid = client.post("/api/users", json={"name": "测试员"}).json()["id"]
                client.headers["X-User"] = uid
                board = client.post("/api/boards", json={"name": "音频画板"}).json()

                mres = client.get("/api/audio/models")
                self.assertEqual(mres.status_code, 200)
                mdata = mres.json()
                self.assertTrue(mdata["enabled"])
                self.assertEqual(len(mdata["models"]), 2)

                # Create 2 jobs with seed=-1 and confirm distinct random seeds
                jres = client.post("/api/audio/jobs", json={
                    "board": board["id"],
                    "node": "a_test1",
                    "model": "breeze-tts-2-q8",
                    "text": "你好，这是测试语音。",
                    "voice_desc": "Clear calm male voice",
                    "count": 2,
                    "seed": -1,
                    "stream_preview": False,
                    "options": {"max_tokens": 900},
                })
                self.assertEqual(jres.status_code, 200, jres.text)
                jids = jres.json()["jobs"]
                self.assertEqual(len(jids), 2)

                deadline = time.time() + 10
                done_jobs = []
                while time.time() < deadline:
                    polled = client.get("/api/jobs", params={"ids": ",".join(jids)}).json()["jobs"]
                    if len(polled) == 2 and all(j["status"] == "done" for j in polled):
                        done_jobs = polled
                        break
                    time.sleep(0.05)
                self.assertEqual(len(done_jobs), 2)
                self.assertEqual(done_jobs[0]["kind"], "audio")
                s0 = done_jobs[0]["audio_meta"]["seed"]
                s1 = done_jobs[1]["audio_meta"]["seed"]
                self.assertNotEqual(s0, s1)
                asset_id = done_jobs[0]["result_asset"]

                # Audio editor open -> render (WSOLA + PSOLA + AutoGain + ToneDetail) -> commit
                open_res = client.post("/api/audio/edit/open", json={"asset_id": asset_id, "file_name": "test.wav"})
                self.assertEqual(open_res.status_code, 200, open_res.text)
                sess = open_res.json()
                self.assertGreater(sess["duration"], 0.5)

                ren_res = client.post("/api/audio/edit/render", json={
                    "fileId": sess["fileId"],
                    "speedTrack": {"segments": [125], "keyframes": []},
                    "pitchTrack": {"segments": [2.0], "keyframes": []},
                    "autoGain": True,
                    "autoGainMode": "standard",
                    "toneDetail": 25,
                })
                self.assertEqual(ren_res.status_code, 200, ren_res.text)
                self.assertIn("audioUrl", ren_res.json())

                com_res = client.post("/api/audio/edit/commit", json={
                    "fileId": sess["fileId"],
                    "speedTrack": {"segments": [125], "keyframes": []},
                    "pitchTrack": {"segments": [2.0], "keyframes": []},
                    "autoGain": True,
                    "autoGainMode": "standard",
                    "toneDetail": 25,
                })
                self.assertEqual(com_res.status_code, 200, com_res.text)
                committed = com_res.json()
                self.assertEqual(committed["mime"], "audio/wav")
                self.assertLess(committed["duration"], sess["duration"])

                # PR-style trim + razor split + ripple-delete render (trim-only lossless + combined DSP)
                test_clips = [{"id": 1, "start": 0.05, "end": 0.25}, {"id": 2, "start": 0.45, "end": 0.70}]
                trim_only_res = client.post("/api/audio/edit/render", json={
                    "fileId": sess["fileId"],
                    "clips": test_clips,
                    "speedTrack": {"segments": [100], "keyframes": []},
                    "pitchTrack": {"segments": [0.0], "keyframes": []},
                    "autoGain": False,
                    "autoGainMode": "standard",
                    "toneDetail": 0,
                })
                self.assertEqual(trim_only_res.status_code, 200, trim_only_res.text)
                trim_only_data = trim_only_res.json()
                self.assertIn("PR", trim_only_data.get("engineLabel", ""))
                self.assertAlmostEqual(trim_only_data["duration"], 0.45, delta=0.05)

                trim_dsp_res = client.post("/api/audio/edit/render", json={
                    "fileId": sess["fileId"],
                    "clips": test_clips,
                    "speedTrack": {"segments": [125], "keyframes": []},
                    "pitchTrack": {"segments": [2.0], "keyframes": []},
                    "autoGain": True,
                    "autoGainMode": "standard",
                    "toneDetail": 25,
                })
                self.assertEqual(trim_dsp_res.status_code, 200, trim_dsp_res.text)
                trim_dsp_data = trim_dsp_res.json()
                self.assertIn("PR 剪辑 + ", trim_dsp_data.get("engineLabel", ""))
                self.assertLess(trim_dsp_data["duration"], 0.42)

                trim_com_res = client.post("/api/audio/edit/commit", json={
                    "fileId": sess["fileId"],
                    "clips": test_clips,
                    "speedTrack": {"segments": [125], "keyframes": []},
                    "pitchTrack": {"segments": [2.0], "keyframes": []},
                    "autoGain": True,
                    "autoGainMode": "standard",
                    "toneDetail": 25,
                })
                self.assertEqual(trim_com_res.status_code, 200, trim_com_res.text)
                committed = trim_com_res.json()
                self.assertLess(committed["duration"], 0.42)

                # Verify board zip export/import preserves agen + audio + audioEdit.baseAssetId & clips
                board_data = {
                    "nodes": [
                        {"id": "a1", "type": "agen", "position": {"x": 0, "y": 0}, "data": {"text": "hi", "voiceDesc": "warm", "model": "breeze-tts-2-q8", "seed": -1, "streamPreview": False, "count": 1, "jobs": [{"id": "x", "status": "running", "progress": ""}], "handled": []}},
                        {"id": "aud1", "type": "audio", "position": {"x": 500, "y": 0}, "data": {"assetId": committed["id"], "duration": committed["duration"], "audioEdit": {"baseAssetId": asset_id, "clips": test_clips, "speedTrack": {"segments": [125], "keyframes": []}, "pitchTrack": {"segments": [2.0], "keyframes": []}, "autoGain": True, "autoGainMode": "standard", "toneDetail": 25}}},
                    ],
                    "edges": [],
                    "viewport": {"x": 0, "y": 0, "zoom": 1},
                }
                self.assertEqual(client.put(f"/api/boards/{board['id']}", json={"data": board_data}).status_code, 200)
                zip_bytes = client.get(f"/api/boards/{board['id']}/zip").content
                imp = client.post("/api/boards/import?name=imported", content=zip_bytes, headers={"Content-Type": "application/zip"})
                self.assertEqual(imp.status_code, 200, imp.text)
                imp_board = client.get(f"/api/boards/{imp.json()['id']}").json()
                imp_nodes = {n["id"]: n for n in imp_board["data"]["nodes"]}
                self.assertEqual(imp_nodes["a1"]["data"]["jobs"], [])
                self.assertEqual(imp_nodes["aud1"]["data"]["assetId"], committed["id"])
                self.assertEqual(imp_nodes["aud1"]["data"]["audioEdit"]["baseAssetId"], asset_id)
                self.assertEqual(imp_nodes["aud1"]["data"]["audioEdit"]["clips"], test_clips)

    def test_idle_watchdog_stops_engine_process(self) -> None:
        class DummyProc:
            def __init__(self) -> None:
                self.terminated = False
                self.rc: int | None = None

            def poll(self) -> int | None:
                return self.rc

            def terminate(self) -> None:
                self.terminated = True
                self.rc = 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        async def scenario() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                s = AudioSettings(models_dir=root, runtime_dir=root / "rt", workspace_dir=root / "ws", idle_unload_ms=50)
                em = EngineManager(s)
                em._watchdog_interval = 0.02
                proc = DummyProc()
                em._proc = proc  # type: ignore[assignment]
                em._in_flight = 1
                em._last_activity = time.monotonic() - 1.0
                em.start_watchdog()
                try:
                    await asyncio.sleep(0.08)
                    self.assertIsNotNone(em._proc)
                    self.assertFalse(proc.terminated)

                    em._in_flight = 0
                    em._last_activity = time.monotonic() - 0.1
                    await asyncio.sleep(0.12)
                    self.assertTrue(proc.terminated)
                    self.assertIsNone(em._proc)
                finally:
                    await em.shutdown()

        asyncio.run(scenario())

    def test_breath_pause_inserted_between_chunks(self) -> None:
        self.assertEqual(target_breath_gap_ms("第一句结束。"), 300)
        self.assertEqual(target_breath_gap_ms("逗号停顿，"), 180)
        self.assertEqual(target_breath_gap_ms("普通切分片段"), 130)

        w1 = make_sine_wav(0.3, 24000, 220.0)
        w2 = make_sine_wav(0.3, 24000, 330.0)
        stitched = _concat_wav_chunks([w1, w2], ["第一句结束。", "第二句开始。"])
        with wave.open(io.BytesIO(stitched), "rb") as wf:
            # 0.3s + 0.3s + 0.3s breath pause = ~0.9s
            dur = wf.getnframes() / float(wf.getframerate())
            self.assertAlmostEqual(dur, 0.9, delta=0.02)


if __name__ == "__main__":
    unittest.main()
