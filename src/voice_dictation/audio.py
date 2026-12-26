"""Low-latency microphone capture and resampling to 16 kHz mono float32."""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from typing import Callable

import numpy as np
import sounddevice as sd
from scipy.signal import butter, resample_poly, sosfilt

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
_HPF_SOS = butter(2, 70.0, btype="highpass", fs=TARGET_SAMPLE_RATE, output="sos")


def preprocess_speech_audio(
    audio_16k: np.ndarray,
    *,
    normalize: bool = True,
) -> tuple[np.ndarray, dict[str, float]]:
    """Condition 16 kHz mono float32 audio: DC removal, 70 Hz HPF, and safe loudness normalization.

    Returns (processed_audio, metrics_dict) without amplifying pure silence noise floors.
    """
    if audio_16k is None or audio_16k.size == 0:
        empty = np.empty(0, dtype=np.float32)
        return empty, {"raw_rms": 0.0, "raw_peak": 0.0, "rms": 0.0, "peak": 0.0, "gain": 1.0}

    audio = np.asarray(audio_16k, dtype=np.float32)
    if audio.ndim > 1:
        audio = np.mean(audio, axis=1, dtype=np.float32)
    audio = np.ascontiguousarray(audio.reshape(-1), dtype=np.float32)

    # 1. Remove DC offset
    audio = audio - float(np.mean(audio))

    # 2. Gentle 70 Hz high-pass filter (cuts fan/AC rumble without touching voice)
    if audio.size >= 64:
        audio = sosfilt(_HPF_SOS, audio).astype(np.float32, copy=False)

    raw_rms = float(np.sqrt(np.mean(audio * audio)))
    raw_peak = float(np.max(np.abs(audio)))
    gain = 1.0

    # 3. Smart loudness normalization: lift quiet laptop mic speech cleanly, never boost pure silence.
    if normalize and (raw_rms >= 0.0012 or raw_peak >= 0.008):
        target_rms = 0.085  # ~ -21.4 dBFS, ideal for modern neural ASR models
        desired_gain = target_rms / max(raw_rms, 1e-5)
        desired_gain = max(0.5, min(12.0, desired_gain))
        # Use 99.5th percentile amplitude so a single key-click doesn't starve voice gain.
        p995 = float(np.percentile(np.abs(audio), 99.5))
        max_safe_gain = 0.88 / max(p995, 1e-5)
        gain = min(desired_gain, max_safe_gain)
        if abs(gain - 1.0) > 0.05:
            audio = np.clip(audio * gain, -0.98, 0.98).astype(np.float32, copy=False)

    rms = float(np.sqrt(np.mean(audio * audio)))
    peak = float(np.max(np.abs(audio)))
    return np.ascontiguousarray(audio, dtype=np.float32), {
        "raw_rms": raw_rms,
        "raw_peak": raw_peak,
        "rms": rms,
        "peak": peak,
        "gain": float(gain),
    }

_EXCLUDED_NAME_SUBSTRINGS = (
    "microsoft sound mapper",
    "primary sound capture driver",
    "声音映射器",
    "主声音捕获驱动程序",
)


@dataclass
class AudioDeviceInfo:
    """Metadata for an available microphone input device."""

    index: int
    name: str
    channels: int
    default_samplerate: float
    is_default: bool


def _hostapi_priority(hostapi_name: str) -> int:
    """Rank Windows audio host APIs (higher is better)."""
    lower = hostapi_name.lower()
    if "wasapi" in lower:
        return 40
    if "directsound" in lower:
        return 30
    if "mme" in lower:
        return 20
    if "asio" in lower:
        return 10
    if "wdm-ks" in lower:
        return 0
    return 15


def _normalize_device_name(name: str) -> str:
    """Normalize device name for cross-API deduplication (handles MME 31-char truncation)."""
    cleaned = " ".join(name.strip().lower().split())
    return cleaned


def _names_match(a: str, b: str) -> bool:
    """Return True if two Windows device names represent the same physical endpoint."""
    na = _normalize_device_name(a)
    nb = _normalize_device_name(b)
    if na == nb:
        return True
    # MME truncates endpoint names at 31 chars while WASAPI keeps the full name.
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) >= 24 and longer.startswith(shorter[:28]):
        return True
    return False


def _rms_to_level(rms: float) -> float:
    """Map raw audio RMS into a smooth perceptual 0.0-1.0 level for the UI."""
    if rms <= 1e-5:
        return 0.0
    db = 20.0 * math.log10(max(rms, 1e-6))
    # -52 dB (quiet room floor) -> 0.0, -10 dB (loud speech) -> 1.0
    normalized = (db + 52.0) / 42.0
    return float(max(0.0, min(1.0, normalized)))


