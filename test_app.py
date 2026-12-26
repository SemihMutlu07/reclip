"""Regression tests for yt-dlp path, format selection, streaming plan, and errors (no network)."""

import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import MagicMock, patch

import app as reclip_app


class YtdlpPathTests(unittest.TestCase):
    def test_resolve_ytdlp_returns_a_runnable_command(self):
        cmd = reclip_app.YTDLP
        self.assertIsInstance(cmd, list)
        self.assertGreaterEqual(len(cmd), 1)
        first = cmd[0]
        self.assertTrue(os.path.exists(first) or shutil.which(first), first)


class FormatSelectionTests(unittest.TestCase):
    def test_pick_video_formats_excludes_av1_vp9_and_first_is_1080p_137(self):
        formats = [
            {"format_id": "313", "height": 2160, "vcodec": "vp9", "tbr": 9000},
            {"format_id": "401", "height": 2160, "vcodec": "av01.0.12M.08", "tbr": 3000},
            {"format_id": "271", "height": 1440, "vcodec": "vp9", "tbr": 3000},
            {"format_id": "400", "height": 1440, "vcodec": "av01.0.12M.08", "tbr": 1600},
            {"format_id": "248", "height": 1080, "vcodec": "vp9", "tbr": 1200},
            {"format_id": "399", "height": 1080, "vcodec": "av01.0.08M.08", "tbr": 684},
            {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "tbr": 1300},
            {"format_id": "247", "height": 720, "vcodec": "vp9", "tbr": 800},
            {"format_id": "136", "height": 720, "vcodec": "avc1.4d401f", "tbr": 400},
        ]
        picked = reclip_app._pick_video_formats(formats)
        ids = [f["id"] for f in picked]
        by_height = {f["height"]: f["id"] for f in picked}
        self.assertEqual(picked[0]["id"], "137")
        self.assertEqual(picked[0]["height"], 1080)
        self.assertEqual(by_height[1080], "137")
        self.assertEqual(by_height[720], "136")
        self.assertNotIn(2160, by_height)
        self.assertNotIn(1440, by_height)
        self.assertNotIn("401", ids)
        self.assertNotIn("400", ids)
        self.assertNotIn("313", ids)
        self.assertNotIn("271", ids)

    def test_pick_video_formats_prefers_h264_over_unknown_at_same_height(self):
        formats = [
            {"format_id": "hls-98", "height": 270, "vcodec": "avc1.4D400D", "tbr": 98},
            {"format_id": "http-256", "height": 270, "vcodec": "none", "tbr": 256, "video_ext": "mp4"},
        ]
        picked = reclip_app._pick_video_formats(formats)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["id"], "hls-98")

    def test_pick_video_formats_unknown_metadata_only_without_h264(self):
        formats = [
            {"format_id": "http-256", "height": 270, "vcodec": "none", "tbr": 256, "video_ext": "mp4"},
        ]
        picked = reclip_app._pick_video_formats(formats)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["id"], "http-256")

    def test_pick_video_formats_instagram_progressive_without_height(self):
        formats = [
            {"format_id": "1", "vcodec": "none", "video_ext": "mp4"},
            {"format_id": "dash-v", "height": 1280, "vcodec": "vp09.00.31.08.00.01.01.01.00", "tbr": 500},
        ]
        picked = reclip_app._pick_video_formats(formats)
        ids = [f["id"] for f in picked]
        self.assertIn("1", ids)
        self.assertIn("dash-v", ids)

    def test_picked_format_metadata_for_streaming(self):
        formats = [
            {"format_id": "137", "height": 1080, "vcodec": "avc1.640028", "acodec": "none", "ext": "mp4", "tbr": 1300},
            {"format_id": "18", "height": 360, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2", "ext": "mp4", "tbr": 500, "filesize": 123456},
        ]
        picked = {f["id"]: f for f in reclip_app._pick_video_formats(formats)}
        self.assertFalse(picked["137"]["combined"])
        self.assertEqual(picked["137"]["ext"], "mp4")
        self.assertEqual(picked["137"]["vcodec"], "avc1.640028")
        self.assertNotIn("size", picked["137"])
        self.assertTrue(picked["18"]["combined"])
        self.assertEqual(picked["18"]["size"], 123456)

    def test_pick_video_formats_prefers_direct_https_over_m3u8_at_same_height(self):
        formats = [
            {"format_id": "312", "height": 1080, "vcodec": "avc1.64002A", "acodec": "none", "ext": "mp4", "protocol": "m3u8_native", "tbr": 3550},
            {"format_id": "299", "height": 1080, "vcodec": "avc1.64002A", "acodec": "none", "ext": "mp4", "protocol": "https", "tbr": 2816, "filesize": 203058347},
        ]
        picked = reclip_app._pick_video_formats(formats)
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["id"], "299")
        self.assertEqual(picked[0]["size"], 203058347)


