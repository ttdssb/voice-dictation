"""End-to-end QA verification suite for voice-dictation (SOTA Chinese+English ASR edition).

Verifies:
  A. CUDA GPU execution (RTX GPU, PyTorch + CTranslate2) & strict cache isolation
     (models stored under configured cache root, ZERO accidental ~/.cache downloads)
  B. Strict Chinese+English recognition accuracy across 9 benchmark fixtures
     (4 SAPI5 Huihui+Zira + 1 quiet laptop mic + 4 Windows OneCore Kangkang/Yaoyao):
     - Exact CER calculation (target avg CER <= 3.0%), < 1.0s latency on every clip
     - ZERO homophone typos (吊用/利用/四代/标点书/要用/误处/无触/广标)
     - Exact English tech terms, Simplified Chinese (OpenCC t2s), accurate punctuation
     - Quiet-mic loudness recovery (no dropped speech!) & silence/click hallucination suppression
  C. Microphone capture flow (WASAPI default resolution, real mic capture,
     16kHz float32, RMS callbacks, preprocess_speech_audio DC+HPF+normalization, cancel)
  D. Non-focus-stealing FloatingCapsule (GetForegroundWindow + Win32 GWL_EXSTYLE) &
     DictationTray (Auto-Sense toggle, Focus Guard toggle, updated MODEL_OPTIONS)
  E. GlobalHotkeyListener (PTT + F9 toggle), TextInjector (40B INPUT + SendInput sequence +
     safe clipboard backup/write/restore), launchers (.vbs/.bat), README, and
     pythonw.exe startup (offline 0-HTTP, clean logs, single-instance mutex)
  G. Auto-Sense: InputFocusGuard (<25ms, no focus steal) & AutoSenseListener
     (WASAPI native 48kHz, 0.55s mid-sentence pause anti-fragmentation hysteresis,
     should_listen=False & set_paused(True) suppression)
  F. Workspace & deliverable integrity check
"""

from __future__ import annotations

import ctypes
import gc
import json
import math
import os
import re
import struct
import subprocess
import sys
import time
import traceback
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = PROJECT_DIR.parent
FIXTURES_DIR = PROJECT_DIR / "tests" / "fixtures"
_DEFAULT_CACHE_BASE = Path("D:/CACHE") if Path("D:/CACHE").exists() else (PROJECT_DIR / ".cache")
EXPECTED_HF_HOME = Path(os.environ.get("HF_HOME", "").strip() or str(_DEFAULT_CACHE_BASE / "huggingface"))
EXPECTED_MODELSCOPE_CACHE = Path(os.environ.get("MODELSCOPE_CACHE", "").strip() or str(_DEFAULT_CACHE_BASE / "modelscope"))
EXPECTED_TORCH_HOME = Path(os.environ.get("TORCH_HOME", "").strip() or str(_DEFAULT_CACHE_BASE / "torch"))
USER_CACHE_ROOT = Path.home() / ".cache"
VENV_PYTHON = PROJECT_DIR / ".venv" / "Scripts" / "python.exe"
VENV_PYTHONW = PROJECT_DIR / ".venv" / "Scripts" / "pythonw.exe"

SRC_DIR = PROJECT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@dataclass
class CheckResult:
    section: str
    name: str
    passed: bool
    detail: str


@dataclass
class Report:
    results: list[CheckResult] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def add(self, section: str, name: str, passed: bool, detail: str) -> None:
        self.results.append(CheckResult(section, name, passed, detail))
        status = "PASS" if passed else "FAIL"
        print(f"  [{status}] {section} :: {name} -> {detail}")

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]


def load_wav_16k_f32(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    assert ch == 1 and sw == 2 and sr == 16000, f"Unexpected WAV format: ch={ch}, sw={sw}, sr={sr}"
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def normalize_for_cer(text: str) -> str:
    """Normalize optional CJK/ASCII boundary spacing while keeping characters, case, and punctuation."""
    s = re.sub(r"\s+", " ", text.strip())
    # Remove spaces directly adjacent to CJK characters or Chinese punctuation so spacing style doesn't skew CER
    s = re.sub(r"(?<=[\u4e00-\u9fff，。？！、])\s+", "", s)
    s = re.sub(r"\s+(?=[\u4e00-\u9fff，。？！、])", "", s)
    return s


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_cer(ref: str, hyp: str) -> float:
    r = normalize_for_cer(ref)
    h = normalize_for_cer(hyp)
    if not r:
        return 0.0 if not h else 1.0
    return levenshtein(r, h) / len(r)


def rms_to_dbfs(rms: float) -> float:
    return 20.0 * math.log10(max(rms, 1e-9))


def query_nvidia_smi() -> tuple[str, int, int] | None:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        first_line = out.splitlines()[0]
        name, used, total = [x.strip() for x in first_line.split(",")]
        return name, int(used), int(total)
    except Exception:
        return None


# --- Win32 helpers ---
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t

user32.OpenClipboard.argtypes = [ctypes.c_void_p]
user32.OpenClipboard.restype = ctypes.c_bool
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = ctypes.c_bool
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = ctypes.c_bool
user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
user32.CountClipboardFormats.argtypes = []
user32.CountClipboardFormats.restype = ctypes.c_int
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p

kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.restype = ctypes.c_bool
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.restype = ctypes.c_void_p


def win32_get_clipboard_state() -> tuple[str, str | None]:
    for _ in range(15):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.015)
    else:
        raise RuntimeError("Could not open clipboard")
    try:
        if user32.CountClipboardFormats() == 0:
            return "empty", None
        if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            h = user32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return "text", ""
            ptr = kernel32.GlobalLock(h)
            if not ptr:
                return "text", ""
            try:
                return "text", ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(h)
        return "non_text", None
    finally:
        user32.CloseClipboard()