class AudioRecorder:
    """Thread-safe microphone recorder producing 16 kHz mono float32 audio."""

    def __init__(
        self,
        device: int | None = None,
        on_level: Callable[[float], None] | None = None,
    ) -> None:
        self._device: int | None = device
        self._on_level = on_level
        self._lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._chunks: list[np.ndarray] = []
        self._recording = False
        self._cancelled = False
        self._active_samplerate: int = TARGET_SAMPLE_RATE
        self._active_channels: int = 1
        # Cache verified (device_key -> (samplerate, channels)) for fast restart.
        self._stream_config_cache: dict[int | None, tuple[int, int]] = {}

    @staticmethod
    def list_input_devices() -> list[AudioDeviceInfo]:
        """List physical input devices, smartly deduplicating Windows host APIs."""
        try:
            devices = sd.query_devices()
            hostapis = sd.query_hostapis()
        except Exception as exc:
            logger.warning("Failed to query audio devices: %s", exc)
            return []

        default_in_idx: int | None = None
        try:
            raw_default = sd.default.device[0]
            if raw_default is not None and int(raw_default) >= 0:
                default_in_idx = int(raw_default)
        except Exception:
            default_in_idx = None

        # Collect candidates per host API priority, skipping WDM-KS unless fallback needed.
        candidates: list[tuple[int, int, dict, bool]] = []
        fallback_candidates: list[tuple[int, int, dict, bool]] = []

        for idx, dev in enumerate(devices):
            max_in = int(dev.get("max_input_channels", 0) or 0)
            if max_in <= 0:
                continue

            name = str(dev.get("name", "")).strip()
            if not name:
                continue
            lower_name = name.lower()
            if any(sub in lower_name for sub in _EXCLUDED_NAME_SUBSTRINGS):
                continue

            hostapi_idx = int(dev.get("hostapi", 0) or 0)
            hostapi = hostapis[hostapi_idx] if 0 <= hostapi_idx < len(hostapis) else {}
            hostapi_name = str(hostapi.get("name", ""))
            prio = _hostapi_priority(hostapi_name)
            is_host_default = hostapi.get("default_input_device") == idx

            entry = (prio, idx, dev, is_host_default)
            if prio == 0:
                fallback_candidates.append(entry)
            else:
                candidates.append(entry)

        if not candidates:
            candidates = fallback_candidates

        # Sort highest-priority host API first (WASAPI > DirectSound > MME), default first.
        candidates.sort(key=lambda item: (-item[0], not item[3], item[1]))

        selected: list[AudioDeviceInfo] = []
        default_name = (
            str(devices[default_in_idx].get("name", ""))
            if default_in_idx is not None and 0 <= default_in_idx < len(devices)
            else ""
        )

        # Prefer the highest-priority host API's default endpoint as the marked default.
        highest_prio = candidates[0][0] if candidates else -1
        has_marked_default = False

        for prio, idx, dev, is_host_default in candidates:
            name = str(dev.get("name", "")).strip()
            if any(_names_match(name, existing.name) for existing in selected):
                continue

            is_default = False
            if not has_marked_default:
                if prio == highest_prio and is_host_default:
                    is_default = True
                    has_marked_default = True
                elif idx == default_in_idx or (default_name and _names_match(name, default_name)):
                    is_default = True
                    has_marked_default = True

            selected.append(
                AudioDeviceInfo(
                    index=idx,
                    name=name,
                    channels=int(dev.get("max_input_channels", 1) or 1),
                    default_samplerate=float(dev.get("default_samplerate", 48000.0) or 48000.0),
                    is_default=is_default,
                )
            )

        if selected and not any(d.is_default for d in selected):
            selected[0].is_default = True

        # Put the default microphone first for user convenience.
        selected.sort(key=lambda d: (not d.is_default, d.name.lower()))
        return selected

    def set_device(self, device: int | None) -> None:
        """Select microphone device index (None uses system default)."""
        with self._lock:
            self._device = device
            self._stream_config_cache.clear()

    def _resolve_device(self) -> int | None:
        """Resolve configured device, preferring deduplicated WASAPI default over legacy MME."""
        if self._device is not None:
            return self._device
        # Prefer deduplicated high-priority (WASAPI) default first: on Windows 11 Intel SST
        # mic arrays, MME default can be heavily attenuated (-96 dBFS) while WASAPI is full-level.
        devices = self.list_input_devices()
        for dev in devices:
            if dev.is_default:
                return dev.index
        if devices:
            return devices[0].index
        try:
            raw_default = sd.default.device[0]
            if raw_default is not None and int(raw_default) >= 0:
                return int(raw_default)
        except Exception:
            pass
        return None

    def _audio_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: object,
        status: sd.CallbackFlags,
    ) -> None:
        if status:
            logger.debug("Audio input status: %s", status)
        if not self._recording or self._cancelled or frames <= 0:
            return

        if indata.ndim == 2 and indata.shape[1] > 1:
            mono = np.mean(indata, axis=1, dtype=np.float32)
        else:
            mono = np.array(indata[:, 0] if indata.ndim == 2 else indata, dtype=np.float32, copy=True)

        self._chunks.append(mono)

        if self._on_level is not None:
            ac = mono - float(np.mean(mono))
            rms = float(np.sqrt(np.mean(ac * ac)))
            level = _rms_to_level(rms)
            try:
                self._on_level(level)
            except Exception:
                logger.debug("on_level callback raised an exception", exc_info=True)

    def _open_stream(self, device: int | None) -> tuple[sd.InputStream, int, int]:
        """Open InputStream using cached config or probing 16 kHz -> native rate."""
        cached = self._stream_config_cache.get(device)
        attempts: list[tuple[int, int]] = []
        if cached is not None:
            attempts.append(cached)

        native_sr = 48000
        max_ch = 1
        is_wasapi = False
        try:
            info = sd.query_devices(device, kind="input")
            native_sr = int(round(float(info.get("default_samplerate", 48000.0) or 48000.0)))
            max_ch = max(1, int(info.get("max_input_channels", 1) or 1))
            hostapis = sd.query_hostapis()
            hidx = int(info.get("hostapi", 0) or 0)
            if 0 <= hidx < len(hostapis):
                is_wasapi = "wasapi" in str(hostapis[hidx].get("name", "")).lower()
        except Exception as exc:
            logger.debug("Could not query device %s info: %s", device, exc)

        # WASAPI shared mode requires native rate (e.g. 48 kHz); open native first to avoid retry latency.
        preferred_order = (
            (
                (native_sr, 1),
                (native_sr, min(2, max_ch)),
                (TARGET_SAMPLE_RATE, 1),
                (48000, 1),
                (44100, 1),
            )
            if is_wasapi
            else (
                (TARGET_SAMPLE_RATE, 1),
                (native_sr, 1),
                (48000, 1),
                (44100, 1),
                (native_sr, min(2, max_ch)),
                (TARGET_SAMPLE_RATE, min(2, max_ch)),
            )
        )
        for candidate in preferred_order:
            if candidate not in attempts and candidate[0] > 0 and candidate[1] >= 1:
                attempts.append(candidate)

        last_exc: Exception | None = None
        for sr, ch in attempts:
            # 30 ms aligns cleanly with Windows WASAPI 10 ms shared-mode periods (~33 fps UI bars).
            blocksize = max(256, int(round(sr * 0.030)))
            try:
                stream = sd.InputStream(
                    device=device,
                    samplerate=sr,
                    channels=ch,
                    dtype="float32",
                    blocksize=blocksize,
                    callback=self._audio_callback,
                )
                stream.start()
                self._stream_config_cache[device] = (sr, ch)
                return stream, sr, ch
            except Exception as exc:
                last_exc = exc
                logger.debug(
                    "InputStream open failed (device=%s, sr=%d, ch=%d): %s",
                    device,
                    sr,
                    ch,
                    exc,
                )

        raise RuntimeError(f"Failed to open microphone input stream (device={device}): {last_exc}") from last_exc

    def start(self) -> None:
        """Start recording from the selected microphone."""
        with self._lock:
            self._close_stream_locked()
            self._chunks = []
            self._cancelled = False
            self._recording = True

            device = self._resolve_device()
            try:
                stream, sr, ch = self._open_stream(device)
            except Exception:
                # If an explicit custom device disappeared, retry system default once.
                if self._device is not None:
                    logger.warning("Configured mic device %s unavailable; falling back to default.", self._device)
                    stream, sr, ch = self._open_stream(None)
                else:
                    self._recording = False
                    raise

            self._stream = stream
            self._active_samplerate = sr
            self._active_channels = ch
            logger.debug("Recording started (device=%s, sr=%d, ch=%d)", device, sr, ch)

    def stop(self) -> np.ndarray:
        """Stop recording and return 1D float32 16 kHz mono audio (empty if cancelled/silent)."""
        with self._lock:
            self._recording = False
            self._close_stream_locked()
            cancelled = self._cancelled
            chunks = self._chunks
            sr = self._active_samplerate
            self._chunks = []

        if self._on_level is not None:
            try:
                self._on_level(0.0)
            except Exception:
                pass

        if cancelled or not chunks:
            return np.empty(0, dtype=np.float32)

        audio = np.concatenate(chunks).astype(np.float32, copy=False)
        if audio.ndim > 1:
            audio = np.mean(audio, axis=1, dtype=np.float32)

        if audio.size == 0 or float(np.max(np.abs(audio))) < 1e-7:
            return np.empty(0, dtype=np.float32)

        if sr != TARGET_SAMPLE_RATE:
            gcd = math.gcd(TARGET_SAMPLE_RATE, sr)
            up = TARGET_SAMPLE_RATE // gcd
            down = sr // gcd
            audio = resample_poly(audio, up, down).astype(np.float32, copy=False)

        audio = np.clip(audio, -1.0, 1.0)
        audio, _ = preprocess_speech_audio(audio, normalize=False)
        return np.ascontiguousarray(audio, dtype=np.float32)

    def cancel(self) -> None:
        """Cancel recording immediately and discard buffered audio."""
        with self._lock:
            self._cancelled = True
            self._recording = False
            self._close_stream_locked()
            self._chunks = []

        if self._on_level is not None:
            try:
                self._on_level(0.0)
            except Exception:
                pass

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
