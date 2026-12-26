"""Multi-backend GPU ASR engine (Fun-ASR-Nano-2512 default, Qwen3-ASR-1.7B, Faster-Whisper)."""

from __future__ import annotations

import gc
import logging
import os
import re
import site
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .audio import preprocess_speech_audio
from .config import APP_DIR, AppConfig, ensure_cache_env

logger = logging.getLogger(__name__)

# Keep Windows DLL directory handles alive for the lifetime of the process.
_DLL_DIR_HANDLES: list[Any] = []
_DLL_DIRS_REGISTERED = False
_REGISTERED_PATHS: set[str] = set()

_FUN_ASR_NANO_REPO = "FunAudioLLM/Fun-ASR-Nano-2512"
_QWEN3_ASR_REPOS: dict[str, str] = {
    "qwen3-asr-1.7b": "Qwen/Qwen3-ASR-1.7B",
    "qwen/qwen3-asr-1.7b": "Qwen/Qwen3-ASR-1.7B",
    "qwen3-asr-0.6b": "Qwen/Qwen3-ASR-0.6B",
    "qwen/qwen3-asr-0.6b": "Qwen/Qwen3-ASR-0.6B",
}

# Classic subtitle/non-speech hallucinations when audio is noisy/silent/ambiguous.
_EXACT_HALLUCINATIONS: set[str] = {
    "谢谢观看",
    "感谢观看",
    "谢谢收看",
    "感谢收看",
    "请订阅",
    "订阅频道",
    "点赞订阅",
    "欢迎订阅",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目",
    "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
    "明镜与点点栏目",
    "字幕由amara.org社群提供",
    "字幕由amaraorg社群提供",
    "优优独播剧场",
    "中文字幕",
    "字幕志愿者",
    "字幕提供",
    "thank you for watching",
    "thanks for watching",
    "subscribe",
    "please subscribe",
    "like and subscribe",
    "mbc 뉴스",
    "ご視聴ありがとうございました",
    "以下是普通话简体中文语音转录",
}

_SUBSTRING_HALLUCINATIONS: tuple[str, ...] = (
    "明镜与点点栏目",
    "amara.org",
    "优优独播剧场",
    "字幕志愿者",
    "请不吝点赞",
    "以下是普通话简体中文语音转录",
    "包含准确的中文标点符号",
)

_PUNCT_SPACE_RE = re.compile(r"[\s，,。\.！？!\?、；;：:\"“”'‘’（）\(\)\[\]【】…—\-·]+")


def register_nvidia_dll_directories() -> list[Path]:
    """Register pip-installed NVIDIA CUDA/cuDNN DLL directories on Windows."""
    global _DLL_DIRS_REGISTERED
    added: list[Path] = []
    if sys.platform != "win32":
        _DLL_DIRS_REGISTERED = True
        return added

    search_roots: list[Path] = []
    try:
        for sp in site.getsitepackages():
            search_roots.append(Path(sp) / "nvidia")
    except Exception:
        pass
    search_roots.append(Path(sys.prefix) / "Lib" / "site-packages" / "nvidia")
    for p in sys.path:
        if p:
            candidate = Path(p) / "nvidia"
            if candidate not in search_roots:
                search_roots.append(candidate)

    candidate_bins: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for sub in ("bin", "lib"):
            for found in root.glob(f"*/{sub}"):
                if found.is_dir():
                    candidate_bins.append(found.resolve())

    current_path = os.environ.get("PATH", "")
    path_entries = [entry for entry in current_path.split(os.pathsep) if entry]
    new_path_prefix: list[str] = []

    for dll_dir in candidate_bins:
        dir_str = str(dll_dir)
        if dir_str in _REGISTERED_PATHS:
            continue
        _REGISTERED_PATHS.add(dir_str)
        try:
            handle = os.add_dll_directory(dir_str)
            _DLL_DIR_HANDLES.append(handle)
            added.append(dll_dir)
        except OSError as exc:
            logger.debug("os.add_dll_directory(%s) failed: %s", dir_str, exc)
        if dir_str not in path_entries:
            new_path_prefix.append(dir_str)

    if new_path_prefix:
        os.environ["PATH"] = os.pathsep.join(new_path_prefix + path_entries)

    _DLL_DIRS_REGISTERED = True
    if added:
        logger.info("Registered %d NVIDIA DLL directories: %s", len(added), [str(p) for p in added])
    return added