def win32_set_clipboard_text(text: str | None) -> None:
    for _ in range(15):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.015)
    else:
        raise RuntimeError("Could not open clipboard for write")
    try:
        user32.EmptyClipboard()
        if text is None:
            return
        raw = text.encode("utf-16-le") + b"\x00\x00"
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not h:
            raise MemoryError("GlobalAlloc failed")
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            raise MemoryError("GlobalLock failed")
        ctypes.memmove(ptr, raw, len(raw))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            raise RuntimeError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def verify_section_a_and_b(report: Report) -> None:
    print("\n=== [A & B] CUDA GPU Execution, Strict D:\\CACHE Storage, SOTA Accuracy & Latency ===")
    from voice_dictation.config import AppConfig, MODEL_OPTIONS, ensure_cache_env

    ensure_cache_env()
    hf_home = Path(os.environ.get("HF_HOME", ""))
    ms_cache = Path(os.environ.get("MODELSCOPE_CACHE", ""))
    torch_home = Path(os.environ.get("TORCH_HOME", ""))
    cache_env_ok = (
        hf_home.resolve() == EXPECTED_HF_HOME.resolve()
        and ms_cache.resolve() == EXPECTED_MODELSCOPE_CACHE.resolve()
        and torch_home.resolve() == EXPECTED_TORCH_HOME.resolve()
    )
    report.add(
        "A.CUDA",
        "Strict D:\\CACHE env vars",
        cache_env_ok,
        f"HF_HOME={hf_home}, MODELSCOPE_CACHE={ms_cache}, TORCH_HOME={torch_home}",
    )

    from voice_dictation.asr import Transcriber
    from voice_dictation.postprocess import TextPostProcessor
    import ctranslate2
    import torch
    from opencc import OpenCC

    t2s = OpenCC("t2s")

    ct2_cuda = ctranslate2.get_cuda_device_count()
    torch_cuda = torch.cuda.is_available()
    torch_dev_name = torch.cuda.get_device_name(0) if torch_cuda else "NONE"
    report.add(
        "A.CUDA",
        "RTX 5070 CUDA runtimes (PyTorch + CTranslate2)",
        ct2_cuda > 0 and torch_cuda,
        f"torch={torch.__version__} cuda={torch_cuda} ({torch_dev_name}), ctranslate2={ctranslate2.__version__} devices={ct2_cuda}",
    )

    cfg = AppConfig()
    expected_models = {"fun-asr-nano", "qwen3-asr-1.7b", "large-v3-turbo"}
    cfg_ok = (
        cfg.model_name == "fun-asr-nano"
        and cfg.auto_sense_enabled is False
        and cfg.auto_sense_toggle_hotkey == "f9"
        and cfg.require_input_focus is True
        and abs(float(cfg.vad_silence_s) - 1.0) < 1e-6
        and expected_models.issubset(set(MODEL_OPTIONS.keys()))
    )
    report.add(
        "A.CUDA",
        "AppConfig SOTA defaults & MODEL_OPTIONS",
        cfg_ok,
        f"model={cfg.model_name}, compute={cfg.compute_type}, vad_silence_s={cfg.vad_silence_s}, options={list(MODEL_OPTIONS.keys())}",
    )
    report.metrics["model_name"] = cfg.model_name
    report.metrics["compute_type"] = cfg.compute_type

    smi_before = query_nvidia_smi()
    transcriber = Transcriber(cfg)
    t_load0 = time.perf_counter()
    transcriber.load()
    load_elapsed = time.perf_counter() - t_load0
    smi_after = query_nvidia_smi()

    dev_info = transcriber.device_info
    report.metrics["device_info"] = dev_info
    report.metrics["load_s"] = round(load_elapsed, 2)

    is_cuda_dev = ("cuda" in dev_info.lower()) and ("cpu" not in dev_info.lower())
    report.add(
        "A.CUDA",
        "Transcriber.load() on CUDA",
        bool(transcriber.is_loaded and is_cuda_dev),
        f"is_loaded={transcriber.is_loaded}, device_info='{dev_info}', load_time={load_elapsed:.2f}s",
    )

    if smi_before and smi_after:
        gpu_name, vram_before, vram_total = smi_before
        _, vram_after, _ = smi_after
        delta = vram_after - vram_before
        report.metrics["gpu_name"] = gpu_name
        report.metrics["vram_delta_mb"] = delta
        report.metrics["vram_after_mb"] = vram_after
        report.add(
            "A.CUDA",
            "GPU VRAM allocation (model footprint <4GB)",
            ("5070" in gpu_name or "RTX" in gpu_name) and 500 < delta < 4000,
            f"GPU='{gpu_name}', VRAM {vram_before} -> {vram_after}/{vram_total} MiB (model delta=+{delta} MiB)",
        )
    else:
        report.add("A.CUDA", "GPU VRAM allocation (<6.5GB budget)", False, "nvidia-smi query failed")

    # Strict cache location isolation (models in configured cache root, ZERO accidental ~/.cache downloads)
    d_ms_models = list(EXPECTED_MODELSCOPE_CACHE.rglob("*Fun-ASR-Nano*")) if EXPECTED_MODELSCOPE_CACHE.exists() else []
    d_hf_hub = EXPECTED_HF_HOME / "hub"
    d_hf_models = list(d_hf_hub.glob("models--*")) if d_hf_hub.exists() else []
    user_cache_forbidden = [
        USER_CACHE_ROOT / "huggingface",
        USER_CACHE_ROOT / "modelscope",
        USER_CACHE_ROOT / "torch",
    ]
    c_found = [str(p) for p in user_cache_forbidden if p.exists() and any(p.rglob("*"))]
    report.add(
        "A.CUDA",
        "Strict cache isolation (ZERO accidental ~/.cache model downloads)",
        len(d_ms_models) > 0 and len(c_found) == 0,
        f"modelscope matches={len(d_ms_models)}, hf models={[p.name for p in d_hf_models]}, user ~/.cache non-empty={c_found}",
    )

    # --- Section B: Strict Chinese+English SOTA Accuracy & <1s Latency ---
    pp = TextPostProcessor(cfg)

    # Known bad homophone/garble regressions strictly forbidden in outputs
    FORBIDDEN_TYPOS = ("吊用", "四代", "标点书", "标点输", "误处", "无触", "广标", "pyython", "giitha")

    benchmark_cases: list[dict[str, Any]] = [
        {
            "id": "bench_1_tech",
            "wav": FIXTURES_DIR / "bench_1_tech.wav",
            "ref": "我在 VS Code 里面用 Python 和 PyTorch 跑 CUDA，在 RTX 5070 上调用 GitHub API。",
            "must_have": ["VS Code", "Python", "PyTorch", "CUDA", "RTX 5070", "GitHub", "API", "调用"],
            "forbid": ["利用", "吊用", "要用"],
        },
        {
            "id": "bench_2_windows",
            "wav": FIXTURES_DIR / "bench_2_windows.wav",
            "ref": "跟 Windows 自带的语音输入差不多，但是识别精度要比它高，还有自动标点符号。",
            "must_have": ["Windows", "自带", "语音输入", "识别精度", "自动标点符号"],
            "forbid": ["四代", "标点书", "标点输"],
        },
        {
            "id": "bench_2_quiet_mic",
            "wav": FIXTURES_DIR / "bench_2_quiet_mic.wav",
            "ref": "跟 Windows 自带的语音输入差不多，但是识别精度要比它高，还有自动标点符号。",
            "must_have": ["Windows", "自带", "语音输入", "识别精度", "自动标点符号"],
            "forbid": ["四代", "标点书", "标点输"],
        },
        {
            "id": "bench_3_ui_focus",
            "wav": FIXTURES_DIR / "bench_3_ui_focus.wav",
            "ref": "这个 UI 弄简洁一点就行，前提是光标在对话框里面才能触发，不要误触。",
            "must_have": ["UI", "简洁", "光标", "对话框", "触发", "误触"],
            "forbid": ["误处", "无触", "广标"],
        },
        {
            "id": "bench_4_colloquial",
            "wav": FIXTURES_DIR / "bench_4_colloquial.wav",
            "ref": "我昨天在 Antigravity 里面配了一下 uv 和 Docker，感觉速度挺快的。",
            "must_have": ["Antigravity", "uv", "Docker", "速度"],
            "forbid": [],
            "check_no_leading_filler": True,
        },
        {
            "id": "kangkang_1_tech",
            "wav": FIXTURES_DIR / "kangkang_1_tech.wav",
            "ref": "我在 VS Code 里用 Python 和 PyTorch 跑 CUDA，在 RTX 5070 上调用 GitHub API。",
            "must_have": ["VS Code", "Python", "PyTorch", "CUDA", "RTX 5070", "GitHub", "API", "调用"],
            "forbid": ["利用", "吊用", "要用"],
        },
        {
            "id": "yaoyao_2_windows",
            "wav": FIXTURES_DIR / "yaoyao_2_windows.wav",
            "ref": "跟 Windows 自带的语音输入差不多，但是识别精度要比它高，还有自动标点符号。",
            "must_have": ["Windows", "自带", "语音输入", "识别精度", "自动标点符号"],
            "forbid": ["四代", "标点书", "标点输"],
        },
        {
            "id": "kangkang_3_ui_focus",
            "wav": FIXTURES_DIR / "kangkang_3_ui_focus.wav",
            "ref": "这个 UI 弄简洁一点就行，前提是光标在对话框里面才能触发，不要误触。",
            "must_have": ["UI", "简洁", "光标", "对话框", "触发", "误触"],
            "forbid": ["误处", "无触", "广标"],
        },
        {
            "id": "yaoyao_4_colloquial",
            "wav": FIXTURES_DIR / "yaoyao_4_colloquial.wav",
            "ref": "我昨天在 Antigravity 里面配了一下 uv 和 Docker，感觉速度挺快的。",
            "must_have": ["Antigravity", "uv", "Docker", "速度"],
            "forbid": [],
            "check_no_leading_filler": True,
        },
    ]

    latencies_ms: dict[str, float] = {}
    cers: dict[str, float] = {}
    samples_out: dict[str, str] = {}

    available_cases = [c for c in benchmark_cases if c["wav"].exists()]
    if not available_cases:
        report.add(
            "B.ASR",
            "Benchmark WAV fixtures",
            True,
            "Skipped WAV fixture benchmark (optional local fixtures/*.wav not generated in fresh clone)",
        )
    else:
        for case in available_cases:
            cid = case["id"]
            wav_path: Path = case["wav"]
            audio = load_wav_16k_f32(wav_path)
            t0 = time.perf_counter()
            res = transcriber.transcribe(audio)
            wall_s = time.perf_counter() - t0
            processed = pp.process(res.text)

            lat_ms = wall_s * 1000.0
            cer = compute_cer(case["ref"], processed)
            latencies_ms[cid] = round(lat_ms, 1)
            cers[cid] = round(cer * 100.0, 2)
            samples_out[cid] = processed

            res_on_cuda = "cuda" in str(res.device).lower() and "cpu" not in str(res.device).lower()
            is_simplified = t2s.convert(processed) == processed
            has_punct = any(p in processed for p in "，。？！、")
            missing_terms = [t for t in case["must_have"] if t not in processed]
            bad_typos = [b for b in (list(FORBIDDEN_TYPOS) + case["forbid"]) if b in processed]
            filler_fail = bool(
                case.get("check_no_leading_filler")
                and re.match(r"^\s*(?:呃|嗯|那个|就是说)", processed)
            )

            passed = (
                res_on_cuda
                and wall_s < 1.0
                and bool(processed.strip())
                and is_simplified
                and has_punct
                and len(missing_terms) == 0
                and len(bad_typos) == 0
                and not filler_fail
                and cer <= 0.10
            )
            report.add(
                "B.ASR",
                f"{cid} (accuracy + <1s latency)",
                passed,
                (
                    f"lat={lat_ms:.1f}ms, CER={cer*100:.2f}%, simplified={is_simplified}, punct={has_punct}, "
                    f"missing={missing_terms}, bad_typos={bad_typos}, out='{processed}'"
                ),
            )

        avg_cer = (sum(cers.values()) / len(cers)) if cers else 100.0
        avg_lat = (sum(latencies_ms.values()) / len(latencies_ms)) if latencies_ms else 9999.0
        max_lat = max(latencies_ms.values()) if latencies_ms else 9999.0
        report.metrics["avg_cer_pct"] = round(avg_cer, 2)
        report.metrics["avg_latency_ms"] = round(avg_lat, 1)
        report.metrics["max_latency_ms"] = round(max_lat, 1)
        report.metrics["cers_pct"] = cers
        report.metrics["latencies_ms"] = latencies_ms
        report.metrics["samples"] = samples_out

        report.add(
            "B.ASR",
            "Aggregate benchmark quality (avg CER <= 3.0%, max latency < 1000ms)",
            avg_cer <= 3.0 and max_lat < 1000.0 and len(cers) == len(available_cases),
            f"clips={len(cers)}/{len(available_cases)}, avg_CER={avg_cer:.2f}%, avg_lat={avg_lat:.1f}ms, max_lat={max_lat:.1f}ms",
        )

    # Direct TextPostProcessor unit tests
    trad_in = "這是一個測試，使用語音輸入來寫程式碼，測試繁體轉簡體。"
    trad_out = pp.process(trad_in)
    report.add(
        "B.Post",
        "Traditional -> Simplified (OpenCC)",
        t2s.convert(trad_out) == trad_out and "这是一个测试" in trad_out and "语音输入" in trad_out,
        f"out='{trad_out}'",
    )

    filler_in = "呃，那个，就是说，我今天想写一个 python 脚本，那个方案不错。"
    filler_out = pp.process(filler_in)
    filler_keep_in = "那个就是我要找的文件。"
    filler_keep_out = pp.process(filler_keep_in)
    report.add(
        "B.Post",
        "Conservative filler cleanup",
        (
            not re.match(r"^\s*(?:呃|那个|就是说)", filler_out)
            and "Python" in filler_out
            and "那个方案不错" in filler_out
            and filler_keep_out == "那个就是我要找的文件。"
        ),
        f"out1='{filler_out}' | keep='{filler_keep_out}'",
    )

    terms_in = "我在vscode里用pytorch和cuda跑RTX 五千零七十，也测试RDX 5070，提交到github并调用fastapi的api和chatgpt。"
    terms_out = pp.process(terms_in)
    must_have = ["VS Code", "PyTorch", "CUDA", "RTX 5070", "GitHub", "FastAPI", "API", "ChatGPT"]
    hits = [t for t in must_have if t in terms_out]
    report.add(
        "B.Post",
        "Tech terms casing & phonetic correction",
        len(hits) == len(must_have) and "RDX" not in terms_out and "五千零七十" not in terms_out,
        f"hits={len(hits)}/{len(must_have)} | out='{terms_out}'",
    )

    cfg_llm = AppConfig(
        enable_llm_polish=True,
        llm_base_url="http://127.0.0.1:1/v1",
        llm_api_key="dummy-key-for-timeout-test",
        llm_timeout=0.5,
    )
    pp_llm = TextPostProcessor(cfg_llm)
    t_llm0 = time.perf_counter()
    llm_out = pp_llm.process("测试一下 python 容错。")
    llm_dt = time.perf_counter() - t_llm0
    report.add(
        "B.Post",
        "LLM polish unreachable fallback",
        ("Python" in llm_out) and llm_dt < 3.0,
        f"out='{llm_out}', elapsed={llm_dt:.2f}s",
    )

    # Hallucination / Silence / Desk-click suppression
    rng = np.random.default_rng(42)
    click_arr = np.zeros(16000, dtype=np.float32)
    for pos in (3000, 8000, 12000):
        click_arr[pos : pos + 40] = rng.normal(0.0, 0.25, 40).astype(np.float32)

    silence_cases = [
        ("pure_silence_1s", np.zeros(16000, dtype=np.float32)),
        ("quiet_noise_1s", rng.normal(0.0, 0.0005, 16000).astype(np.float32)),
        ("short_blip_0.15s", rng.normal(0.0, 0.05, 2400).astype(np.float32)),
        ("desk_clicks_1s", click_arr),
    ]
    hallucination_keywords = ["点赞", "订阅", "字幕", "打赏", "明镜", "Thanks for watching", "Amara", "MBC"]
    all_clean = True
    case_details = []
    for cname, arr in silence_cases:
        r = transcriber.transcribe(arr)
        cleaned = pp.process(r.text)
        has_halluc = any(k.lower() in cleaned.lower() for k in hallucination_keywords)
        if cleaned.strip() != "" or has_halluc:
            all_clean = False
        case_details.append(f"{cname}='{cleaned}'")
    report.add(
        "B.ASR",
        "Silence, short-blip & desk-click suppression",
        all_clean,
        ", ".join(case_details),
    )

    # Free GPU model explicitly before launching pythonw subprocess in Section E so VRAM stays well within 8GB
    del transcriber
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def verify_section_c_audio(report: Report) -> None:
    print("\n=== [C] Microphone Capture Flow & Signal Conditioning ===")
    from voice_dictation.audio import AudioRecorder, preprocess_speech_audio

    devices = AudioRecorder.list_input_devices()
    defaults = [d for d in devices if d.is_default]
    dev_summary = [f"[{d.index}] {d.name} ({d.channels}ch@{int(d.default_samplerate)}Hz{' *' if d.is_default else ''})" for d in devices]
    report.metrics["mic_devices"] = dev_summary
    report.add(
        "C.Audio",
        "list_input_devices() (deduplicated WASAPI default)",
        len(devices) > 0 and len(defaults) == 1 and defaults[0].default_samplerate >= 44100,
        f"found {len(devices)} device(s), defaults={len(defaults)}: {dev_summary}",
    )

    # Test preprocess_speech_audio(): DC removal, quiet speech lift, silence non-amplification
    quiet_fixture = FIXTURES_DIR / "bench_2_quiet_mic.wav"
    if quiet_fixture.exists():
        quiet_audio = load_wav_16k_f32(quiet_fixture)
    else:
        t_axis = np.linspace(0.0, 2.0, 32000, endpoint=False, dtype=np.float32)
        quiet_audio = (0.015 + 0.010 * np.sin(2.0 * np.pi * 240.0 * t_axis)).astype(np.float32)
    raw_dc = float(np.mean(quiet_audio))
    norm_audio, meta = preprocess_speech_audio(quiet_audio, normalize=True)
    post_dc = float(np.mean(norm_audio))
    sil_noise = np.random.default_rng(7).normal(0.0, 0.0003, 16000).astype(np.float32)
    sil_out, sil_meta = preprocess_speech_audio(sil_noise, normalize=True)
    prep_ok = (
        abs(raw_dc) > 0.01
        and abs(post_dc) < 0.002
        and meta["gain"] > 3.0
        and meta["rms"] > 0.05
        and sil_meta["gain"] == 1.0
    )
    report.add(
        "C.Audio",
        "preprocess_speech_audio (DC+HPF+smart gain)",
        prep_ok,
        f"quiet DC {raw_dc:+.4f}->{post_dc:+.5f}, gain={meta['gain']:.2f}x, rms={meta['raw_rms']:.4f}->{meta['rms']:.4f}; silence gain={sil_meta['gain']:.2f}x",
    )

    # Real default WASAPI mic 0.8s capture (verify WASAPI hostapi resolution + valid 16kHz float32 stream)
    import sounddevice as sd

    levels: list[float] = []
    rec = AudioRecorder(device=None, on_level=lambda lv: levels.append(float(lv)))
    resolved_idx = rec._resolve_device()
    resolved_dev = sd.query_devices(resolved_idx) if resolved_idx is not None else {}
    resolved_api = sd.query_hostapis(resolved_dev["hostapi"])["name"] if resolved_dev else "UNKNOWN"
    is_wasapi_resolved = "wasapi" in str(resolved_api).lower()

    rec.start()
    time.sleep(0.8)
    audio = rec.stop()

    rms = float(np.sqrt(np.mean(audio**2))) if len(audio) else 0.0
    peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
    dbfs = rms_to_dbfs(rms)
    valid_arr = (
        isinstance(audio, np.ndarray)
        and audio.ndim == 1
        and audio.dtype == np.float32
        and len(audio) >= 4000
        and bool(np.all(np.isfinite(audio)))
    )
    valid_levels = len(levels) > 0 and all(0.0 <= x <= 1.01 for x in levels)

    report.metrics["mic_resolved_device"] = f"[{resolved_idx}] {resolved_api}"
    report.metrics["mic_record_samples"] = int(len(audio))
    report.metrics["mic_record_dur_s"] = round(len(audio) / 16000.0, 2)
    report.metrics["mic_rms_dbfs"] = round(dbfs, 1)
    report.metrics["mic_peak"] = round(peak, 5)
    report.metrics["mic_rms_callbacks"] = len(levels)
    report.add(
        "C.Audio",
        "Default WASAPI mic 0.8s capture (16kHz float32 + hostapi check)",
        valid_arr and valid_levels and is_wasapi_resolved,
        f"dev=[{resolved_idx}] ({resolved_api}), shape={getattr(audio, 'shape', None)}, dur={len(audio)/16000.0:.2f}s, rms={rms:.5f} ({dbfs:.1f} dBFS), peak={peak:.5f}, level_cbs={len(levels)}",
    )

    rec.start()
    time.sleep(0.15)
    rec.cancel()
    after_cancel = rec.stop()
    report.add(
        "C.Audio",
        "Cancel flow cleanliness",
        isinstance(after_cancel, np.ndarray) and len(after_cancel) == 0,
        f"post-cancel stop len={len(after_cancel)}",
    )


