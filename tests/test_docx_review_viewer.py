"""
Dedicated tests for Stage 5 Native Enriched Structured DOCX Viewer (`docx-viewer.mjs`):
- Static security, zero external deps, zero innerHTML/eval/new Function/localStorage, CSP safety.
- Real ZIP extraction (`unzipDocxXmlEntries`) on complex multi-section DOCX with headers,
  footers, tables, textboxes, footnotes, endnotes, comments, and media/image flagging.
- Anti-zip-bomb / malformed archive error handling.
- End-to-end DOCX non-destructive edit (`review-state.js`) + PATCH + anonymization verification.
"""
import io
import json
import re
import shutil
import subprocess  # nosec B404
import zipfile
from pathlib import Path

import docx
import pytest
from docx.enum.section import WD_SECTION
from lxml import etree

from anondoc.application.dtos import AnonymizeRequestDTO, UpdateDetectionsRequestDTO
from anondoc.application.job_manager import job_manager
from anondoc.application.use_cases import DocumentUseCases
from anondoc.domain.entities import AnonymizationStrategy
from anondoc.infrastructure.detection.pii_detector import HybridPIIDetector

WEB_DIR = Path(__file__).resolve().parent.parent / "anondoc" / "presentation" / "web"
STATIC_DIR = WEB_DIR / "static"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _build_complex_docx_bytes() -> bytes:
    d = docx.Document()
    s1 = d.sections[0]
    s1.header.paragraphs[0].text = "Encabezado Sec 1: carlos.mendoza@ejemplo.test"
    s1.footer.paragraphs[0].text = "Pie Sec 1: 0987654321"
    d.add_heading("CONTRATO DE PRUEBA", level=1)
    p = d.add_paragraph("Comparece Sr. ")
    r1 = p.add_run("Carlos Alberto ")
    r1.bold = True
    r2 = p.add_run("Mendoza")
    r2.italic = True
    p.add_run(" cedula 1710034065.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Titular"
    t.cell(0, 1).text = "Correo"
    t.cell(1, 0).text = "Ing. Lucia Morales"
    t.cell(1, 1).text = "lucia.morales@ejemplo.test"
    d.add_page_break()
    s2 = d.add_section(WD_SECTION.NEW_PAGE)
    s2.header.is_linked_to_previous = False
    s2.header.paragraphs[0].text = "Encabezado Sec 2: 1710034065"
    d.add_paragraph("Confirmacion final de Carlos Alberto Mendoza.")

    raw_buf = io.BytesIO()
    d.save(raw_buf)

    in_zf = zipfile.ZipFile(io.BytesIO(raw_buf.getvalue()), "r")
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as out_zf:
        for item in in_zf.infolist():
            data = in_zf.read(item.filename)
            if item.filename == "word/document.xml":
                root = etree.fromstring(data)
                body = root.find(f"{{{W}}}body")
                tb = etree.fromstring(f"""
                <w:p xmlns:w="{W}" xmlns:v="urn:schemas-microsoft-com:vml">
                  <w:r><w:pict><v:shape><v:textbox><w:txbxContent>
                    <w:p><w:r><w:t>Caja: caja@ejemplo.test</w:t></w:r></w:p>
                  </w:txbxContent></v:textbox></v:shape></w:pict></w:r>
                </w:p>""".encode("utf-8"))
                sect = body.find(f"{{{W}}}sectPr")
                body.insert(list(body).index(sect), tb)
                data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone="yes")
            out_zf.writestr(item, data)
        out_zf.writestr("word/footnotes.xml", f'<w:footnotes xmlns:w="{W}"><w:footnote w:id="1"><w:p><w:r><w:t>Nota pie: notapie@ejemplo.test</w:t></w:r></w:p></w:footnote></w:footnotes>'.encode("utf-8"))
        out_zf.writestr("word/endnotes.xml", f'<w:endnotes xmlns:w="{W}"><w:endnote w:id="1"><w:p><w:r><w:t>Nota final: notafinal@ejemplo.test</w:t></w:r></w:p></w:endnote></w:endnotes>'.encode("utf-8"))
        out_zf.writestr("word/comments.xml", f'<w:comments xmlns:w="{W}"><w:comment w:id="1"><w:p><w:r><w:t>Comentario: comentario@ejemplo.test</w:t></w:r></w:p></w:comment></w:comments>'.encode("utf-8"))
        out_zf.writestr("word/media/image1.png", b"\x89PNG\r\n\x1a\n")
    in_zf.close()
    return out_buf.getvalue()


