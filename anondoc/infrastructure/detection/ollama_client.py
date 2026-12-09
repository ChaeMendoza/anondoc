"""
Local HTTP client for Ollama (/api/tags and /api/chat) using Python stdlib only.

Security & operational guarantees:
- Strictly local by default (loopback only: 127.0.0.1, localhost, ::1).
- Explicitly disables HTTP proxies and HTTP redirects to prevent SSRF/exfiltration.
- Never triggers model downloads (never calls /api/pull, /api/create, /api/push).
- Bounded concurrency (non-blocking semaphore -> DetectorBusyError).
- Bounded response size (MAX_RESPONSE_BYTES) and strict per-request timeouts.
- Circuit breaker on repeated connection/timeout errors.
- Zero document text, prompts, or raw model content in logs or exception messages.
"""
import ipaddress
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from anondoc.domain.interfaces import DetectorBusyError, DetectorInferenceError

ops_log = logging.getLogger("anondoc.ops")
security_log = logging.getLogger("anondoc.security")

MAX_RESPONSE_BYTES = 65_536
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_ALLOWED_INTERNAL_NAMES = frozenset({"ollama", "host.docker.internal"})


class OllamaError(DetectorInferenceError):
    """Base error for local Ollama adapter failures (never contains document data)."""


class OllamaSecurityError(OllamaError):
    """Raised when Ollama base URL violates locality / SSRF policy."""


class OllamaConnectionError(OllamaError):
    """Raised when Ollama is unreachable or circuit breaker is open."""


class OllamaTimeoutError(OllamaError):
    """Raised when an Ollama HTTP call exceeds the configured timeout."""


class OllamaModelNotFoundError(OllamaError):
    """Raised when the configured Ollama model is missing or not installed locally."""


class OllamaInvalidResponseError(OllamaError):
    """Raised when Ollama returns malformed, oversized, or unexpected payloads."""