def verify_section_d_ui(report: Report) -> None:
    print("\n=== [D] Non-Focus-Stealing FloatingCapsule & DictationTray ===")
    from PySide6.QtWidgets import QApplication
    from voice_dictation.ui_capsule import FloatingCapsule
    from voice_dictation.tray import DictationTray
    from voice_dictation.config import AppConfig, MODEL_OPTIONS

    app = QApplication.instance() or QApplication(sys.argv)

    def pump(ms: int = 120) -> None:
        deadline = time.perf_counter() + ms / 1000.0
        while time.perf_counter() < deadline:
            app.processEvents()
            time.sleep(0.015)

    fg_before = user32.GetForegroundWindow()
    capsule = FloatingCapsule()
    pump(60)

    focus_log: list[str] = []
    focus_stolen = False
    ex_style_seen = 0
    capsule_hwnd = 0

    states = [
        ("loading", "模型加载中…"),
        ("standby", ""),
        ("recording", ""),
        ("transcribing", ""),
        ("info", "已就绪"),
        ("error", "测试提示"),
        ("hidden", ""),
    ]

    for st, msg in states:
        if msg:
            capsule.set_state(st, msg)
        else:
            capsule.set_state(st)
        if st == "recording":
            for lv in (0.2, 0.55, 0.85, 0.4):
                capsule.set_audio_level(lv)
                pump(40)
        else:
            pump(120)

        hwnd = int(capsule.winId())
        capsule_hwnd = hwnd
        fg_now = user32.GetForegroundWindow()
        if st == "recording":
            ex_style_seen = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
        stole = (fg_now == hwnd) or (fg_before and fg_now != fg_before)
        if stole:
            focus_stolen = True
        focus_log.append(f"{st}:fg={hex(fg_now or 0)}")

    has_noactivate = bool(ex_style_seen & WS_EX_NOACTIVATE)
    has_toolwindow = bool(ex_style_seen & WS_EX_TOOLWINDOW)
    has_topmost = bool(ex_style_seen & WS_EX_TOPMOST)
    has_transparent = bool(ex_style_seen & WS_EX_TRANSPARENT)

    report.metrics["fg_before"] = hex(fg_before or 0)
    report.metrics["capsule_hwnd"] = hex(capsule_hwnd)
    report.metrics["capsule_exstyle"] = hex(ex_style_seen)

    report.add(
        "D.UI",
        "FloatingCapsule non-focus-stealing",
        not focus_stolen,
        f"fg_before={hex(fg_before or 0)}, capsule_hwnd={hex(capsule_hwnd)}, transitions=[{', '.join(focus_log)}]",
    )
    report.add(
        "D.UI",
        "FloatingCapsule Win32 GWL_EXSTYLE",
        has_noactivate and has_toolwindow and has_topmost and has_transparent,
        f"exstyle={hex(ex_style_seen)} (NOACTIVATE={has_noactivate}, TOOLWINDOW={has_toolwindow}, TOPMOST={has_topmost}, TRANSPARENT={has_transparent})",
    )

    capsule.close()
    capsule.deleteLater()
    pump(40)

    cfg = AppConfig()
    tray = DictationTray(config=cfg, get_devices=lambda: [])
    pump(60)
    menu = tray.contextMenu()
    actions = menu.actions() if menu else []
    action_texts = [a.text() for a in actions if a.text()]
    has_panel_act = any("控制面板" in t for t in action_texts)
    has_auto_sense_act = any("自感应" in t for t in action_texts)
    has_focus_act = any("输入框" in t or "焦点" in t for t in action_texts)

    # Check updated MODEL_OPTIONS in tray's model submenu
    model_submenu_labels: list[str] = []
    for a in actions:
        if "识别模型" in a.text() and a.menu() is not None:
            model_submenu_labels = [ma.text() for ma in a.menu().actions()]
            break
    expected_labels = list(MODEL_OPTIONS.values())
    models_synced = all(lbl in model_submenu_labels for lbl in expected_labels)

    report.add(
        "D.UI",
        "DictationTray construction, panel action, toggles & SOTA model menu",
        menu is not None and len(actions) >= 4 and has_panel_act and has_auto_sense_act and has_focus_act and models_synced,
        f"actions={len(actions)}, open_panel={has_panel_act}, auto_sense={has_auto_sense_act}, focus_guard={has_focus_act}, model_submenu={model_submenu_labels}",
    )

    # Verify new matte-obsidian ControlPanel (ui_panel.py): construction, sync_config,
    # runtime updates, hide-to-tray closeEvent, and DictationController wiring
    from PySide6.QtGui import QCloseEvent
    from voice_dictation.ui_panel import ControlPanel
    from voice_dictation.app import DictationController

    panel = ControlPanel(config=cfg, get_devices=lambda: [])
    pump(40)

    # Bidirectional config sync check (panel + tray)
    cfg_alt = AppConfig(
        auto_sense_enabled=True,
        require_input_focus=False,
        model_name="qwen3-asr-1.7b",
        hotkey="f8",
        enable_local_clean=False,
        enable_llm_polish=True,
        restore_clipboard=False,
    )
    panel.sync_config(cfg_alt)
    tray.sync_config(cfg_alt)
    panel.set_runtime_status("ready", "RTX 5070 · 0.35s")
    panel.set_audio_level(0.42)
    panel.set_last_result("测试控制面板最近识别显示。", 0.352)
    pump(30)

    sync_ok = (
        panel._sw_auto_sense.isChecked() is True
        and panel._sw_focus_guard.isChecked() is False
        and panel._cmb_model.currentData() == "qwen3-asr-1.7b"
        and panel._cmb_hotkey.currentData() == "f8"
        and panel._chip_local_clean.isChecked() is False
        and panel._chip_llm_polish.isChecked() is True
        and panel._chip_restore_clip.isChecked() is False
        and tray._act_auto_sense.isChecked() is True
        and tray._act_require_focus.isChecked() is False
        and "352 ms" in panel._latency_badge.text()
    )

    # Verify closeEvent hides-to-tray (ignores close when _allow_close is False)
    close_ev = QCloseEvent()
    panel.closeEvent(close_ev)
    hide_on_close_ok = (not close_ev.isAccepted()) and (not panel.isVisible())

    # Verify allow_close=True lets close succeed cleanly during shutdown
    panel.set_allow_close(True)
    close_ev2 = QCloseEvent()
    panel.closeEvent(close_ev2)
    allow_close_ok = close_ev2.isAccepted()

    report.add(
        "D.UI",
        "ControlPanel construction, sync_config & hide-to-tray closeEvent",
        sync_ok and hide_on_close_ok and allow_close_ok,
        f"size={panel.width()}x{panel.height()}, sync_ok={sync_ok}, hide_on_close={hide_on_close_ok}, allow_close={allow_close_ok}",
    )

    panel.deleteLater()
    tray.hide()
    tray.deleteLater()
    pump(40)

    # Verify DictationController integrates ControlPanel + DictationTray + FloatingCapsule cleanly
    ctrl = DictationController(app)
    ctrl_wired = (
        isinstance(getattr(ctrl, "_panel", None), ControlPanel)
        and isinstance(getattr(ctrl, "_tray", None), DictationTray)
        and isinstance(getattr(ctrl, "_capsule", None), FloatingCapsule)
    )
    # Cleanly release controller widgets without calling QApplication.quit() loop issues
    ctrl._panel.set_allow_close(True)
    ctrl._panel.close()
    ctrl._capsule.close()
    ctrl._tray.hide()
    ctrl._panel.deleteLater()
    ctrl._capsule.deleteLater()
    ctrl._tray.deleteLater()
    pump(40)
    report.add(
        "D.UI",
        "DictationController wires ControlPanel + Tray + Capsule",
        ctrl_wired,
        f"panel={type(getattr(ctrl, '_panel', None)).__name__}, tray={type(getattr(ctrl, '_tray', None)).__name__}, capsule={type(getattr(ctrl, '_capsule', None)).__name__}",
    )