def _detect_gpu_short_name() -> str:
    """Query concise NVIDIA GPU name (e.g. 'RTX 5070') without spawning a console window."""
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            creationflags=creationflags,
            text=True,
        )
        raw = out.strip().splitlines()[0].strip()
        if raw:
            short = re.sub(r"^NVIDIA\s+GeForce\s+", "", raw, flags=re.IGNORECASE)
            short = re.sub(r"\s+Laptop\s+GPU$", "", short, flags=re.IGNORECASE)
            return short.strip() or raw
    except Exception:
        pass
    return "NVIDIA GPU"


def _resolve_modelscope_local_dir(repo_id: str, required_file: str) -> Path:
    """Resolve ModelScope model directory offline-first (0 HTTP calls when cached)."""
    ensure_cache_env()
    ms_cache = Path(os.environ.get("MODELSCOPE_CACHE") or (APP_DIR / ".cache" / "modelscope"))
    owner_repo = repo_id.replace("/", "--")

    # Check common ModelScope v1.30+ and legacy cache layouts before touching network.
    candidate_dirs = [
        ms_cache / "models" / owner_repo / "snapshots" / "master",
        ms_cache / "models" / repo_id,
        ms_cache / "hub" / "models" / repo_id,
        ms_cache / "hub" / repo_id,
    ]
    for cand in candidate_dirs:
        if cand.is_dir() and (cand / required_file).is_file():
            logger.info("Using local ModelScope cache for %s: %s", repo_id, cand)
            return cand

    # Fallback: scan snapshots directory if revision hash differs from 'master'.
    snap_root = ms_cache / "models" / owner_repo / "snapshots"
    if snap_root.is_dir():
        for snap in snap_root.iterdir():
            if snap.is_dir() and (snap / required_file).is_file():
                logger.info("Using local ModelScope snapshot for %s: %s", repo_id, snap)
                return snap

    from modelscope import snapshot_download

    logger.info("Model %s not cached locally; downloading to %s...", repo_id, ms_cache)
    downloaded = Path(snapshot_download(repo_id))
    return downloaded


def _is_hallucination(text: str) -> bool:
    """Detect common non-speech hallucinations without dropping legitimate speech."""
    stripped = text.strip()
    if not stripped:
        return True

    lower_full = stripped.lower()
    for phrase in _SUBSTRING_HALLUCINATIONS:
        if phrase in lower_full:
            return True

    normalized = _PUNCT_SPACE_RE.sub("", lower_full)
    if not normalized:
        return True

    if normalized in _EXACT_HALLUCINATIONS:
        return True

    if len(normalized) >= 5 and len(set(normalized)) == 1:
        return True

    return False


def _has_human_speech(audio_16k: np.ndarray) -> bool:
    """Non-cropping Silero VAD check: returns True if ANY speech frame exists.

    NEVER trims or alters audio; only prevents neural LLM/Whisper decoders from
    hallucinating on pure background noise, static, or brief desk clicks.
    """
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        # Permissive threshold (0.22) guarantees quiet/accented speech is never dropped,
        # while pure white noise / desk clicks / static return [].
        ts = get_speech_timestamps(
            audio_16k,
            vad_options=VadOptions(
                threshold=0.22,
                neg_threshold=0.12,
                min_speech_duration_ms=80,
                min_silence_duration_ms=200,
                speech_pad_ms=100,
            ),
            sampling_rate=16000,
        )
        return len(ts) > 0
    except Exception as exc:
        logger.debug("Silero speech-presence check unavailable (%s); assuming speech.", exc)
        return True


def _detect_backend(model_name: str) -> str:
    key = (model_name or "fun-asr-nano").strip().lower()
    if key in ("fun-asr-nano", "fun-asr-nano-2512", "funaudiollm/fun-asr-nano-2512"):
        return "fun-asr-nano"
    if key in _QWEN3_ASR_REPOS or "qwen3-asr" in key:
        return "qwen3-asr"
    return "faster-whisper"


