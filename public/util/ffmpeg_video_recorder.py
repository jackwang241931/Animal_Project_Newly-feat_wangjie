"""Segmented HEVC/Matroska recording with durable capture-frame indexes."""
from __future__ import annotations

import csv
import json
import math
import os
import shutil
import subprocess
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import cv2
from loguru import logger
from public.entity.MyQThread import MyQThread

FRAME_COLUMNS = (
    "group_id", "cage_number", "a_path", "b_path", "a_frame_idx", "b_frame_idx",
    "a_monotonic_ns", "a_utc_ns", "b_monotonic_ns", "b_utc_ns", "delta_ns",
    "a_capture_frame_id", "a_camera_session_id",
)
SEGMENT_COLUMNS = (
    "event", "group_id", "cage_number", "camera_id", "path", "segment_index",
    "start_monotonic_ns", "end_monotonic_ns", "start_utc_ns", "end_utc_ns",
    "frame_count", "byte_count", "status", "encoder_return_code",
)


@dataclass(frozen=True)
class FFmpegVideoRecorderConfig:
    ffmpeg_path: str = ""
    output_dir_name: str = "video"
    fps: float = 10.0
    width: int = 640
    height: int = 360
    encoder: str = "libx265"
    rate_control: str = "crf"
    crf: float = 26.0
    bitrate_kbps: int = 100
    maxrate_kbps: int = 120
    bufsize_kbps: int = 240
    preset: str = "superfast"
    keyframe_seconds: float = 2.0
    bframes: int = 0
    encoder_threads: int = 1
    segment_seconds: float = 600.0
    fsync_interval_seconds: float = 5.0
    max_pending_frames: int = 128
    close_timeout_seconds: float = 10.0
    stats_interval_seconds: float = 5.0


@dataclass(frozen=True)
class _CapturedFrame:
    cage_number: int
    frame: Any
    monotonic_ns: int
    utc_ns: int
    capture_frame_id: int | None
    camera_session_id: int | None


@dataclass
class _WriterState:
    cage_number: int
    segment_index: int
    path: Path
    relative_path: str
    process: Any
    start_monotonic_ns: int
    start_utc_ns: int
    end_monotonic_ns: int | None = None
    end_utc_ns: int | None = None
    frame_count: int = 0


def find_ffmpeg_executable(configured_path: str = "") -> str:
    configured_path = str(configured_path or "").strip().strip('"')
    if configured_path and os.path.isfile(configured_path):
        return os.path.abspath(configured_path)
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return os.path.abspath(system_ffmpeg)
    try:
        import imageio_ffmpeg
        bundled_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled_ffmpeg and os.path.isfile(bundled_ffmpeg):
            return os.path.abspath(bundled_ffmpeg)
    except Exception:
        pass
    return ""


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)


