"""
Reproducible preparation and offline cache verification for GLiNER model weights.

Usage (one-shot init service in Compose or manual CLI):
    python -m anondoc.infrastructure.detection.gliner_model_prep

Guarantees:
- Skips download and exits 0 when `ANONDOC_ENABLE_GLINER=false` (unless `--force`).
- Checks actual presence and integrity of essential GLiNER and backbone tokenizer files
  before deciding whether a download is needed (never assumes an existing directory is complete).
- Downloads only required files (avoids duplicating `pytorch_model.bin` when `model.safetensors`
  is available, and downloads only config/tokenizer files for the backbone encoder).
- Verifies real offline loadability (`local_files_only=True`) before reporting success.
- Exits non-zero on download, validation, or offline-load failure.
- Never logs document content, PII, or secrets.
"""
import argparse
import inspect
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from anondoc.config import AppConfig

ops_log = logging.getLogger("anondoc.ops")
security_log = logging.getLogger("anondoc.security")

MODEL_CONFIG_FILE = "gliner_config.json"
MODEL_WEIGHT_CANDIDATES = ("model.safetensors", "pytorch_model.bin")
BACKBONE_CONFIG_FILE = "config.json"
KNOWN_BACKBONE_REVISIONS: Dict[str, str] = {
    "microsoft/mdeberta-v3-base": "a0484667b22365f84929a935b5e50a51f71f159d",
}
BACKBONE_TOKENIZER_CANDIDATES = (
    "spm.model",
    "tokenizer.json",
    "sentencepiece.bpe.model",
    "vocab.txt",
    "vocab.json",
)
BACKBONE_ALLOW_PATTERNS = [
    "config.json",
    "tokenizer_config.json",
    "tokenizer.json",
    "spm.model",
    "sentencepiece.bpe.model",
    "special_tokens_map.json",
    "added_tokens.json",
    "vocab*",
    "merges.txt",
]
INIT_LOCK_FILENAME = ".anondoc_gliner_init.lock"
READY_MARKER_FILENAME = ".anondoc_gliner_ready.json"
STALE_LOCK_SECONDS = 900.0  # 15 minutes


