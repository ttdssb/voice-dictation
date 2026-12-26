"""Text post-processing: Traditional->Simplified, filler cleanup, tech terms, optional LLM polish."""

from __future__ import annotations

import logging
import re

import httpx
from opencc import OpenCC

from .config import AppConfig

logger = logging.getLogger(__name__)

# Canonical casing for programming, AI, and developer terminology.
_CANONICAL_TECH_TERMS: dict[str, str] = {
    "python": "Python",
    "pytorch": "PyTorch",
    "cuda": "CUDA",
    "cudnn": "cuDNN",
    "cublas": "cuBLAS",
    "antigravity": "Antigravity",
    "vscode": "VS Code",
    "vs code": "VS Code",
    "v s code": "VS Code",
    "vs.code": "VS Code",
    "github": "GitHub",
    "git hub": "GitHub",
    "gitlab": "GitLab",
    "git": "Git",
    "fastapi": "FastAPI",
    "fast api": "FastAPI",
    "docker": "Docker",
    "kubernetes": "Kubernetes",
    "k8s": "K8s",
    "catppuccin": "Catppuccin",
    "cat puccin": "Catppuccin",
    "catpuccin": "Catppuccin",
    "api": "API",
    "a p i": "API",
    "json": "JSON",
    "j son": "JSON",
    "yaml": "YAML",
    "toml": "TOML",
    "xml": "XML",
    "html": "HTML",
    "css": "CSS",
    "sql": "SQL",
    "http": "HTTP",
    "https": "HTTPS",
    "ssh": "SSH",
    "gpu": "GPU",
    "g p u": "GPU",
    "cpu": "CPU",
    "c p u": "CPU",
    "vram": "VRAM",
    "llm": "LLM",
    "l l m": "LLM",
    "chatgpt": "ChatGPT",
    "chat gpt": "ChatGPT",
    "chat-gpt": "ChatGPT",
    "openai": "OpenAI",
    "open ai": "OpenAI",
    "claude": "Claude",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "deep seek": "DeepSeek",
    "transformer": "Transformer",
    "transformers": "Transformers",
    "whisper": "Whisper",
    "faster-whisper": "Faster-Whisper",
    "faster whisper": "Faster-Whisper",
    "ctranslate2": "CTranslate2",
    "pyside6": "PySide6",
    "py side 6": "PySide6",
    "pyqt": "PyQt",
    "numpy": "NumPy",
    "scipy": "SciPy",
    "pandas": "Pandas",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "react": "React",
    "next.js": "Next.js",
    "nextjs": "Next.js",
    "node.js": "Node.js",
    "nodejs": "Node.js",
    "linux": "Linux",
    "windows": "Windows",
    "powershell": "PowerShell",
    "markdown": "Markdown",
    "nvidia": "NVIDIA",
    "rtx 5070": "RTX 5070",
    "rtx5070": "RTX 5070",
    "rtx 5080": "RTX 5080",
    "rtx5080": "RTX 5080",
    "rtx 5090": "RTX 5090",
    "rtx5090": "RTX 5090",
    "rtx 4090": "RTX 4090",
    "rtx4090": "RTX 4090",
    "rtx": "RTX",
    "mcp": "MCP",
    "rag": "RAG",
    "sdk": "SDK",
    "cli": "CLI",
    "gui": "GUI",
    "ui": "UI",
    "ux": "UX",
    "ide": "IDE",
    "uv": "uv",
    "pip": "pip",
    "venv": "venv",
    "asr": "ASR",
    "tts": "TTS",
    "vad": "VAD",
    "onnx": "ONNX",
    "tensorrt": "TensorRT",
    "huggingface": "Hugging Face",
    "hugging face": "Hugging Face",
    "anti-gravity": "Antigravity",
    "anti gravity": "Antigravity",
    "py torch": "PyTorch",
    "pie torch": "PyTorch",
    "pi torch": "PyTorch",
}

# Common Chinese-accent phonetic mishearings produced by Whisper for tech terms.
_PHONETIC_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"派森|拍森"), "Python"),
    (re.compile(r"派套曲|拍套曲|排套曲"), "PyTorch"),
    (re.compile(r"库达|酷达"), "CUDA"),
    (re.compile(r"维斯扣德|VS扣德|vs扣德", re.IGNORECASE), "VS Code"),
    (re.compile(r"给特哈布|吉特哈布"), "GitHub"),
    (re.compile(r"安提格拉维蒂"), "Antigravity"),
    (re.compile(r"迪普西克"), "DeepSeek"),
    (re.compile(r"茶特\s*GPT", re.IGNORECASE), "ChatGPT"),
    (re.compile(r"RTX\s*50\s*70", re.IGNORECASE), "RTX 5070"),
    (re.compile(r"RTX\s*(?:五零七零|五千零七十)", re.IGNORECASE), "RTX 5070"),
    (re.compile(r"(?<![A-Za-z0-9_])RDX\s*(5070|5080|5090|4090|4080|4070)(?![A-Za-z0-9_])", re.IGNORECASE), r"RTX \1"),
)