class StreamPlanTests(unittest.TestCase):
    def test_audio_plan_streams_mp3_through_ffmpeg(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "audio", "", False, "", "My Song", "",
        )
        self.assertEqual(plan["content_type"], "audio/mpeg")
        self.assertEqual(plan["filename"], "My Song.mp3")
        self.assertIsNone(plan["ytdlp_audio"])
        self.assertIn("libmp3lame", plan["ffmpeg"])
        self.assertEqual(plan["ytdlp"][-3:-1], ["-o", "-"])
        self.assertEqual(plan["ytdlp"][-1], "https://example.com/v")

    def test_merged_video_plan_uses_two_producers_and_fragmented_mp4(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "video", "137", False, "avc1.4d401f", "Clip", "",
        )
        self.assertEqual(plan["content_type"], "video/mp4")
        self.assertEqual(plan["filename"], "Clip.mp4")
        self.assertIsNotNone(plan["ytdlp_audio"])
        self.assertIn("137", plan["ytdlp"])
        self.assertIn(reclip_app.AAC_AUDIO_SELECTOR, plan["ytdlp_audio"])
        self.assertIn("pipe:IN_VIDEO", plan["ffmpeg"])
        self.assertIn("pipe:IN_AUDIO", plan["ffmpeg"])
        self.assertIn("frag_keyframe+empty_moov+default_base_moof", plan["ffmpeg"])
        copy_idx = plan["ffmpeg"].index("-c:v")
        self.assertEqual(plan["ffmpeg"][copy_idx + 1], "copy")

    def test_merged_video_plan_reencodes_non_h264_when_compat_enabled(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "video", "248", False, "vp9", "Clip", "",
        )
        c_idx = plan["ffmpeg"].index("-c:v")
        self.assertEqual(plan["ffmpeg"][c_idx + 1], "libx264")

    @patch.dict(os.environ, {"RECLIP_WHATSAPP_COMPAT": "0"}, clear=False)
    def test_merged_video_plan_keeps_vp9_copy_when_compat_disabled(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "video", "248", False, "vp9", "Clip", "",
        )
        c_idx = plan["ffmpeg"].index("-c:v")
        self.assertEqual(plan["ffmpeg"][c_idx + 1], "copy")

    def test_combined_video_plan_streams_ytdlp_bytes_directly(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "video", "18", True, "avc1.42001E", "Clip", "webm",
        )
        self.assertIsNone(plan["ffmpeg"])
        self.assertIsNone(plan["ytdlp_audio"])
        self.assertEqual(plan["content_type"], "video/webm")
        self.assertEqual(plan["filename"], "Clip.webm")
        self.assertEqual(plan["ytdlp"][-1], "https://example.com/v")

    def test_tiktok_plan_impersonates_chrome(self):
        plan = reclip_app._stream_plan(
            "https://www.tiktok.com/@u/video/1", "video", "h264", True, "h264", "TT", "mp4",
        )
        self.assertIn("--impersonate", plan["ytdlp"])
        self.assertIn("chrome", plan["ytdlp"])

    def test_safe_filename_strips_path_and_quotes(self):
        self.assertEqual(
            reclip_app._safe_filename('a/b:c*d?"e<f>g|h', ".mp4"),
            "abcdefgh.mp4",
        )
        self.assertEqual(reclip_app._safe_filename("   ", ".mp3"), "reclip.mp3")
        self.assertEqual(len(reclip_app._safe_filename("x" * 300, ".mp4")), 104)

    def test_audio_selector_prefers_original_audio(self):
        self.assertIn("format_note*=original", reclip_app.AAC_AUDIO_SELECTOR)

    def test_stream_plan_includes_retry_flags(self):
        plan = reclip_app._stream_plan(
            "https://example.com/v", "video", "299", False, "avc1.64002A", "Clip", "mp4",
        )
        for cmd in (plan["ytdlp"], plan["ytdlp_audio"]):
            self.assertIn("--retries", cmd)
            self.assertIn("--fragment-retries", cmd)


