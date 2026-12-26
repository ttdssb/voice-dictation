"""Continuous hands-free Voice Activity Detection (Auto-Sense) listener.

Streams microphone audio (preferring the deduplicated WASAPI native-rate
default microphone matching ``AudioRecorder``) through click-free overlap-save
resampling to 16 kHz, stateful 70 Hz DC/rumble high-pass filtering, and
stateful Silero VAD ONNX (via ``faster_whisper.vad``) on CPU (<1% load,
rejecting keyboard clicks and fan noise).

Features:
- Dual-threshold hysteresis (default onset 0.45 / sustain 0.25) so soft
  Chinese syllables and natural tone dips never prematurely split a sentence.
- ~450 ms pre-roll ring buffer (480 ms) + ~200 ms trailing pad (224 ms) so
  sentence starts and endings are never clipped.
- Default 1.0 s end-of-speech silence window (configurable via
  ``silence_duration_s`` / ``set_silence_duration``).
- Gentle ~150 ms ``should_listen()`` polling while idle so VAD stays inactive
  outside text input boxes.
- Deterministic ``process_chunk(audio_16k_chunk)`` entry point for unit tests.
"""

from __future__ import annotations

from collections import deque
import logging
import math
import queue
import threading
import time
from typing import Callable

import numpy as np
from scipy.signal import butter, resample_poly, sosfilt, sosfilt_zi
import sounddevice as sd

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
VAD_FRAME_SAMPLES = 512  # 32 ms @ 16 kHz (native Silero VAD frame size)
_SILERO_CONTEXT_SAMPLES = 64
_FRAME_DURATION_MS = VAD_FRAME_SAMPLES * 1000.0 / TARGET_SAMPLE_RATE  # 32.0 ms
_PRE_ROLL_MS = 450.0
_PRE_ROLL_FRAMES = max(1, math.ceil(_PRE_ROLL_MS / _FRAME_DURATION_MS))  # 15 frames = 480 ms
_TRAILING_PAD_MS = 200.0
_TRAILING_PAD_FRAMES = max(1, math.ceil(_TRAILING_PAD_MS / _FRAME_DURATION_MS))  # 7 frames = 224 ms
_MAX_CONFIRM_GAP_FRAMES = 4  # ~128 ms brief dip tolerance during speech onset confirmation
_HIGHPASS_CUTOFF_HZ = 70.0
_LISTEN_POLL_INTERVAL_S = 0.15
_LISTEN_POLL_INTERVAL_SAMPLES = int(round(_LISTEN_POLL_INTERVAL_S * TARGET_SAMPLE_RATE))


def _rms_to_level(rms: float) -> float:
    """Map raw audio RMS into a smooth perceptual 0.0-1.0 level for the UI."""
    if rms <= 1e-5:
        return 0.0
    db = 20.0 * math.log10(max(rms, 1e-6))
    normalized = (db + 52.0) / 42.0
    return float(max(0.0, min(1.0, normalized)))


def _normalize_to_mono_float32(chunk: np.ndarray) -> np.ndarray:
    """Convert arbitrary 1D/2D audio array into contiguous 1D float32 in [-1, 1]."""
    arr = np.asarray(chunk)
    if arr.size == 0:
        return np.empty(0, dtype=np.float32)

    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        scale = float(max(abs(info.min), abs(info.max)))
        arr = arr.astype(np.float32) / scale
    elif arr.dtype != np.float32:
        arr = arr.astype(np.float32, copy=False)

    if arr.ndim == 2:
        if arr.shape[1] > 1:
            arr = np.mean(arr, axis=1, dtype=np.float32)
        else:
            arr = arr[:, 0]
    elif arr.ndim > 2:
        arr = arr.reshape(-1)

    return np.ascontiguousarray(arr, dtype=np.float32)