def verify_section_e_hooks_and_launchers(report: Report) -> None:
    print("\n=== [E] Hotkey, Clipboard Injector, Launchers & App Startup ===")
    from voice_dictation import hotkey as hotkey_mod
    from voice_dictation import injector as injector_mod

    expected_keys = {"right_alt", "right_ctrl", "f2", "f8", "caps_lock"}
    opts = getattr(hotkey_mod, "HOTKEY_OPTIONS", {})
    report.add(
        "E.Hooks",
        "HOTKEY_OPTIONS completeness",
        expected_keys.issubset(set(opts.keys())),
        f"keys={list(opts.keys())}",
    )

    listener = hotkey_mod.GlobalHotkeyListener(hotkey="right_alt", toggle_hotkey="f9")
    listener.start()
    time.sleep(0.2)
    listener.set_hotkey("f8")
    time.sleep(0.05)
    listener.set_hotkey("right_ctrl")
    time.sleep(0.05)
    listener.set_hotkey("right_alt")
    has_toggle_setter = hasattr(listener, "set_toggle_hotkey")
    if has_toggle_setter:
        listener.set_toggle_hotkey("f8")
        time.sleep(0.05)
        listener.set_toggle_hotkey("f9")
    t_stop0 = time.perf_counter()
    listener.stop()
    stop_dt = time.perf_counter() - t_stop0
    report.add(
        "E.Hooks",
        "GlobalHotkeyListener start/switch/toggle/stop",
        stop_dt < 2.0 and has_toggle_setter,
        f"cleanly started, switched PTT & toggle hotkeys, stopped in {stop_dt*1000:.1f}ms",
    )

    input_cls = getattr(injector_mod, "INPUT", None) or getattr(injector_mod, "_INPUT", None)
    if input_cls is not None:
        sz = ctypes.sizeof(input_cls)
        report.add("E.Hooks", "Win32 INPUT struct size (x64 == 40)", sz == 40, f"sizeof(INPUT)={sz}")
    else:
        report.add("E.Hooks", "Win32 INPUT struct size (x64 == 40)", False, "INPUT class not found")

    inj = injector_mod.TextInjector()
    empty_ret = inj.inject("")
    report.add("E.Hooks", "TextInjector.inject('') returns False", empty_ret is False, f"returned {empty_ret}")

    # Verify send_ctrl_v builds exact 4x40-byte Ctrl+V INPUT sequence with mocked SendInput
    u32_inj = getattr(injector_mod, "_user32", None)
    if u32_inj is not None and hasattr(inj, "send_ctrl_v"):
        orig_si = u32_inj.SendInput
        orig_gaks = u32_inj.GetAsyncKeyState
        captured_seq: list[tuple[int, int]] = []
        captured_meta: list[tuple[int, int]] = []

        def _mock_gaks(vk: int) -> int:
            return 0

        def _mock_si(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
            captured_meta.append((int(n_inputs), int(cb_size)))
            for i in range(int(n_inputs)):
                item = p_inputs[i]
                captured_seq.append((int(item.ki.wVk), int(item.ki.dwFlags)))
            return int(n_inputs)

        try:
            u32_inj.GetAsyncKeyState = _mock_gaks
            u32_inj.SendInput = _mock_si
            scv_ok = inj.send_ctrl_v()
        finally:
            u32_inj.SendInput = orig_si
            u32_inj.GetAsyncKeyState = orig_gaks

        got_vks = [vk for vk, _ in captured_seq]
        got_ups = [bool(fl & 0x0002) for _, fl in captured_seq]
        seq_ok = (
            scv_ok
            and captured_meta == [(4, 40)]
            and got_vks == [0x11, 0x56, 0x56, 0x11]
            and got_ups == [False, False, True, True]
        )
        report.add(
            "E.Hooks",
            "TextInjector.send_ctrl_v() INPUT sequence (mocked SendInput)",
            seq_ok,
            f"meta={captured_meta}, vks={[hex(v) for v in got_vks]}, keyups={got_ups}",
        )

    orig_kind, orig_text = win32_get_clipboard_state()
    if orig_kind == "non_text":
        report.add(
            "E.Hooks",
            "TextInjector clipboard save/write/restore",
            True,
            "Skipped mutating clipboard because user currently has non-text data (e.g. image/file) on clipboard",
        )
    else:
        sentinel = "__VOICE_DICTATION_QA_SENTINEL_原有剪贴板__"
        test_payload = "QA测试 Fun-ASR-Nano RTX 5070 注入文本"
        observed_during_paste: list[str | None] = []
        orig_fn = inj.send_ctrl_v

        def fake_send_ctrl_v(*args: Any, **kwargs: Any) -> bool:
            _, cur = win32_get_clipboard_state()
            observed_during_paste.append(cur)
            return True

        try:
            inj.send_ctrl_v = fake_send_ctrl_v  # type: ignore[assignment]
            win32_set_clipboard_text(sentinel)
            ok = inj.inject(test_payload, restore_clipboard=True)
            _, final_val = win32_get_clipboard_state()
            pasted_ok = len(observed_during_paste) >= 1 and observed_during_paste[0] == test_payload
            restored_ok = final_val == sentinel

            user_new = "__USER_COPIED_DURING_PASTE__"

            def fake_send_user_copies(*args: Any, **kwargs: Any) -> bool:
                win32_set_clipboard_text(user_new)
                return True

            inj.send_ctrl_v = fake_send_user_copies  # type: ignore[assignment]
            win32_set_clipboard_text(sentinel)
            inj.inject(test_payload, restore_clipboard=True)
            _, after_user_copy = win32_get_clipboard_state()
            no_clobber_ok = after_user_copy == user_new
            report.add(
                "E.Hooks",
                "TextInjector clipboard save/write/restore",
                bool(ok and pasted_ok and restored_ok and no_clobber_ok),
                f"inject_ok={ok}, pasted_ok={pasted_ok}, restored={restored_ok}, no_clobber={no_clobber_ok}",
            )
        finally:
            inj.send_ctrl_v = orig_fn  # type: ignore[assignment]
            win32_set_clipboard_text(orig_text if orig_kind == "text" else None)

    vbs_path = PROJECT_DIR / "start_voice_dictation.vbs"
    bat_path = PROJECT_DIR / "start_voice_dictation.bat"
    readme_path = PROJECT_DIR / "README.md"

    vbs_text = vbs_path.read_text(encoding="utf-8", errors="replace") if vbs_path.exists() else ""
    vbs_ok = "pythonw.exe" in vbs_text.lower() and "-m voice_dictation" in vbs_text
    report.add("E.Launch", "start_voice_dictation.vbs paths & env", vbs_ok, f"exists={vbs_path.exists()}, size={len(vbs_text)}B")

    bat_text = bat_path.read_text(encoding="utf-8", errors="replace") if bat_path.exists() else ""
    bat_ok = "python.exe" in bat_text.lower() and "-m voice_dictation" in bat_text
    report.add("E.Launch", "start_voice_dictation.bat paths", bat_ok, f"exists={bat_path.exists()}, size={len(bat_text)}B")

    readme_ok = readme_path.exists() and readme_path.stat().st_size > 200
    report.add("E.Launch", "README.md present", readme_ok, f"exists={readme_path.exists()}, size={readme_path.stat().st_size if readme_path.exists() else 0}B")

    # Verify redesigned multi-size voice_dictation.ico (16..256px) + Win32 LoadImageW
    ico_path = PROJECT_DIR / "assets" / "voice_dictation.ico"
    ico_sizes: list[int] = []
    ico_load_ok = False
    if ico_path.exists():
        raw_ico = ico_path.read_bytes()
        if len(raw_ico) >= 6:
            reserved, ico_type, count = struct.unpack("<HHH", raw_ico[:6])
            if reserved == 0 and ico_type == 1 and len(raw_ico) >= 6 + 16 * count:
                for i in range(count):
                    b_w, b_h = raw_ico[6 + 16 * i], raw_ico[6 + 16 * i + 1]
                    w = 256 if b_w == 0 else b_w
                    h = 256 if b_h == 0 else b_h
                    if w == h:
                        ico_sizes.append(w)
        user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.DestroyIcon.argtypes = [ctypes.c_void_p]
        user32.DestroyIcon.restype = ctypes.c_bool
        loaded_all = True
        for sz in (16, 32, 48, 64, 128, 256):
            hicon = user32.LoadImageW(None, str(ico_path), 1, sz, sz, 0x0010)
            if hicon:
                user32.DestroyIcon(hicon)
            else:
                loaded_all = False
        ico_load_ok = loaded_all

    expected_ico_sizes = [16, 32, 48, 64, 128, 256]
    ico_ok = ico_path.exists() and sorted(ico_sizes) == expected_ico_sizes and ico_load_ok
    report.add(
        "E.Launch",
        "voice_dictation.ico multi-size & Win32 LoadImageW",
        ico_ok,
        f"size={ico_path.stat().st_size if ico_path.exists() else 0}B, sizes={sorted(ico_sizes)}, LoadImageW_6of6={ico_load_ok}",
    )

    # Verify Windows Desktop shortcut (AI 语音输入.lnk) if created on this machine
    ps_lnk = (
        "$desk = [Environment]::GetFolderPath('Desktop'); "
        "$lnkPath = Join-Path $desk 'AI 语音输入.lnk'; "
        "if (-not (Test-Path $lnkPath)) { Write-Output '{\"exists\":false}'; exit 0 }; "
        "$sh = New-Object -ComObject WScript.Shell; "
        "$sc = $sh.CreateShortcut($lnkPath); "
        "@{exists=$true; path=$lnkPath; target=$sc.TargetPath; args=$sc.Arguments; "
        "workdir=$sc.WorkingDirectory; icon=$sc.IconLocation; desc=$sc.Description} | ConvertTo-Json -Compress"
    )
    lnk_raw = subprocess.check_output(
        ["powershell", "-NoProfile", "-Command", ps_lnk],
        text=True,
        timeout=10,
    ).strip()
    lnk_info = json.loads(lnk_raw) if lnk_raw else {"exists": False}
    if not lnk_info.get("exists"):
        report.add(
            "E.Launch",
            "Desktop shortcut AI 语音输入.lnk properties",
            True,
            "Skipped (optional user desktop shortcut not present on this machine)",
        )
    else:
        lnk_target = str(lnk_info.get("target", ""))
        lnk_args = str(lnk_info.get("args", ""))
        lnk_wd = str(lnk_info.get("workdir", ""))
        lnk_icon = str(lnk_info.get("icon", ""))
        lnk_desc = str(lnk_info.get("desc", ""))
        target_ok = (
            (Path(lnk_target).resolve() == VENV_PYTHONW.resolve() and "-m voice_dictation" in lnk_args)
            or ("wscript.exe" in lnk_target.lower() and "start_voice_dictation.vbs" in lnk_args.lower())
        )
        wd_ok = bool(lnk_wd) and Path(lnk_wd).resolve() == PROJECT_DIR.resolve()
        icon_file_part = lnk_icon.split(",")[0].strip()
        icon_ok = bool(icon_file_part) and Path(icon_file_part).resolve() == ico_path.resolve() and lnk_icon.endswith(",0")
        lnk_ok = target_ok and wd_ok and icon_ok and bool(lnk_desc.strip())
        report.add(
            "E.Launch",
            "Desktop shortcut AI 语音输入.lnk properties",
            lnk_ok,
            f"path={lnk_info.get('path')}, target={lnk_target}, args={lnk_args!r}, workdir={lnk_wd}, icon={lnk_icon}",
        )

    # pythonw.exe -m voice_dictation startup + single-instance mutex check
    # Check first if user already has a live Voice Dictation instance holding the mutex
    MUTEX_SYNCHRONIZE = 0x00100000
    kernel32.OpenMutexW.argtypes = [ctypes.c_uint, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool

    existing_mutex = kernel32.OpenMutexW(MUTEX_SYNCHRONIZE, False, "Local\\AntigravityVoiceDictationMutex")
    user_instance_running = bool(existing_mutex)
    if existing_mutex:
        kernel32.CloseHandle(existing_mutex)

    log_path = PROJECT_DIR / "logs" / "app.log"
    log_offset = log_path.stat().st_size if log_path.exists() else 0

    def _read_log_delta() -> str:
        if not log_path.exists():
            return ""
        raw = log_path.read_bytes()
        return raw[log_offset:].decode("utf-8", errors="replace")

    env = os.environ.copy()
    env["HF_HOME"] = str(EXPECTED_HF_HOME)
    env["HF_ENDPOINT"] = "https://hf-mirror.com"
    env["MODELSCOPE_CACHE"] = str(EXPECTED_MODELSCOPE_CACHE)
    env["TORCH_HOME"] = str(EXPECTED_TORCH_HOME)

    if user_instance_running:
        # User already has a live instance running: verify pythonw.exe boots cleanly,
        # loads all redesigned modules under pythonw (null stdout/stderr), detects the
        # existing mutex, posts raise-panel message, and exits cleanly with rc=0.
        t_start = time.perf_counter()
        proc = subprocess.Popen(
            [str(VENV_PYTHONW), "-m", "voice_dictation"],
            cwd=str(PROJECT_DIR),
            env=env,
        )
        try:
            rc_dup = proc.wait(timeout=12.0)
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            rc_dup = -999
        dt_dup = time.perf_counter() - t_start
        time.sleep(0.2)
        new_log = _read_log_delta()
        mutex_logged = "Another Voice Dictation instance is already running" in new_log

        # Also verify real pythonw.exe (stdout=None, stderr=None) can construct ControlPanel,
        # FloatingCapsule, DictationTray & DictationController cleanly without crashing!
        pyw_smoke_code = (
            "import sys; assert sys.stdout is None and sys.stderr is None; "
            "from PySide6.QtWidgets import QApplication; "
            "from voice_dictation.config import AppConfig, ensure_cache_env; ensure_cache_env(); "
            "from voice_dictation.app import DictationController; "
            "app = QApplication([]); ctrl = DictationController(app); "
            "ctrl._panel.set_allow_close(True); ctrl._panel.close(); ctrl._capsule.close(); ctrl._tray.hide()"
        )
        pyw_smoke = subprocess.run(
            [str(VENV_PYTHONW), "-c", pyw_smoke_code],
            cwd=str(PROJECT_DIR),
            env=env,
            timeout=15.0,
        )

        report.metrics["pythonw_mode"] = "live_user_instance_present"
        report.add(
            "E.Launch",
            "pythonw.exe clean UI/Controller boot (null stdout/stderr)",
            pyw_smoke.returncode == 0,
            f"pythonw smoke rc={pyw_smoke.returncode} (real pythonw.exe with stdout=None, stderr=None)",
        )
        report.add(
            "E.Launch",
            "Single-instance mutex & raise-panel on duplicate pythonw launch",
            rc_dup == 0 and mutex_logged,
            f"live user instance detected; duplicate pythonw exited rc={rc_dup} in {dt_dup:.2f}s, mutex_logged={mutex_logged}",
        )
        has_err = (
            "Traceback (most recent call last)" in new_log
            or "[CRITICAL]" in new_log
            or "[ERROR]" in new_log
        )
        tail = " | ".join(line.strip() for line in new_log.strip().splitlines()[-4:])
        report.add(
            "E.Launch",
            "app.log clean on pythonw launch (0 errors)",
            bool(new_log.strip()) and (not has_err),
            f"new_bytes={len(new_log.encode('utf-8'))}, has_err={has_err}, tail='{tail[:240]}'",
        )
    else:
        proc: subprocess.Popen[Any] | None = None
        proc2: subprocess.Popen[Any] | None = None
        try:
            t_start = time.perf_counter()
            proc = subprocess.Popen(
                [str(VENV_PYTHONW), "-m", "voice_dictation"],
                cwd=str(PROJECT_DIR),
                env=env,
            )

            asr_ready_logged = False
            ready_s = 0.0
            deadline = t_start + 45.0
            while time.perf_counter() < deadline:
                if proc.poll() is not None:
                    break
                delta_log = _read_log_delta()
                if "ASR ready:" in delta_log:
                    asr_ready_logged = True
                    ready_s = time.perf_counter() - t_start
                    break
                time.sleep(0.3)

            alive = proc.poll() is None

            mutex_ok = False
            proc2_rc = None
            if alive:
                proc2 = subprocess.Popen(
                    [str(VENV_PYTHON), "-m", "voice_dictation"],
                    cwd=str(PROJECT_DIR),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    proc2_rc = proc2.wait(timeout=12.0)
                    mutex_ok = proc2_rc == 0
                except subprocess.TimeoutExpired:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc2.pid)], capture_output=True)
                    proc2_rc = -999
                    mutex_ok = False

            report.metrics["pythonw_ready_s"] = round(ready_s, 2)
            report.add(
                "E.Launch",
                "pythonw.exe -m voice_dictation startup & ASR ready",
                alive and asr_ready_logged,
                f"pid={proc.pid}, alive={alive}, asr_ready={asr_ready_logged} ({ready_s:.2f}s), rc={proc.poll()}",
            )
            report.add(
                "E.Launch",
                "Single-instance mutex enforcement",
                mutex_ok,
                f"second_instance_rc={proc2_rc} (expected 0)",
            )
        finally:
            for p in (proc2, proc):
                if p is not None and p.poll() is None:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                    try:
                        p.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        pass

        new_log = _read_log_delta()
        has_err = (
            "Traceback (most recent call last)" in new_log
            or "[CRITICAL]" in new_log
            or "[ERROR]" in new_log
        )
        has_http = "HTTP Request:" in new_log
        tail = " | ".join(line.strip() for line in new_log.strip().splitlines()[-4:])
        report.add(
            "E.Launch",
            "app.log startup clean & offline-cached (0 errors, 0 HTTP)",
            bool(new_log.strip()) and (not has_err) and (not has_http),
            f"new_bytes={len(new_log.encode('utf-8'))}, has_err={has_err}, has_http={has_http}, tail='{tail[:240]}'",
        )