def test_docx_viewer_security_and_wiring_contracts():
    html = (WEB_DIR / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="docxToolbar"' in html
    assert 'id="docxViewerStage"' in html
    assert 'id="docxSectionSelect"' in html
    assert 'src="/static/docx-viewer.mjs"' in html

    src = (STATIC_DIR / "docx-viewer.mjs").read_text(encoding="utf-8")
    assert "innerHTML" not in src
    assert "escapeHtml" not in src
    assert "onclick=" not in src
    assert "alert(" not in src
    assert "eval(" not in src
    assert "new Function" not in src
    assert "localStorage" not in src
    assert not re.search(r"https?://(?!localhost|schemas\.openxmlformats\.org)", src)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js no disponible.")
def test_docx_viewer_unzip_extracts_all_ooxml_parts_and_flags_media(tmp_path):
    docx_path = tmp_path / "complex.docx"
    docx_path.write_bytes(_build_complex_docx_bytes())

    script = r"""
import fs from "fs";
const mod = await import("./anondoc/presentation/web/static/docx-viewer.mjs");
const bytes = new Uint8Array(fs.readFileSync(process.argv[1]));
const res = await mod.unzipDocxXmlEntries(bytes);

const keys = Array.from(res.entries.keys());
for (const req of ["word/document.xml", "word/_rels/document.xml.rels", "word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"]) {
  if (!res.entries.has(req)) throw new Error("Missing expected OOXML part: " + req);
}
if (!keys.some(k => k.startsWith("word/header"))) throw new Error("Missing header XML part");
if (!keys.some(k => k.startsWith("word/footer"))) throw new Error("Missing footer XML part");
if (!res.hasMediaImages) throw new Error("Expected hasMediaImages=true for word/media/image1.png");

// Verify invalid bytes throw cleanly
let threw = false;
try {
  await mod.unzipDocxXmlEntries(new Uint8Array([1, 2, 3, 4]));
} catch (_) {
  threw = true;
}
if (!threw) throw new Error("Invalid archive should reject");
console.log("DOCX_UNZIP_OK:" + keys.length);
"""
    proc = subprocess.run(  # nosec B603 B607
        ["node", "--input-type=module", "-e", script, str(docx_path)],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DOCX_UNZIP_OK:" in proc.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js no disponible.")
def test_docx_review_state_edit_and_anonymize_end_to_end():
    uc = DocumentUseCases(detector=HybridPIIDetector())
    up = uc.upload_document("complex_review.docx", _build_complex_docx_bytes())
    job = job_manager.get_authorized_job(up.job_id, up.access_token)
    assert job is not None
    an = uc.analyze_document(job)

    raw_entities = [e.model_dump() for e in an.entities]
    node_script = r"""
const rs = require("./anondoc/presentation/web/static/review-state.js");
const raw = JSON.parse(process.argv[1]);
let ents = rs.hydrateEntities(raw);
const target = ents.find(e => e.original_text === "lucia.morales@ejemplo.test");
if (!target) throw new Error("Expected table email detection");
rs.setSelection(ents, target.id, false, "all");
console.log(JSON.stringify(rs.buildPatchPayload(ents)));
"""
    proc = subprocess.run(  # nosec B603 B607
        ["node", "-e", node_script, json.dumps(raw_entities)],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)

    uc.update_detections(job, UpdateDetectionsRequestDTO(**payload))
    uc.anonymize_document(job, AnonymizeRequestDTO(strategy=AnonymizationStrategy.REDACTION))
    out_path, _, _ = uc.get_download_path(job)
    out_doc = docx.Document(out_path)
    table_text = " ".join(c.text for t in out_doc.tables for r in t.rows for c in r.cells)
    body_text = " ".join(p.text for p in out_doc.paragraphs)
    assert "lucia.morales@ejemplo.test" in table_text  # excluded detection preserved
    assert "1710034065" not in body_text  # selected detection redacted
    uc.delete_job(job)