def _utc_text(utc_ns: int | None) -> str | None:
    if utc_ns is None:
        return None
    seconds, nanos = divmod(utc_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{nanos:09d}Z"


class FFmpegVideoRecorderThread(MyQThread):
    """Each cage is one single-camera group; stale frames are never repeated.

    (a_path, a_frame_idx) identifies an encoded frame. B fields/delta_ns stay
    empty. Capture timestamps are integers, never reconstructed from video FPS.
    """

    def __init__(self, config: FFmpegVideoRecorderConfig, session_timestamp: float | None = None,
                 diagnostic_callback: Callable[[str, str], None] | None = None, recovery_root: str = ""):
        super().__init__(name="deep_camera_ffmpeg_video_recorder")
        self.config = config
        self.ffmpeg_executable = find_ffmpeg_executable(config.ffmpeg_path)
        self.session_timestamp = float(session_timestamp or time.time())
        self.diagnostic_callback = diagnostic_callback
        # Keep the existing constructor argument; previous recordings are
        # never rewritten by the new recorder.
        self.storage_root = Path(recovery_root) if recovery_root else None
        output_name = Path(config.output_dir_name or "video")
        if output_name.is_absolute() or ".." in output_name.parts:
            raise ValueError("video_dir must be a relative directory inside camera storage")
        self.output_dir_name = str(output_name)
        self.width = max(2, int(config.width) // 2 * 2)
        self.height = max(2, int(config.height) // 2 * 2)
        self.fps = max(float(config.fps), 0.1)
        self.rate_control = str(config.rate_control).strip().lower()
        if self.rate_control not in {"crf", "abr"}:
            raise ValueError("video_rate_control must be crf or abr")
        if not math.isfinite(config.crf) or not 0 <= config.crf <= 51:
            raise ValueError("video_crf must be between 0 and 51")
        if not math.isfinite(config.keyframe_seconds) or config.keyframe_seconds <= 0:
            raise ValueError("video_keyframe_seconds must be positive")
        if not 0 <= config.bframes <= 16:
            raise ValueError("video_bframes must be between 0 and 16")
        self.keyframe_frames = max(1, round(self.fps * config.keyframe_seconds))
        self.segment_ns = max(1, int(float(config.segment_seconds) * 1_000_000_000))
        self.fsync_interval_seconds = max(0.01, float(config.fsync_interval_seconds))
        self.max_pending_frames = max(1, int(config.max_pending_frames))
        self.pending_lock = threading.Lock()
        self.pending_frames: deque[_CapturedFrame] = deque()
        self.next_frame_due_ns: dict[int, int] = {}
        self.submitted_frames = Counter()
        self.sampled_out_frames = Counter()
        self.dropped_frames = Counter()
        self.recorded_frames = Counter()
        self.segment_numbers = Counter()
        self.writer_states: dict[int, _WriterState] = {}
        self.disabled_cages: set[int] = set()
        self.errors: list[str] = []
        self.session_dir: Path | None = None
        self.start_utc_ns: int | None = None
        self.end_utc_ns: int | None = None
        self._frames_stream = self._segments_stream = self._encoder_log = None
        self._frames_writer = self._segments_writer = None
        self._availability_error = ""
        self._available: bool | None = None
        self._last_sync = time.monotonic()
        self._last_stats = time.monotonic()
        self._finished = False
        self.finalization_succeeded = False
        self.accepting_frames = bool(self.ffmpeg_executable)

    @property
    def availability_error(self) -> str:
        self.available
        return self._availability_error

    @property
    def available(self) -> bool:
        if self._available is None:
            self._available = False
            if not self.ffmpeg_executable:
                self._availability_error = "ffmpeg executable was not found"
            elif self.config.encoder != "libx265" and not self.config.encoder.startswith("hevc_"):
                self._availability_error = "video_encoder must be an HEVC/H.265 encoder"
            elif self.rate_control == "crf" and self.config.encoder != "libx265":
                self._availability_error = "CRF mode requires video_encoder=libx265"
            else:
                try:
                    result = subprocess.run(
                        [self.ffmpeg_executable, "-hide_banner", "-encoders"],
                        capture_output=True, timeout=10, creationflags=_creation_flags(),
                    )
                    self._available = result.returncode == 0 and any(
                        len(fields := line.split()) >= 2 and fields[1] == self.config.encoder
                        for line in result.stdout.decode(errors="replace").splitlines()
                    )
                    if not self._available:
                        self._availability_error = f"HEVC encoder {self.config.encoder} is unavailable"
                except Exception as error:
                    self._availability_error = str(error)
            self.accepting_frames = self.accepting_frames and bool(self._available) and not self._stop_requested
        return self._available

    def _emit_diagnostic(self, event: str, message: str) -> None:
        if self.diagnostic_callback is not None:
            try:
                self.diagnostic_callback(event, message)
            except Exception as error:
                logger.debug(f"video recorder diagnostic callback failed: {error}")

    def _error(self, message: str) -> None:
        self.errors.append(str(message))
        logger.error(message)
        self._emit_diagnostic("video_record_failed", str(message))

    def submit_frame(self, cage_number: int, cage_path: str, frame, timestamp: float | None = None, *,
                     capture_monotonic_ns: int | None = None, capture_utc_ns: int | None = None,
                     frame_id: int | None = None, camera_session_id: int | None = None) -> bool:
        if frame is None:
            return False
        cage_number = int(cage_number)
        if not 1 <= cage_number <= 8:
            raise ValueError("visible-camera cage number must be 1..8")
        monotonic_ns = int(capture_monotonic_ns if capture_monotonic_ns is not None else time.monotonic_ns())
        utc_ns = int(capture_utc_ns if capture_utc_ns is not None else time.time_ns())
        with self.pending_lock:
            if not self.accepting_frames or cage_number in self.disabled_cages:
                return False
            if self.storage_root is None:
                self.storage_root = Path(cage_path).parent
            self.submitted_frames[cage_number] += 1
            interval_ns = max(1, int(1_000_000_000 / self.fps))
            due_ns = self.next_frame_due_ns.get(cage_number, monotonic_ns)
            if monotonic_ns < due_ns:
                self.sampled_out_frames[cage_number] += 1
                return False
            if len(self.pending_frames) >= self.max_pending_frames:
                self.dropped_frames[cage_number] += 1
                return False
            # Keep the sampling cadence anchored to scheduled capture times.
            # Anchoring to the last received frame would accumulate UVC jitter.
            self.next_frame_due_ns[cage_number] = due_ns + (
                (monotonic_ns - due_ns) // interval_ns + 1
            ) * interval_ns
            # Only recording pixels are reduced here; capture/trajectory retain
            # their full-resolution array. Buffering 640x360 frames also bounds
            # memory during simultaneous segment rotation across eight cages.
            recording_frame = cv2.resize(frame, (self.width, self.height), interpolation=cv2.INTER_AREA)
            self.pending_frames.append(_CapturedFrame(
                cage_number, recording_frame, monotonic_ns, utc_ns, frame_id, camera_session_id,
            ))
        return True

    def stop(self):
        with self.pending_lock:
            self.accepting_frames = False
        super().stop()

    def run(self):
        self._running = not self._stop_requested
        try:
            if not self.available:
                raise RuntimeError(self.availability_error)
            if self.storage_root is None:
                raise ValueError("camera recording storage root is missing")
            self._ensure_session()
            self._emit_diagnostic("video_record_started", f"codec=HEVC, container=MKV, output={self.session_dir}")
            while True:
                with self.pending_lock:
                    pending = bool(self.pending_frames)
                if not pending and (self._stop_requested or not self._running or self.isInterruptionRequested()):
                    break
                self.dosomething()
        except Exception as error:
            self._error(f"video recording session failed: {error}")
        finally:
            with self.pending_lock:
                self.accepting_frames = False
            self._finish_session()
            self._running = False

    def _ensure_session(self) -> None:
        if self.session_dir is not None:
            return
        if self.storage_root is None:
            raise ValueError("camera recording storage root is missing")
        parent = self.storage_root / self.output_dir_name
        parent.mkdir(parents=True, exist_ok=True)
        stem = datetime.fromtimestamp(self.session_timestamp, timezone.utc).strftime("capture_%Y%m%dT%H%M%S_%fZ")
        number = 1
        while True:
            directory = parent / (stem if number == 1 else f"{stem}_{number}")
            try:
                directory.mkdir()
                break
            except FileExistsError:
                number += 1
        self.start_utc_ns = time.time_ns()
        self._frames_stream = (directory / "frames.csv").open("w", newline="", encoding="utf-8-sig")
        self._segments_stream = (directory / "video_segments.csv").open("w", newline="", encoding="utf-8-sig")
        self._frames_writer = csv.DictWriter(self._frames_stream, fieldnames=FRAME_COLUMNS)
        self._segments_writer = csv.DictWriter(self._segments_stream, fieldnames=SEGMENT_COLUMNS)
        self._frames_writer.writeheader()
        self._segments_writer.writeheader()
        self._encoder_log = (directory / "encoder_errors.log").open("ab", buffering=0)
        self.session_dir = directory
        self._sync_metadata(force=True)

    def dosomething(self):
        with self.pending_lock:
            packet = self.pending_frames.popleft() if self.pending_frames else None
        if packet is not None:
            self._ensure_session()
            if packet.cage_number not in self.disabled_cages:
                try:
                    self._record_frame(packet)
                except Exception as error:
                    self.disabled_cages.add(packet.cage_number)
                    self._error(f"video write failed: cage={packet.cage_number}, reason={error}")
                    self._close_writer(packet.cage_number, failed=True)
        else:
            time.sleep(0.002)
        self._sync_metadata()
        now = time.monotonic()
        if now - self._last_stats >= max(1.0, self.config.stats_interval_seconds):
            self._emit_diagnostic("video_record_runtime", json.dumps(self._counters(), ensure_ascii=False))
            self._last_stats = now

    def _record_frame(self, packet: _CapturedFrame) -> None:
        state = self.writer_states.get(packet.cage_number)
        if state is not None and packet.monotonic_ns - state.start_monotonic_ns >= self.segment_ns:
            self._close_writer(packet.cage_number)
            if packet.cage_number in self.disabled_cages:
                return
            state = None
        if state is None:
            state = self._open_writer(packet)
            self.writer_states[packet.cage_number] = state
        if state.process.poll() is not None:
            raise RuntimeError(f"encoder exited early (code {state.process.returncode}); see encoder_errors.log")
        image = packet.frame
        if image.ndim != 3 or image.shape[2] != 3 or image.dtype.name != "uint8":
            raise ValueError("video input must be a uint8 BGR image")
        data = memoryview(image.tobytes())
        while data:
            written = state.process.stdin.write(data)
            if not written:
                raise OSError("encoder pipe closed during frame write")
            data = data[written:]
        row = dict.fromkeys(FRAME_COLUMNS, "")
        row.update(
            group_id=packet.cage_number, cage_number=packet.cage_number,
            a_path=state.relative_path, a_frame_idx=state.frame_count,
            a_monotonic_ns=packet.monotonic_ns, a_utc_ns=packet.utc_ns,
            a_capture_frame_id=packet.capture_frame_id if packet.capture_frame_id is not None else "",
            a_camera_session_id=packet.camera_session_id if packet.camera_session_id is not None else "",
        )
        state.frame_count += 1
        state.end_monotonic_ns, state.end_utc_ns = packet.monotonic_ns, packet.utc_ns
        self._frames_writer.writerow(row)
        self._frames_stream.flush()
        self.recorded_frames[packet.cage_number] += 1

    def _open_writer(self, packet: _CapturedFrame) -> _WriterState:
        cage = packet.cage_number
        self.segment_numbers[cage] += 1
        index = self.segment_numbers[cage]
        relative = Path(f"group_{cage}") / "camera_0" / f"seg_{index:06d}.mkv"
        path = self.session_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        command = [
            self.ffmpeg_executable, "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s:v", f"{self.width}x{self.height}",
            "-r", f"{self.fps:g}", "-i", "pipe:0", "-an", "-c:v", self.config.encoder,
            "-preset", self.config.preset,
        ]
        if self.rate_control == "crf":
            command += ["-crf", f"{self.config.crf:g}"]
        else:
            command += [
                "-b:v", f"{max(1, self.config.bitrate_kbps)}k",
                "-maxrate", f"{max(self.config.bitrate_kbps, self.config.maxrate_kbps)}k",
                "-bufsize", f"{max(self.config.maxrate_kbps, self.config.bufsize_kbps)}k",
            ]
        command += [
            "-g", str(self.keyframe_frames), "-keyint_min", str(self.keyframe_frames),
            "-bf", str(self.config.bframes), "-threads", str(max(1, self.config.encoder_threads)),
            "-pix_fmt", "yuv420p",
        ]
        if self.config.encoder == "libx265":
            command += ["-x265-params", (
                f"pools=none:frame-threads={max(1, self.config.encoder_threads)}:log-level=error:"
                f"keyint={self.keyframe_frames}:min-keyint={self.keyframe_frames}:scenecut=0:"
                f"bframes={self.config.bframes}"
            )]
        command += ["-flush_packets", "1", "-cluster_time_limit", "1000", "-f", "matroska", "-y", str(path)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=self._encoder_log, bufsize=0, creationflags=_creation_flags())
        state = _WriterState(cage, index, path, relative.as_posix(), process, packet.monotonic_ns, packet.utc_ns)
        self._segment_event(state, "opened", "open")
        return state

    def _segment_event(self, state: _WriterState, event: str, status: str, code=None) -> None:
        self._segments_writer.writerow({
            "event": event, "group_id": state.cage_number, "cage_number": state.cage_number,
            "camera_id": 0, "path": state.relative_path, "segment_index": state.segment_index,
            "start_monotonic_ns": state.start_monotonic_ns, "end_monotonic_ns": state.end_monotonic_ns,
            "start_utc_ns": state.start_utc_ns, "end_utc_ns": state.end_utc_ns,
            "frame_count": state.frame_count, "byte_count": state.path.stat().st_size if state.path.exists() else 0,
            "status": status, "encoder_return_code": code,
        })
        self._segments_stream.flush()

    def _close_writer(self, cage: int, failed=False) -> None:
        state = self.writer_states.pop(cage, None)
        if state is None:
            return
        try:
            state.process.stdin.close()
        except (BrokenPipeError, OSError):
            failed = True
        try:
            code = state.process.wait(timeout=max(0.1, self.config.close_timeout_seconds))
        except subprocess.TimeoutExpired:
            state.process.kill()
            code = state.process.wait(timeout=2)
            failed = True
        failed = failed or code != 0 or not state.path.exists() or state.path.stat().st_size == 0
        if not failed:
            try:
                with state.path.open("r+b") as stream:
                    os.fsync(stream.fileno())
            except OSError as error:
                failed = True
                self._error(f"video segment sync failed: {state.relative_path}, reason={error}")
        if failed:
            self.disabled_cages.add(cage)
            self._error(f"video segment seal failed: {state.relative_path}, code={code}; see encoder_errors.log")
        self._segment_event(state, "closed", "failed" if failed else "sealed", code)
        self._sync_metadata(force=True)

    def _counters(self) -> dict:
        with self.pending_lock:
            return {
                "submitted_frames": dict(self.submitted_frames), "recorded_frames": dict(self.recorded_frames),
                "sampled_out_frames": dict(self.sampled_out_frames), "queue_dropped_frames": dict(self.dropped_frames),
                "pending_frames": len(self.pending_frames),
            }

    def _write_capture_meta(self) -> None:
        if self.session_dir is None:
            return
        meta = {
            "format_version": 1, "layout": "single_camera_per_cage", "codec": "HEVC/H.265",
            "container": "Matroska", "encoder": self.config.encoder, "ffmpeg_path": self.ffmpeg_executable,
            "width": self.width, "height": self.height, "fps": self.fps,
            "rate_control": self.rate_control, "preset": self.config.preset,
            "crf": self.config.crf if self.rate_control == "crf" else None,
            "target_bitrate_kbps": self.config.bitrate_kbps if self.rate_control == "abr" else None,
            "maxrate_kbps": self.config.maxrate_kbps if self.rate_control == "abr" else None,
            "bufsize_kbps": self.config.bufsize_kbps if self.rate_control == "abr" else None,
            "keyframe_interval_seconds": self.config.keyframe_seconds,
            "keyframe_interval_frames": self.keyframe_frames, "bframes": self.config.bframes,
            "segment_seconds": self.config.segment_seconds, "fsync_interval_seconds": self.fsync_interval_seconds,
            "start_utc_ns": self.start_utc_ns, "end_utc_ns": self.end_utc_ns,
            "start_utc": _utc_text(self.start_utc_ns), "end_utc": _utc_text(self.end_utc_ns),
            "timestamp_source": "host_after_capture_read", "frame_index_scope": "zero_based_per_segment",
            "sampling": "capture_monotonic_ns; no repeated frames",
            "status": ("failed" if self.errors else "completed_with_drops" if any(self.dropped_frames.values())
                       else "completed") if self._finished else "recording",
            "camera_groups": [{"group_id": cage, "cage_number": cage, "a_camera_id": 0, "b_camera_id": None}
                              for cage in sorted(self.segment_numbers)],
            "segment_counts": dict(self.segment_numbers), "counters": self._counters(), "errors": self.errors,
        }
        temporary = self.session_dir / "capture_meta.json.tmp"
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(meta, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.session_dir / "capture_meta.json")

    def _sync_metadata(self, force=False) -> None:
        if self.session_dir is None:
            return
        now = time.monotonic()
        if not force and now - self._last_sync < self.fsync_interval_seconds:
            return
        for stream in (self._frames_stream, self._segments_stream):
            stream.flush()
            os.fsync(stream.fileno())
        self._write_capture_meta()
        self._last_sync = now

    def _finish_session(self) -> None:
        if self._finished:
            return
        try:
            for cage in list(self.writer_states):
                try:
                    self._close_writer(cage)
                except Exception as error:
                    self._error(f"video close failed: cage={cage}, reason={error}")
            self.end_utc_ns = time.time_ns()
            self._finished = True
            self._sync_metadata(force=True)
            self.finalization_succeeded = self.session_dir is not None and not self.errors
            self._emit_diagnostic("video_record_finalized", f"output={self.session_dir}, success={self.finalization_succeeded}")
        except Exception as error:
            self._error(f"video metadata finalization failed: {error}")
        finally:
            for stream in (self._frames_stream, self._segments_stream, self._encoder_log):
                if stream is not None:
                    stream.close()