def verify_section_g_auto_sense(report: Report) -> None:
    print("\n=== [G] Auto-Sense: InputFocusGuard & Upgraded AutoSenseListener ===")
    from voice_dictation.audio import AudioRecorder
    from voice_dictation.focus_guard import FocusCheckResult, InputFocusGuard
    from voice_dictation.vad_listener import AutoSenseListener

    # 1. InputFocusGuard speed & non-focus-stealing
    guard = InputFocusGuard()
    fg_before = user32.GetForegroundWindow()
    _ = guard.is_text_input_focused()
    times_ms: list[float] = []
    res_last: Any = None
    for _ in range(5):
        t0 = time.perf_counter()
        res_last = guard.is_text_input_focused()
        times_ms.append((time.perf_counter() - t0) * 1000.0)
    fg_after = user32.GetForegroundWindow()
    avg_ms = sum(times_ms) / len(times_ms)
    valid_res = (
        isinstance(res_last, FocusCheckResult)
        and isinstance(res_last.is_input_box, bool)
        and isinstance(res_last.reason, str)
        and isinstance(res_last.app_name, str)
        and isinstance(res_last.control_type, str)
    )
    report.metrics["focus_guard_avg_ms"] = round(avg_ms, 2)
    report.add(
        "G.AutoSense",
        "InputFocusGuard live check (<25ms, no focus steal)",
        valid_res and avg_ms < 25.0 and (fg_after == fg_before),
        f"avg={avg_ms:.2f}ms (max={max(times_ms):.2f}ms), fg_unchanged={fg_after == fg_before}, result={res_last}",
    )

    # 2. AutoSenseListener.process_chunk: speech + 0.55s mid-sentence pause MUST stay 1 intact segment!
    yaoyao_wav = FIXTURES_DIR / "yaoyao_2_windows.wav"
    if not yaoyao_wav.exists():
        report.add(
            "G.AutoSense",
            "AutoSenseListener hysteresis (0.55s pause kept intact as 1 segment)",
            True,
            "Skipped (optional local fixture yaoyao_2_windows.wav not present)",
        )
        stream_with_pause = np.zeros(16000 * 2, dtype=np.float32)
    else:
        speech_audio = load_wav_16k_f32(yaoyao_wav)
        mid = len(speech_audio) // 2
        pre_sil = np.zeros(int(16000 * 0.5), dtype=np.float32)
        breath_pause = np.zeros(int(16000 * 0.55), dtype=np.float32)  # 0.55s breathing pause (< 1.0s silence_duration_s)
        post_sil = np.zeros(int(16000 * 1.4), dtype=np.float32)
        stream_with_pause = np.concatenate([pre_sil, speech_audio[:mid], breath_pause, speech_audio[mid:], post_sil])

        chunk_size = 512
        starts: list[float] = []
        segments: list[np.ndarray] = []
        levels: list[float] = []

        vad_active = AutoSenseListener(
            on_speech_start=lambda: starts.append(time.perf_counter()),
            on_speech_end=lambda seg: segments.append(seg),
            on_level=lambda lv: levels.append(float(lv)),
            should_listen=lambda: True,
            silence_duration_s=1.0,
            min_speech_s=0.35,
        )
        for idx in range(0, len(stream_with_pause), chunk_size):
            vad_active.process_chunk(stream_with_pause[idx : idx + chunk_size])

        seg_durs = [round(len(s) / 16000.0, 2) for s in segments]
        intact_ok = len(starts) == 1 and len(segments) == 1 and seg_durs[0] >= 7.5
        report.metrics["vad_hysteresis_segments_s"] = seg_durs
        report.add(
            "G.AutoSense",
            "AutoSenseListener hysteresis (0.55s pause kept intact as 1 segment)",
            intact_ok,
            f"starts={len(starts)}, segments={len(segments)} (durs_s={seg_durs}), level_cbs={len(levels)}",
        )

    chunk_size = 512

    # 3. should_listen=False suppression
    sup_starts: list[int] = []
    sup_ends: list[np.ndarray] = []
    vad_suppressed = AutoSenseListener(
        on_speech_start=lambda: sup_starts.append(1),
        on_speech_end=lambda seg: sup_ends.append(seg),
        should_listen=lambda: False,
        silence_duration_s=1.0,
    )
    for idx in range(0, len(stream_with_pause), chunk_size):
        vad_suppressed.process_chunk(stream_with_pause[idx : idx + chunk_size])
    report.add(
        "G.AutoSense",
        "AutoSenseListener should_listen=False suppression",
        len(sup_starts) == 0 and len(sup_ends) == 0,
        f"starts={len(sup_starts)}, ends={len(sup_ends)}",
    )

    # 4. set_paused(True) suppression
    p_starts: list[int] = []
    p_ends: list[np.ndarray] = []
    vad_paused = AutoSenseListener(
        on_speech_start=lambda: p_starts.append(1),
        on_speech_end=lambda seg: p_ends.append(seg),
        should_listen=lambda: True,
        silence_duration_s=1.0,
    )
    vad_paused.set_paused(True)
    for idx in range(0, len(stream_with_pause), chunk_size):
        vad_paused.process_chunk(stream_with_pause[idx : idx + chunk_size])
    report.add(
        "G.AutoSense",
        "AutoSenseListener set_paused(True) suppression",
        len(p_starts) == 0 and len(p_ends) == 0,
        f"starts={len(p_starts)}, ends={len(p_ends)}",
    )

    # 5. Live WASAPI native-rate resolution & clean start/stop
    default_devs = [d for d in AudioRecorder.list_input_devices() if d.is_default]
    expected_dev = default_devs[0].index if default_devs else None
    expected_sr = int(default_devs[0].default_samplerate) if default_devs else 48000

    vad_live = AutoSenseListener(device=None, should_listen=lambda: False)
    vad_live.start()
    time.sleep(0.3)
    active_dev = getattr(vad_live, "active_device", None)
    active_sr = getattr(vad_live, "active_samplerate", None)
    t_s0 = time.perf_counter()
    vad_live.stop()
    stop_ms = (time.perf_counter() - t_s0) * 1000.0
    wasapi_ok = (active_dev == expected_dev) and (active_sr == expected_sr) and stop_ms < 2000.0
    report.add(
        "G.AutoSense",
        "AutoSenseListener live WASAPI native-rate resolution & stop",
        wasapi_ok,
        f"active_device={active_dev} (expected {expected_dev}), active_samplerate={active_sr}Hz (expected {expected_sr}Hz), stop={stop_ms:.1f}ms",
    )


