"""
Phase 2A Hardening Regression Suite.

Verifies all seven work packages (WP-1 through WP-7) plus ReDoS and privacy invariants:
- WP-1: Span union synchronization of original_text & context in CompositePIIDetector.
- WP-2: Block-index grouping preventing multi-paragraph DOCX table cell collisions & source_engines provenance.
- WP-3: Explicit error propagation from GLiNERDetector (no silent return [] hiding partial analysis).
- WP-4: Provider-neutral exceptions (DetectorBusyError / DetectorInferenceError), DetectionExecutionStatus,
        and provider-agnostic partial warning messages.
- WP-5: Spanish Unicode accents & sentence-boundary safety in ADDRESS, MEDICAL_DATA, BANK_ACCOUNT,
        PASSPORT, DATE_OF_BIRTH, and FINANCIAL_DATA.
- WP-6: Hardened USERNAME activation without prose false positives.
- WP-7: PHONE vs CEDULA/BANK_ACCOUNT/document-code disambiguation, '+' preservation, repeated PERSON
        detection within the same block, and Spanish z->ces pluralization.
"""
import logging
import time
from unittest.mock import MagicMock

import docx
import pymupdf
import pytest

from anondoc.application.use_cases import enrich_entities_with_ocr_metadata
from anondoc.domain.entities import (
    AnonymizationStrategy,
    DetectionConfidence,
    DetectionExecutionStatus,
    EntityCategory,
    PIIEntity,
)
from anondoc.domain.interfaces import DetectorBusyError, DetectorInferenceError
from anondoc.infrastructure.detection.composite_detector import CompositePIIDetector
from anondoc.infrastructure.detection.context_analyzer import ADMINISTRATIVE_TOKENS
from anondoc.infrastructure.detection.gliner_detector import GLiNERBusyError, GLiNERDetector
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector
from anondoc.infrastructure.engines.docx_engine import DOCXEngine
from anondoc.infrastructure.engines.pdf_engine import PDFEngine
from anondoc.presentation.api.routes import use_cases

from conftest import upload_ok


# =====================================================================
# WP-1: Span union synchronization (original_text & context)
# =====================================================================


def test_wp1_composite_union_updates_original_text_and_context(tmp_path):
    """When Layer 2 widens a Layer 1 span of the same category, original_text must match block_text[start:end]."""
    text = "Asistió María Elena de la Cruz a la diligencia."
    sem_start = text.index("María")
    sem_end = text.index("de la Cruz") + len("de la Cruz")

    sem = MagicMock()
    sem.is_ready = True
    sem.detect_entities.return_value = [
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text=text[sem_start:sem_end],
            start_char=sem_start,
            end_char=sem_end,
            confidence=DetectionConfidence.HIGH,
            context=text,
            page_or_section="1",
            validation_details="GLiNER bi-encoder span (score: 0.94)",
            block_index=0,
            source_engines=["gliner"],
        )
    ]

    comp = CompositePIIDetector(semantic_detector=sem)
    merged = comp.detect_entities([{"text": text, "page_or_section": "1"}])
    persons = [e for e in merged if e.category == EntityCategory.PERSON]

    assert len(persons) == 1
    ent = persons[0]
    assert ent.original_text == text[ent.start_char:ent.end_char]
    assert "de la Cruz" in ent.original_text
    assert ent.confidence == DetectionConfidence.HIGH
    assert set(ent.source_engines) == {"deterministic", "gliner"}

    # Confirm the synchronized original_text redacts the full expanded name in a digital PDF
    src_pdf = tmp_path / "union_src.pdf"
    out_pdf = tmp_path / "union_out.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((50, 100), text)
    doc.save(str(src_pdf))
    doc.close()

    passed, _ = PDFEngine().anonymize(
        input_path=str(src_pdf),
        output_path=str(out_pdf),
        entities=persons,
        strategy=AnonymizationStrategy.REDACTION,
        pseudonym_map={},
    )
    assert passed is True
    vdoc = pymupdf.open(str(out_pdf))
    remaining = vdoc[0].get_text("text")
    vdoc.close()
    assert "María Elena" not in remaining
    assert "de la Cruz" not in remaining