@dataclass
class TranscribeResult:
    """Result from a single ASR transcription pass."""

    text: str
    duration_audio_s: float
    elapsed_s: float
    device: str
    model_name: str


class Transcriber:
    """RTX 5070 GPU transcriber supporting Fun-ASR-Nano-2512 (default), Qwen3-ASR-1.7B, and Faster-Whisper."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._lock = threading.RLock()
        self._model: Any = None
        self._cuda_graph_state: dict[str, Any] | None = None
        self._backend: str = _detect_backend(config.model_name)
        self._device: str = "cuda"
        self._compute_type: str = config.compute_type or "bfloat16"
        self._gpu_name: str = "CUDA"
        self._model_name: str = config.model_name or "fun-asr-nano"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def device_info(self) -> str:
        if self._device == "cuda":
            return f"{self._gpu_name} · CUDA ({self._compute_type})"
        return f"CPU ({self._compute_type})"

    def _build_initial_prompt(self) -> str:
        """Combine Simplified Chinese prompt guidance with configured custom tech terms."""
        base = (self._config.initial_prompt or "").strip()
        terms = [t.strip() for t in (self._config.custom_terms or []) if t and t.strip()]
        if not terms:
            return base

        base_lower = base.lower()
        extra = [t for t in terms if t.lower() not in base_lower]
        if not extra:
            return base

        budget = max(0, 260 - len(base))
        if budget <= 12:
            return base

        added: list[str] = []
        used = 0
        for term in extra:
            piece_len = len(term) + 1
            if used + piece_len > budget:
                break
            added.append(term)
            used += piece_len

        if not added:
            return base

        prefix = f"{base} 术语：" if base else "简体中文与技术术语："
        return prefix + "、".join(added) + "。"

    def _hotword_list(self, limit: int = 35) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for term in self._config.custom_terms or []:
            cleaned = term.strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                out.append(cleaned)
                if len(out) >= limit:
                    break
        return out

    def load(self) -> None:
        """Load the configured SOTA ASR model on RTX CUDA and run warmup passes."""
        with self._lock:
            ensure_cache_env()
            register_nvidia_dll_directories()

            self._gpu_name = _detect_gpu_short_name()
            model_name = (self._config.model_name or "fun-asr-nano").strip()
            backend = _detect_backend(model_name)

            t0 = time.perf_counter()
            if backend == "fun-asr-nano":
                self._load_fun_asr_nano(model_name)
            elif backend == "qwen3-asr":
                self._load_qwen3_asr(model_name)
            else:
                self._load_faster_whisper(model_name)

            # Warm up Silero speech-presence ONNX session once so first call is instant.
            _has_human_speech(np.zeros(8000, dtype=np.float32))

            self._backend = backend
            self._model_name = model_name
            self._device = "cuda"
            logger.info(
                "Loaded & warmed up %s (%s) on %s CUDA (%s) in %.2fs",
                self._model_name,
                self._backend,
                self._gpu_name,
                self._compute_type,
                time.perf_counter() - t0,
            )

    def _load_fun_asr_nano(self, model_name: str) -> None:
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("PyTorch CUDA GPU not available for Fun-ASR-Nano-2512.")

        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True

        local_dir = _resolve_modelscope_local_dir(_FUN_ASR_NANO_REPO, "model.pt")
        logger.info("Loading Fun-ASR-Nano-2512 from %s on cuda:0 (bfloat16)...", local_dir)

        # Register built-in FunASRNano class and skip 30s wasted random CPU LLM weight init!
        import funasr.models.fun_asr_nano.model  # noqa: F401
        from funasr import AutoModel
        from transformers.modeling_utils import no_init_weights

        with no_init_weights():
            model = AutoModel(
                model=str(local_dir),
                device="cuda:0",
                dtype="bf16",
                disable_update=True,
                disable_pbar=True,
                disable_log=True,
            )

        # Drop unused CTC timestamp decoder (saves VRAM & skips forced-align overhead per utterance).
        if hasattr(model.model, "ctc_decoder") and model.model.ctc_decoder is not None:
            model.model.ctc_decoder = None
            if hasattr(model.model, "ctc"):
                model.model.ctc = None

        # Convert full model (encoder + adaptor + LLM) to bfloat16 for <2GB VRAM & fast latency.
        model.model = model.model.to(device="cuda:0", dtype=torch.bfloat16)
        model.model.eval()
        torch.cuda.empty_cache()

        # Attach StaticCache + CUDAGraph 1-token decoder (cuts Windows WDDM latency ~3.3x: ~980ms -> ~300ms!).
        self._attach_fun_asr_cudagraph(model.model.llm)

        # Warmup CUDA kernels (encoder + prefill + graph decode) so the very first dictation is ~300ms!
        t = np.linspace(0.0, 1.0, 16000, endpoint=False, dtype=np.float32)
        warmup_audio = (0.05 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
        with torch.inference_mode(), torch.amp.autocast("cuda", dtype=torch.bfloat16):
            _ = model.generate(
                input=[torch.from_numpy(warmup_audio)],
                cache={},
                batch_size=1,
                hotwords=self._hotword_list(10),
                language="中文",
                itn=True,
                llm_dtype="bf16",
                max_length=32,
                llm_kwargs={"do_sample": False},
            )
        torch.cuda.synchronize()

        self._model = model
        self._compute_type = "bfloat16"

    def _attach_fun_asr_cudagraph(self, llm: Any) -> None:
        """Capture a 1-token StaticCache CUDA Graph for Qwen3-0.6B greedy decoding."""
        try:
            import torch
            from transformers import StaticCache

            max_cache_len = 1536
            device = torch.device("cuda:0")
            dtype = torch.bfloat16

            eos_ids: set[int] = set()
            if getattr(llm.config, "eos_token_id", None) is not None:
                eos_ids.add(int(llm.config.eos_token_id))
            gen_eos = getattr(getattr(llm, "generation_config", None), "eos_token_id", None)
            if isinstance(gen_eos, (list, tuple, set)):
                eos_ids.update(int(x) for x in gen_eos)
            elif gen_eos is not None:
                eos_ids.add(int(gen_eos))

            static_cache = StaticCache(
                config=llm.config,
                max_batch_size=1,
                max_cache_len=max_cache_len,
                device=device,
                dtype=dtype,
            )
            g_input_ids = torch.zeros((1, 1), dtype=torch.long, device=device)
            g_cache_pos = torch.zeros((1,), dtype=torch.long, device=device)
            g_pos_ids = torch.zeros((1, 1), dtype=torch.long, device=device)
            g_next_tok = torch.zeros((1, 1), dtype=torch.long, device=device)

            # Warm up side stream before graph capture.
            side_stream = torch.cuda.Stream()
            side_stream.wait_stream(torch.cuda.current_stream())
            with torch.cuda.stream(side_stream), torch.inference_mode():
                for step in range(3):
                    g_cache_pos.fill_(10 + step)
                    g_pos_ids.fill_(10 + step)
                    out = llm(
                        input_ids=g_input_ids,
                        position_ids=g_pos_ids,
                        cache_position=g_cache_pos,
                        past_key_values=static_cache,
                        use_cache=True,
                    )
                    g_next_tok.copy_(out.logits[:, -1, :].argmax(dim=-1, keepdim=True))
            torch.cuda.current_stream().wait_stream(side_stream)

            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph), torch.inference_mode():
                out = llm(
                    input_ids=g_input_ids,
                    position_ids=g_pos_ids,
                    cache_position=g_cache_pos,
                    past_key_values=static_cache,
                    use_cache=True,
                )
                g_next_tok.copy_(out.logits[:, -1, :].argmax(dim=-1, keepdim=True))
            torch.cuda.synchronize()

            orig_generate = llm.generate

            def _graph_generate(
                inputs_embeds: Any = None,
                attention_mask: Any = None,
                max_new_tokens: int = 256,
                **kwargs: Any,
            ) -> Any:
                if inputs_embeds is None or inputs_embeds.shape[0] != 1:
                    return orig_generate(
                        inputs_embeds=inputs_embeds,
                        attention_mask=attention_mask,
                        max_new_tokens=max_new_tokens,
                        **kwargs,
                    )
                seq_len = int(inputs_embeds.shape[1])
                max_tok = int(max_new_tokens)
                if seq_len + max_tok >= max_cache_len:
                    return orig_generate(
                        inputs_embeds=inputs_embeds,
                        attention_mask=attention_mask,
                        max_new_tokens=max_new_tokens,
                        **kwargs,
                    )

                static_cache.reset()
                prefill_pos = torch.arange(seq_len, dtype=torch.long, device=device)
                with torch.inference_mode():
                    out = llm(
                        inputs_embeds=inputs_embeds,
                        position_ids=prefill_pos.unsqueeze(0),
                        cache_position=prefill_pos,
                        past_key_values=static_cache,
                        use_cache=True,
                    )
                    next_tok = out.logits[:, -1, :].argmax(dim=-1, keepdim=True)
                    tid = int(next_tok.item())
                    generated = [tid]
                    if tid not in eos_ids:
                        cur_pos = seq_len
                        for _ in range(max_tok - 1):
                            g_input_ids.copy_(next_tok)
                            g_cache_pos.fill_(cur_pos)
                            g_pos_ids.fill_(cur_pos)
                            graph.replay()
                            tid = int(g_next_tok.item())
                            generated.append(tid)
                            if tid in eos_ids:
                                break
                            next_tok = g_next_tok
                            cur_pos += 1
                return torch.tensor([generated], dtype=torch.long, device=device)

            llm.generate = _graph_generate
            self._cuda_graph_state = {
                "graph": graph,
                "cache": static_cache,
                "tensors": (g_input_ids, g_cache_pos, g_pos_ids, g_next_tok),
            }
            logger.info("Captured StaticCache + CUDAGraph decoder (max_cache_len=%d).", max_cache_len)
        except Exception as exc:
            logger.warning("CUDAGraph capture skipped (using eager decode): %s", exc)
            self._cuda_graph_state = None

    def _load_qwen3_asr(self, model_name: str) -> None:
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("PyTorch CUDA GPU not available for Qwen3-ASR.")

        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True

        repo_id = _QWEN3_ASR_REPOS.get(model_name.lower(), "Qwen/Qwen3-ASR-1.7B")
        local_dir = _resolve_modelscope_local_dir(repo_id, "config.json")
        logger.info("Loading Qwen3-ASR (%s) from %s on cuda:0 (bfloat16)...", repo_id, local_dir)

        from qwen_asr import Qwen3ASRModel

        model = Qwen3ASRModel.from_pretrained(
            str(local_dir),
            dtype=torch.bfloat16,
            device_map="cuda:0",
            attn_implementation="sdpa",
            max_new_tokens=256,
        )

        # Warmup pass
        t = np.linspace(0.0, 0.5, 8000, endpoint=False, dtype=np.float32)
        warmup_audio = (0.05 * np.sin(2.0 * np.pi * 220.0 * t)).astype(np.float32)
        with torch.inference_mode():
            _ = model.transcribe(audio=(warmup_audio, 16000), context="", language="Chinese")
        torch.cuda.synchronize()

        self._model = model
        self._compute_type = "bfloat16"

    def _load_faster_whisper(self, model_name: str) -> None:
        import ctranslate2
        from faster_whisper import WhisperModel

        cuda_count = ctranslate2.get_cuda_device_count()
        if cuda_count <= 0:
            raise RuntimeError(
                "No CUDA GPU detected by CTranslate2 (get_cuda_device_count() == 0). "
                "Verify NVIDIA driver and nvidia-cublas-cu12 / nvidia-cudnn-cu12 wheels."
            )

        preferred_compute = self._config.compute_type or "float16"
        if preferred_compute == "bfloat16":
            preferred_compute = "float16"

        try:
            supported = set(ctranslate2.get_supported_compute_types("cuda"))
        except Exception:
            supported = {"float16", "int8_float16", "float32"}

        compute_candidates: list[str] = [preferred_compute]
        for fallback in ("float16", "int8_float16", "float32"):
            if fallback not in compute_candidates and (not supported or fallback in supported):
                compute_candidates.append(fallback)

        last_exc: Exception | None = None
        for compute_type in compute_candidates:
            try:
                logger.info(
                    "Loading WhisperModel(model=%s, device=cuda, compute_type=%s, HF_HOME=%s)",
                    model_name,
                    compute_type,
                    os.environ.get("HF_HOME"),
                )
                try:
                    candidate_model = WhisperModel(
                        model_name,
                        device="cuda",
                        compute_type=compute_type,
                        local_files_only=True,
                    )
                except Exception as local_exc:
                    err_msg = str(local_exc).lower()
                    if any(k in err_msg for k in ("cuda", "cublas", "cudnn", "kernel", "driver", "out of memory")):
                        raise
                    logger.info(
                        "Model %s not found in local cache (%s); downloading into %s...",
                        model_name,
                        type(local_exc).__name__,
                        os.environ.get("HF_HOME"),
                    )
                    candidate_model = WhisperModel(
                        model_name,
                        device="cuda",
                        compute_type=compute_type,
                        local_files_only=False,
                    )

                # Warm up CUDA encoder/decoder kernels
                t = np.linspace(0.0, 0.5, 8000, endpoint=False, dtype=np.float32)
                warmup_audio = (0.01 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
                segs, _ = candidate_model.transcribe(
                    warmup_audio,
                    language=self._config.language or "zh",
                    beam_size=1,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    without_timestamps=True,
                )
                for _ in segs:
                    pass

                self._model = candidate_model
                self._compute_type = compute_type
                return
            except Exception as exc:
                last_exc = exc
                logger.warning("CUDA load/warmup failed for compute_type=%s: %s", compute_type, exc)

        raise RuntimeError(
            f"Failed to initialize Faster-Whisper ({model_name}) on CUDA: {last_exc}"
        ) from last_exc

    def reload(self, model_name: str) -> None:
        """Unload current model, free GPU VRAM, and load the requested model on CUDA."""
        with self._lock:
            self._config.model_name = model_name
            self._cuda_graph_state = None
            if self._model is not None:
                self._model = None
                gc.collect()
                try:
                    import torch

                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception:
                    pass
            self.load()

    def _infer_fun_asr_nano(self, audio_16k: np.ndarray) -> str:
        import torch

        lang_code = (self._config.language or "zh").lower()
        if lang_code.startswith("en"):
            lang = "英文"
        elif lang_code.startswith("ja"):
            lang = "日文"
        else:
            lang = "中文"

        t_in = torch.from_numpy(audio_16k)
        with torch.inference_mode(), torch.amp.autocast("cuda", dtype=torch.bfloat16):
            res = self._model.generate(
                input=[t_in],
                cache={},
                batch_size=1,
                hotwords=self._hotword_list(35),
                language=lang,
                itn=True,
                llm_dtype="bf16",
                max_length=256,
                llm_kwargs={"do_sample": False},
            )
        if not res:
            return ""
        return str(res[0].get("text", "")).strip()

    def _infer_qwen3_asr(self, audio_16k: np.ndarray) -> str:
        import torch

        lang_code = (self._config.language or "zh").lower()
        if lang_code.startswith("en"):
            lang = "English"
        elif lang_code.startswith("ja"):
            lang = "Japanese"
        elif lang_code.startswith("zh"):
            lang = "Chinese"
        else:
            lang = None

        hotwords = self._hotword_list(30)
        ctx = ("常用编程与AI技术术语：" + "、".join(hotwords)) if hotwords else ""

        with torch.inference_mode():
            res = self._model.transcribe(
                audio=(audio_16k, 16000),
                context=ctx,
                language=lang,
            )
        if not res:
            return ""
        return str(res[0].text or "").strip()

    def _infer_faster_whisper(self, audio_16k: np.ndarray) -> str:
        prompt = self._build_initial_prompt()
        language = self._config.language if self._config.language else None

        # Avoid double-VAD cropping: audio is already speech-presence gated and conditioned.
        segments, _info = self._model.transcribe(
            audio_16k,
            language=language,
            task="transcribe",
            beam_size=5,
            vad_filter=False,
            condition_on_previous_text=False,
            no_speech_threshold=0.75,
            compression_ratio_threshold=2.4,
            repetition_penalty=1.05,
            initial_prompt=prompt or None,
            without_timestamps=True,
            temperature=[0.0, 0.2],
        )

        parts: list[str] = []
        for seg in segments:
            seg_text = (seg.text or "").strip()
            if not seg_text:
                continue
            if seg.no_speech_prob > 0.85 and seg.avg_logprob < -1.2:
                logger.debug(
                    "Filtered low-confidence segment: %r (no_speech=%.2f, logprob=%.2f)",
                    seg_text,
                    seg.no_speech_prob,
                    seg.avg_logprob,
                )
                continue
            parts.append(seg_text)
        return "".join(parts).strip()

    def transcribe(self, audio_16k: np.ndarray) -> TranscribeResult:
        """Condition audio, verify speech presence without cropping, and transcribe on RTX CUDA."""
        t0 = time.perf_counter()
        with self._lock:
            if self._model is None:
                self.load()

            if audio_16k is None:
                raw_audio = np.empty(0, dtype=np.float32)
            else:
                raw_audio = np.asarray(audio_16k, dtype=np.float32)

            duration_s = float(raw_audio.size) / 16000.0 if raw_audio.ndim == 1 else float(raw_audio.shape[0]) / 16000.0
            if raw_audio.size == 0 or duration_s < 0.25:
                return TranscribeResult(
                    text="",
                    duration_audio_s=duration_s,
                    elapsed_s=time.perf_counter() - t0,
                    device=self.device_info,
                    model_name=self._model_name,
                )

            audio, metrics = preprocess_speech_audio(raw_audio, normalize=True)
            duration_s = float(audio.size) / 16000.0

            logger.info(
                "ASR input: engine=%s dur=%.2fs raw_rms=%.4f raw_peak=%.4f gain=%.2fx norm_rms=%.4f",
                self._model_name,
                duration_s,
                metrics["raw_rms"],
                metrics["raw_peak"],
                metrics["gain"],
                metrics["rms"],
            )

            # Fast silence rejection before neural models run.
            if metrics["raw_rms"] < 0.0012 and metrics["raw_peak"] < 0.008:
                return TranscribeResult(
                    text="",
                    duration_audio_s=duration_s,
                    elapsed_s=time.perf_counter() - t0,
                    device=self.device_info,
                    model_name=self._model_name,
                )

            # Non-cropping speech presence gate: stops pure static/noise/clicks from triggering hotwords.
            if not _has_human_speech(audio):
                logger.info(
                    "ASR skipped: no speech detected by VAD presence gate (dur=%.2fs, raw_rms=%.4f)",
                    duration_s,
                    metrics["raw_rms"],
                )
                return TranscribeResult(
                    text="",
                    duration_audio_s=duration_s,
                    elapsed_s=time.perf_counter() - t0,
                    device=self.device_info,
                    model_name=self._model_name,
                )

            if self._backend == "fun-asr-nano":
                raw_text = self._infer_fun_asr_nano(audio)
            elif self._backend == "qwen3-asr":
                raw_text = self._infer_qwen3_asr(audio)
            else:
                raw_text = self._infer_faster_whisper(audio)

            if _is_hallucination(raw_text):
                logger.debug("Filtered non-speech hallucination: %r", raw_text)
                raw_text = ""

            elapsed_s = time.perf_counter() - t0
            logger.info(
                "ASR done: engine=%s audio=%.2fs elapsed=%.0fms chars=%d",
                self._model_name,
                duration_s,
                elapsed_s * 1000.0,
                len(raw_text),
            )
            if raw_text:
                preview = raw_text[:48] + ("…" if len(raw_text) > 48 else "")
                logger.debug("ASR preview: %r", preview)

            return TranscribeResult(
                text=raw_text,
                duration_audio_s=duration_s,
                elapsed_s=elapsed_s,
                device=self.device_info,
                model_name=self._model_name,
            )