class _StreamingResampler:
    """Click-free overlap-save polyphase resampler to 16 kHz mono float32."""

    def __init__(self, src_rate: int, dst_rate: int = TARGET_SAMPLE_RATE) -> None:
        self._src_rate = int(src_rate)
        self._dst_rate = int(dst_rate)
        gcd = math.gcd(self._dst_rate, self._src_rate)
        self._up = self._dst_rate // gcd
        self._down = self._src_rate // gcd
        # Half-length of resample_poly's default Kaiser FIR is 10 * max(up, down) in upsampled domain.
        # Choose symmetric overlap pad (multiple of down) >= 12 * max(up, down) / up input samples.
        blocks = max(1, math.ceil(12 * max(self._up, self._down) / (self._up * self._down)))
        self._pad_in = blocks * self._down
        self._pad_out = blocks * self._up
        self._buf = np.zeros(self._pad_in, dtype=np.float32)

    @property
    def src_rate(self) -> int:
        return self._src_rate

    def reset(self) -> None:
        self._buf = np.zeros(self._pad_in, dtype=np.float32)

    def process(self, chunk: np.ndarray) -> np.ndarray:
        if chunk.size == 0:
            return np.empty(0, dtype=np.float32)
        if self._src_rate == self._dst_rate:
            return np.ascontiguousarray(chunk, dtype=np.float32)

        self._buf = np.concatenate((self._buf, chunk))
        available = self._buf.size - 2 * self._pad_in
        usable_in = (available // self._down) * self._down
        if usable_in <= 0:
            return np.empty(0, dtype=np.float32)

        seg = self._buf[: usable_in + 2 * self._pad_in]
        resampled = resample_poly(seg, self._up, self._down)
        out_len = (usable_in // self._down) * self._up
        out = resampled[self._pad_out : self._pad_out + out_len]
        self._buf = self._buf[usable_in:].copy()
        return np.ascontiguousarray(out, dtype=np.float32)


class _StreamingHighPassFilter:
    """Stateful 2nd-order Butterworth high-pass filter (~70 Hz) removing DC offset & rumble."""

    def __init__(self, cutoff_hz: float = _HIGHPASS_CUTOFF_HZ, samplerate: int = TARGET_SAMPLE_RATE) -> None:
        self._sos = butter(2, cutoff_hz, btype="highpass", fs=samplerate, output="sos")
        self._base_zi = sosfilt_zi(self._sos)
        self._zi: np.ndarray | None = None

    def reset(self) -> None:
        self._zi = None

    def process(self, chunk: np.ndarray) -> np.ndarray:
        if chunk.size == 0:
            return np.empty(0, dtype=np.float32)
        if self._zi is None:
            self._zi = self._base_zi * float(chunk[0])
        filtered, self._zi = sosfilt(self._sos, chunk, zi=self._zi)
        return np.ascontiguousarray(filtered, dtype=np.float32)


class _StreamingSileroVAD:
    """Stateful 32 ms frame Silero VAD ONNX wrapper with safe RMS fallback."""

    def __init__(self) -> None:
        self._backend: str = "uninitialized"
        self._session = None
        self._model = None
        # Silero VAD v6 LSTM state + 64-sample context
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, _SILERO_CONTEXT_SAMPLES), dtype=np.float32)
        # Silero VAD v5 state fallback
        self._state_v5 = np.zeros((2, 1, 128), dtype=np.float32)
        self._sr_v5 = np.array(TARGET_SAMPLE_RATE, dtype=np.int64)
        # Adaptive RMS fallback state
        self._noise_floor: float = 0.004

    @property
    def backend_name(self) -> str:
        self._ensure_loaded()
        return self._backend

    def _ensure_loaded(self) -> None:
        if self._backend != "uninitialized":
            return
        try:
            from faster_whisper.vad import get_vad_model

            model = get_vad_model()
            sess = getattr(model, "session", None)
            if sess is not None:
                input_names = {inp.name for inp in sess.get_inputs()}
                if {"input", "h", "c"}.issubset(input_names):
                    self._session = sess
                    self._model = model
                    self._backend = "silero_v6_onnx"
                    logger.debug("AutoSense VAD initialized: silero_v6_onnx")
                    return
                if {"input", "state", "sr"}.issubset(input_names):
                    self._session = sess
                    self._model = model
                    self._backend = "silero_v5_onnx"
                    logger.debug("AutoSense VAD initialized: silero_v5_onnx")
                    return
            if callable(model):
                self._model = model
                self._backend = "silero_callable"
                logger.debug("AutoSense VAD initialized: silero_callable")
                return
        except Exception as exc:
            logger.warning("Silero VAD unavailable (%s); falling back to adaptive RMS VAD.", exc)

        self._backend = "rms_fallback"

    def reset(self) -> None:
        """Reset recurrent VAD hidden states between utterances or idle periods."""
        self._h.fill(0.0)
        self._c.fill(0.0)
        self._context.fill(0.0)
        self._state_v5.fill(0.0)

    def predict(self, frame_512: np.ndarray) -> float:
        """Return speech probability in [0.0, 1.0] for one 512-sample 16 kHz frame."""
        self._ensure_loaded()

        if self._backend == "silero_v6_onnx":
            try:
                frame_2d = frame_512.reshape(1, VAD_FRAME_SAMPLES)
                inp = np.concatenate([self._context, frame_2d], axis=1)
                self._context = frame_2d[:, -_SILERO_CONTEXT_SAMPLES:].copy()
                out, h_new, c_new = self._session.run(
                    None,
                    {"input": inp, "h": self._h, "c": self._c},
                )
                self._h = h_new
                self._c = c_new
                return float(np.asarray(out).reshape(-1)[0])
            except Exception as exc:
                logger.warning("Silero v6 ONNX error (%s); switching to RMS fallback.", exc)
                self._backend = "rms_fallback"

        elif self._backend == "silero_v5_onnx":
            try:
                frame_2d = frame_512.reshape(1, VAD_FRAME_SAMPLES)
                inp = np.concatenate([self._context, frame_2d], axis=1)
                self._context = frame_2d[:, -_SILERO_CONTEXT_SAMPLES:].copy()
                out, state_new = self._session.run(
                    None,
                    {"input": inp, "state": self._state_v5, "sr": self._sr_v5},
                )
                self._state_v5 = state_new
                return float(np.asarray(out).reshape(-1)[0])
            except Exception as exc:
                logger.warning("Silero v5 ONNX error (%s); switching to RMS fallback.", exc)
                self._backend = "rms_fallback"

        elif self._backend == "silero_callable":
            try:
                out = self._model(frame_512)
                return float(np.asarray(out).reshape(-1)[0])
            except Exception as exc:
                logger.warning("Silero callable error (%s); switching to RMS fallback.", exc)
                self._backend = "rms_fallback"

        # Safe adaptive RMS fallback
        rms = float(np.sqrt(np.mean(frame_512 * frame_512)))
        if rms < self._noise_floor * 1.8:
            self._noise_floor = 0.96 * self._noise_floor + 0.04 * rms
        floor = max(self._noise_floor, 0.003)
        ratio = rms / (floor * 3.0)
        return float(max(0.0, min(1.0, (ratio - 0.5) / 1.5)))