def validate_ollama_base_url(base_url: str, *, allow_internal_host: bool = False) -> str:
    """
    Validates and normalizes an Ollama base URL.
    Enforces http/https and loopback-only by default; rejects credentials,
    queries, fragments, cloud metadata IPs, and public hosts.
    """
    raw = (base_url or "").strip()
    if not raw:
        raise OllamaSecurityError("OLLAMA_BASE_URL vacío.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise OllamaSecurityError("OLLAMA_BASE_URL debe usar esquema http o https.")
    if parsed.username or parsed.password:
        raise OllamaSecurityError("OLLAMA_BASE_URL no permite credenciales embebidas.")
    if parsed.query or parsed.fragment:
        raise OllamaSecurityError("OLLAMA_BASE_URL no permite query ni fragment.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise OllamaSecurityError("OLLAMA_BASE_URL sin hostname válido.")

    if not _is_host_allowed(host, allow_internal_host=allow_internal_host):
        raise OllamaSecurityError("OLLAMA_BASE_URL apunta a un host no permitido por política local.")

    # Normalize without trailing slash
    port_part = f":{parsed.port}" if parsed.port else ""
    formatted_host = f"[{host}]" if ":" in host else host
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{formatted_host}{port_part}{path}"


def _is_host_allowed(host: str, *, allow_internal_host: bool) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Hostname (not IP literal)
        if not allow_internal_host:
            return False
        # Allow explicit internal service names or single-label container names (no public dots)
        if host in _ALLOWED_INTERNAL_NAMES:
            return True
        return "." not in host and host.replace("-", "").replace("_", "").isalnum()

    if ip.is_loopback:
        return True
    if not allow_internal_host:
        return False
    # Explicitly block cloud metadata / link-local, unspecified, multicast, and global IPs
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    return bool(ip.is_private)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbids HTTP redirects to prevent local-to-external SSRF pivoting."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise OllamaInvalidResponseError("HTTP redirects are forbidden for Ollama client.")


def _model_matches(configured: str, installed_names: List[str]) -> bool:
    target = configured.strip().lower()
    if not target:
        return False
    candidates = {target}
    if ":" not in target:
        candidates.add(f"{target}:latest")
    for name in installed_names:
        norm = (name or "").strip().lower()
        if norm in candidates:
            return True
    return False


# Optional transport hook signature for deterministic unit testing:
# (method, url, body_bytes_or_None, timeout_seconds) -> (status_code, response_bytes)
HttpTransport = Callable[[str, str, Optional[bytes], float], Tuple[int, bytes]]


class OllamaHttpClient:
    """
    Minimal, hardened stdlib HTTP client for a local Ollama server.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        allow_internal_host: bool = False,
        connect_timeout_s: float = 2.0,
        request_timeout_s: float = 15.0,
        max_concurrency: int = 1,
        availability_cache_ttl_s: float = 10.0,
        circuit_failure_threshold: int = 3,
        circuit_cooldown_s: float = 30.0,
        transport: Optional[HttpTransport] = None,
    ) -> None:
        self.base_url = validate_ollama_base_url(
            base_url, allow_internal_host=allow_internal_host
        )
        self.connect_timeout_s = max(0.2, float(connect_timeout_s))
        self.request_timeout_s = max(0.5, float(request_timeout_s))
        self._sem = threading.Semaphore(max(1, int(max_concurrency)))
        self._availability_ttl = max(0.0, float(availability_cache_ttl_s))
        self._circuit_threshold = max(1, int(circuit_failure_threshold))
        self._circuit_cooldown = max(1.0, float(circuit_cooldown_s))
        self._transport = transport

        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self._tags_cache: Optional[Tuple[float, List[str]]] = None
        self._think_supported: Dict[str, bool] = {}

        # ProxyHandler({}) prevents HTTP_PROXY/HTTPS_PROXY from exfiltrating local requests
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _is_circuit_open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._circuit_open_until

    def _record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0

    def _record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._circuit_threshold:
                self._circuit_open_until = time.monotonic() + self._circuit_cooldown
                security_log.warning(
                    "event=ollama_circuit_open failures=%d cooldown_s=%.1f",
                    self._consecutive_failures,
                    self._circuit_cooldown,
                )

    def _http_request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]],
        timeout_s: float,
    ) -> Tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None

        if self._transport is not None:
            return self._transport(method, url, body, timeout_s)

        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url=url, data=body, headers=headers, method=method)  # nosec B310
        try:
            with self._opener.open(req, timeout=timeout_s) as resp:  # nosec B310
                status = getattr(resp, "status", 200)
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise OllamaInvalidResponseError("Respuesta de Ollama excede el límite permitido.")
                return int(status), raw
        except OllamaError:
            raise
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                err_body = exc.read(4096)
            except OSError:
                err_body = b""
            return int(exc.code), err_body
        except (TimeoutError, socket.timeout) as exc:
            raise OllamaTimeoutError("Timeout de comunicación con Ollama.") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise OllamaTimeoutError("Timeout de comunicación con Ollama.") from exc
            raise OllamaConnectionError("No se pudo conectar al servicio local de Ollama.") from exc
        except OSError as exc:
            raise OllamaConnectionError("Error de red local al contactar Ollama.") from exc

    def list_local_models(self, *, force_refresh: bool = False) -> List[str]:
        """Queries GET /api/tags to enumerate models already installed locally."""
        if not force_refresh and self._availability_ttl > 0:
            with self._lock:
                if self._tags_cache is not None:
                    ts, cached = self._tags_cache
                    if (time.monotonic() - ts) < self._availability_ttl:
                        return list(cached)

        status, raw = self._http_request("GET", "/api/tags", None, self.connect_timeout_s)
        if status != 200:
            raise OllamaConnectionError(f"Ollama /api/tags respondió HTTP {status}.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OllamaInvalidResponseError("JSON inválido en /api/tags de Ollama.") from exc

        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise OllamaInvalidResponseError("Estructura inesperada en /api/tags de Ollama.")

        names: List[str] = []
        for item in data["models"]:
            if isinstance(item, dict):
                for key in ("name", "model"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip() and val.strip() not in names:
                        names.append(val.strip())

        with self._lock:
            self._tags_cache = (time.monotonic(), list(names))
        self._record_success()
        return names

    def is_available(self, model: str, *, force_refresh: bool = False) -> bool:
        """Returns True iff local Ollama responds and `model` is already installed."""
        if not (model or "").strip():
            return False
        if self._is_circuit_open() and not force_refresh:
            return False
        try:
            installed = self.list_local_models(force_refresh=force_refresh)
        except OllamaError:
            return False
        return _model_matches(model, installed)

    def chat_json(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        json_schema: Dict[str, Any],
        timeout_s: Optional[float] = None,
        num_ctx: int = 2048,
        num_predict: int = 160,
    ) -> Dict[str, Any]:
        """
        Executes a single non-streaming structured JSON chat call against /api/chat.
        Never downloads models. Raises typed OllamaError or DetectorBusyError on failure.
        """
        clean_model = (model or "").strip()
        if not clean_model:
            raise OllamaModelNotFoundError("No hay modelo Ollama configurado.")

        if self._is_circuit_open():
            raise OllamaConnectionError("Circuit breaker de Ollama abierto temporalmente.")

        if not self._sem.acquire(blocking=False):
            raise DetectorBusyError("El motor contextual local Ollama está ocupado.")

        effective_timeout = max(0.5, float(timeout_s if timeout_s is not None else self.request_timeout_s))
        try:
            return self._chat_json_locked(
                model=clean_model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                json_schema=json_schema,
                timeout_s=effective_timeout,
                num_ctx=num_ctx,
                num_predict=num_predict,
            )
        finally:
            self._sem.release()

    def _chat_json_locked(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        json_schema: Dict[str, Any],
        timeout_s: float,
        num_ctx: int,
        num_predict: int,
    ) -> Dict[str, Any]:
        use_think_false = self._think_supported.get(model, True)
        payload: Dict[str, Any] = {
            "model": model,
            "stream": False,
            "format": json_schema,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {
                "temperature": 0,
                "seed": 42,
                "num_ctx": int(num_ctx),
                "num_predict": int(num_predict),
            },
        }
        if use_think_false:
            payload["think"] = False

        try:
            status, raw = self._http_request("POST", "/api/chat", payload, timeout_s)
        except (OllamaConnectionError, OllamaTimeoutError):
            self._record_failure()
            raise

        # Graceful compatibility: some non-thinking models reject `"think": false` with HTTP 400
        if status == 400 and use_think_false and b"think" in raw.lower():
            self._think_supported[model] = False
            payload.pop("think", None)
            try:
                status, raw = self._http_request("POST", "/api/chat", payload, timeout_s)
            except (OllamaConnectionError, OllamaTimeoutError):
                self._record_failure()
                raise

        if status == 404:
            raise OllamaModelNotFoundError("Modelo Ollama no encontrado localmente.")
        if status != 200:
            # Check for model-not-found signaled via HTTP 400/500 JSON error field
            err_hint = ""
            try:
                err_obj = json.loads(raw.decode("utf-8", errors="ignore"))
                if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), str):
                    err_hint = err_obj["error"].lower()
            except json.JSONDecodeError:
                err_hint = ""
            if "not found" in err_hint or "no such" in err_hint:
                raise OllamaModelNotFoundError("Modelo Ollama no encontrado localmente.")
            if status >= 500:
                self._record_failure()
            raise OllamaInvalidResponseError(f"Ollama /api/chat respondió HTTP {status}.")

        if len(raw) > MAX_RESPONSE_BYTES:
            raise OllamaInvalidResponseError("Respuesta de Ollama excede el límite permitido.")

        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OllamaInvalidResponseError("Respuesta HTTP de Ollama no es JSON válido.") from exc

        if not isinstance(envelope, dict):
            raise OllamaInvalidResponseError("Sobre JSON de Ollama inválido.")

        message = envelope.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise OllamaInvalidResponseError("Respuesta de Ollama sin campo message.content.")

        content_str = message["content"].strip()
        if not content_str:
            raise OllamaInvalidResponseError("Respuesta de Ollama con contenido vacío.")

        try:
            parsed_content = json.loads(content_str)
        except json.JSONDecodeError as exc:
            raise OllamaInvalidResponseError("El contenido estructurado de Ollama no es JSON válido.") from exc

        if not isinstance(parsed_content, dict):
            raise OllamaInvalidResponseError("El contenido estructurado de Ollama debe ser un objeto JSON.")

        self._record_success()
        return parsed_content