def get_hf_home() -> Path:
    raw = (os.getenv("HF_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".cache" / "huggingface"


def get_hf_hub_cache() -> Path:
    raw = (os.getenv("HF_HUB_CACHE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return get_hf_home() / "hub"


def get_init_lock_path() -> Path:
    return get_hf_home() / INIT_LOCK_FILENAME


def get_ready_marker_path() -> Path:
    return get_hf_home() / READY_MARKER_FILENAME


def _non_empty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def validate_local_model_dir(model_dir: Path) -> Tuple[bool, str, Optional[str]]:
    """
    Validates that `model_dir` contains a parseable `gliner_config.json` and
    at least one non-empty model weight file (`model.safetensors` or `pytorch_model.bin`).
    Returns `(is_valid, detail_code, backbone_model_name)`.
    """
    if not model_dir.is_dir():
        return False, "model_dir_missing", None

    cfg_path = model_dir / MODEL_CONFIG_FILE
    if not _non_empty_file(cfg_path):
        return False, "gliner_config_missing", None

    try:
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, "gliner_config_corrupted", None

    if not isinstance(cfg_data, dict):
        return False, "gliner_config_corrupted", None

    has_weights = any(_non_empty_file(model_dir / fname) for fname in MODEL_WEIGHT_CANDIDATES)
    if not has_weights:
        return False, "weights_file_missing", None

    raw_backbone = cfg_data.get("model_name")
    backbone = raw_backbone.strip() if isinstance(raw_backbone, str) and raw_backbone.strip() else None
    return True, "ok", backbone


def validate_local_backbone_dir(backbone_dir: Path) -> Tuple[bool, str]:
    """
    Validates that the cached backbone directory contains a valid `config.json`
    and at least one non-empty tokenizer file required for offline initialization.
    """
    if not backbone_dir.is_dir():
        return False, "backbone_dir_missing"

    cfg_path = backbone_dir / BACKBONE_CONFIG_FILE
    if not _non_empty_file(cfg_path):
        return False, "backbone_config_missing"

    try:
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, "backbone_config_corrupted"

    if not isinstance(cfg_data, dict):
        return False, "backbone_config_corrupted"

    has_tokenizer = any(
        _non_empty_file(backbone_dir / fname) for fname in BACKBONE_TOKENIZER_CANDIDATES
    )
    if not has_tokenizer:
        return False, "backbone_tokenizer_missing"

    return True, "ok"


def _resolve_hf_cache_dir_directly(
    model_id: str,
    revision: Optional[str] = None,
) -> Optional[Path]:
    """
    Looks up a Hugging Face snapshot directory directly under `HF_HUB_CACHE`
    (`models--<org>--<repo>/snapshots/<commit>`). This avoids `IncompleteSnapshotError`
    raised by huggingface_hub >= 2.x when intentionally omitting redundant files
    such as `.gitattributes`, `README.md`, duplicate `pytorch_model.bin`, or unused
    backbone pretrained weights.
    """
    hub_cache = get_hf_hub_cache()
    repo_dir = hub_cache / f"models--{model_id.replace('/', '--')}"
    snapshots_dir = repo_dir / "snapshots"
    if not snapshots_dir.is_dir():
        return None

    clean_rev = (revision or "").strip()
    if clean_rev:
        direct_snap = snapshots_dir / clean_rev
        if direct_snap.is_dir():
            return direct_snap
        ref_file = repo_dir / "refs" / clean_rev
        if ref_file.is_file():
            try:
                commit = ref_file.read_text(encoding="utf-8").strip()
                if commit and (snapshots_dir / commit).is_dir():
                    return snapshots_dir / commit
            except OSError:
                return None
        return None

    # No explicit revision: prefer refs/main, otherwise newest snapshot directory
    main_ref = repo_dir / "refs" / "main"
    if main_ref.is_file():
        try:
            commit = main_ref.read_text(encoding="utf-8").strip()
            if commit and (snapshots_dir / commit).is_dir():
                return snapshots_dir / commit
        except OSError as exc:
            ops_log.debug("op=gliner_read_main_ref_skipped error=%s", type(exc).__name__)

    candidates = [p for p in snapshots_dir.iterdir() if p.is_dir()]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def resolve_cached_snapshot(
    model_id: str,
    revision: Optional[str] = None,
) -> Tuple[Optional[Path], str]:
    """
    Resolves a local directory or Hugging Face cached snapshot strictly offline
    (never triggers network access).
    """
    clean_id = (model_id or "").strip()
    if not clean_id:
        return None, "model_id_empty"

    direct_path = Path(clean_id)
    if direct_path.exists():
        if direct_path.is_dir():
            return direct_path, "local_path"
        return None, "model_path_not_dir"

    cached_dir = _resolve_hf_cache_dir_directly(clean_id, revision=revision)
    if cached_dir is not None:
        return cached_dir, "hf_cache"

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        return None, "huggingface_hub_missing"

    try:
        snapshot_path = snapshot_download(
            repo_id=clean_id,
            revision=(revision or "").strip() or None,
            local_files_only=True,
        )
        return Path(snapshot_path), "hf_cache"
    except Exception:  # noqa: BLE001 - HF cache errors vary across versions
        return None, "cache_missing"


def check_cached_gliner_artifacts(
    model_id: str,
    revision: Optional[str] = None,
) -> Tuple[bool, str, Optional[Path], Optional[str]]:
    """
    Verifies offline completeness of both the GLiNER model snapshot and its
    referenced backbone config/tokenizer in local cache.
    Returns `(is_complete, detail_code, local_model_dir, backbone_model_name)`.
    """
    model_dir, resolve_status = resolve_cached_snapshot(model_id, revision=revision)
    if model_dir is None:
        return False, resolve_status, None, None

    ok_model, model_detail, backbone = validate_local_model_dir(model_dir)
    if not ok_model:
        return False, model_detail, model_dir, backbone

    if backbone and backbone != model_id:
        bb_rev = KNOWN_BACKBONE_REVISIONS.get(backbone)
        backbone_dir, bb_resolve = resolve_cached_snapshot(backbone, revision=bb_rev)
        if backbone_dir is None and bb_rev:
            backbone_dir, bb_resolve = resolve_cached_snapshot(backbone, revision=None)
        if backbone_dir is None:
            return False, f"backbone_{bb_resolve}", model_dir, backbone
        ok_bb, bb_detail = validate_local_backbone_dir(backbone_dir)
        if not ok_bb:
            return False, bb_detail, model_dir, backbone

    return True, "ok", model_dir, backbone


def wait_for_init_lock(
    timeout_seconds: float = 120.0,
    poll_interval: float = 1.0,
) -> bool:
    """
    Waits bounded time if a concurrent `gliner-init` container is actively populating
    the shared Hugging Face cache volume (important on podman-compose 1.0.6 where
    `depends_on` does not block on `service_completed_successfully`).
    Returns True if no active lock remains, False if timed out while lock was still active.
    """
    lock_path = get_init_lock_path()
    if not lock_path.exists():
        return True

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while lock_path.exists():
        try:
            age = time.time() - lock_path.stat().st_mtime
            if age > STALE_LOCK_SECONDS:
                ops_log.warning("op=gliner_init_lock_stale age_s=%.1f", age)
                return True
        except OSError:
            return True

        if time.monotonic() >= deadline:
            ops_log.warning("op=gliner_init_lock_wait_timeout timeout_s=%.1f", timeout_seconds)
            return False
        time.sleep(max(0.05, float(poll_interval)))
    return True


def _build_from_pretrained_kwargs(from_pretrained_fn: Any, *, device: str, local_files_only: bool) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    try:
        sig = inspect.signature(from_pretrained_fn)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    if "local_files_only" in params or has_var_kw:
        kwargs["local_files_only"] = local_files_only
    if "map_location" in params or has_var_kw:
        kwargs["map_location"] = device
    return kwargs


def verify_offline_load(model_dir: Path, *, device: str = "cpu") -> Tuple[bool, str]:
    """
    Verifies that the cached GLiNER model loads cleanly in strict offline mode on CPU.
    """
    try:
        from gliner import GLiNER
    except ImportError:
        return False, "package_missing"

    prev_offline = os.environ.get("HF_HUB_OFFLINE")
    prev_tf_offline = os.environ.get("TRANSFORMERS_OFFLINE")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    try:
        kwargs = _build_from_pretrained_kwargs(
            GLiNER.from_pretrained, device=device, local_files_only=True
        )
        model = GLiNER.from_pretrained(str(model_dir), **kwargs)
        if hasattr(model, "to"):
            model.to(device)
        if hasattr(model, "eval"):
            model.eval()
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        security_log.warning("event=gliner_offline_verify_failed error=%s", type(exc).__name__)
        return False, type(exc).__name__
    finally:
        if prev_offline is None:
            os.environ.pop("HF_HUB_OFFLINE", None)
        else:
            os.environ["HF_HUB_OFFLINE"] = prev_offline
        if prev_tf_offline is None:
            os.environ.pop("TRANSFORMERS_OFFLINE", None)
        else:
            os.environ["TRANSFORMERS_OFFLINE"] = prev_tf_offline


def _write_ready_marker(model_id: str, revision: str, backbone: Optional[str]) -> None:
    marker_path = get_ready_marker_path()
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "model": model_id,
        "revision": revision,
        "backbone": backbone or "",
        "verified_offline": True,
        "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    tmp_path = marker_path.with_name(f".{marker_path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp_path.replace(marker_path)


def _ensure_main_ref(snapshot_dir: Path, revision: str) -> None:
    """
    When downloading a pinned commit SHA, huggingface_hub writes `snapshots/<sha>`
    without `refs/main`. Writing `refs/main` pointing to that pinned SHA lets
    transformers/AutoTokenizer load the backbone offline with default revision='main'.
    """
    if not revision or snapshot_dir.parent.name != "snapshots":
        return
    refs_dir = snapshot_dir.parent.parent / "refs"
    try:
        refs_dir.mkdir(parents=True, exist_ok=True)
        (refs_dir / "main").write_text(revision, encoding="utf-8")
    except OSError as exc:
        ops_log.debug("op=gliner_ensure_main_ref_skipped error=%s", type(exc).__name__)


def _select_model_ignore_patterns(model_id: str, revision: Optional[str]) -> List[str]:
    """Avoid downloading duplicate `pytorch_model.bin` when `model.safetensors` is available."""
    ignore: List[str] = ["*.md", ".gitattributes"]
    try:
        from huggingface_hub import HfApi

        files = HfApi().list_repo_files(repo_id=model_id, revision=(revision or "").strip() or None)
        if "model.safetensors" in files and "pytorch_model.bin" in files:
            ignore.append("pytorch_model.bin")
    except Exception as exc:  # noqa: BLE001 - fallback to downloading default set
        ops_log.debug("op=gliner_list_repo_files_skipped error=%s", type(exc).__name__)
    return ignore


def prepare_gliner_model(
    *,
    model_id: Optional[str] = None,
    revision: Optional[str] = None,
    force: bool = False,
    verify_load: bool = True,
) -> int:
    """
    Ensures GLiNER weights and backbone tokenizer are cached and verified offline.
    Returns process exit code (0 on success/skip, 1 on error).
    """
    if not force and not AppConfig.ENABLE_GLINER:
        ops_log.info("op=gliner_prep status=disabled action=skip")
        return 0

    target_model = (model_id or AppConfig.GLINER_MODEL).strip()
    target_rev = (
        revision if revision is not None else (
            AppConfig.GLINER_MODEL_REVISION if target_model == AppConfig.GLINER_MODEL else ""
        )
    ).strip()

    try:
        import gliner  # noqa: F401
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        security_log.error("event=gliner_prep_package_missing error=%s", type(exc).__name__)
        return 1

    hf_home = get_hf_home()
    hf_home.mkdir(parents=True, exist_ok=True)
    lock_path = get_init_lock_path()

    try:
        lock_path.write_text(
            json.dumps({"pid": os.getpid(), "model": target_model, "revision": target_rev}),
            encoding="utf-8",
        )

        # 1. Check existing cache first to avoid redundant downloads
        is_cached, detail, cached_dir, backbone = check_cached_gliner_artifacts(
            target_model, revision=target_rev or None
        )
        if is_cached and cached_dir is not None:
            if not verify_load:
                ops_log.info("op=gliner_prep status=cached_ready model=%s", target_model)
                _write_ready_marker(target_model, target_rev, backbone)
                return 0
            ok_load, load_detail = verify_offline_load(cached_dir, device="cpu")
            if ok_load:
                ops_log.info(
                    "op=gliner_prep status=cached_verified model=%s revision=%s",
                    target_model,
                    target_rev or "default",
                )
                _write_ready_marker(target_model, target_rev, backbone)
                return 0
            ops_log.warning(
                "op=gliner_prep status=cache_verify_failed detail=%s action=redownload",
                load_detail,
            )
        else:
            ops_log.info(
                "op=gliner_prep status=cache_incomplete detail=%s model=%s action=download",
                detail,
                target_model,
            )

        # 2. Download main GLiNER model snapshot (only if not a local path)
        t0 = time.perf_counter()
        if Path(target_model).is_dir():
            downloaded_dir = Path(target_model)
        else:
            os.environ["HF_HUB_OFFLINE"] = "0"
            ignore_patterns = _select_model_ignore_patterns(target_model, target_rev or None)
            downloaded_str = snapshot_download(
                repo_id=target_model,
                revision=target_rev or None,
                ignore_patterns=ignore_patterns,
                local_files_only=False,
            )
            downloaded_dir = Path(downloaded_str)

        ok_model, model_detail, backbone = validate_local_model_dir(downloaded_dir)
        if not ok_model:
            security_log.error("event=gliner_prep_invalid_model detail=%s", model_detail)
            return 1

        # 3. Download backbone config + tokenizer only (without unused backbone pretrained weights)
        if backbone and backbone != target_model and not Path(backbone).is_dir():
            bb_rev = KNOWN_BACKBONE_REVISIONS.get(backbone, "main")
            ops_log.info("op=gliner_prep_backbone backbone=%s revision=%s", backbone, bb_rev)
            bb_downloaded = Path(
                snapshot_download(
                    repo_id=backbone,
                    revision=bb_rev,
                    allow_patterns=BACKBONE_ALLOW_PATTERNS,
                    local_files_only=False,
                )
            )
            if bb_rev != "main":
                _ensure_main_ref(bb_downloaded, bb_rev)

        # 4. Re-validate complete offline cache artifacts
        is_cached, detail, final_dir, backbone = check_cached_gliner_artifacts(
            target_model, revision=target_rev or None
        )
        if not is_cached or final_dir is None:
            security_log.error("event=gliner_prep_postcheck_failed detail=%s", detail)
            return 1

        # 5. Verify real offline load on CPU
        if verify_load:
            ok_load, load_detail = verify_offline_load(final_dir, device="cpu")
            if not ok_load:
                security_log.error("event=gliner_prep_offline_load_failed detail=%s", load_detail)
                return 1

        _write_ready_marker(target_model, target_rev, backbone)
        elapsed_s = round(time.perf_counter() - t0, 2)
        ops_log.info(
            "op=gliner_prep status=ready model=%s revision=%s backbone=%s duration_s=%.2f",
            target_model,
            target_rev or "default",
            backbone or "none",
            elapsed_s,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        security_log.error("event=gliner_prep_failed error=%s", type(exc).__name__)
        return 1
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError as exc:
            ops_log.debug("op=gliner_lock_cleanup_skipped error=%s", type(exc).__name__)


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Prepara y valida la caché offline del modelo GLiNER para AnonDoc."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ejecuta la preparación aunque ANONDOC_ENABLE_GLINER sea false.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Solo valida si los pesos existen en caché sin descargar.",
    )
    args = parser.parse_args(argv)

    if args.check_only:
        if not AppConfig.ENABLE_GLINER and not args.force:
            ops_log.info("op=gliner_check status=disabled")
            return 0
        ok, detail, model_dir, backbone = check_cached_gliner_artifacts(
            AppConfig.GLINER_MODEL,
            revision=AppConfig.GLINER_MODEL_REVISION or None,
        )
        ops_log.info(
            "op=gliner_check cached=%s detail=%s model=%s backbone=%s",
            ok,
            detail,
            AppConfig.GLINER_MODEL,
            backbone or "none",
        )
        return 0 if ok and model_dir is not None else 1

    return prepare_gliner_model(force=args.force)


if __name__ == "__main__":
    sys.exit(main())