def test_wp1_composite_handles_multiple_overlapping_semantic_entities():
    """Multiple semantic entities overlapping one deterministic entity should be consolidated cleanly."""
    text = "Intervino Ana María del Pozo Carrión hoy."
    det_mock = MagicMock()
    det_mock.detect_entities.return_value = [
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="Ana María",
            start_char=10,
            end_char=19,
            confidence=DetectionConfidence.LOW,
            context=text,
            page_or_section="1",
            block_index=0,
            source_engines=["deterministic"],
        )
    ]

    sem_mock = MagicMock()
    sem_mock.is_ready = True
    sem_mock.detect_entities.return_value = [
        PIIEntity(
            category=EntityCategory.ADDRESS,
            original_text="Ana María",
            start_char=10,
            end_char=19,
            confidence=DetectionConfidence.LOW,
            context=text,
            page_or_section="1",
            block_index=0,
            source_engines=["gliner"],
        ),
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="Ana María del Pozo Carrión",
            start_char=10,
            end_char=36,
            confidence=DetectionConfidence.HIGH,
            context=text,
            page_or_section="1",
            validation_details="GLiNER bi-encoder span (score: 0.91)",
            block_index=0,
            source_engines=["gliner"],
        ),
    ]

    comp = CompositePIIDetector(deterministic_detector=det_mock, semantic_detector=sem_mock)
    merged = comp.detect_entities([{"text": text, "page_or_section": "1"}])
    persons = [e for e in merged if e.category == EntityCategory.PERSON]
    assert len(persons) == 1
    assert persons[0].original_text == "Ana María del Pozo Carrión"
    assert (persons[0].start_char, persons[0].end_char) == (10, 36)


# =====================================================================
# WP-2: Block-index grouping (DOCX multi-paragraph table cells)
# =====================================================================


def test_wp2_docx_multiparagraph_table_cell_entities_do_not_collide(tmp_path):
    """Two paragraphs inside the same DOCX table cell share page_or_section; neither entity may be dropped."""
    docx_path = tmp_path / "multiparagraph_cell.docx"
    d = docx.Document()
    tbl = d.add_table(rows=1, cols=1)
    cell = tbl.rows[0].cells[0]
    cell.paragraphs[0].text = "Dr. Carlos Mendoza"
    cell.add_paragraph("1710034065")
    d.save(str(docx_path))

    blocks = DOCXEngine().extract_text_and_blocks(str(docx_path))
    assert len(blocks) == 2
    assert blocks[0]["page_or_section"] == blocks[1]["page_or_section"]

    sem_mock = MagicMock()
    sem_mock.is_ready = True
    sem_mock.detect_entities.return_value = [
        PIIEntity(
            category=EntityCategory.PERSON,
            original_text="Carlos Mendoza",
            start_char=4,
            end_char=18,
            confidence=DetectionConfidence.HIGH,
            context=blocks[0]["text"],
            page_or_section=blocks[0]["page_or_section"],
            validation_details="GLiNER bi-encoder span (score: 0.92)",
            block_index=0,
            source_engines=["gliner"],
        )
    ]

    det_spy = MagicMock(wraps=HybridPIIDetector())
    comp = CompositePIIDetector(deterministic_detector=det_spy, semantic_detector=sem_mock)
    merged = comp.detect_entities(blocks)
    enriched = enrich_entities_with_ocr_metadata(merged, blocks)

    # Strict single-invocation invariant preserved
    assert det_spy.detect_entities.call_count == 1
    assert sem_mock.detect_entities.call_count == 1

    cats = {e.category for e in enriched}
    assert EntityCategory.PERSON in cats
    assert EntityCategory.ECUADOR_CEDULA in cats
    assert any(e.original_text == "1710034065" and e.block_index == 1 for e in enriched)
    assert any(e.original_text == "Carlos Mendoza" and e.block_index == 0 for e in enriched)