class AutoSenseListener:
    """Continuous hands-free VAD microphone monitor with pre-roll and focus gating."""

    def __init__(
        self,
        device: int | None = None,
        on_speech_start: Callable[[], None] | None = None,
        on_speech_end: Callable[[np.ndarray], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        should_listen: Callable[[], bool] | None = None,
        silence_duration_s: float = 1.0,
        min_speech_s: float = 0.35,
        max_speech_s: float = 30.0,
        vad_threshold: float = 0.45,
        vad_sustain_threshold: float | None = None,
    ) -> None:
        self._device: int | None = device
        self._on_speech_start = on_speech_start
        self._on_speech_end = on_speech_end
        self._on_level = on_level
        self._should_listen = should_listen

        self._silence_duration_s = max(0.15, float(silence_duration_s))
        self._min_speech_s = max(0.064, float(min_speech_s))
        self._max_speech_s = max(self._min_speech_s + 0.5, float(max_speech_s))
        self._vad_threshold = max(0.10, min(0.95, float(vad_threshold)))
        if vad_sustain_threshold is None:
            self._end_threshold = max(0.12, round(self._vad_threshold - 0.20, 4))
        else:
            self._end_threshold = max(0.05, min(self._vad_threshold, float(vad_sustain_threshold)))

        frame_dur_s = VAD_FRAME_SAMPLES / TARGET_SAMPLE_RATE
        self._silence_frames_needed = max(1, int(round(self._silence_duration_s / frame_dur_s)))
        self._min_speech_frames = max(1, int(round(self._min_speech_s / frame_dur_s)))
        self._max_speech_samples = max(
            VAD_FRAME_SAMPLES,
            int(round(self._max_speech_s * TARGET_SAMPLE_RATE)),
        )

        self._vad = _StreamingSileroVAD()

        # Locks & lifecycle
        self._lifecycle_lock = threading.Lock()
        self._process_lock = threading.RLock()
        self._running = False
        self._paused = False
        self._stop_event = threading.Event()
        self._stream: sd.InputStream | None = None
        self._worker_thread: threading.Thread | None = None
        self._audio_queue: queue.Queue[tuple[np.ndarray, int] | None] = queue.Queue(maxsize=96)
        self._active_device: int | None = None
        self._active_device_name: str = ""
        self._active_samplerate: int = TARGET_SAMPLE_RATE
        self._active_channels: int = 1
        self._stream_config_cache: dict[int | None, tuple[int, int]] = {}

        # Live-stream signal conditioning (resampler + 70 Hz DC/rumble HPF)
        self._resampler: _StreamingResampler | None = None
        self._hp_filter = _StreamingHighPassFilter()

        # 16 kHz framing & VAD FSM state
        # States: "idle" | "confirming" | "speaking"
        self._fsm_state: str = "idle"
        self._pending_16k: np.ndarray = np.empty(0, dtype=np.float32)
        self._pre_roll: deque[np.ndarray] = deque(maxlen=_PRE_ROLL_FRAMES)
        self._candidate_preroll: list[np.ndarray] = []
        self._candidate_frames: list[np.ndarray] = []
        self._candidate_voiced: int = 0
        self._candidate_gap: int = 0
        self._speech_frames: list[np.ndarray] = []
        self._speech_total_samples: int = 0
        self._silence_frames: int = 0

        # Gentle should_listen() polling cache (~150 ms when idle)
        self._can_listen: bool = True
        self._has_listen_sample: bool = False
        self._last_listen_check_t: float = 0.0
        self._samples_since_listen_check: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_speaking(self) -> bool:
        return self._fsm_state == "speaking"

    @property
    def vad_backend(self) -> str:
        return self._vad.backend_name

    @property
    def active_device(self) -> int | None:
        return self._active_device

    @property
    def active_samplerate(self) -> int:
        return self._active_samplerate

    def set_silence_duration(self, silence_duration_s: float) -> None:
        """Update end-of-speech pause duration live."""
        with self._process_lock:
            self._silence_duration_s = max(0.15, float(silence_duration_s))
            frame_dur_s = VAD_FRAME_SAMPLES / TARGET_SAMPLE_RATE
            self._silence_frames_needed = max(
                1, int(round(self._silence_duration_s / frame_dur_s))
            )

    def set_device(self, device: int | None) -> None:
        """Switch microphone input device (restarts stream seamlessly if active)."""
        with self._lifecycle_lock:
            if device == self._device and not self._running:
                return
            self._device = device
            self._stream_config_cache.clear()
            if not self._running:
                return

            self._close_stream_locked()
            self._drain_queue()
            with self._process_lock:
                self._reset_vad_state_locked(reset_listen_cache=True)
                self._reset_stream_dsp_locked()
            self._open_active_stream_locked()

    def set_paused(self, paused: bool) -> None:
        """Pause or resume VAD monitoring (e.g. while transcribing or pasting)."""
        paused_bool = bool(paused)
        emit_zero_level = False
        with self._process_lock:
            if self._paused == paused_bool:
                return
            self._paused = paused_bool
            if self._fsm_state == "speaking":
                emit_zero_level = True
            self._reset_vad_state_locked(reset_listen_cache=True)
            self._reset_stream_dsp_locked()
        self._drain_queue()
        if emit_zero_level:
            self._safe_emit_level(0.0)

    def start(self) -> None:
        """Start continuous background microphone monitoring."""
        with self._lifecycle_lock:
            if self._running:
                return
            # Warm up Silero VAD before opening audio stream so first frame has zero stall.
            self._vad._ensure_loaded()
            with self._process_lock:
                self._reset_vad_state_locked(reset_listen_cache=True)
                self._reset_stream_dsp_locked()
            self._drain_queue()
            self._stop_event.clear()

            try:
                self._open_active_stream_locked()
            except Exception:
                self._running = False
                raise

            self._running = True
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="auto-sense-vad",
                daemon=True,
            )
            self._worker_thread.start()
            logger.info(
                "AutoSenseListener started (device=%s [%s], sr=%d, ch=%d, vad=%s, "
                "onset=%.2f, sustain=%.2f, silence=%.2fs, preroll=%dms, tail=%dms)",
                self._active_device,
                self._active_device_name or "default",
                self._active_samplerate,
                self._active_channels,
                self._vad.backend_name,
                self._vad_threshold,
                self._end_threshold,
                self._silence_duration_s,
                int(round(_PRE_ROLL_FRAMES * _FRAME_DURATION_MS)),
                int(round(_TRAILING_PAD_FRAMES * _FRAME_DURATION_MS)),
            )

    def stop(self) -> None:
        """Stop microphone monitoring and join worker thread cleanly."""
        worker: threading.Thread | None = None
        emit_zero_level = False
        with self._lifecycle_lock:
            if not self._running and self._stream is None:
                return
            self._running = False
            self._stop_event.set()
            self._close_stream_locked()
            worker = self._worker_thread
            self._worker_thread = None

        # Wake worker thread promptly
        try:
            self._audio_queue.put_nowait(None)
        except queue.Full:
            self._drain_queue()
            try:
                self._audio_queue.put_nowait(None)
            except queue.Full:
                pass

        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)

        self._drain_queue()
        with self._process_lock:
            if self._fsm_state == "speaking":
                emit_zero_level = True
            self._reset_vad_state_locked(reset_listen_cache=True)
            self._reset_stream_dsp_locked()

        if emit_zero_level:
            self._safe_emit_level(0.0)
        logger.info("AutoSenseListener stopped.")

    # ------------------------------------------------------------------
    # Audio stream management (prefers deduplicated WASAPI default mic)
    # ------------------------------------------------------------------

    def _resolve_device(self) -> tuple[int | None, str]:
        """Resolve configured mic, preferring AudioRecorder's WASAPI default when None."""
        if self._device is not None:
            name = ""
            try:
                info = sd.query_devices(self._device, kind="input")
                name = str(info.get("name", "")).strip()
            except Exception:
                pass
            return self._device, name

        # Prefer deduplicated highest-priority host API default (WASAPI 48 kHz > DirectSound > MME)
        try:
            from .audio import AudioRecorder

            devices = AudioRecorder.list_input_devices()
            for dev in devices:
                if dev.is_default:
                    return dev.index, dev.name
            if devices:
                return devices[0].index, devices[0].name
        except Exception as exc:
            logger.debug("AudioRecorder.list_input_devices() fallback: %s", exc)

        # Fallback to PortAudio default
        try:
            raw_default = sd.default.device[0]
            if raw_default is not None and int(raw_default) >= 0:
                idx = int(raw_default)
                info = sd.query_devices(idx, kind="input")
                return idx, str(info.get("name", "")).strip()
        except Exception:
            pass
        return None, ""

    def _open_stream(self, device: int | None) -> tuple[sd.InputStream, int, int]:
        cached = self._stream_config_cache.get(device)
        attempts: list[tuple[int, int]] = []
        if cached is not None:
            attempts.append(cached)

        native_sr = 48000
        max_ch = 1
        try:
            info = sd.query_devices(device, kind="input")
            native_sr = int(round(float(info.get("default_samplerate", 48000.0) or 48000.0)))
            max_ch = max(1, int(info.get("max_input_channels", 1) or 1))
        except Exception as exc:
            logger.debug("Could not query input device %s: %s", device, exc)

        # Prefer native high-rate capture (e.g. WASAPI 48 kHz) -> clean polyphase resample_poly
        # over OS-resampled 16 kHz whenever native_sr >= 16 kHz.
        preferred_rates: list[tuple[int, int]] = []
        if native_sr >= TARGET_SAMPLE_RATE:
            preferred_rates.extend(
                [
                    (native_sr, 1),
                    (native_sr, min(2, max_ch)),
                    (TARGET_SAMPLE_RATE, 1),
                    (48000, 1),
                    (44100, 1),
                    (48000, min(2, max_ch)),
                    (TARGET_SAMPLE_RATE, min(2, max_ch)),
                ]
            )
        else:
            preferred_rates.extend(
                [
                    (TARGET_SAMPLE_RATE, 1),
                    (native_sr, 1),
                    (48000, 1),
                    (44100, 1),
                    (native_sr, min(2, max_ch)),
                    (TARGET_SAMPLE_RATE, min(2, max_ch)),
                ]
            )

        for candidate in preferred_rates:
            if candidate not in attempts and candidate[0] > 0 and candidate[1] >= 1:
                attempts.append(candidate)

        last_exc: Exception | None = None
        for sr, ch in attempts:
            blocksize = max(256, int(round(sr * (VAD_FRAME_SAMPLES / TARGET_SAMPLE_RATE))))
            try:
                stream = sd.InputStream(
                    device=device,
                    samplerate=sr,
                    channels=ch,
                    dtype="float32",
                    blocksize=blocksize,
                    latency="low",
                    callback=self._audio_callback,
                )
                stream.start()
                self._stream_config_cache[device] = (sr, ch)
                return stream, sr, ch
            except Exception as exc:
                last_exc = exc
                logger.debug(
                    "AutoSense InputStream open failed (device=%s, sr=%d, ch=%d): %s",
                    device,
                    sr,
                    ch,
                    exc,
                )

        raise RuntimeError(
            f"AutoSenseListener failed to open microphone stream (device={device}): {last_exc}"
        ) from last_exc

    def _open_active_stream_locked(self) -> None:
        device, dev_name = self._resolve_device()
        try:
            stream, sr, ch = self._open_stream(device)
        except Exception:
            if device is not None:
                logger.warning(
                    "AutoSense mic device %s (%s) unavailable; falling back to system default.",
                    device,
                    dev_name,
                )
                stream, sr, ch = self._open_stream(None)
                device = None
                dev_name = "system_default"
            else:
                raise
        self._stream = stream
        self._active_device = device
        self._active_device_name = dev_name
        self._active_samplerate = sr
        self._active_channels = ch

    def _close_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def _drain_queue(self) -> None:
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                break

    def _audio_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: object,
        status: sd.CallbackFlags,
    ) -> None:
        if status:
            logger.debug("AutoSense audio status: %s", status)
        if not self._running or self._paused or frames <= 0:
            return

        if indata.ndim == 2 and indata.shape[1] > 1:
            mono = np.mean(indata, axis=1, dtype=np.float32)
        else:
            mono = np.array(
                indata[:, 0] if indata.ndim == 2 else indata,
                dtype=np.float32,
                copy=True,
            )

        item = (mono, self._active_samplerate)
        try:
            self._audio_queue.put_nowait(item)
        except queue.Full:
            try:
                self._audio_queue.get_nowait()
                self._audio_queue.put_nowait(item)
            except Exception:
                pass

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            if item is None or self._stop_event.is_set():
                break

            mono, sr = item
            if self._paused or mono.size == 0:
                continue

            # Click-free overlap-save resampling to 16 kHz + stateful 70 Hz DC/rumble high-pass
            with self._process_lock:
                if sr != TARGET_SAMPLE_RATE:
                    if self._resampler is None or self._resampler.src_rate != sr:
                        self._resampler = _StreamingResampler(sr, TARGET_SAMPLE_RATE)
                    mono_16k = self._resampler.process(mono)
                else:
                    mono_16k = mono
                if mono_16k.size > 0:
                    mono_16k = self._hp_filter.process(mono_16k)

            if mono_16k.size == 0:
                continue

            try:
                self.process_chunk(mono_16k)
            except Exception:
                logger.exception("AutoSenseListener error processing audio chunk")

    # ------------------------------------------------------------------
    # Core deterministic 16 kHz VAD processing (public for unit testing)
    # ------------------------------------------------------------------

    def process_chunk(self, audio_16k_chunk: np.ndarray) -> None:
        """Process a 16 kHz mono float32 audio chunk through the VAD state machine.

        Safe to call directly without ``start()`` for deterministic unit tests.
        """
        if self._paused:
            return

        chunk = _normalize_to_mono_float32(audio_16k_chunk)
        if chunk.size == 0:
            return

        with self._process_lock:
            if self._paused:
                return
            if self._pending_16k.size > 0:
                buf = np.concatenate((self._pending_16k, chunk))
            else:
                buf = chunk

            n_frames = buf.size // VAD_FRAME_SAMPLES
            remainder_start = n_frames * VAD_FRAME_SAMPLES
            self._pending_16k = (
                buf[remainder_start:].copy()
                if remainder_start < buf.size
                else np.empty(0, dtype=np.float32)
            )

            frames = [
                np.ascontiguousarray(buf[i * VAD_FRAME_SAMPLES : (i + 1) * VAD_FRAME_SAMPLES])
                for i in range(n_frames)
            ]

        for frame in frames:
            if self._paused:
                break
            self._process_frame(frame)

    def _poll_should_listen(self, force: bool = False) -> bool:
        """Query ``should_listen`` gently (~150 ms cadence when idle, or forced on onset)."""
        cb = self._should_listen
        if cb is None:
            return True

        now = time.monotonic()
        with self._process_lock:
            if (
                not force
                and self._has_listen_sample
                and (now - self._last_listen_check_t) < _LISTEN_POLL_INTERVAL_S
                and self._samples_since_listen_check < _LISTEN_POLL_INTERVAL_SAMPLES
            ):
                return self._can_listen

        try:
            allowed = bool(cb())
        except Exception:
            logger.debug("should_listen callback raised; defaulting to False", exc_info=True)
            allowed = False

        with self._process_lock:
            was_allowed = self._can_listen
            self._can_listen = allowed
            self._has_listen_sample = True
            self._last_listen_check_t = time.monotonic()
            self._samples_since_listen_check = 0
            if not allowed and (was_allowed or self._fsm_state != "idle"):
                # Clear buffered audio and VAD hidden state when leaving input focus.
                self._pre_roll.clear()
                self._candidate_preroll.clear()
                self._candidate_frames.clear()
                self._candidate_voiced = 0
                self._candidate_gap = 0
                if self._fsm_state != "speaking":
                    self._fsm_state = "idle"
                    self._vad.reset()

        return allowed

    def _process_frame(self, frame: np.ndarray) -> None:
        # While idle or confirming speech onset, gently check should_listen (~150 ms).
        with self._process_lock:
            in_speaking = self._fsm_state == "speaking"
            if not in_speaking:
                self._samples_since_listen_check += VAD_FRAME_SAMPLES

        if not in_speaking:
            if not self._poll_should_listen(force=False):
                return

        fire_speech_start = False
        utterance_to_emit: np.ndarray | None = None
        level_to_emit: float | None = None

        with self._process_lock:
            if self._paused:
                return

            # Remove significant DC bias before VAD/RMS if caller fed raw unconditioned audio
            frame_mean = float(np.mean(frame))
            vad_frame = (frame - frame_mean) if abs(frame_mean) > 0.005 else frame

            prob = self._vad.predict(vad_frame)
            rms = float(np.sqrt(np.mean(vad_frame * vad_frame)))
            level = _rms_to_level(rms)

            if self._fsm_state == "idle":
                if prob >= self._vad_threshold:
                    self._fsm_state = "confirming"
                    self._candidate_preroll = list(self._pre_roll)
                    self._pre_roll.clear()
                    self._candidate_frames = [frame]
                    self._candidate_voiced = 1
                    self._candidate_gap = 0
                    if self._candidate_voiced >= self._min_speech_frames:
                        fire_speech_start = True
                else:
                    self._pre_roll.append(frame)

            elif self._fsm_state == "confirming":
                self._candidate_frames.append(frame)
                if prob >= self._vad_threshold:
                    self._candidate_voiced += 1
                    self._candidate_gap = 0
                    if self._candidate_voiced >= self._min_speech_frames:
                        fire_speech_start = True
                elif prob >= self._end_threshold:
                    # Sustain threshold: soft syllable continues speech onset smoothly
                    self._candidate_voiced += 1
                    self._candidate_gap = 0
                    if self._candidate_voiced >= self._min_speech_frames:
                        fire_speech_start = True
                else:
                    self._candidate_gap += 1
                    if self._candidate_gap > _MAX_CONFIRM_GAP_FRAMES:
                        # Too short (cough/click/transient): discard cleanly, no UI flicker.
                        for f in self._candidate_frames[-_PRE_ROLL_FRAMES:]:
                            self._pre_roll.append(f)
                        self._candidate_preroll.clear()
                        self._candidate_frames.clear()
                        self._candidate_voiced = 0
                        self._candidate_gap = 0
                        self._fsm_state = "idle"

            elif self._fsm_state == "speaking":
                self._speech_frames.append(frame)
                self._speech_total_samples += frame.size
                level_to_emit = level

                # Dual-threshold hysteresis: stay in speaking while prob >= sustain threshold
                if prob >= self._end_threshold:
                    self._silence_frames = 0
                else:
                    self._silence_frames += 1

                if self._silence_frames >= self._silence_frames_needed:
                    # Trim excess trailing silence while keeping ~224 ms tail pad after last speech.
                    trim = max(0, self._silence_frames - _TRAILING_PAD_FRAMES)
                    frames_out = (
                        self._speech_frames[:-trim] if trim > 0 else list(self._speech_frames)
                    )
                    utterance_to_emit = self._finalize_utterance_locked(frames_out)
                    level_to_emit = 0.0
                elif self._speech_total_samples >= self._max_speech_samples:
                    utterance_to_emit = self._finalize_utterance_locked(list(self._speech_frames))
                    level_to_emit = 0.0

        # Confirm focus right at speech onset before firing on_speech_start
        if fire_speech_start:
            if self._poll_should_listen(force=True):
                with self._process_lock:
                    if not self._paused and self._fsm_state == "confirming":
                        self._speech_frames = self._candidate_preroll + self._candidate_frames
                        self._speech_total_samples = sum(f.size for f in self._speech_frames)
                        self._candidate_preroll.clear()
                        self._candidate_frames.clear()
                        self._candidate_voiced = 0
                        self._candidate_gap = 0
                        self._silence_frames = 0
                        self._fsm_state = "speaking"
                        level_to_emit = level
                    else:
                        fire_speech_start = False
            else:
                fire_speech_start = False

        # Invoke external callbacks strictly OUTSIDE internal locks to prevent deadlocks
        if fire_speech_start:
            self._safe_emit_speech_start()

        if level_to_emit is not None:
            self._safe_emit_level(level_to_emit)

        if utterance_to_emit is not None and utterance_to_emit.size > 0:
            dur_s = utterance_to_emit.size / float(TARGET_SAMPLE_RATE)
            seg_rms = float(np.sqrt(np.mean(utterance_to_emit * utterance_to_emit)))
            seg_peak = float(np.max(np.abs(utterance_to_emit)))
            logger.info(
                "AutoSense segment emitted (duration=%.2fs, rms=%.4f, peak=%.4f, samples=%d)",
                dur_s,
                seg_rms,
                seg_peak,
                utterance_to_emit.size,
            )
            self._safe_emit_speech_end(utterance_to_emit)

    def _finalize_utterance_locked(self, frames: list[np.ndarray]) -> np.ndarray:
        self._speech_frames.clear()
        self._speech_total_samples = 0
        self._silence_frames = 0
        self._pre_roll.clear()
        self._fsm_state = "idle"
        self._vad.reset()
        self._samples_since_listen_check = _LISTEN_POLL_INTERVAL_SAMPLES

        if not frames:
            return np.empty(0, dtype=np.float32)

        audio = np.concatenate(frames).astype(np.float32, copy=False)
        # Remove significant DC bias without touching clean zero-mean audio
        dc = float(np.mean(audio))
        if abs(dc) > 1e-3:
            audio = audio - dc
        audio = np.clip(audio, -1.0, 1.0)
        return np.ascontiguousarray(audio, dtype=np.float32)

    def _reset_vad_state_locked(self, reset_listen_cache: bool = False) -> None:
        self._fsm_state = "idle"
        self._pending_16k = np.empty(0, dtype=np.float32)
        self._pre_roll.clear()
        self._candidate_preroll.clear()
        self._candidate_frames.clear()
        self._candidate_voiced = 0
        self._candidate_gap = 0
        self._speech_frames.clear()
        self._speech_total_samples = 0
        self._silence_frames = 0
        self._vad.reset()
        if reset_listen_cache:
            self._has_listen_sample = False
            self._last_listen_check_t = 0.0
            self._samples_since_listen_check = _LISTEN_POLL_INTERVAL_SAMPLES

    def _reset_stream_dsp_locked(self) -> None:
        if self._resampler is not None:
            self._resampler.reset()
        self._hp_filter.reset()

    def _safe_emit_speech_start(self) -> None:
        if self._on_speech_start is not None:
            try:
                self._on_speech_start()
            except Exception:
                logger.exception("on_speech_start callback raised an exception")

    def _safe_emit_speech_end(self, audio: np.ndarray) -> None:
        if self._on_speech_end is not None:
            try:
                self._on_speech_end(audio)
            except Exception:
                logger.exception("on_speech_end callback raised an exception")

    def _safe_emit_level(self, level: float) -> None:
        if self._on_level is not None:
            try:
                self._on_level(level)
            except Exception:
                logger.debug("on_level callback raised an exception", exc_info=True)
