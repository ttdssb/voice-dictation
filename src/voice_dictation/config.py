"""Configuration and cache environment management for voice-dictation."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"


def _default_cache_root() -> Path:
    """Use D:/CACHE when present on this host; otherwise keep caches inside APP_DIR/.cache."""
    d_cache = Path("D:/CACHE")
    if d_cache.exists():
        return d_cache
    return APP_DIR / ".cache"


DEFAULT_HF_HOME = str(_default_cache_root() / "huggingface")
DEFAULT_MODELSCOPE_CACHE = str(_default_cache_root() / "modelscope")
DEFAULT_UV_CACHE_DIR = str(_default_cache_root() / "uv")
DEFAULT_PIP_CACHE_DIR = str(_default_cache_root() / "pip")
DEFAULT_TORCH_HOME = str(_default_cache_root() / "torch")

MODEL_OPTIONS: dict[str, str] = {
    "fun-asr-nano": "Fun-ASR-Nano-2512 (推荐 · 中英高精度)",
    "qwen3-asr-1.7b": "Qwen3-ASR-1.7B (旗舰 · 极致准确)",
    "large-v3-turbo": "Whisper large-v3-turbo (极速轻量)",
}

DEFAULT_CUSTOM_TERMS: list[str] = [
    "Python",
    "PyTorch",
    "CUDA",
    "cuDNN",
    "Antigravity",
    "VS Code",
    "GitHub",
    "Git",
    "FastAPI",
    "Docker",
    "Kubernetes",
    "Catppuccin",
    "API",
    "JSON",
    "YAML",
    "HTTP",
    "HTTPS",
    "SQL",
    "uv",
    "RTX 5070",
    "GPU",
    "CPU",
    "LLM",
    "ChatGPT",
    "Claude",
    "Gemini",
    "DeepSeek",
    "Transformer",
    "Whisper",
    "PySide6",
    "TypeScript",
    "JavaScript",
    "React",
    "Next.js",
    "Node.js",
    "Linux",
    "Windows",
    "PowerShell",
    "Markdown",
    "MCP",
]

DEFAULT_INITIAL_PROMPT = (
    "以下是普通话简体中文语音转录，包含准确的中文标点符号以及常见编程与AI技术术语。"
    "例如：Python、PyTorch、CUDA、VS Code、GitHub、API、JSON、FastAPI、Docker、"
    "RTX 5070、ChatGPT、Claude、Gemini、Transformer、Antigravity。"
)


def ensure_cache_env() -> None:
    """Ensure Hugging Face, ModelScope, and PyTorch caches avoid polluting the system drive.

    Respects already-configured environment variables first; when unset, uses
    D:\\CACHE\\... if D:\\CACHE exists, otherwise falls back cleanly to APP_DIR/.cache.
    """
    cache_root = _default_cache_root()
    has_d_cache = Path("D:/CACHE").exists()

    hf_home = os.environ.get("HF_HOME", "").strip()
    if not hf_home:
        hf_home = str(cache_root / "huggingface")
        os.environ["HF_HOME"] = hf_home

    hf_hub_cache = os.environ.get("HF_HUB_CACHE", "").strip()
    if not hf_hub_cache:
        hf_hub_cache = str(Path(hf_home) / "hub")
        os.environ["HF_HUB_CACHE"] = hf_hub_cache

    if not os.environ.get("HUGGINGFACE_HUB_CACHE", "").strip():
        os.environ["HUGGINGFACE_HUB_CACHE"] = hf_hub_cache

    if not os.environ.get("HF_ENDPOINT", "").strip() and has_d_cache:
        os.environ["HF_ENDPOINT"] = DEFAULT_HF_ENDPOINT

    modelscope_cache = os.environ.get("MODELSCOPE_CACHE", "").strip()
    if not modelscope_cache:
        modelscope_cache = str(cache_root / "modelscope")
        os.environ["MODELSCOPE_CACHE"] = modelscope_cache

    if not os.environ.get("TORCH_HOME", "").strip():
        os.environ["TORCH_HOME"] = str(cache_root / "torch")

    if not os.environ.get("UV_CACHE_DIR", "").strip():
        os.environ["UV_CACHE_DIR"] = str(cache_root / "uv")

    if not os.environ.get("PIP_CACHE_DIR", "").strip():
        os.environ["PIP_CACHE_DIR"] = str(cache_root / "pip")

    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    for dir_path in (hf_home, hf_hub_cache, modelscope_cache):
        try:
            Path(dir_path).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("Could not create cache directory %s: %s", dir_path, exc)


@dataclass
class AppConfig:
    """Application configuration persisted in config.json."""

    hotkey: str = "right_alt"
    mic_device: int | None = None
    model_name: str = "fun-asr-nano"
    compute_type: str = "bfloat16"
    language: str | None = "zh"
    enable_local_clean: bool = True
    enable_llm_polish: bool = False
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout: float = 5.0
    restore_clipboard: bool = True
    auto_sense_enabled: bool = False
    auto_sense_toggle_hotkey: str = "f9"
    require_input_focus: bool = True
    vad_silence_s: float = 1.0
    action_router_enabled: bool = True
    action_router_url: str = "http://127.0.0.1:18765"
    action_router_auto_start: bool = True
    action_router_dir: str = field(
        default_factory=lambda: str(APP_DIR.parent / "voice-action-router")
    )
    action_router_timeout_s: float = 4.5
    action_router_llm_in_input_box: bool = False
    custom_terms: list[str] = field(default_factory=lambda: list(DEFAULT_CUSTOM_TERMS))
    initial_prompt: str = DEFAULT_INITIAL_PROMPT


def _coerce_config(raw: dict[str, Any]) -> AppConfig:
    """Build an AppConfig from a raw JSON dict, ignoring unknown keys safely."""
    defaults = AppConfig()
    valid_keys = set(asdict(defaults).keys())
    filtered: dict[str, Any] = {}

    for key, value in raw.items():
        if key not in valid_keys:
            continue
        if key == "mic_device":
            if value is None or value == "":
                filtered[key] = None
            else:
                try:
                    filtered[key] = int(value)
                except (TypeError, ValueError):
                    filtered[key] = None
        elif key == "language":
            filtered[key] = str(value).strip() if value else None
        elif key == "llm_timeout":
            try:
                filtered[key] = max(0.5, float(value))
            except (TypeError, ValueError):
                filtered[key] = defaults.llm_timeout
        elif key == "vad_silence_s":
            try:
                filtered[key] = max(0.2, min(5.0, float(value)))
            except (TypeError, ValueError):
                filtered[key] = defaults.vad_silence_s
        elif key == "action_router_timeout_s":
            try:
                filtered[key] = max(0.5, min(30.0, float(value)))
            except (TypeError, ValueError):
                filtered[key] = defaults.action_router_timeout_s
        elif key == "action_router_url":
            cleaned = str(value).strip() if value is not None else ""
            filtered[key] = cleaned or defaults.action_router_url
        elif key == "action_router_dir":
            cleaned = str(value).strip() if value is not None else ""
            filtered[key] = cleaned or defaults.action_router_dir
        elif key == "custom_terms":
            if isinstance(value, list):
                filtered[key] = [str(item).strip() for item in value if str(item).strip()]
            else:
                filtered[key] = list(DEFAULT_CUSTOM_TERMS)
        elif key in {
            "enable_local_clean",
            "enable_llm_polish",
            "restore_clipboard",
            "auto_sense_enabled",
            "require_input_focus",
            "action_router_enabled",
            "action_router_auto_start",
            "action_router_llm_in_input_box",
        }:
            if isinstance(value, str):
                filtered[key] = value.strip().lower() not in {"", "0", "false", "no", "off"}
            else:
                filtered[key] = bool(value)
        elif isinstance(value, str):
            filtered[key] = value
        else:
            filtered[key] = value

    return AppConfig(**filtered)


def load_config() -> AppConfig:
    """Load configuration from CONFIG_PATH, creating defaults if missing."""
    if not CONFIG_PATH.exists():
        cfg = AppConfig()
        try:
            save_config(cfg)
        except OSError as exc:
            logger.warning("Could not write initial config to %s: %s", CONFIG_PATH, exc)
        return cfg

    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            logger.warning("Invalid config root in %s; using defaults.", CONFIG_PATH)
            return AppConfig()
        return _coerce_config(data)
    except Exception as exc:
        logger.warning("Failed to load config from %s: %s; using defaults.", CONFIG_PATH, exc)
        return AppConfig()


def save_config(cfg: AppConfig) -> None:
    """Atomically save configuration to CONFIG_PATH as UTF-8 JSON."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n"
    tmp_path = CONFIG_PATH.with_suffix(".json.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, CONFIG_PATH)
