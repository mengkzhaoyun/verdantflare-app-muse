import json
import os
from pathlib import Path
import subprocess
import unittest
from hashlib import sha256
from unittest.mock import patch

import httpx

from muse_orders import Orders
from muse_video import first_frame_similarity, inspect_video


class VideoTest(unittest.TestCase):
    def setUp(self):
        self.data = b"\x00\x00\x00\x10ftypisom0000"
        self.video = dict(codec_type="video", codec_name="h264", width=720, height=576,
                          sample_aspect_ratio="16:15", duration="5.125", nb_read_frames="123",
                          nb_frames="123", side_data_list=[dict(rotation=-90)])
        self.report = dict(format=dict(tags=dict(major_brand="isom")), streams=[self.video])

    def probe(self, **kwargs):
        with patch("muse_video.shutil.which", return_value="ffprobe"), patch(
                "muse_video.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], kwargs.get("status", 0), json.dumps(self.report).encode(), kwargs.get("error", b""))) as run:
            result = inspect_video(self.data)
            self.assertFalse(Path(run.call_args.args[0][-1]).exists())
            return result

    def test_rotation_and_audio(self):
        info = self.probe()
        self.assertEqual((info["width"], info["height"], info["aspect_ratio"]), (720, 576, "3:4"))
        self.assertEqual((info["frames"], info["duration_ms"], info["rotation"]), (123, 5125, 270))
        self.assertEqual(info["audio_tracks"], [])
        track = dict(codec_type="audio", codec_name="aac", channels=2, nb_read_frames="240")
        self.report["streams"].append(track)
        self.assertEqual(self.probe()["audio_tracks"], [dict(codec="aac", channels=2, frames=240)])
        track["nb_read_frames"] = "0"
        with self.assertRaisesRegex(ValueError, "invalid_video"):
            self.probe()

    def test_reject_incomplete_or_invalid(self):
        for changes in (dict(nb_read_frames="122"), dict(width=0), dict(duration="nan"),
                        dict(duration="-2"), dict(sample_aspect_ratio="1:0"),
                        dict(disposition=dict(attached_pic=1)), dict(side_data_list=[dict(rotation=45)])):
            self.report["streams"] = [dict(self.video, **changes)]
            with self.assertRaisesRegex(ValueError, "invalid_video"):
                self.probe()
        self.report["streams"] = [self.video]
        for options in (dict(error=b"decoder error"), dict(status=1)):
            with self.assertRaisesRegex(ValueError, "invalid_video"):
                self.probe(**options)
        with patch("muse_video.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "video_probe_unavailable"):
                inspect_video(self.data)
        with patch("muse_video.shutil.which", return_value="ffprobe"), patch(
                "muse_video.subprocess.run", side_effect=subprocess.TimeoutExpired("probe", 90)):
            with self.assertRaisesRegex(ValueError, "video_probe_unavailable"):
                inspect_video(self.data)

    def test_first_frame_incompatible_or_ambiguous(self):
        image = dict(width=2048, height=1152, aspect_ratio="16:9", orientation=1)
        film = dict(width=1280, height=720, rotation=90, aspect_ratio="16:9")
        with patch("muse_image.inspect_image", return_value=image), patch(
                "muse_video.inspect_video", return_value=film), patch(
                "muse_video.shutil.which", return_value="ffmpeg"), patch("muse_video.subprocess.run") as run:
            with self.assertRaisesRegex(ValueError, "incompatible_frame_geometry"):
                first_frame_similarity(b"image", b"film")
            run.assert_not_called()
            film["rotation"] = 0
            for line in (b"", b"n:1 Y:1 All:1.2 (inf)", b"n:1 Y:0 All:0.3 (1)\nn:2 Y:0 All:0.1 (1)"):
                run.return_value = subprocess.CompletedProcess([], 0, line, b"")
                with self.assertRaisesRegex(ValueError, "frame_comparison_failed"):
                    first_frame_similarity(b"image", b"film")
            run.side_effect = subprocess.TimeoutExpired("ffmpeg", 90)
            with self.assertRaisesRegex(ValueError, "frame_comparison_unavailable"):
                first_frame_similarity(b"image", b"film")

    def test_matching_headers_are_insufficient(self):
        data = b"not video"
        def response(request):
            return httpx.Response(200, content=data, headers={
                "X-Schema-Version": "1", "X-Call-ID": "call", "X-Output-Index": "0",
                "Content-Type": "video/mp4", "X-Content-SHA256": sha256(data).hexdigest()})
        with httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(response)) as client:
            with self.assertRaisesRegex(ValueError, "invalid_video"):
                Orders(client, "video").result("call")

    @unittest.skipUnless(os.getenv("MUSE_LOCAL_FIXTURES"), "requires archived Muse videos and ffprobe")
    def test_archived_videos(self):
        for file, width, height, aspect, seconds, audio in (
            ("V1-snow-street.mp4", 720, 960, "3:4", 10, True),
            ("V2-lake.mp4", 1280, 720, "16:9", 5, True),
            ("V3-gold.mp4", 1280, 720, "16:9", 5, True),
            ("V3-gold-silent.mp4", 1280, 720, "16:9", 5, False),
            ("V4-iceland-original.mp4", 1280, 720, "16:9", 5, True),
            ("V4-iceland.mp4", 1280, 720, "16:9", 5, False),
        ):
            data = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / file).read_bytes()
            info = inspect_video(data)
            self.assertEqual((info["width"], info["height"], info["aspect_ratio"]), (width, height, aspect))
            self.assertEqual((info["frames"], info["duration_ms"]), (seconds * 24, seconds * 1000))
            self.assertEqual(bool(info["audio_tracks"]), audio)
            with self.assertRaisesRegex(ValueError, "invalid_video"):
                inspect_video(data[:len(data)//2])
