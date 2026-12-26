"""Local HTTP bridge and silent lifecycle manager for Voice Action Router."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import AppConfig

logger = logging.getLogger(__name__)

DEFAULT_ACTION_ROUTER_URL = "http://127.0.0.1:18765"
_CREATE_NO_WINDOW = 0x08000000
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass
class ActionDispatchResult:
    """Result returned by ActionRouterBridge.dispatch()."""

    handled: bool
    ok: bool
    summary: str
    route: str
    fallback_text: str | None = None
    error: str = ""


def _parse_host_port(base_url: str) -> tuple[str, int]:
    parsed = urlsplit(base_url)
    host = parsed.hostname or "127.0.0.1"
    if parsed.port is not None:
        port = int(parsed.port)
    elif parsed.scheme == "https":
        port = 443
    else:
        port = 18765
    return host, port


class ActionRouterBridge:
    """Fault-tolerant local HTTP bridge to ``voice-action-router``.

    Features:
    - Persistent ``httpx.Client(trust_env=False)`` to avoid Windows system proxy
      interference on ``127.0.0.1``.
    - Silent auto-start via ``voice-action-router/.venv/Scripts/pythonw.exe``
      with ``CREATE_NO_WINDOW`` when the service is not already running.
    - Safe lifecycle: ``stop()`` only terminates a router process spawned by
      this bridge, never an externally launched instance.
    - Fail-open semantics: any network/startup error returns ``handled=False``
      without raising so dictation never breaks.
    """

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._managed_proc: subprocess.Popen[bytes] | None = None
        self._closed: bool = False
        self._base_url = self._normalize_url(config.action_router_url)
        self._timeout_s = max(0.5, float(getattr(config, "action_router_timeout_s", 4.5)))
        self._client = httpx.Client(
            trust_env=False,
            timeout=self._timeout_s,
        )

    @staticmethod
    def _normalize_url(url: str | None) -> str:
        cleaned = (url or DEFAULT_ACTION_ROUTER_URL).strip().rstrip("/")
        return cleaned or DEFAULT_ACTION_ROUTER_URL

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def manages_process(self) -> bool:
        with self._lock:
            return self._managed_proc is not None and self._managed_proc.poll() is None

    def update_config(self, config: AppConfig) -> None:
        """Apply updated runtime configuration cleanly."""
        with self._lock:
            self._config = config
            self._base_url = self._normalize_url(config.action_router_url)
            self._timeout_s = max(0.5, float(getattr(config, "action_router_timeout_s", 4.5)))
            if not self._closed:
                self._client.timeout = httpx.Timeout(self._timeout_s)

    def __enter__(self) -> ActionRouterBridge:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def is_alive(self, timeout_s: float = 0.4) -> bool:
        """Check ``GET /health`` with a short timeout; never raises."""
        if self._closed:
            return False
        try:
            resp = self._client.get(f"{self._base_url}/health", timeout=timeout_s)
            if resp.status_code != 200:
                return False
            data = resp.json()
            return isinstance(data, dict)
        except (httpx.HTTPError, ValueError, OSError, RuntimeError):
            return False

    def ensure_started(self) -> bool:
        """Ensure the local action router HTTP daemon is reachable.

        If an external server is already running at ``action_router_url``, leaves
        ``_managed_proc = None`` and returns ``True``. Otherwise, when
        ``action_router_auto_start`` is enabled, silently launches the router
        process and waits up to ~3.5s for ``GET /health`` to succeed.
        """
        if self._closed:
            return False

        # Fast check before taking lock: reuse any already-running router
        if self.is_alive(timeout_s=0.4):
            with self._lock:
                if self._managed_proc is not None and self._managed_proc.poll() is not None:
                    self._managed_proc = None
            return True

        with self._lock:
            if self._closed:
                return False
            if self.is_alive(timeout_s=0.4):
                return True
            if not bool(getattr(self._config, "action_router_auto_start", True)):
                return False

            if self._managed_proc is not None and self._managed_proc.poll() is not None:
                self._managed_proc = None

            if self._managed_proc is None:
                proc = self._spawn_router_process()
                if proc is None:
                    return False
                self._managed_proc = proc

            proc = self._managed_proc

        # Poll /health outside the lock? Keep waiting cleanly up to ~3.5s
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            if self._closed:
                return False
            if proc.poll() is not None:
                logger.warning(
                    "Managed voice-action-router process exited early (code=%s).",
                    proc.returncode,
                )
                with self._lock:
                    if self._managed_proc is proc:
                        self._managed_proc = None
                return False
            if self.is_alive(timeout_s=0.35):
                logger.info(
                    "Voice Action Router silently started at %s (pid=%d).",
                    self._base_url,
                    proc.pid,
                )
                return True
            time.sleep(0.15)

        logger.warning(
            "Timed out waiting for Voice Action Router at %s to become healthy.",
            self._base_url,
        )
        return False

    def _spawn_router_process(self) -> subprocess.Popen[bytes] | None:
        router_dir = Path(str(getattr(self._config, "action_router_dir", "")).strip())
        if not router_dir.exists():
            logger.warning("Action router directory not found: %s", router_dir)
            return None

        venv_scripts = router_dir / ".venv" / "Scripts"
        exe = venv_scripts / "pythonw.exe"
        if not exe.exists():
            exe = venv_scripts / "python.exe"
        if not exe.exists():
            logger.warning("Action router Python executable not found in %s", venv_scripts)
            return None

        host, port = _parse_host_port(self._base_url)
        if host not in _LOCAL_HOSTS:
            logger.warning(
                "Refusing to auto-start action router for non-local host '%s'.",
                host,
            )
            return None

        cmd = [
            str(exe),
            "-m",
            "voice_action_router.cli",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
        ]
        env = os.environ.copy()
        env.pop("VIRTUAL_ENV", None)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        creationflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            return subprocess.Popen(
                cmd,
                cwd=str(router_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            logger.warning("Failed to spawn voice-action-router process: %s", exc)
            return None

    def _post_dispatch(
        self,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        if self._closed:
            return None, "closed"
        try:
            resp = self._client.post(f"{self._base_url}/dispatch", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.debug("Action router connection failed (%s): %s", self._base_url, exc)
            return None, "connect_error"
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            logger.debug("Action router HTTP error (%s): %s", self._base_url, exc)
            return None, str(exc)

        if resp.status_code != 200:
            logger.debug(
                "Action router /dispatch returned HTTP %d: %s",
                resp.status_code,
                resp.text[:200],
            )
            return None, f"HTTP {resp.status_code}"

        try:
            data = resp.json()
        except ValueError as exc:
            logger.debug("Action router /dispatch returned invalid JSON: %s", exc)
            return None, "invalid_json"

        if not isinstance(data, dict):
            return None, "invalid_payload"
        return data, ""

    def dispatch(
        self,
        text: str,
        *,
        in_input_box: bool,
        force_command: bool = False,
        dry_run: bool | None = None,
    ) -> ActionDispatchResult:
        """Dispatch transcribed text to the local action router.

        Inside an input box, ``allow_llm`` defaults to ``False`` (unless
        ``action_router_llm_in_input_box`` is enabled) so normal dictation pays
        <2ms local fast-path cost and 0 LLM API calls. Outside an input box,
        ``allow_llm`` is ``True`` to enable full multi-tool LLM planning.
        """
        if not isinstance(text, str) or not text.strip():
            return ActionDispatchResult(
                handled=False,
                ok=True,
                summary="",
                route="empty",
                fallback_text=text if isinstance(text, str) else None,
            )

        if self._closed:
            return ActionDispatchResult(
                handled=False,
                ok=False,
                summary="",
                route="offline",
                fallback_text=text,
                error="closed",
            )

        allow_llm = (not in_input_box) or bool(
            getattr(self._config, "action_router_llm_in_input_box", False)
        )
        payload: dict[str, Any] = {
            "text": text,
            "force_command": bool(force_command),
            "allow_llm": allow_llm,
        }
        if dry_run is not None:
            payload["dry_run"] = bool(dry_run)

        data, err = self._post_dispatch(payload)
        if (
            data is None
            and err == "connect_error"
            and bool(getattr(self._config, "action_router_auto_start", True))
        ):
            if self.ensure_started():
                data, err = self._post_dispatch(payload)

        if data is None:
            return ActionDispatchResult(
                handled=False,
                ok=False,
                summary="",
                route="offline",
                fallback_text=text,
                error=err,
            )

        handled = bool(data.get("handled", False))
        route = str(data.get("route") or "")
        summary = str(data.get("summary") or "")
        fallback_raw = data.get("fallback_dictation_text")
        fallback_text = (
            fallback_raw
            if isinstance(fallback_raw, str) and fallback_raw
            else None
        )

        results = data.get("results")
        if isinstance(results, list) and results:
            ok = all(
                bool(item.get("ok", True))
                for item in results
                if isinstance(item, dict)
            )
        else:
            ok = True

        return ActionDispatchResult(
            handled=handled,
            ok=ok,
            summary=summary,
            route=route,
            fallback_text=fallback_text,
        )

    def stop(self) -> None:
        """Close the HTTP client and terminate ONLY a process spawned by this bridge."""
        with self._lock:
            self._closed = True
            proc = self._managed_proc
            self._managed_proc = None

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    logger.info("Stopped managed Voice Action Router process (pid=%d).", proc.pid)
            except Exception as exc:
                logger.warning("Error terminating managed action router process: %s", exc)

        try:
            self._client.close()
        except Exception:
            pass


__all__ = [
    "ActionDispatchResult",
    "ActionRouterBridge",
    "DEFAULT_ACTION_ROUTER_URL",
]