# =====================================================================
# WP-3: Explicit error propagation in GLiNERDetector
# =====================================================================


def test_wp3_gliner_inference_exception_raises_and_marks_partial(caplog):
    """A runtime error inside GLiNER prediction must raise DetectorInferenceError and mark partial=True."""
    secret_sentinel = "SENSITIVE_NAME_998877"

    gliner = GLiNERDetector.__new__(GLiNERDetector)
    gliner.model_name = "stub-model"
    gliner.threshold = 0.5
    gliner.labels_map = {"persona": EntityCategory.PERSON}
    gliner.labels = ["persona"]
    gliner.device = "cpu"
    gliner.inference_timeout_seconds = 5.0
    gliner._model = MagicMock()
    gliner._model.predict_entities.side_effect = RuntimeError(f"boom {secret_sentinel}")
    import concurrent.futures
    import threading
    gliner._admission_slot = threading.Semaphore(1)
    gliner._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    try:
        caplog.set_level(logging.DEBUG)
        blocks = [{"text": f"Correo ana@ejemplo.ec de {secret_sentinel}", "page_or_section": "1"}]

        with pytest.raises(DetectorInferenceError) as exc_info:
            gliner.detect_entities(blocks)
        assert secret_sentinel not in str(exc_info.value)
        assert secret_sentinel not in caplog.text

        comp = CompositePIIDetector(semantic_detector=gliner)
        ents = comp.detect_entities(blocks)
        assert any(e.category == EntityCategory.EMAIL for e in ents)
        assert comp.last_analysis_was_partial is True
        assert comp.last_partial_reason == "failed"
        assert comp.last_execution_status.is_partial is True
        assert comp.last_execution_status.reason == "failed"
    finally:
        gliner.close()


# =====================================================================
# WP-4: Provider-neutral exceptions, execution status & UI/API messaging
# =====================================================================


def test_wp4_provider_neutral_exceptions_and_status(client, monkeypatch):
    assert issubclass(GLiNERBusyError, DetectorBusyError)

    sem = MagicMock()
    sem.is_ready = True
    sem.name = "custom_local_llm"
    sem.detect_entities.side_effect = DetectorBusyError("busy")

    comp = CompositePIIDetector(semantic_detector=sem)
    ents = comp.detect_entities([{"text": "Correo juan@ejemplo.ec", "page_or_section": "1"}])
    assert len(ents) == 1
    assert comp.last_analysis_was_partial is True
    assert comp.last_partial_reason == "busy"
    status = comp.last_execution_status
    assert isinstance(status, DetectionExecutionStatus)
    assert status.is_partial is True
    assert status.reason == "busy"
    assert status.degraded_engines == ["custom_local_llm"]
    assert status.active_engines == ["deterministic"]

    # End-to-end API warning must stay provider-agnostic (no hardcoded '(GLiNER)')
    original = use_cases.detector
    use_cases.detector = comp
    try:
        job_id, h = upload_ok(client)
        analysis = client.post(f"/api/v1/documents/{job_id}/analyze", headers=h).json()
        assert analysis["analysis_partial"] is True
        assert analysis["partial_reason"] == "busy"
        partial_lims = [lim for lim in analysis["limitations"] if lim.startswith("ANÁLISIS PARCIAL")]
        assert len(partial_lims) == 1
        assert "GLiNER" not in partial_lims[0]
    finally:
        use_cases.detector = original


# =====================================================================
# WP-5: Spanish Unicode accents & phrasing fixes
# =====================================================================


