"""
Domain Interfaces for Document Processing and Anonymization Engines.
"""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, List, Dict, Any, Tuple, Optional
from anondoc.domain.entities import (
    AnonymizationStrategy,
    BoundingBox,
    ContextualDecision,
    OCRResult,
    PIIEntity,
)

class IOCRProvider(ABC):
    """Contract for local Optical Character Recognition engines."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable engine identifier (e.g. 'tesseract', 'paddleocr')."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """Returns True if the local OCR engine and language resources are ready."""
        pass

    @abstractmethod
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
        """
        Recognizes text from a single rendered page image (PNG bytes in memory).
        Must run strictly locally and never log recognized document text.
        """
        pass

class IDocumentExtractor(ABC):
    @abstractmethod
    def extract_text_and_blocks(self, file_path: str) -> List[Dict[str, Any]]:
        """
        Extracts structured blocks of text with page/section coordinates or identifiers.
        Returns a list of dicts: [{"text": str, "page_or_section": str, "metadata": dict}]
        """
        pass

class DetectorBusyError(RuntimeError):
    """Raised when an optional local detector is busy and rejects concurrent admission."""


class DetectorInferenceError(RuntimeError):
    """Raised when an optional local detector fails during inference (never contains document content)."""


class IPIIDetector(ABC):
    @abstractmethod
    def detect_entities(self, text_blocks: List[Dict[str, Any]]) -> List[PIIEntity]:
        """Detects PII entities across extracted text blocks."""
        pass


class IContextualDisambiguator(ABC):
    """
    Provider-neutral domain port for optional local contextual disambiguation of existing PII candidates.
    Implementations receive only bounded context windows around candidates and must never mutate
    entity spans, offsets, or original_text.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier of the disambiguation engine (e.g. 'ollama')."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """Returns True if the local contextual engine and configured model are ready."""
        pass

    @abstractmethod
    def disambiguate_candidates(
        self,
        candidates: List[Tuple[PIIEntity, str]],
    ) -> List[ContextualDecision]:
        """
        Evaluates each (candidate_entity, bounded_context_window) pair and returns one
        ContextualDecision per candidate in matching order.
        """
        pass

class IDocumentAnonymizer(ABC):
    @abstractmethod
    def anonymize(
        self,
        input_path: str,
        output_path: str,
        entities: List[PIIEntity],
        strategy: AnonymizationStrategy,
        pseudonym_map: Dict[str, str],
        custom_placeholder: str = None
    ) -> Tuple[bool, List[str]]:
        """
        Applies redactions/pseudonymization to document.
        Returns (success: bool, warnings: List[str]).
        """
        pass

class IStorageService(ABC):
    @abstractmethod
    def get_job_dir(self, job_id: str) -> Path:
        """Returns the private job directory path."""
        pass

    @abstractmethod
    def save_upload(self, job_id: str, extension: str, content: bytes) -> str:
        """Saves uploaded file securely and returns file path."""
        pass

    @abstractmethod
    def output_path(self, job_id: str, extension: str) -> str:
        """Returns the destination path for anonymized document."""
        pass

    @abstractmethod
    def remove_file(self, path: str) -> None:
        """Removes an individual file safely."""
        pass

    @abstractmethod
    def cleanup_job(self, job_id: str) -> bool:
        """Deletes all files associated with a job."""
        pass

    @abstractmethod
    def purge_expired_jobs(self, max_age_seconds: Optional[int] = None) -> int:
        """Purges job directories older than the TTL."""
        pass