# Conservative Chinese filler patterns: handle punctuated and chained leading fillers
# without stripping meaningful demonstratives like "那个方案不错" or "那个就是我要找的文件".
_LEADING_FILLER_RE = re.compile(
    r"^(?:"
    r"(?:呃+|额+|嗯+)\s*[，,、。\.…!！?？]*\s*"
    r"|(?:就是说|然后呢)\s*[，,、。\.…!！?？]*\s*"
    r"|(?:那个|这个|就是|啊+|哦+|唉+)\s*[，,、。\.…!！?？]+\s*"
    r"|(?:那个|这个)\s*(?=(?:呃+|额+|嗯+|那个|就是说|然后呢))"
    r")+"
)
_LEADING_HESITATION_DEMONSTRATIVE_RE = re.compile(
    r"^(?:呃+|额+|嗯+)\s*[，,、]*\s*(?:那个)\s*[，,、]*\s*(?=(?:我|我们|你|你们|咱|大家|今天|其实|可以|请|帮))"
)
_ISOLATED_FILLER_ONLY_RE = re.compile(r"^(?:呃+|额+|嗯+|啊+|哦+|唉+|那个|就是说)[，,、。\.…!！?？]*$")
_MID_HESITATION_RE = re.compile(
    r"([，,、。！？])\s*(?:(?:呃+|额+|嗯+|那个)\s*[，,、]?\s*)*(?:呃+|额+|嗯+|那个|就是说)\s*[，,、]"
)
_MID_JIUSHISHUO_RE = re.compile(
    r"([，,、。！？])\s*(?:(?:呃+|额+|嗯+|那个)\s*)*就是说\s*[，,、]?"
)
_INLINE_UH_RE = re.compile(r"(?<=[\u4e00-\u9fff])(?:呃+|额+)[，,、](?=[\u4e00-\u9fffA-Za-z0-9])")

# Spacing & punctuation cleanup regexes.
_CJK_SPACE_CJK_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_SPACE_BEFORE_ZH_PUNCT_RE = re.compile(r"\s+([，。！？；：、）】》」』])")
_SPACE_AFTER_ZH_OPEN_RE = re.compile(r"([（【《「『])\s+")
_ZH_HALF_COMMA_RE = re.compile(
    r"(?:(?<=[\u4e00-\u9fff])\s*,\s*(?=[\u4e00-\u9fffA-Za-z0-9])|(?<=[A-Za-z0-9])\s*,\s*(?=[\u4e00-\u9fff]))"
)
_ZH_HALF_QMARK_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s*\?")
_ZH_HALF_EXCL_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s*!")
_ZH_TRAILING_QMARK_RE = re.compile(r"(?<=[A-Za-z0-9])\s*\?(?=\s*(?:[\u4e00-\u9fff]|$))")
_ZH_TRAILING_EXCL_RE = re.compile(r"(?<=[A-Za-z0-9])\s*!(?=\s*(?:[\u4e00-\u9fff]|$))")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_TO_ALNUM_RE = re.compile(r"([\u4e00-\u9fff])([A-Za-z0-9])")
_ALNUM_TO_CJK_RE = re.compile(r"([A-Za-z0-9])([\u4e00-\u9fff])")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_DUP_PUNCT_RE = re.compile(r"([，。！？；：、])\1+")
_COMMA_BEFORE_END_RE = re.compile(r"[，,、]+([。！？])")
_LEADING_PUNCT_RE = re.compile(r"^[，,、；;：:\s]+")

_LLM_SYSTEM_PROMPT = (
    "你是一个专业的中英文语音听写润色助手。请仅做最小必要的修正：\n"
    "1. 修正明显的同音错别字、口语卡顿词与标点符号。\n"
    "2. 严格保留用户的原意、语气和所有英文/编程/AI技术术语，不扩写、不总结、不回答问题。\n"
    "3. 必须使用简体中文。\n"
    "4. 只输出润色后的纯文本，不要添加引号、前缀或解释。"
)