def test_wp5_spanish_accents_and_sentence_boundary_in_addresses():
    det = HybridPIIDetector()

    # Accented addresses with unit continuations
    t1 = "Domicilio tributario ubicado en Calle Junín 456 y Córdova, piso 3, oficina 302, correo a@b.ec."
    addrs1 = [e.original_text for e in det.detect_entities([{"text": t1, "page_or_section": "1"}]) if e.category == EntityCategory.ADDRESS]
    assert addrs1 == ["Calle Junín 456 y Córdova, piso 3, oficina 302"]

    t2 = "Domiciliada en la Av. Amazonas N24-150 y Colón, portadora de la cédula 1710034065."
    addrs2 = [e.original_text for e in det.detect_entities([{"text": t2, "page_or_section": "1"}]) if e.category == EntityCategory.ADDRESS]
    assert addrs2 == ["Av. Amazonas N24-150 y Colón"]

    # Must NOT cross sentence boundary into institutional title
    t3 = "Domicilio Calle Bolívar y Sucre S/N, sector Carolina. Atestigua la Directora Nacional de Servicios."
    addrs3 = [e.original_text for e in det.detect_entities([{"text": t3, "page_or_section": "1"}]) if e.category == EntityCategory.ADDRESS]
    assert addrs3 == ["Calle Bolívar y Sucre S/N, sector Carolina"]
    assert all("Directora" not in a for a in addrs3)

    # Narrative street reference without civic number/domicile context must NOT swallow Hospital Básico
    t4 = "La ambulancia circuló por la Av. Simón Bolívar hacia el Hospital Básico."
    ents4 = det.detect_entities([{"text": t4, "page_or_section": "1"}])
    assert ents4 == []


def test_wp5_medical_bank_passport_dob_financial():
    det = HybridPIIDetector()
    text = (
        "Paciente con diagnóstico: neumonía bilateral y tratamiento oncológico. "
        "Diagnóstico confirmado es adenocarcinoma gástrico estadio II. "
        "Nacida el 28/11/1988, Pasaporte Nro. PA1234567. "
        "Cuenta de ahorros 2201938475 y cuenta bancaria 4001239876. "
        "Sueldo básico unificado: $ 1.250,00 y sueldo de $ 2.800,00."
    )
    ents = det.detect_entities([{"text": text, "page_or_section": "1"}])
    by_cat = {}
    for e in ents:
        by_cat.setdefault(e.category, []).append(e.original_text)

    assert any("neumonía bilateral" in m for m in by_cat.get(EntityCategory.MEDICAL_DATA, []))
    assert any("tratamiento oncológico" in m for m in by_cat.get(EntityCategory.MEDICAL_DATA, []))
    assert any("adenocarcinoma gástrico" in m for m in by_cat.get(EntityCategory.MEDICAL_DATA, []))
    assert "28/11/1988" in by_cat.get(EntityCategory.DATE_OF_BIRTH, [])
    assert "PA1234567" in by_cat.get(EntityCategory.PASSPORT, [])
    assert "2201938475" in by_cat.get(EntityCategory.BANK_ACCOUNT, [])
    assert "4001239876" in by_cat.get(EntityCategory.BANK_ACCOUNT, [])
    assert "$ 1.250,00" in by_cat.get(EntityCategory.FINANCIAL_DATA, [])
    assert "$ 2.800,00" in by_cat.get(EntityCategory.FINANCIAL_DATA, [])

    # Negative control: public budget code must NOT match FINANCIAL_DATA
    neg = "El presupuesto asignado corresponde a la partida presupuestaria 530804 del clasificador central."
    assert det.detect_entities([{"text": neg, "page_or_section": "1"}]) == []


# =====================================================================
# WP-6: Hardened USERNAME activation
# =====================================================================


def test_wp6_username_detected_safely_without_prose_false_positives():
    det = HybridPIIDetector()

    pos = "Conexiones asociadas al usuario con alias @dark_operator, username sysaudit_root y usuario: juan_perez."
    users = [e.original_text for e in det.detect_entities([{"text": pos, "page_or_section": "1"}]) if e.category == EntityCategory.USERNAME]
    assert set(users) == {"dark_operator", "sysaudit_root", "juan_perez"}

    # Must NOT flag ordinary Spanish prose or email domains
    neg = "El usuario Juan Pérez con correo juan@test.com solicita revisión del trámite."
    neg_users = [e.original_text for e in det.detect_entities([{"text": neg, "page_or_section": "1"}]) if e.category == EntityCategory.USERNAME]
    assert neg_users == []


