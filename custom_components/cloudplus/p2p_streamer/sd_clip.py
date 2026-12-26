"""Disk-backed, bounded SD recording remux; never writes public media files."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, date
import math
import os
import shutil
import subprocess
import tempfile
from typing import BinaryIO

from .sd_playback import RecordingInterval

MAX_RECORDING_BYTES = 512 * 1024 * 1024
MIN_FREE_BYTES = 128 * 1024 * 1024
AUDIO_RATE = 8000
SILENCE = b"\xff" * AUDIO_RATE


def interval_duration(interval: RecordingInterval) -> int:
    """Return recording duration, including a range crossing midnight."""
    start = datetime.combine(date.min, interval.start)
    end = datetime.combine(date.min, interval.end)
    return int((end - start).total_seconds()) % 86400


@dataclass
class Preview:
    """Private temporary MP4; owns the file until its cache entry expires."""

    file: BinaryIO
    size: int
    frames: int
    codec: str
    audio_samples: int
    duration: float

    def close(self) -> None:
        self.file.close()

    def duplicate_fd(self) -> int:
        return os.dup(self.file.fileno())


class SdClip:
    """Spool one selected recording; use at most bounded disk, not RAM."""

    def __init__(self, interval: RecordingInterval, storage_dir: str | None = None) -> None:
        self.duration = interval_duration(interval)
        if self.duration <= 0:
            raise ValueError("Invalid SD recording duration")
        self._storage_dir = storage_dir or tempfile.gettempdir()
        self._video: BinaryIO | None = None
        self._audio: BinaryIO | None = None
        self._video_bytes = 0
        self.audio_samples = 0
        self.frames = 0
        self.done = False
        self.failed = False
        self._first_ts: int | None = None
        self._last_ts: int | None = None
        self._audio_packets = 0

    def _open(self) -> None:
        if self._video is None:
            self._video = tempfile.TemporaryFile(dir=self._storage_dir)
            self._audio = tempfile.TemporaryFile(dir=self._storage_dir)

    def close(self) -> None:
        for fd in (self._video, self._audio):
            if fd is not None:
                fd.close()
        self._video = self._audio = None

    def _reserve(self, size: int) -> bool:
        # Reserve space for the raw and remuxed file simultaneously.
        total = self._video_bytes + self.audio_samples + size
        if total > MAX_RECORDING_BYTES or shutil.disk_usage(self._storage_dir).free < (
            MIN_FREE_BYTES + total + 8 * 1024 * 1024
        ):
            self.failed = self.done = True
            return False
        return True

    @property
    def media_span(self) -> float:
        if self._first_ts is None or self._last_ts is None:
            return 0
        return ((self._last_ts - self._first_ts) & 0xFFFFFFFF) / 1000

    @property
    def complete(self) -> bool:
        # The final frame is normally just before the reported wall-time end.
        return not self.failed and self.frames >= 2 and self.media_span >= max(
            0.1, self.duration - 0.5
        )

    def add_video(self, data: bytes, timestamp_ms: int | None) -> None:
        """Write accepted video from recovery keyframe to selected interval end."""
        if self.done or not data:
            return
        if timestamp_ms is not None:
            timestamp_ms &= 0xFFFFFFFF
            if self._first_ts is None:
                self._first_ts = timestamp_ms
            elapsed = (timestamp_ms - self._first_ts) & 0xFFFFFFFF
            if elapsed >= self.duration * 1000:
                self.done = True
                return
            self._last_ts = timestamp_ms
        if not self._reserve(len(data)):
            return
        self._open()
        assert self._video is not None
        self._video.write(data)
        self._video_bytes += len(data)
        self.frames += 1

    def add_audio(self, data: bytes, timestamp_ms: int | None) -> None:
        """Align camera G.711 µ-law with video timestamps in 8 kHz samples."""
        if self.done or not data or self._first_ts is None or self._audio is None:
            return
        start = self.audio_samples
        if timestamp_ms is not None:
            delta = ((timestamp_ms - self._first_ts + 0x80000000) & 0xFFFFFFFF) - 0x80000000
            # Ignore a packet outside the requested recording.
            if delta < -1000 or delta >= self.duration * 1000:
                return
            start = round(delta * AUDIO_RATE / 1000)
        if start < self.audio_samples:
            data = data[self.audio_samples - start:]
            start = self.audio_samples
        data = data[:max(0, self.duration * AUDIO_RATE - start)]
        if not data:
            return
        gap = start - self.audio_samples
        if not self._reserve(gap + len(data)):
            return
        while gap:
            count = min(gap, len(SILENCE))
            self._audio.write(SILENCE[:count])
            gap -= count
        self._audio.write(data)
        self.audio_samples = start + len(data)
        self._audio_packets += 1

    def render(self, codec: str) -> Preview:
        """Remux original video + available AAC audio in a private file."""
        if not self.complete or self._video is None or codec not in ("h264", "hevc"):
            raise RuntimeError("SD recording incomplete or unsupported")
        fps = (self.frames - 1) / self.media_span
        if not math.isfinite(fps) or not 1 <= fps <= 60:
            raise RuntimeError("SD video clock invalid")
        self._video.flush()
        self._video.seek(0)
        output = tempfile.TemporaryFile(dir=self._storage_dir)
        inputs = [self._video.fileno()]
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", codec,
            "-framerate", f"{fps:.4f}", "-i", f"/proc/self/fd/{inputs[0]}",
        ]
        if self._audio_packets and self._audio is not None:
            target_samples = min(self.duration * AUDIO_RATE, round(self.frames / fps * AUDIO_RATE))
            if self.audio_samples > target_samples:
                self._audio.truncate(target_samples)
                self.audio_samples = target_samples
            elif self.audio_samples < target_samples:
                gap = target_samples - self.audio_samples
                if not self._reserve(gap):
                    output.close()
                    raise RuntimeError("Insufficient SD recording cache space")
                while gap:
                    count = min(gap, len(SILENCE))
                    self._audio.write(SILENCE[:count])
                    gap -= count
            self._audio.flush()
            self._audio.seek(0)
            inputs.append(self._audio.fileno())
            cmd.extend(["-f", "mulaw", "-ar", str(AUDIO_RATE), "-ac", "1",
                        "-i", f"/proc/self/fd/{inputs[-1]}",
                        "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac",
                        "-ar", "16000", "-b:a", "32k"])
        else:
            cmd.extend(["-map", "0:v:0", "-an"])
        cmd.extend(["-c:v", "copy"])
        if codec == "hevc":
            cmd.extend(["-tag:v", "hvc1"])
        # Fragmented MP4 is playable progressively, range requests are supported.
        cmd.extend(["-movflags", "frag_keyframe+empty_moov+default_base_moof",
                    "-fs", str(MAX_RECORDING_BYTES + 8 * 1024 * 1024),
                    "-f", "mp4", "pipe:1"])
        try:
            subprocess.run(
                cmd, stdout=output, pass_fds=tuple(inputs), stderr=subprocess.DEVNULL,
                check=True, timeout=max(30, min(self.duration * 2 + 20, 1800)),
            )
            size = os.fstat(output.fileno()).st_size
            header = os.pread(output.fileno(), min(size, 65536), 0)
            if (size >= MAX_RECORDING_BYTES + 8 * 1024 * 1024
                    or b"ftyp" not in header[:32] or b"moov" not in header
                    or size <= len(header) and b"mdat" not in header):
                raise RuntimeError("Invalid or oversized SD MP4")
            return Preview(output, size, self.frames, codec, self.audio_samples,
                           self.frames / fps)
        except (OSError, subprocess.SubprocessError, RuntimeError):
            output.close()
            raise RuntimeError("Could not remux complete SD recording") from None
