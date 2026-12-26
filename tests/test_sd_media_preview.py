"""SD media selection and actual offline, synthetic MP4 remux tests."""

from datetime import date, time, datetime
import json
import shutil
import struct
import subprocess
import unittest

from test_sd_query import query_module, sd, _response
from custom_components.cloudplus.p2p_streamer.sd_clip import SdClip, interval_duration


class SelectedRecordingTest(unittest.TestCase):
    def make(self):
        self.now = 10.0
        self.sent = []
        self.interval = sd.RecordingInterval(time(8, 15), time(8, 15, 20))
        self.query = query_module.SdQuery(
            date(2030, 5, 24), by_month=False, http_password="synthetic",
            signer=lambda *_: "a" * 32, month_first=True,
            selected_interval=self.interval, playback=True, clock=lambda: self.now,
        )
        self.addCleanup(self.query.clip.close)
        self.query.start(self.sent.append)

    def test_exact_recording_not_latest(self):
        self.make()
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response(["081500-081520", "090000-090020"], sequence=1))
        self.assertEqual(self.sent[2][8:16], struct.pack(">II", 2, 0x131A))
        self.assertEqual(self.sent[2][52:], sd.build_playback_start(
            datetime(2030, 5, 24, 8, 15)))
        self.query.clip.add_video(b"fake fixture", 1000)
        self.query.observe_playback_media(10, 100, True)
        self.assertTrue(self.query.playback_active)  # not the 10-frame diagnostic
        self.query.clip.add_video(b"outside fixture", 21000)
        self.query.observe_playback_media(1, 15, False)
        self.assertFalse(self.query.playback_active)
        self.assertEqual(self.sent[3][52:], sd.build_playback_stop())

    def test_stalled_long_recording_stops(self):
        self.make()
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response(["081500-081520"], sequence=1))
        self.now += 12.1
        self.query.expire()
        self.assertFalse(self.query.playback_active)
        self.assertEqual(self.sent[3][52:], sd.build_playback_stop())

    def test_cancelled_playback_stops(self):
        self.make()
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response(["081500-081520"], sequence=1))
        self.query._cancelled = lambda: True
        self.query.expire()
        self.assertFalse(self.query.playback_active)
        self.assertTrue(self.query.clip.failed)
        self.now += 1
        self.query.expire()
        self.assertTrue(self.query.done)

    def test_removed_recording_never_starts(self):
        self.make()
        self.query.feed(_response([1] * 24 + [0] * 7))
        self.query.feed(_response(["090000-090020"], sequence=1))
        self.assertTrue(self.query.done)
        self.assertEqual(self.query.diagnostics["playback"], "recording_missing")
        self.assertEqual(len(self.sent), 2)

    def test_unlisted_day_does_not_fallback(self):
        self.make()
        self.query.feed(_response([1] * 23 + [0] * 8))
        self.assertEqual(self.query.result(), ())
        self.assertEqual(len(self.sent), 1)

    def test_month_only_returns_days(self):
        query = query_module.SdQuery(
            date(2030, 5, 1), by_month=True, http_password="synthetic",
            signer=lambda *_: "a" * 32,
        )
        sent = []
        query.start(sent.append)
        query.feed(_response([1] * 24 + [0] * 7))
        self.assertEqual(len(query.result()), 24)
        self.assertEqual(len(sent), 1)


class ClipTest(unittest.TestCase):
    def test_bounds_and_timestamp_wrap(self):
        interval = sd.RecordingInterval(time(23, 59, 50), time(0, 0, 5))
        self.assertEqual(interval_duration(interval), 15)
        clip = SdClip(interval)
        self.addCleanup(clip.close)
        clip.add_video(b"some fixture", 0xFFFFFF00)
        clip.add_video(b"another fixture", 0x40)
        self.assertEqual(clip.frames, 2)
        clip.add_video(b"outside interval", 18000)
        self.assertTrue(clip.done)
        self.assertEqual(clip.frames, 2)

    def test_recording_not_capped_at_thirty_seconds(self):
        clip = SdClip(sd.RecordingInterval(time(8), time(9)))
        self.addCleanup(clip.close)
        self.assertEqual(clip.duration, 3600)
        clip.add_video(b"x", 1000)
        clip.add_video(b"x", 31000)
        self.assertFalse(clip.done)
        self.assertEqual(clip.frames, 2)

    def test_partial_recording_rejected(self):
        clip = SdClip(sd.RecordingInterval(time(8), time(8, 1)))
        self.addCleanup(clip.close)
        clip.add_video(b"x", 1000)
        clip.add_video(b"x", 1100)
        with self.assertRaises(RuntimeError):
            clip.render("h264")

    def test_audio_alignment_and_overlap(self):
        clip = SdClip(sd.RecordingInterval(time(8), time(8, 0, 2)))
        self.addCleanup(clip.close)
        clip.add_video(b"x", 1000)
        clip.add_audio(b"\x80" * 800, 1100)
        clip.add_audio(b"\x80" * 800, 1150)
        self.assertEqual(clip.audio_samples, 2000)
        clip._audio.flush()
        clip._audio.seek(0)
        self.assertEqual(clip._audio.read(800), b"\xff" * 800)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                         "FFmpeg unavailable")
    def test_actual_mp4_remux(self):
        # Encode synthetic colour frames only; no real camera content.
        for codec, encoder in (("h264", "libx264"), ("hevc", "libx265")):
            with self.subTest(codec=codec):
                raw = subprocess.run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                    "-i", "color=c=blue:s=64x64:r=10:d=32",
                    "-c:v", encoder, "-threads", "1",
                    *([] if codec == "h264" else ["-x265-params", "pools=1:frame-threads=1"]),
                    "-f", codec, "pipe:1",
                ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   check=True, timeout=15).stdout
                clip = SdClip(sd.RecordingInterval(time(8), time(8, 0, 32)))
                self.addCleanup(clip.close)
                # Synthetic stream preserves raw bytes; exact 10 fps fixture.
                for i in range(320):
                    clip.add_video(raw[i*len(raw)//320:(i+1)*len(raw)//320], 1000+i*100)
                    clip.add_audio(b"\x80" * 800, 1000+i*100)
                video = clip.render(codec)
                self.addCleanup(video.close)
                video.file.seek(0)
                data = video.file.read()
                probed = subprocess.run([
                    "ffprobe", "-v", "error", "-count_packets", "-show_streams", "-of", "json", "pipe:0",
                ], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                   check=True, timeout=15)
                info = json.loads(probed.stdout)
                self.assertEqual(info["streams"][0]["codec_name"], codec)
                self.assertEqual(len(info["streams"]), 2)
                self.assertEqual(info["streams"][1]["codec_name"], "aac")
                self.assertGreater(int(info["streams"][1]["nb_read_packets"]), 200)
                self.assertGreater(float(info["streams"][1]["duration"]), 31)
                self.assertGreater(float(info["streams"][0]["duration"]), 31)
                # Decode the output to confirm the synthetic clip is playable.
                subprocess.run([
                    "ffmpeg", "-hide_banner", "-v", "error", "-xerror",
                    "-i", "pipe:0", "-f", "null", "-",
                ], input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