# =====================================================================
# WP-7: PHONE disambiguation, '+' prefix, repeated PERSON, z->ces plurals
# =====================================================================


def test_wp7_phone_vs_cedula_bank_and_document_codes():
    det = HybridPIIDetector()

    # Invalid-checksum cédula starting with 09 must remain ECUADOR_CEDULA, not PHONE
    t1 = "Carlos Eduardo Jaramillo Vega, con cédula número 0910034068."
    e1 = det.detect_entities([{"text": t1, "page_or_section": "1"}])
    assert any(e.category == EntityCategory.ECUADOR_CEDULA and e.original_text == "0910034068" for e in e1)
    assert not any(e.category == EntityCategory.PHONE for e in e1)

    # 10-digit bank account that happens to pass Mod-10 must be BANK_ACCOUNT, not ECUADOR_CEDULA or PHONE
    t2 = "El Departamento de Talento Humano registra su cuenta de ahorros 2201938475."
    e2 = det.detect_entities([{"text": t2, "page_or_section": "1"}])
    assert any(e.category == EntityCategory.BANK_ACCOUNT and e.original_text == "2201938475" for e in e2)
    assert not any(e.category in (EntityCategory.ECUADOR_CEDULA, EntityCategory.PHONE) for e in e2)

    # Document / judicial / inventory / barcode codes must NOT be flagged as PHONE
    t3 = (
        "Acción de Protección Nro. 17230-2026. Expediente 17204-2024-01234. "
        "Matrícula Nro. 17-2024-567 y Matrícula Nro. 09876543. "
        "Código 9991234567, lote 0001234567890 y EAN 7861001234567."
    )
    e3 = det.detect_entities([{"text": t3, "page_or_section": "1"}])
    assert [e for e in e3 if e.category == EntityCategory.PHONE] == []

    # International Ecuadorian phone with spaces must preserve leading '+'
    t4 = "Teléfono de contacto: +593 99 876 5432."
    phones4 = [e.original_text for e in det.detect_entities([{"text": t4, "page_or_section": "1"}]) if e.category == EntityCategory.PHONE]
    assert phones4 == ["+593 99 876 5432"]


def test_wp7_repeated_person_in_same_block_is_detected():
    det = HybridPIIDetector()
    text = "El Dr. Carlos Pérez firmó el informe. Más adelante Carlos Pérez declara que no tiene observaciones."
    persons = [e for e in det.detect_entities([{"text": text, "page_or_section": "1"}]) if e.category == EntityCategory.PERSON]
    assert len(persons) == 2
    assert [p.original_text for p in persons] == ["Carlos Pérez", "Carlos Pérez"]
    assert persons[0].start_char < persons[1].start_char


def test_wp7_spanish_z_pluralization():
    assert "jueces" in ADMINISTRATIVE_TOKENS
    assert "juezes" not in ADMINISTRATIVE_TOKENS
    det = HybridPIIDetector()
    persons = [
        e.original_text
        for e in det.detect_entities([{"text": "Los Jueces Constitucionales resolvieron la causa.", "page_or_section": "1"}])
        if e.category == EntityCategory.PERSON
    ]
    assert persons == []


# =====================================================================
# Security: ReDoS resistance on all modified regexes
# =====================================================================


@pytest.mark.parametrize(
    "payload",
    [
        "Av. " + ("Amazonas " * 15_000),
        "diagnóstico: " + ("hipertensión arterial " * 8_000),
        "sueldo " + ("básico " * 20_000) + "$ 1.250,00",
        "usuario: " + ("a" * 100_000),
        "Teléfono: " + ("099-876-5432 " * 5_000),
        "cuenta de ahorros " + ("1" * 100_000),
    ],
)
def test_phase2a_modified_regexes_resist_redos(payload):
    det = HybridPIIDetector()
    started = time.perf_counter()
    det.detect_entities([{"text": payload, "page_or_section": "1"}])
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0, f"ReDoS regression detected: {elapsed:.3f}s"
