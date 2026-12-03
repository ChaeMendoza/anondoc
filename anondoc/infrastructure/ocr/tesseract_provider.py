"""
Local Tesseract OCR Provider (selected Phase 1 engine).

Invokes the local `tesseract` binary directly via stdin/stdout PNG piping:
- 100% local, zero external API calls.
- Zero temporary image files written to disk.
- Strict OMP_THREAD_LIMIT=1 to stay well within the worker's RLIMIT_AS and CPU budget.
- Exact word/line TSV bounding boxes transformed cleanly from image_pixels to pdf_points.
- Never logs recognized document text.
"""
import csv
import io
import logging
import os
import re
import shutil
import subprocess  # nosec B404
import time
from typing import Callable, Dict, List, Optional, Tuple

from anondoc.domain.entities import BoundingBox, ContentOrigin, ExtractedRegion, OCRResult
from anondoc.domain.interfaces import IOCRProvider

ops_log = logging.getLogger("anondoc.ops")

_SAFE_LANG_RE = re.compile(r"^[a-zA-Z0-9_+]{2,32}$")


class TesseractOCRProvider(IOCRProvider):
    """Local Tesseract 5 (LSTM) OCR provider using memory-piped PNG input and TSV output."""

    def __init__(
        self,
        binary_path: Optional[str] = None,
        language: str = "spa",
        oem: int = 1,
        psm: int = 3,
        threads: int = 1,
        default_timeout_seconds: float = 20.0,
        confidence_threshold: float = 0.65,
    ):
        self._binary_path = binary_path or shutil.which("tesseract")
        self.language = language if _SAFE_LANG_RE.fullmatch(language or "") else "spa"
        self.oem = int(oem)
        self.psm = int(psm)
        self.threads = max(1, int(threads))
        self.default_timeout_seconds = float(default_timeout_seconds)
        self.confidence_threshold = float(confidence_threshold)
        self._availability_cache: Optional[bool] = None
        self._installed_langs: Optional[List[str]] = None

    @property
    def name(self) -> str:
        return "tesseract"

    def _subprocess_env(self) -> Dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
            "OMP_THREAD_LIMIT": str(self.threads),
        }
        if "TMPDIR" in os.environ:
            env["TMPDIR"] = os.environ["TMPDIR"]
        if "TESSDATA_PREFIX" in os.environ:
            env["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
        return env

    def _query_languages(self) -> List[str]:
        if self._installed_langs is not None:
            return self._installed_langs
        if not self._binary_path:
            self._installed_langs = []
            return self._installed_langs
        try:
            proc = subprocess.run(  # nosec B603
                [self._binary_path, "--list-langs"],
                capture_output=True,
                text=True,
                timeout=5,
                env=self._subprocess_env(),
                check=False,
            )
            if proc.returncode != 0:
                self._installed_langs = []
                return self._installed_langs
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
            # First line is header: "List of available languages in ..."
            self._installed_langs = [ln for ln in lines if not ln.lower().startswith("list of available")]
        except Exception:  # noqa: BLE001
            self._installed_langs = []
        return self._installed_langs

    def _resolve_language(self, requested: Optional[str]) -> Optional[str]:
        lang = requested if (requested and _SAFE_LANG_RE.fullmatch(requested)) else self.language
        installed = self._query_languages()
        if not installed:
            return None
        parts = [p for p in lang.split("+") if p]
        available_parts = [p for p in parts if p in installed]
        if available_parts:
            return "+".join(available_parts)
        if "eng" in installed:
            return "eng"
        return installed[0]

    def is_available(self) -> bool:
        if self._availability_cache is not None:
            return self._availability_cache
        if not self._binary_path:
            self._availability_cache = False
            return False
        self._availability_cache = self._resolve_language(self.language) is not None
        return self._availability_cache

    def detect_orientation(self, image_bytes: bytes, timeout_seconds: float = 5.0) -> Tuple[int, float]:
        """
        Runs Tesseract OSD (--psm 0) to detect 90/180/270-degree rotated scans.
        Returns (rotate_cw_degrees, orientation_confidence). Fails gracefully to (0, 0.0).
        """
        if not self._binary_path or "osd" not in self._query_languages():
            return 0, 0.0
        try:
            proc = subprocess.run(  # nosec B603
                [self._binary_path, "stdin", "stdout", "--psm", "0"],
                input=image_bytes,
                capture_output=True,
                timeout=max(1.0, float(timeout_seconds)),
                env=self._subprocess_env(),
                check=False,
            )
            if proc.returncode != 0:
                return 0, 0.0
            out = proc.stdout.decode("utf-8", errors="ignore")
            rot_match = re.search(r"Rotate:\s*(\d+)", out)
            conf_match = re.search(r"Orientation confidence:\s*([0-9.]+)", out)
            rotate_cw = int(rot_match.group(1)) % 360 if rot_match else 0
            orient_conf = float(conf_match.group(1)) if conf_match else 0.0
            if rotate_cw not in (0, 90, 180, 270):
                return 0, 0.0
            return rotate_cw, orient_conf
        except Exception:  # noqa: BLE001
            return 0, 0.0

    def recognize_image(
        self,
        image_bytes: bytes,
        page_number: int,
        image_width: int,
        image_height: int,
        page_width_pts: float,
        page_height_pts: float,
        render_dpi: int,
        language: str = "spa",
        timeout_seconds: Optional[float] = None,
        coord_transformer: Optional[Callable[[float, float, float, float], BoundingBox]] = None,
    ) -> OCRResult:
        started = time.monotonic()
        timeout = float(timeout_seconds if timeout_seconds is not None else self.default_timeout_seconds)

        if not self._binary_path:
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=language,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_binary_unavailable",
            )

        resolved_lang = self._resolve_language(language)
        if not resolved_lang:
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=language,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_language_unavailable",
            )

        cmd = [
            self._binary_path,
            "stdin",
            "stdout",
            "-l",
            resolved_lang,
            "--oem",
            str(self.oem),
            "--psm",
            str(self.psm),
            "--dpi",
            str(max(72, int(render_dpi))),
            "tsv",
        ]

        try:
            proc = subprocess.run(  # nosec B603
                cmd,
                input=image_bytes,
                capture_output=True,
                timeout=timeout,
                env=self._subprocess_env(),
                check=False,
            )
        except subprocess.TimeoutExpired:
            ops_log.warning("op=ocr_page engine=tesseract page=%d result=timeout limit=%.1fs", page_number, timeout)
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=resolved_lang,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_timeout",
            )
        except OSError:
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=resolved_lang,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=(time.monotonic() - started) * 1000.0,
                error="ocr_execution_error",
            )

        elapsed_ms = (time.monotonic() - started) * 1000.0
        if proc.returncode != 0:
            ops_log.warning("op=ocr_page engine=tesseract page=%d result=error rc=%d", page_number, proc.returncode)
            return OCRResult(
                page_number=page_number,
                engine=self.name,
                language=resolved_lang,
                render_dpi=render_dpi,
                image_width=image_width,
                image_height=image_height,
                page_width_pts=page_width_pts,
                page_height_pts=page_height_pts,
                processing_time_ms=elapsed_ms,
                error="ocr_engine_failed",
            )

        tsv_text = proc.stdout.decode("utf-8", errors="replace")
        full_text, regions, avg_conf = self.parse_tsv(
            tsv_text=tsv_text,
            page_number=page_number,
            coord_transformer=coord_transformer,
        )
        low_conf = avg_conf is not None and avg_conf < self.confidence_threshold

        ops_log.info(
            "op=ocr_page engine=tesseract page=%d result=ok regions=%d duration_ms=%d",
            page_number,
            len(regions),
            int(elapsed_ms),
        )
        return OCRResult(
            page_number=page_number,
            text=full_text,
            regions=regions,
            average_confidence=avg_conf,
            origin=ContentOrigin.OCR,
            engine=self.name,
            language=resolved_lang,
            render_dpi=render_dpi,
            image_width=image_width,
            image_height=image_height,
            page_width_pts=page_width_pts,
            page_height_pts=page_height_pts,
            processing_time_ms=elapsed_ms,
            error=None,
            low_confidence=low_conf,
        )

    @staticmethod
    def parse_tsv(
        tsv_text: str,
        page_number: int,
        coord_transformer: Optional[Callable[[float, float, float, float], BoundingBox]] = None,
    ) -> Tuple[str, List[ExtractedRegion], Optional[float]]:
        """
        Parses Tesseract TSV output into normalized reading-order text and word-level
        ExtractedRegions with exact character offsets and separated coordinate spaces.
        """
        reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE)
        lines_order: List[Tuple[int, int, int]] = []
        lines_words: Dict[Tuple[int, int, int], List[Tuple[str, float, float, float, float, Optional[float]]]] = {}

        for row in reader:
            raw_word = (row.get("text") or "").strip()
            if not raw_word:
                continue
            try:
                block_num = int(row.get("block_num") or 0)
                par_num = int(row.get("par_num") or 0)
                line_num = int(row.get("line_num") or 0)
                left = float(row.get("left") or 0.0)
                top = float(row.get("top") or 0.0)
                width = float(row.get("width") or 0.0)
                height = float(row.get("height") or 0.0)
                conf_raw = float(row.get("conf") if row.get("conf") not in (None, "") else -1.0)
            except (TypeError, ValueError):
                continue

            if width <= 0 or height <= 0:
                continue

            conf = max(0.0, min(1.0, conf_raw / 100.0)) if conf_raw >= 0.0 else None
            key = (block_num, par_num, line_num)
            if key not in lines_words:
                lines_order.append(key)
                lines_words[key] = []
            lines_words[key].append((raw_word, left, top, left + width, top + height, conf))

        text_parts: List[str] = []
        regions: List[ExtractedRegion] = []
        confs: List[float] = []
        cursor = 0

        for line_idx, key in enumerate(lines_order):
            if line_idx > 0:
                text_parts.append("\n")
                cursor += 1
            for word_idx, (word, x0, y0, x1, y1, conf) in enumerate(lines_words[key]):
                if word_idx > 0:
                    text_parts.append(" ")
                    cursor += 1
                start = cursor
                text_parts.append(word)
                cursor += len(word)
                end = cursor

                img_bbox = BoundingBox(x0=x0, y0=y0, x1=x1, y1=y1, coord_space="image_pixels")
                pdf_bbox = coord_transformer(x0, y0, x1, y1) if coord_transformer is not None else None
                if conf is not None:
                    confs.append(conf)

                regions.append(
                    ExtractedRegion(
                        text=word,
                        page_number=page_number,
                        origin=ContentOrigin.OCR,
                        pdf_bbox=pdf_bbox,
                        image_bbox=img_bbox,
                        confidence=conf,
                        char_start=start,
                        char_end=end,
                        line_index=line_idx,
                    )
                )

        full_text = "".join(text_parts)
        avg_conf = (sum(confs) / len(confs)) if confs else None
        return full_text, regions, avg_conf