class TextPostProcessor:
    """Converts Traditional->Simplified Chinese, cleans fillers, normalizes tech terms, and optionally polishes via LLM."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._opencc = OpenCC("t2s")
        self._term_patterns: list[tuple[re.Pattern[str], str]] = []
        self._rebuild_term_patterns()

    def update_config(self, config: AppConfig) -> None:
        """Refresh configuration and custom term normalization rules."""
        self._config = config
        self._rebuild_term_patterns()

    def _rebuild_term_patterns(self) -> None:
        term_map: dict[str, str] = dict(_CANONICAL_TECH_TERMS)
        for term in self._config.custom_terms or []:
            cleaned = term.strip()
            if len(cleaned) >= 2 and re.search(r"[A-Za-z]", cleaned):
                term_map[cleaned.lower()] = cleaned

        # Longest match first so "VS Code" / "RTX 5070" / "Faster-Whisper" match before shorter substrings.
        sorted_items = sorted(term_map.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        compiled: list[tuple[re.Pattern[str], str]] = []
        for key, canonical in sorted_items:
            escaped = re.escape(key)
            # Match ASCII word boundaries cleanly even when adjacent to Chinese characters.
            pattern = re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
            compiled.append((pattern, canonical))
        self._term_patterns = compiled

    def _clean_local(self, text: str) -> str:
        # 1. Conservative filler removal
        if _ISOLATED_FILLER_ONLY_RE.match(text):
            return ""
        text = _LEADING_HESITATION_DEMONSTRATIVE_RE.sub("", text)
        text = _LEADING_FILLER_RE.sub("", text)
        text = _MID_HESITATION_RE.sub(r"\1", text)
        text = _MID_JIUSHISHUO_RE.sub(r"\1", text)
        text = _INLINE_UH_RE.sub("，", text)

        # 2. Common phonetic mishearings -> exact technical spelling
        for pattern, replacement in _PHONETIC_REPLACEMENTS:
            text = pattern.sub(replacement, text)

        # 3. Canonical casing for programming & AI terminology
        for pattern, canonical in self._term_patterns:
            text = pattern.sub(canonical, text)

        # 4. Punctuation & spacing normalization
        text = _ZH_HALF_COMMA_RE.sub("，", text)
        text = _ZH_HALF_QMARK_RE.sub("？", text)
        text = _ZH_HALF_EXCL_RE.sub("！", text)
        if _HAS_CJK_RE.search(text):
            text = _ZH_TRAILING_QMARK_RE.sub("？", text)
            text = _ZH_TRAILING_EXCL_RE.sub("！", text)
        text = _CJK_SPACE_CJK_RE.sub("", text)
        text = _SPACE_BEFORE_ZH_PUNCT_RE.sub(r"\1", text)
        text = _SPACE_AFTER_ZH_OPEN_RE.sub(r"\1", text)
        text = _CJK_TO_ALNUM_RE.sub(r"\1 \2", text)
        text = _ALNUM_TO_CJK_RE.sub(r"\1 \2", text)
        text = _DUP_PUNCT_RE.sub(r"\1", text)
        text = _COMMA_BEFORE_END_RE.sub(r"\1", text)
        text = _MULTI_SPACE_RE.sub(" ", text)
        text = _LEADING_PUNCT_RE.sub("", text)
        return text.strip()

    def _polish_with_llm(self, text: str) -> str:
        base_url = (self._config.llm_base_url or "").strip().rstrip("/")
        api_key = (self._config.llm_api_key or "").strip()
        model = (self._config.llm_model or "gpt-4o-mini").strip()
        timeout = max(0.5, float(self._config.llm_timeout or 5.0))

        if not base_url or not api_key:
            return text

        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": _LLM_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        }

        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                return text
            polished = str(choices[0].get("message", {}).get("content", "")).strip()
            if not polished:
                return text
            # Ensure LLM output is also guaranteed Simplified Chinese.
            return self._opencc.convert(polished).strip()
        except Exception as exc:
            logger.warning("LLM polish failed (falling back to local result): %s", exc)
            return text

    def process(self, text: str) -> str:
        """Process raw ASR text into clean, punctuated Simplified Chinese + tech terms."""
        if not text or not text.strip():
            return ""

        # Always guarantee Simplified Chinese (never Traditional).
        result = self._opencc.convert(text.strip())

        if self._config.enable_local_clean:
            result = self._clean_local(result)

        if not result:
            return ""

        if (
            self._config.enable_llm_polish
            and self._config.llm_base_url.strip()
            and self._config.llm_api_key.strip()
        ):
            result = self._polish_with_llm(result)

        return result.strip()
