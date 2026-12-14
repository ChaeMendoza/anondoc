"""
Data Transfer Objects (DTOs) for Application and API Layers.
"""
from pydantic import BaseModel, ConfigDict, Field
from typing import List, Optional, Dict, Any
from anondoc.domain.entities import EntityCategory, DetectionConfidence, AnonymizationStrategy, JobStatus, DocumentFormat

class PIIEntityDTO(BaseModel):
    id: str
    category: EntityCategory
    original_text: str
    confidence: DetectionConfidence
    context: str
    page_or_section: str
    selected: bool
    replacement_value: Optional[str] = None
    is_manual: bool = False
    validation_details: Optional[str] = None
    content_origin: str = "native_text"
    ocr_confidence: Optional[float] = None
    bounding_boxes: List[Dict[str, Any]] = Field(default_factory=list)
    requires_manual_review: bool = False

class PageOCRReportDTO(BaseModel):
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

class OCRDocumentSummaryDTO(BaseModel):
    ocr_enabled: bool = True
    engine: str = "tesseract"
    language: str = "spa"
    total_pages: int = 0
    digital_pages: List[int] = Field(default_factory=list)
    digital_pages_with_images: List[int] = Field(default_factory=list)
    existing_ocr_pages: List[int] = Field(default_factory=list)
    ocr_processed_pages: List[int] = Field(default_factory=list)
    ocr_low_confidence_pages: List[int] = Field(default_factory=list)
    ocr_required_unavailable_pages: List[int] = Field(default_factory=list)
    ocr_error_pages: List[int] = Field(default_factory=list)
    empty_pages: List[int] = Field(default_factory=list)
    unreadable_pages: List[int] = Field(default_factory=list)
    pages_requiring_manual_review: List[int] = Field(default_factory=list)
    scanned_or_visual_pages: List[int] = Field(default_factory=list)
    is_mixed_document: bool = False
    visual_redaction_blocked: bool = False
    requires_visual_redaction: bool = False
    review_required_reasons: List[str] = Field(default_factory=list)
    pages: List[PageOCRReportDTO] = Field(default_factory=list)

class DocumentUploadResponseDTO(BaseModel):
    job_id: str
    filename: str
    format: DocumentFormat
    file_size_bytes: int
    status: JobStatus
    message: str
    access_token: str

class AnalysisResponseDTO(BaseModel):
    job_id: str
    status: JobStatus
    total_entities: int
    high_confidence_count: int
    medium_confidence_count: int
    low_confidence_count: int
    entities: List[PIIEntityDTO]
    categories_found: List[str]
    limitations: List[str] = Field(default_factory=list)
    analysis_partial: bool = False
    partial_reason: Optional[str] = None
    active_engines: List[str] = Field(default_factory=list)
    degraded_engines: List[str] = Field(default_factory=list)
    analysis_stage: Optional[str] = None
    analysis_outcome: Optional[str] = None
    analysis_error: Optional[str] = None
    ocr_summary: Optional[OCRDocumentSummaryDTO] = None
    visual_redaction_blocked: bool = False
    requires_visual_redaction: bool = False
    review_required: bool = False
    review_required_reasons: List[str] = Field(default_factory=list)

class EntityUpdateItemDTO(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    category: EntityCategory
    original_text: str = Field(max_length=500)
    selected: bool = True
    page_or_section: str = Field(default="1", max_length=100)
    is_manual: bool = False

class UpdateDetectionsRequestDTO(BaseModel):
    entities: List[EntityUpdateItemDTO] = Field(max_length=5000)

class AnonymizeRequestDTO(BaseModel):
    strategy: AnonymizationStrategy = AnonymizationStrategy.REDACTION
    custom_placeholder: Optional[str] = Field(default=None, max_length=64)

class AnonymizeResponseDTO(BaseModel):
    job_id: str
    status: JobStatus
    strategy_used: AnonymizationStrategy
    total_anonymized: int
    download_url: str
    warnings: List[str]
    stats: Dict[str, Any]
    analysis_partial: bool = False
    partial_reason: Optional[str] = None
    visual_redaction_applied: bool = False
    visually_redacted_pages: List[int] = Field(default_factory=list)
    verification_details: Dict[str, Any] = Field(default_factory=dict)

class HealthResponseDTO(BaseModel):
    status: str
    version: str
    active_jobs: int
    max_file_size_bytes: int = 0
    allowed_extensions: List[str] = Field(default_factory=list)
    semantic_engine_enabled: bool = False
    ollama_enabled: bool = False
    ocr_enabled: bool = False
