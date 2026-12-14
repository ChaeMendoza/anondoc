"""
Domain Entities for AnonDoc.
Pure domain layer without external framework dependencies.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional, Dict, Any
import uuid

class EntityCategory(str, Enum):
    PERSON = "PERSON"
    ECUADOR_CEDULA = "ECUADOR_CEDULA"
    ECUADOR_RUC = "ECUADOR_RUC"
    PASSPORT = "PASSPORT"
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    CREDIT_CARD = "CREDIT_CARD"
    BANK_ACCOUNT = "BANK_ACCOUNT"
    DATE_OF_BIRTH = "DATE_OF_BIRTH"
    IP_ADDRESS = "IP_ADDRESS"
    VEHICLE_PLATE = "VEHICLE_PLATE"
    ADDRESS = "ADDRESS"
    USERNAME = "USERNAME"
    MEDICAL_DATA = "MEDICAL_DATA"
    FINANCIAL_DATA = "FINANCIAL_DATA"

class DetectionConfidence(str, Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"

class AnonymizationStrategy(str, Enum):
    REDACTION = "REDACTION"
    PSEUDONYMIZATION = "PSEUDONYMIZATION"
    MASKING = "MASKING"

class DocumentFormat(str, Enum):
    PDF = "pdf"
    DOCX = "docx"

class JobStatus(str, Enum):
    UPLOADED = "UPLOADED"
    ANALYZING = "ANALYZING"
    ANALYZED = "ANALYZED"
    ANONYMIZING = "ANONYMIZING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FAILED = "FAILED"
    ERROR = "ERROR"

class ContentOrigin(str, Enum):
    """Origin of extracted textual content."""
    NATIVE_TEXT = "native_text"
    OCR = "ocr"

class PageClassification(str, Enum):
    """Structural classification of a PDF page prior to/after OCR."""
    DIGITAL = "digital"
    EXISTING_OCR = "existing_ocr"
    SCANNED = "scanned"
    MIXED = "mixed"
    EMPTY = "empty"
    UNREADABLE = "unreadable"

class PageOCRStatus(str, Enum):
    """User-facing OCR processing outcome for a single PDF page."""
    DIGITAL = "digital"
    EXISTING_OCR = "existing_ocr"
    OCR_PROCESSED = "ocr_processed"
    OCR_LOW_CONFIDENCE = "ocr_low_confidence"
    OCR_REQUIRED_UNAVAILABLE = "ocr_required_unavailable"
    OCR_ERROR = "ocr_error"
    EMPTY = "empty"
    UNREADABLE = "unreadable"

@dataclass
class BoundingBox:
    """
    Axis-aligned bounding box with explicit coordinate space.
    coord_space is strictly either 'pdf_points' (PyMuPDF page display space)
    or 'image_pixels' (rendered raster pixmap space) — never mixed.
    """
    x0: float
    y0: float
    x1: float
    y1: float
    coord_space: str = "pdf_points"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "x0": round(float(self.x0), 2),
            "y0": round(float(self.y0), 2),
            "x1": round(float(self.x1), 2),
            "y1": round(float(self.y1), 2),
            "coord_space": self.coord_space,
        }

@dataclass
class ExtractedRegion:
    """Normalized text region preserving origin, offsets, confidence and separated coordinates."""
    text: str
    page_number: int
    origin: ContentOrigin = ContentOrigin.NATIVE_TEXT
    pdf_bbox: Optional[BoundingBox] = None
    image_bbox: Optional[BoundingBox] = None
    confidence: Optional[float] = None
    char_start: int = 0
    char_end: int = 0
    line_index: Optional[int] = None

    def to_dict(self, compact: bool = False) -> Dict[str, Any]:
        if compact:
            return {
                "origin": self.origin.value,
                "pdf_bbox": self.pdf_bbox.to_dict() if self.pdf_bbox else None,
                "confidence": round(float(self.confidence), 4) if self.confidence is not None else None,
                "char_start": self.char_start,
                "char_end": self.char_end,
                "line_index": self.line_index,
            }
        return {
            "text": self.text,
            "page_number": self.page_number,
            "origin": self.origin.value,
            "pdf_bbox": self.pdf_bbox.to_dict() if self.pdf_bbox else None,
            "image_bbox": self.image_bbox.to_dict() if self.image_bbox else None,
            "confidence": round(float(self.confidence), 4) if self.confidence is not None else None,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "line_index": self.line_index,
        }

@dataclass
class OCRResult:
    """Normalized result returned by any local IOCRProvider for a single page."""
    page_number: int
    text: str = ""
    regions: List[ExtractedRegion] = field(default_factory=list)
    average_confidence: Optional[float] = None
    origin: ContentOrigin = ContentOrigin.OCR
    engine: str = ""
    language: str = ""
    render_dpi: int = 0
    image_width: int = 0
    image_height: int = 0
    page_width_pts: float = 0.0
    page_height_pts: float = 0.0
    processing_time_ms: float = 0.0
    error: Optional[str] = None
    low_confidence: bool = False

@dataclass
class PageOCRReport:
    """Per-page extraction and OCR status report (contains zero PII)."""
    page_number: int
    classification: str
    status: str
    origin: Optional[str] = None
    requires_ocr: bool = False
    ocr_applied: bool = False
    average_confidence: Optional[float] = None
    needs_manual_review: bool = False
    has_visual_content: bool = False
    has_unanalyzed_images: bool = False
    reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_number": self.page_number,
            "classification": self.classification,
            "status": self.status,
            "origin": self.origin,
            "requires_ocr": self.requires_ocr,
            "ocr_applied": self.ocr_applied,
            "average_confidence": round(float(self.average_confidence), 4) if self.average_confidence is not None else None,
            "needs_manual_review": self.needs_manual_review,
            "has_visual_content": self.has_visual_content,
            "has_unanalyzed_images": self.has_unanalyzed_images,
            "reason": self.reason,
        }

class DisambiguationVerdict(str, Enum):
    """Structured contextual classification returned by a local disambiguator."""
    PERSONAL_DATA = "PERSONAL_DATA"
    NON_PERSONAL = "NON_PERSONAL"
    UNCERTAIN = "UNCERTAIN"


@dataclass
class ContextualDecision:
    """Auditable record of a contextual disambiguation decision on a single candidate (zero raw PII)."""
    entity_id: str
    verdict: DisambiguationVerdict = DisambiguationVerdict.UNCERTAIN
    engine: str = "ollama"
    model: Optional[str] = None
    reason_code: str = "unspecified"
    confidence: Optional[float] = None
    action_taken: str = "retained"
    latency_ms: float = 0.0


@dataclass
class DetectionExecutionStatus:
    """Provider-agnostic execution summary for multi-layer PII detection."""
    is_partial: bool = False
    reason: Optional[str] = None
    degraded_engines: List[str] = field(default_factory=list)
    active_engines: List[str] = field(default_factory=list)
    disambiguation_stats: Dict[str, int] = field(default_factory=dict)

@dataclass
class PIIEntity:
    """Represents a single detected or manual personal identification item."""
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    category: EntityCategory = EntityCategory.PERSON
    original_text: str = ""
    start_char: int = 0
    end_char: int = 0
    confidence: DetectionConfidence = DetectionConfidence.MEDIUM
    context: str = ""
    page_or_section: str = "1"
    selected: bool = True
    replacement_value: Optional[str] = None
    is_manual: bool = False
    validation_details: Optional[str] = None
    content_origin: str = ContentOrigin.NATIVE_TEXT.value
    ocr_confidence: Optional[float] = None
    bounding_boxes: List[Dict[str, Any]] = field(default_factory=list)
    requires_manual_review: bool = False
    block_index: Optional[int] = None
    source_engines: List[str] = field(default_factory=list)
    contextual_decision: Optional[ContextualDecision] = None

@dataclass
class DocumentJob:
    """Represents an isolated document anonymization job."""
    job_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    filename: str = ""
    format: DocumentFormat = DocumentFormat.PDF
    file_size_bytes: int = 0
    original_path: str = ""
    anonymized_path: Optional[str] = None
    status: JobStatus = JobStatus.UPLOADED
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: Optional[datetime] = None
    entities: List[PIIEntity] = field(default_factory=list)
    strategy: AnonymizationStrategy = AnonymizationStrategy.REDACTION
    custom_placeholder: Optional[str] = None
    stats: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    pseudonym_map: Dict[str, str] = field(default_factory=dict)
    access_token_hash: str = ""
    limitations: List[str] = field(default_factory=list)
    busy: bool = False
    analysis_partial: bool = False
    partial_reason: Optional[str] = None
    active_engines: List[str] = field(default_factory=list)
    degraded_engines: List[str] = field(default_factory=list)
    analysis_stage: Optional[str] = None
    analysis_outcome: Optional[str] = None
    analysis_error: Optional[str] = None
    page_count: int = 0
    ocr_summary: Optional[Dict[str, Any]] = None
    has_unredactable_scanned_pages: bool = False
    requires_visual_redaction: bool = False
    review_required_reasons: List[str] = field(default_factory=list)