class PrepareAndStreamTests(unittest.TestCase):
    def setUp(self):
        self.client = reclip_app.app.test_client()
        reclip_app._pending_streams.clear()

    def tearDown(self):
        reclip_app._pending_streams.clear()

    def _prepare(self, payload=None):
        payload = payload or {"url": "https://example.com/v", "format": "video", "title": "My Clip"}
        fake_pipe = MagicMock()
        fake_pipe.fd = 3
        with patch("app._start_pipeline", return_value=fake_pipe), \
             patch("app._read_first_chunk", return_value=b"first"):
            resp = self.client.post("/api/prepare", json=payload)
        return resp, fake_pipe

    def test_prepare_rejects_missing_or_non_http_url(self):
        resp = self.client.post("/api/prepare", json={"format": "video"})
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/api/prepare", json={"url": "file:///etc/passwd"})
        self.assertEqual(resp.status_code, 400)

    def test_prepare_reports_pipeline_error_before_first_byte(self):
        fake_pipe = MagicMock()
        with patch("app._start_pipeline", return_value=fake_pipe), \
             patch("app._read_first_chunk", return_value=b""), \
             patch("app._pipeline_error", return_value="ERROR: nope"):
            resp = self.client.post("/api/prepare", json={"url": "https://example.com/v"})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("nope", resp.get_json()["error"])
        fake_pipe.close.assert_called_once()
        self.assertEqual(reclip_app._pending_streams, {})

    def test_prepare_then_stream_returns_attachment_and_chunks_once(self):
        prep, fake_pipe = self._prepare()
        self.assertEqual(prep.status_code, 200)
        token = prep.get_json()["token"]
        self.assertEqual(prep.get_json()["filename"], "My Clip.mp4")

        with patch("app.os.read", side_effect=[b"second", b""]):
            resp = self.client.get(f"/api/stream/{token}")
            body = resp.get_data()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body, b"firstsecond")
        self.assertEqual(resp.headers["Content-Type"], "video/mp4")
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        self.assertIn("My%20Clip.mp4", resp.headers["Content-Disposition"])
        self.assertNotIn("Content-Length", resp.headers)
        fake_pipe.close.assert_called_once()

        # Token is single-use.
        again = self.client.get(f"/api/stream/{token}")
        self.assertEqual(again.status_code, 404)
        self.assertIn("error", again.get_json())

    def test_stream_unknown_token_returns_404(self):
        resp = self.client.get("/api/stream/nosuchtoken")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("error", resp.get_json())

    def test_stream_sets_content_length_when_combined_size_is_known(self):
        prep, _ = self._prepare({
            "url": "https://example.com/v",
            "format": "video",
            "combined": True,
            "size": "11",
            "title": "Clip",
        })
        token = prep.get_json()["token"]
        with patch("app.os.read", side_effect=[b"second", b""]):
            resp = self.client.get(f"/api/stream/{token}")
            resp.get_data()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Content-Length"], "11")

    def test_sweep_closes_expired_prepared_streams(self):
        fake_pipe = MagicMock()
        reclip_app._pending_streams["old"] = {"pipe": fake_pipe, "created": 0.0}
        with patch("app.time.time", return_value=reclip_app.PENDING_STREAM_TTL + 1):
            reclip_app._sweep_pending_streams()
        self.assertNotIn("old", reclip_app._pending_streams)
        fake_pipe.close.assert_called_once()


class ErrorExtractionTests(unittest.TestCase):
    def test_ytdlp_error_prefers_error_line(self):
        stderr = (
            "WARNING: foo\n"
            "ERROR: [TikTok] 123: Log in for access\n"
            "Some trailing noise\n"
        )
        self.assertTrue(reclip_app._ytdlp_error(stderr).startswith("ERROR:"))

    def test_ytdlp_error_falls_back_to_last_line(self):
        stderr = "download failed\nnetwork timeout"
        self.assertEqual(reclip_app._ytdlp_error(stderr), "network timeout")

    def test_instagram_carousel_error_message(self):
        stderr = "ERROR: [Instagram] abc: No video formats found!\nERROR: [Instagram] def: No video formats found!\n"
        url = "https://www.instagram.com/p/DXl9N_GAuCj/"
        msg = reclip_app._info_error(stderr, url)
        self.assertEqual(msg, reclip_app.INSTAGRAM_PHOTO_CAROUSEL_ERROR)
        self.assertNotIn("login", msg.lower())
        self.assertIn("not yet support", msg.lower())

    @patch("app.subprocess.run")
    def test_instagram_carousel_detected_via_playlist_json(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({
                "_type": "playlist",
                "playlist_count": 3,
                "entries": [None, None, None],
            }),
            stderr="",
        )
        stderr = "ERROR: [Instagram] abc: No video formats found!\n"
        url = "https://www.instagram.com/p/test/"
        self.assertEqual(
            reclip_app._instagram_photo_carousel_error(stderr, url),
            reclip_app.INSTAGRAM_PHOTO_CAROUSEL_ERROR,
        )


if __name__ == "__main__":
    unittest.main()