def verify_section_f_workspace(report: Report) -> None:
    print("\n=== [F] Workspace Organization & Cleanliness ===")
    loose_files = [p.name for p in WORKSPACE_ROOT.iterdir() if p.is_file()]
    report.add(
        "F.Workspace",
        "No loose files in parent workspace root",
        len(loose_files) == 0,
        f"loose_files={loose_files}",
    )

    expected_project_files = [
        "pyproject.toml",
        "LICENSE",
        ".gitignore",
        "config.example.json",
        "start_voice_dictation.vbs",
        "start_voice_dictation.bat",
        "README.md",
        "assets/voice_dictation.ico",
        "src/voice_dictation/__init__.py",
        "src/voice_dictation/__main__.py",
        "src/voice_dictation/config.py",
        "src/voice_dictation/audio.py",
        "src/voice_dictation/asr.py",
        "src/voice_dictation/postprocess.py",
        "src/voice_dictation/hotkey.py",
        "src/voice_dictation/injector.py",
        "src/voice_dictation/focus_guard.py",
        "src/voice_dictation/vad_listener.py",
        "src/voice_dictation/ui_capsule.py",
        "src/voice_dictation/ui_panel.py",
        "src/voice_dictation/tray.py",
        "src/voice_dictation/app.py",
    ]
    missing = [rel for rel in expected_project_files if not (PROJECT_DIR / rel).exists()]
    report.add(
        "F.Workspace",
        "All expected deliverables present",
        len(missing) == 0,
        f"missing={missing}",
    )


def main() -> int:
    report = Report()
    sections = [
        ("A&B", verify_section_a_and_b),
        ("C", verify_section_c_audio),
        ("D", verify_section_d_ui),
        ("G", verify_section_g_auto_sense),
        ("E", verify_section_e_hooks_and_launchers),
        ("F", verify_section_f_workspace),
    ]
    for label, fn in sections:
        try:
            fn(report)
        except Exception as exc:
            tb = traceback.format_exc()
            report.add(label, "Unhandled exception", False, f"{exc!r}\n{tb}")

    print("\n================ QA SUMMARY ================")
    total = len(report.results)
    failed = report.failed
    print(f"Total checks: {total} | Passed: {total - len(failed)} | Failed: {len(failed)}")
    if report.metrics:
        print("Key metrics:")
        for k, v in report.metrics.items():
            print(f"  - {k}: {v}")
    if failed:
        print("FAILED CHECKS:")
        for f in failed:
            print(f"  * [{f.section}] {f.name}: {f.detail}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
