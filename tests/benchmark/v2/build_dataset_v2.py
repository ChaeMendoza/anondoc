"""
Builder and integrity validator for AnonDoc Benchmark v2 synthetic dataset (`dataset_v2.jsonl`).

Strictly synthetic data only — ZERO real personal data or real documents.
Covers all Phase 2B evaluation dimensions:
- Compound Spanish names & particles (de, del, de la, de los)
- ALL-CAPS names (with and without signature attribution)
- Public/private institutions inside and outside the deterministic lexicon
- Ecuadorian cédulas (valid Mod-10 & invalid-checksum contextual), RUC, phones, bank accounts
- Personal vs institutional/generic emails (explicitly separated as GT vs ambiguous)
- Spanish accented addresses, civic qualifiers, dates of birth vs document dates
- Clinical/medical and financial/payroll PII vs public budget codes
- Technical identifiers (IPv4, usernames/@handles, vehicle plates)
- Document reference codes & false-positive traps
- Ambiguity between PII and ordinary/eponymous text
- Fragmented OCR-like noisy text
- Multi-block documents including shared `page_or_section` (multi-paragraph DOCX table cells)
- Long multi-page document (5 blocks, >1,000 words)
- Pure negative legal/administrative control
"""
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

from anondoc.domain.validators import PIIValidators
from tests.benchmark.v2.schema import DATASET_SCHEMA_VERSION, validate_documents

# (block_index, category, substring, justification) or (block_index, category, substring, occurrence, justification)
RawEntity = Union[Tuple[int, str, str, str], Tuple[int, str, str, int, str]]
# (block_index, substring, justification) or (block_index, substring, occurrence, justification)
RawSpan = Union[Tuple[int, str, str], Tuple[int, str, int, str]]


def _find_span(text: str, substr: str, occurrence: int = 0) -> Tuple[int, int]:
    idx = -1
    for _ in range(occurrence + 1):
        idx = text.find(substr, idx + 1)
        if idx == -1:
            raise ValueError(f"Subcadena {substr!r} (ocurrencia {occurrence}) no encontrada en bloque.")
    return idx, idx + len(substr)


DOCUMENTS_V2: List[Dict[str, Any]] = [
    # 1. Personas y nombres compuestos con partículas (de, del, de la, de los)
    {
        "id": "v2_01_personas_compuestas_particulas",
        "domain": "notarial",
        "title": "Comparecencia con nombres compuestos y partículas",
        "case_tags": ["person", "particles", "compound_names"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "En diligencia notarial comparecen María de los Ángeles del Castillo Vega y "
                    "José Antonio de la Torre Paredes, acompañados por Luis Alberto del Pozo Carrión. "
                    "Los otorgantes declaran domicilio común para notificaciones futuras."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "María de los Ángeles del Castillo Vega", "Nombre compuesto con partículas 'de los' y 'del'."),
            (0, "PERSON", "José Antonio de la Torre Paredes", "Nombre compuesto con partícula 'de la'."),
            (0, "PERSON", "Luis Alberto del Pozo Carrión", "Nombre compuesto con partícula 'del' sin honorífico."),
        ],
        "raw_preserve": [],
        "raw_ambiguous": [],
    },
    # 2. Nombres en MAYÚSCULAS sostenidas (con y sin disparador de atribución)
    {
        "id": "v2_02_nombres_mayusculas",
        "domain": "administrativo",
        "title": "Resolución con nombres en mayúsculas sostenidas",
        "case_tags": ["person", "uppercase_names", "signatures"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "RESOLUCIÓN ADMINISTRATIVA NRO. 2026-014.\n"
                    "Compareciente principal: SONIA PATRICIA ALMEIDA CRESPO.\n"
                    "Testigo presencial: ROBERTO CARLOS QUINTERO VERA.\n"
                    "Firmado digitalmente por GALITO ANDRÉS JAPÓN NÚÑEZ.\n"
                    "Emitido por la Coordinación General."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "SONIA PATRICIA ALMEIDA CRESPO", "Nombre propio en mayúsculas sostenidas sin honorífico."),
            (0, "PERSON", "ROBERTO CARLOS QUINTERO VERA", "Nombre propio en mayúsculas sostenidas tras etiqueta genérica."),
            (0, "PERSON", "GALITO ANDRÉS JAPÓN NÚÑEZ", "Nombre en mayúsculas tras fórmula de firma digital."),
        ],
        "raw_preserve": [
            (0, "RESOLUCIÓN ADMINISTRATIVA NRO.", "Encabezado documental administrativo."),
            (0, "Firmado digitalmente", "Fórmula estándar de firma electrónica, no dato personal."),
            (0, "Coordinación General", "Dependencia institucional sin persona nombrada."),
        ],
        "raw_ambiguous": [],
    },
    # 3. Instituciones y organizaciones (dentro y fuera del lexicón determinista)
    {
        "id": "v2_03_instituciones_y_organizaciones",
        "domain": "institucional",
        "title": "Convenio interinstitucional con organismos públicos y empresas",
        "case_tags": ["institutions", "organizations", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "El Hospital Básico de Pelileo, el Instituto Ecuatoriano de Seguridad Social y la "
                    "Empresa Eléctrica Quito suscriben cooperación operativa junto con la Cruz Roja Ecuatoriana, "
                    "la Corporación Nacional de Electricidad y el Servicio Integrado de Seguridad ECU 911. "
                    "Actúa como delegada técnica la Ing. Verónica Paola Cevallos Zambrano, cédula 1717028755."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Verónica Paola Cevallos Zambrano", "Persona natural delegada con tratamiento profesional."),
            (0, "ECUADOR_CEDULA", "1717028755", "Cédula ecuatoriana válida (Mod-10)."),
        ],
        "raw_preserve": [
            (0, "Hospital Básico", "Establecimiento de salud genérico, no PII."),
            (0, "Instituto Ecuatoriano de Seguridad Social", "Institución pública de seguridad social."),
            (0, "Empresa Eléctrica Quito", "Empresa pública fuera del lexicón base."),
            (0, "Cruz Roja Ecuatoriana", "Organización humanitaria, no persona natural."),
            (0, "Corporación Nacional de Electricidad", "Entidad pública de energía."),
            (0, "ECU 911", "Nombre de servicio de emergencias; trampa de placa vehicular."),
        ],
        "raw_ambiguous": [],
    },
    # 4. Cédulas, RUC, teléfonos y cuentas bancarias (incluyendo colisiones numéricas)
    {
        "id": "v2_04_identificadores_ecuador_colisiones",
        "domain": "financiero",
        "title": "Registro de identificación y cuentas con colisiones numéricas",
        "case_tags": ["identifiers", "ecuador_id", "phone", "bank_account", "collisions"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "Titular: Fernando Xavier Loor Mendieta, cédula 1111392252, RUC 1710034065001.\n"
                    "Representante legal secundario con cédula número 0910034068 (registro antiguo).\n"
                    "Acreditar en cuenta de ahorros 2201938475 o cuenta bancaria 4001239876 y cta. corriente 3456789012.\n"
                    "Teléfonos de contacto: +593 99 876 5432, celular 0987654321 y fijo 022456789."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Fernando Xavier Loor Mendieta", "Titular persona natural."),
            (0, "ECUADOR_CEDULA", "1111392252", "Cédula ecuatoriana válida Mod-10."),
            (0, "ECUADOR_RUC", "1710034065001", "RUC persona natural válido."),
            (0, "ECUADOR_CEDULA", "0910034068", "Cédula con dígito verificador anómalo pero contexto explícito de cédula; no debe robarlo PHONE."),
            (0, "BANK_ACCOUNT", "2201938475", "Cuenta bancaria de 10 dígitos que casualmente pasa Mod-10; contexto bancario prevalece."),
            (0, "BANK_ACCOUNT", "4001239876", "Cuenta bancaria precedida por 'cuenta bancaria'."),
            (0, "BANK_ACCOUNT", "3456789012", "Cuenta corriente bancaria con abreviatura 'cta.'."),
            (0, "PHONE", "+593 99 876 5432", "Teléfono móvil internacional con espacios y prefijo '+'."),
            (0, "PHONE", "0987654321", "Teléfono móvil ecuatoriano nacional."),
            (0, "PHONE", "022456789", "Teléfono fijo ecuatoriano."),
        ],
        "raw_preserve": [],
        "raw_ambiguous": [],
    },
    # 5. Correos personales vs institucionales/genéricos
    {
        "id": "v2_05_correos_personales_e_institucionales",
        "domain": "administrativo",
        "title": "Notificación con correos personales e institucionales",
        "case_tags": ["email", "ambiguity", "institutions"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "Se notifica a Patricia Alexandra Morales Dávila al correo personal patricia.morales@ejemplo.ec "
                    "y a su abogado al correo j.castro88@correo-ficticio.org. "
                    "Las respuestas institucionales deben remitirse a notificaciones@entidad-ficticia.gob.ec "
                    "o mesa.ayuda@hospital-ficticio.gob.ec del Instituto de Seguridad Social."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Patricia Alexandra Morales Dávila", "Destinataria persona natural."),
            (0, "EMAIL", "patricia.morales@ejemplo.ec", "Correo electrónico personal directo."),
            (0, "EMAIL", "j.castro88@correo-ficticio.org", "Correo electrónico personal del apoderado."),
        ],
        "raw_preserve": [
            (0, "Instituto de Seguridad Social", "Organismo público de seguridad social."),
        ],
        "raw_ambiguous": [
            (0, "notificaciones@entidad-ficticia.gob.ec", "Buzón institucional genérico; política de anonimización depende del contexto."),
            (0, "mesa.ayuda@hospital-ficticio.gob.ec", "Correo de mesa de ayuda institucional sin persona natural."),
        ],
    },
    # 6. Direcciones con tildes/ñ y fechas (nacimiento vs emisión)
    {
        "id": "v2_06_direcciones_y_fechas",
        "domain": "tributario",
        "title": "Notificación domiciliaria con tildes y fechas mixtas",
        "case_tags": ["address", "dates", "accents", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "Quito, 15 de marzo de 2026. Se notifica a Esteban Andrés Guerrero Vinueza, "
                    "nacido el 05/03/1974, con domicilio en Calle Junín 456 y Córdova, piso 3, oficina 302. "
                    "Su garante, Diana Lucía Vera Caicedo, nacida el 14/09/1987, reside en "
                    "Urbanización Los Álamos Mz. C villa 9 y Av. Naciones Unidas. "
                    "Certifica la Directora Nacional de Servicios."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Esteban Andrés Guerrero Vinueza", "Contribuyente persona natural."),
            (0, "DATE_OF_BIRTH", "05/03/1974", "Fecha de nacimiento explícita (masculino)."),
            (0, "ADDRESS", "Calle Junín 456 y Córdova, piso 3, oficina 302", "Dirección con tildes y continuación de piso/oficina."),
            (0, "PERSON", "Diana Lucía Vera Caicedo", "Garante persona natural."),
            (0, "DATE_OF_BIRTH", "14/09/1987", "Fecha de nacimiento explícita (femenino 'nacida el')."),
            (0, "ADDRESS", "Urbanización Los Álamos Mz. C villa 9 y Av. Naciones Unidas", "Dirección residencial con abreviaturas 'Mz.' y 'Av.'."),
        ],
        "raw_preserve": [
            (0, "15 de marzo de 2026", "Fecha de emisión documental, no fecha de nacimiento."),
            (0, "Directora Nacional de Servicios", "Cargo institucional no asociado a nombre propio."),
        ],
        "raw_ambiguous": [],
    },
    # 7. Salud / clínica con tildes y condiciones médicas
    {
        "id": "v2_07_salud_clinica_acentuada",
        "domain": "salud",
        "title": "Resumen clínico hospitalario con diagnósticos acentuados",
        "case_tags": ["medical", "accents", "institutions"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "HOSPITAL GENERAL DOCENTE - UNIDAD DE CUIDADOS INTENSIVOS.\n"
                    "El paciente Iván Eduardo Cárdenas Bravo, cédula 1138156086, ingresa con "
                    "diagnóstico: neumonía bilateral e hipertensión arterial refractaria. "
                    "También mantiene antecedente de tratamiento oncológico previo. "
                    "Atiende la Dra. Lorena Patricia Carrión Vintimilla; emergencia: 072834567. "
                    "Cobertura cubierta por la Seguridad Social."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Iván Eduardo Cárdenas Bravo", "Paciente identificado."),
            (0, "ECUADOR_CEDULA", "1138156086", "Cédula ecuatoriana válida."),
            (0, "MEDICAL_DATA", "diagnóstico: neumonía bilateral e hipertensión arterial refractaria", "Diagnóstico clínico sensible con acentos."),
            (0, "MEDICAL_DATA", "tratamiento oncológico", "Antecedente clínico sensible."),
            (0, "PERSON", "Lorena Patricia Carrión Vintimilla", "Médica tratante."),
            (0, "PHONE", "072834567", "Teléfono fijo de emergencia."),
        ],
        "raw_preserve": [
            (0, "UNIDAD DE CUIDADOS INTENSIVOS", "Servicio hospitalario genérico."),
            (0, "Seguridad Social", "Expresión institucional protegida."),
        ],
        "raw_ambiguous": [],
    },
    # 8. Nómina, tarjetas y datos financieros vs partida presupuestaria
    {
        "id": "v2_08_nomina_tarjetas_financiero",
        "domain": "laboral",
        "title": "Rol de pagos y tarjeta corporativa frente a presupuesto público",
        "case_tags": ["financial", "credit_card", "bank_account", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "El Departamento de Talento Humano registra a Cristian Rolando Yánez Lara, cédula 1354820415, "
                    "con sueldo básico unificado: $ 1.480,00 y salario de $ 2.350,00 por subrogación. "
                    "Tarjeta de pago asignada: 4532015112830341. "
                    "El gasto institucional se imputa a la partida presupuestaria 530804 de la Dirección Financiera."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Cristian Rolando Yánez Lara", "Trabajador identificado."),
            (0, "ECUADOR_CEDULA", "1354820415", "Cédula ecuatoriana válida."),
            (0, "FINANCIAL_DATA", "$ 1.480,00", "Remuneración personal explícita."),
            (0, "FINANCIAL_DATA", "$ 2.350,00", "Salario personal por subrogación."),
            (0, "CREDIT_CARD", "4532015112830341", "Tarjeta Visa 16 dígitos válida según Luhn."),
        ],
        "raw_preserve": [
            (0, "Departamento de Talento Humano", "Área administrativa interna."),
            (0, "partida presupuestaria 530804", "Código presupuestario estatal, no dato financiero personal."),
            (0, "Dirección Financiera", "Dependencia administrativa."),
        ],
        "raw_ambiguous": [],
    },
    # 9. Tecnología: usuarios, alias, IP y placas
    {
        "id": "v2_09_tecnologia_usuarios_ip_placa",
        "domain": "tecnologia",
        "title": "Informe de incidentes informáticos y logística",
        "case_tags": ["username", "ip_address", "vehicle_plate", "ambiguity"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "El usuario solicita revisión del acceso desde la IP 10.24.18.92 hacia 192.168.55.14. "
                    "Los registros muestran username: ops_audit99, alias @net_guardian y usuario: carlos_dev. "
                    "El perito Ing. Álvaro Paul Montalvo Suárez se trasladó en vehículo placa PBA-4521."
                ),
            }
        ],
        "raw_entities": [
            (0, "IP_ADDRESS", "10.24.18.92", "Dirección IPv4 origen."),
            (0, "IP_ADDRESS", "192.168.55.14", "Dirección IPv4 destino."),
            (0, "USERNAME", "ops_audit99", "Nombre de usuario técnico con disparador 'username:'."),
            (0, "USERNAME", "net_guardian", "Alias técnico con prefijo '@'."),
            (0, "USERNAME", "carlos_dev", "Identificador de usuario tras 'usuario:'."),
            (0, "PERSON", "Álvaro Paul Montalvo Suárez", "Perito informático."),
            (0, "VEHICLE_PLATE", "PBA-4521", "Placa vehicular ecuatoriana con contexto."),
        ],
        "raw_preserve": [
            (0, "El usuario solicita", "Prosa ordinaria en español; 'solicita' no es un username."),
        ],
        "raw_ambiguous": [],
    },
    # 10. Falsos positivos en referencias documentales y códigos
    {
        "id": "v2_10_referencias_documentales_codigos",
        "domain": "administrativo",
        "title": "Expediente cargado de códigos administrativos y matrículas",
        "case_tags": ["doc_codes", "false_positives", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "Oficio Nro. MSP-DNE-2026-0456-O y Memorando Nro. IESS-DG-2026-0789-M.\n"
                    "Acción de Protección Nro. 17230-2026 | Expediente 17204-2025-01234 | Licencia LMU-2026-8971.\n"
                    "Matrícula Nro. 17-2024-567 y Matrícula Nro. 09876543. Código EAN 7861001234567.\n"
                    "Notificado a Segundo Armando Vera Intriago, cédula 1743602037."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Segundo Armando Vera Intriago", "Persona notificada."),
            (0, "ECUADOR_CEDULA", "1743602037", "Cédula ecuatoriana válida."),
        ],
        "raw_preserve": [
            (0, "MSP-DNE-2026-0456-O", "Código de oficio administrativo; no placa ni teléfono."),
            (0, "IESS-DG-2026-0789-M", "Código de memorando institucional."),
            (0, "17230-2026", "Número de causa judicial; trampa de teléfono."),
            (0, "17204-2025-01234", "Número de expediente judicial; trampa de teléfono."),
            (0, "LMU-2026-8971", "Código de licencia urbanística; trampa de placa."),
            (0, "Matrícula Nro.", "Etiqueta documental protegida."),
            (0, "7861001234567", "Código de barras EAN; trampa de teléfono."),
        ],
        "raw_ambiguous": [
            (0, "17-2024-567", "Número de matrícula profesional: puede ser identificador indirecto según política."),
            (0, "09876543", "Número de matrícula sin contexto telefónico; ambiguo entre matrícula y número personal."),
        ],
    },
    # 11. Ambigüedad entre entidades PII y texto ordinario / epónimos
    {
        "id": "v2_11_ambiguedad_eponimos_y_texto_ordinario",
        "domain": "salud",
        "title": "Epónimos institucionales/viales frente a persona homónima",
        "case_tags": ["ambiguity", "eponyms", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "El Hospital Pablo Arévalo Sotomayor y la Unidad Educativa Eugenio Espejo firmaron el acuerdo. "
                    "La ambulancia circuló por la Av. Simón Bolívar hacia el Hospital Básico. "
                    "El paciente Pablo Arévalo Sotomayor, cédula 1108136324, es el titular de la cédula y el solicitante. "
                    "El paciente refiere dolor leve y su cónyuge acompaña el trámite."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Pablo Arévalo Sotomayor", 1, "Segunda mención corresponde al paciente real, no al hospital."),
            (0, "ECUADOR_CEDULA", "1108136324", "Cédula ecuatoriana válida."),
        ],
        "raw_preserve": [
            (0, "Hospital Pablo Arévalo Sotomayor", "Nombre propio de institución de salud (epónimo)."),
            (0, "Unidad Educativa Eugenio Espejo", "Nombre propio de institución educativa (epónimo)."),
            (0, "Av. Simón Bolívar", "Referencia vial narrativa sin numeración ni domicilio personal."),
            (0, "Hospital Básico", "Denominación hospitalaria genérica."),
            (0, "titular de la cédula", "Rol documental sin nombre propio."),
            (0, "cónyuge", "Sustantivo de parentesco sin identidad."),
        ],
        "raw_ambiguous": [],
    },
    # 12. Ruido OCR y texto fragmentado (multibloque)
    {
        "id": "v2_12_ruido_ocr_fragmentado",
        "domain": "ocr_simulado",
        "title": "Documento con ruido OCR y saltos de línea fragmentados",
        "case_tags": ["ocr_noise", "fragmented", "multi_block"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "CERTIFICADO DE ATENCION\n"
                    "Paciente: Rosa Elena Cabezas Mora\n"
                    "Cedula: 1823905896\n"
                    "Telf.: 099 123 4567\n"
                    "Correo: rosa.cabezas@ejemplo.ec"
                ),
            },
            {
                "page_or_section": "2",
                "text": (
                    "Domicilio registrado:\n"
                    "Calle Los Cedros N45-12 y Av. Mariana de Jesus\n"
                    "Responsable: Dr. Marco Antonio Velastegui Ruiz\n"
                    "Firmado Digitalmente\n"
                    "Hospital Basico"
                ),
            },
        ],
        "raw_entities": [
            (0, "PERSON", "Rosa Elena Cabezas Mora", "Nombre extraído de bloque OCR sin tildes."),
            (0, "ECUADOR_CEDULA", "1823905896", "Cédula válida bajo etiqueta OCR 'Cedula' sin tilde."),
            (0, "PHONE", "099 123 4567", "Teléfono fragmentado con espacios típicos de OCR."),
            (0, "EMAIL", "rosa.cabezas@ejemplo.ec", "Correo electrónico limpio en salida OCR."),
            (1, "ADDRESS", "Calle Los Cedros N45-12 y Av. Mariana de Jesus", "Dirección sin tildes tras salto de línea OCR."),
            (1, "PERSON", "Marco Antonio Velastegui Ruiz", "Profesional firmante en página 2 OCR."),
        ],
        "raw_preserve": [
            (1, "Firmado Digitalmente", "Sello de firma electrónica reconocido por OCR."),
            (1, "Hospital Basico", "Expresión hospitalaria sin tilde proveniente de OCR."),
        ],
        "raw_ambiguous": [],
    },
    # 13. Ruido OCR judicial con sellos constitucionales
    {
        "id": "v2_13_ocr_escaneo_judicial",
        "domain": "juridico",
        "title": "Extracto judicial escaneado con ruido tipográfico",
        "case_tags": ["ocr_noise", "legal", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "CORTE CONSTITUCIONAL DEL ECUADOR\n"
                    "Ley Organica de Garantias Jurisdiccionales y Control Constitucional\n"
                    "Accionante: Gabriela Alejandra Moncayo Ruiz\n"
                    "C.I. 0948878327 - Pasaporte Nro. EC987654\n"
                    "Policia Nacional del Ecuador - Proteccion Nro. 0045-2026"
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Gabriela Alejandra Moncayo Ruiz", "Accionante en acta judicial escaneada."),
            (0, "ECUADOR_CEDULA", "0948878327", "Cédula válida precedida de 'C.I.'."),
            (0, "PASSPORT", "EC987654", "Pasaporte tras 'Pasaporte Nro.'."),
        ],
        "raw_preserve": [
            (0, "CORTE CONSTITUCIONAL DEL ECUADOR", "Órgano judicial."),
            (0, "Garantias Jurisdiccionales", "Expresión normativa sin tildes."),
            (0, "Control Constitucional", "Expresión jurídica protegida."),
            (0, "Policia Nacional", "Institución pública sin tildes."),
            (0, "Proteccion Nro.", "Etiqueta documental sin tilde."),
        ],
        "raw_ambiguous": [],
    },
    # 14. Bloques múltiples con mismo page_or_section (celdas DOCX multipárrafo — prueba directa WP-2)
    {
        "id": "v2_14_multibloque_celda_docx",
        "domain": "laboral",
        "title": "Documento multibloque simulando tabla DOCX con párrafos repetidos en misma celda",
        "case_tags": ["multi_block", "docx_table_cell", "offsets"],
        "blocks": [
            {"page_or_section": "Encabezado Sección 1", "text": "MINISTERIO DE EDUCACIÓN - COORDINACIÓN ZONAL 9"},
            {"page_or_section": "Párrafo 1", "text": "Acta de vinculación del personal técnico."},
            {"page_or_section": "Tabla 1 (Fila 2, Col 1)", "text": "Dr. Carlos Mendoza Salazar"},
            {"page_or_section": "Tabla 1 (Fila 2, Col 1)", "text": "1710034065"},
            {"page_or_section": "Tabla 1 (Fila 2, Col 2)", "text": "carlos.mendoza@ejemplo-educacion.ec"},
            {"page_or_section": "Pie de Página Sección 1", "text": "Documento firmado electrónicamente."},
        ],
        "raw_entities": [
            (2, "PERSON", "Carlos Mendoza Salazar", "Párrafo 1 dentro de celda Tabla 1 (Fila 2, Col 1) en offset inicial."),
            (3, "ECUADOR_CEDULA", "1710034065", "Párrafo 2 dentro de la MISMA celda en offset 0..10 (no debe colisionar con bloque 2)."),
            (4, "EMAIL", "carlos.mendoza@ejemplo-educacion.ec", "Correo personal en celda adyacente."),
        ],
        "raw_preserve": [
            (0, "COORDINACIÓN ZONAL", "Encabezado institucional."),
            (5, "Documento firmado electrónicamente", "Pie documental estándar."),
        ],
        "raw_ambiguous": [],
    },
    # 15. Documento extenso multipágina (5 bloques, >1,000 palabras)
    {
        "id": "v2_15_documento_extenso_multipagina",
        "domain": "contratacion_publica",
        "title": "Expediente contractual extenso de 5 páginas con controles negativos intercalados",
        "case_tags": ["long_document", "multi_block", "legal", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "CONTRATO ADMINISTRATIVO DE PRESTACIÓN DE SERVICIOS TÉCNICOS ESPECIALIZADOS.\n"
                    "En la ciudad capital, el día 20 de abril de 2026, comparecen a la celebración del presente "
                    "instrumento jurídico: por una parte, la Dirección Administrativa y la Coordinación General "
                    "de la entidad contratante, representada legalmente por la Dra. Gloria Esperanza Quishpe Tipán, "
                    "portadora de la cédula de ciudadanía 1734509258, con correo electrónico institucional personal "
                    "gloria.quishpe@entidad-ejemplo.ec; y por otra parte, en calidad de contratista, el ciudadano "
                    "Marcos Vinicio Aguirre Toapanta, portador de la cédula 1309211975 y RUC 1710034065001, "
                    "domiciliado en Avenida Los Shyris N34-56 y Calle Suecia, teléfono celular 0998765432. "
                    "Las partes declaran hallarse legalmente capacitadas para contratar y obligarse conforme a las "
                    "disposiciones vigentes de la Ley Orgánica del Sistema Nacional de Contratación Pública, su "
                    "Reglamento General y las resoluciones emitidas por la entidad rectora correspondiente. "
                    "El presente instrumento tiene por objeto establecer los términos técnicos, administrativos, "
                    "financieros y de confidencialidad que regirán la ejecución de los entregables previstos en los "
                    "pliegos del procedimiento de contratación institucional."
                ),
            },
            {
                "page_or_section": "2",
                "text": (
                    "CLÁUSULA SEGUNDA: ANTECEDENTES NORMATIVOS Y MARCO LEGAL APLICABLE.\n"
                    "De conformidad con lo establecido en la Constitución de la República del Ecuador, el Código "
                    "Orgánico Administrativo y la Ley Orgánica de Garantías Jurisdiccionales y Control Constitucional, "
                    "los procedimientos de contratación pública deben observar los principios de legalidad, trato justo, "
                    "igualdad, calidad, vigencia tecnológica, oportunidad, concurrencia, transparencia, publicidad y "
                    "participación nacional. La Comisión Técnica, el Departamento Jurídico y la Dirección Financiera "
                    "revisaron los informes de necesidad, los términos de referencia y el estudio de mercado, "
                    "verificando la existencia de disponibilidad presupuestaria en la partida presupuestaria 530601 "
                    "del clasificador central de gastos. Asimismo, la Contraloría General del Estado y la "
                    "Procuraduría General del Estado ejercen sus competencias constitucionales de control y "
                    "asesoramiento conforme a la normativa vigente, sin que en esta sección figure dato personal "
                    "identificable alguno. Los documentos preparatorios, actas de preguntas y respuestas, informes "
                    "de calificación y resoluciones de adjudicación forman parte integrante del expediente "
                    "administrativo archivado en el Sistema de Gestión Documental bajo el código interno "
                    "Oficio Nro. ENT-DA-2026-0199-O y Memorando Nro. ENT-DJ-2026-0412-M."
                ),
            },
            {
                "page_or_section": "3",
                "text": (
                    "CLÁUSULA TERCERA: OBLIGACIONES, FORMA DE PAGO Y CONFIDENCIALIDAD.\n"
                    "El valor total pactado por la ejecución íntegra de los servicios técnicos se fija en "
                    "honorarios de $ 4.850,00, monto que será cancelado contra entrega recepción definitiva "
                    "mediante transferencia bancaria a la cuenta de ahorros 1029384756 registrada por el contratista. "
                    "Para efectos de soporte técnico remoto, el contratista recibirá el identificador temporal "
                    "username: soporte_ext26 con acceso auditado desde la dirección IP 172.16.40.18. "
                    "En caso de requerirse movilización de equipos en sitio, se autoriza el ingreso del vehículo "
                    "placa PCH-7654 previamente registrado ante la Jefatura de Seguridad Física. "
                    "El contratista se compromete a mantener estricta reserva sobre toda documentación confidencial, "
                    "información personal, registros médicos, datos financieros o expedientes ciudadanos que conozca "
                    "con ocasión de la prestación del servicio, obligándose a devolver o destruir de forma segura "
                    "cualquier copia temporal al concluir el plazo contractual establecido."
                ),
            },
            {
                "page_or_section": "4",
                "text": (
                    "CLÁUSULA CUARTA: MULTAS, GARANTÍAS, TERMINACIÓN Y SOLUCIÓN DE CONTROVERSIAS.\n"
                    "Por cada día de retraso injustificado en la entrega de los informes parciales o finales, la "
                    "entidad contratante aplicará la multa diaria prevista en la normativa general de contratación "
                    "pública, salvo caso fortuito o fuerza mayor debidamente comprobado y notificado oportunamente "
                    "a la administración del contrato. El contrato podrá terminar por cumplimiento de las "
                    "obligaciones contractuales, por mutuo acuerdo de las partes, por sentencia o laudo ejecutoriado "
                    "o por declaración unilateral y anticipada conforme a las causales legales. Si se suscitaren "
                    "divergencias o controversias en la interpretación o ejecución del presente contrato, las partes "
                    "procurarán resolverlas de manera directa y amistosa; de persistir el desacuerdo, podrán acudir "
                    "a los centros de mediación acreditados o a los Tribunales Distritales de lo Contencioso "
                    "Administrativo competentes, de acuerdo con la legislación procesal vigente. Ninguna estipulación "
                    "de esta cláusula incorpora nombres de personas naturales ni identificadores personales directos."
                ),
            },
            {
                "page_or_section": "5",
                "text": (
                    "CLÁUSULA QUINTA: ADMINISTRACIÓN, NOTIFICACIONES Y SUSCRIPCIÓN.\n"
                    "Se designa como administrador del contrato al Ing. Hugo Armando Salazar Ponce, cédula 1010577920, "
                    "con domicilio laboral en Pasaje Los Pinos 123, sector La Floresta, y correo electrónico "
                    "hugo.salazar@entidad-ejemplo.ec. Para constancia de lo actuado, las partes suscriben el presente "
                    "instrumento en unidad de acto mediante firma electrónica certificada.\n"
                    "Firmado digitalmente por Elena Cristina Burbano Mejía\n"
                    "Revisado por Mateo Sebastián Reinoso Cueva\n"
                    "Aprobado por Silvana Mercedes Ochoa Barrera\n"
                    "Departamento Jurídico - Dirección Administrativa"
                ),
            },
        ],
        "raw_entities": [
            (0, "PERSON", "Gloria Esperanza Quishpe Tipán", "Representante legal en página 1."),
            (0, "ECUADOR_CEDULA", "1734509258", "Cédula válida página 1."),
            (0, "EMAIL", "gloria.quishpe@entidad-ejemplo.ec", "Correo personal página 1."),
            (0, "PERSON", "Marcos Vinicio Aguirre Toapanta", "Contratista página 1."),
            (0, "ECUADOR_CEDULA", "1309211975", "Cédula válida contratista página 1."),
            (0, "ECUADOR_RUC", "1710034065001", "RUC persona natural página 1."),
            (0, "ADDRESS", "Avenida Los Shyris N34-56 y Calle Suecia", "Domicilio contratista página 1."),
            (0, "PHONE", "0998765432", "Teléfono móvil página 1."),
            (2, "FINANCIAL_DATA", "$ 4.850,00", "Honorarios contractuales página 3."),
            (2, "BANK_ACCOUNT", "1029384756", "Cuenta de ahorros página 3."),
            (2, "USERNAME", "soporte_ext26", "Usuario técnico página 3."),
            (2, "IP_ADDRESS", "172.16.40.18", "IP asignada página 3."),
            (2, "VEHICLE_PLATE", "PCH-7654", "Placa vehicular página 3."),
            (4, "PERSON", "Hugo Armando Salazar Ponce", "Administrador del contrato página 5."),
            (4, "ECUADOR_CEDULA", "1010577920", "Cédula administrador página 5."),
            (4, "ADDRESS", "Pasaje Los Pinos 123, sector La Floresta", "Domicilio página 5."),
            (4, "EMAIL", "hugo.salazar@entidad-ejemplo.ec", "Correo administrador página 5."),
            (4, "PERSON", "Elena Cristina Burbano Mejía", "Firmante digital página 5."),
            (4, "PERSON", "Mateo Sebastián Reinoso Cueva", "Revisor página 5."),
            (4, "PERSON", "Silvana Mercedes Ochoa Barrera", "Aprobadora página 5."),
        ],
        "raw_preserve": [
            (0, "Dirección Administrativa", "Dependencia institucional página 1."),
            (0, "Coordinación General", "Dependencia institucional página 1."),
            (1, "Garantías Jurisdiccionales", "Expresión normativa página 2."),
            (1, "Control Constitucional", "Expresión normativa página 2."),
            (1, "Departamento Jurídico", "Dependencia institucional página 2."),
            (1, "partida presupuestaria 530601", "Partida presupuestaria pública página 2."),
            (1, "ENT-DA-2026-0199-O", "Código de oficio página 2."),
            (4, "Firmado digitalmente", "Fórmula de firma electrónica página 5."),
            (4, "Departamento Jurídico", "Pie institucional página 5."),
        ],
        "raw_ambiguous": [],
    },
    # 16. Control negativo puro jurídico/administrativo (0 entidades PII)
    {
        "id": "v2_16_control_negativo_puro",
        "domain": "control_negativo",
        "title": "Texto normativo e institucional sin datos personales",
        "case_tags": ["negative_control", "legal", "institutions", "preserve"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "La Asamblea Nacional de la República del Ecuador, conforme a la Constitución Art. 88 y la "
                    "Ley Orgánica de Garantías Jurisdiccionales y Control Constitucional, coordina con la "
                    "Corte Constitucional y Los Jueces Constitucionales la aplicación normativa. "
                    "El Ministerio de Salud Pública, el Hospital Básico, la Seguridad Social y la Policía Nacional "
                    "emitieron la Resolución Administrativa Nro. 045-2026 y la Matrícula Nro. institucional. "
                    "Firmado Digitalmente. Referencia de inventario código 9991234567 y lote técnico 0001234567890."
                ),
            }
        ],
        "raw_entities": [],
        "raw_preserve": [
            (0, "Asamblea Nacional", "Órgano legislativo."),
            (0, "Constitución Art.", "Cita constitucional."),
            (0, "Garantías Jurisdiccionales", "Expresión normativa."),
            (0, "Control Constitucional", "Expresión normativa."),
            (0, "Corte Constitucional", "Órgano judicial."),
            (0, "Los Jueces Constitucionales", "Plural morfológico z->ces institucional."),
            (0, "Hospital Básico", "Establecimiento genérico."),
            (0, "Seguridad Social", "Expresión institucional."),
            (0, "Policía Nacional", "Institución pública."),
            (0, "Matrícula Nro.", "Etiqueta documental."),
            (0, "Firmado Digitalmente", "Fórmula de firma."),
            (0, "9991234567", "Código de inventario, no teléfono."),
        ],
        "raw_ambiguous": [],
    },
    # 17. Firmas múltiples y nombre repetido dentro del mismo bloque (prueba directa WP-7)
    {
        "id": "v2_17_firmas_y_repeticiones_mismo_bloque",
        "domain": "documental",
        "title": "Múltiples fórmulas de atribución y repetición de nombre en mismo bloque",
        "case_tags": ["signatures", "repeated_person", "person"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "El Dr. Carlos Pérez Andrade presentó el informe inicial. "
                    "En el segundo punto del acta, Carlos Pérez Andrade ratifica su conformidad sin observaciones. "
                    "Elaborado por Ana Lucía Paredes Guerrero. "
                    "Aprobado por Wilson Patricio Heredia Escobar. "
                    "Responsable: Mónica Alexandra Tapia Reyes."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Carlos Pérez Andrade", 0, "Primera aparición precedida por tratamiento 'Dr.'."),
            (0, "PERSON", "Carlos Pérez Andrade", 1, "Segunda aparición independiente del mismo nombre en el mismo bloque."),
            (0, "PERSON", "Ana Lucía Paredes Guerrero", "Autora tras fórmula 'Elaborado por'."),
            (0, "PERSON", "Wilson Patricio Heredia Escobar", "Aprobador tras fórmula 'Aprobado por'."),
            (0, "PERSON", "Mónica Alexandra Tapia Reyes", "Responsable tras etiqueta 'Responsable:'."),
        ],
        "raw_preserve": [],
        "raw_ambiguous": [],
    },
    # 18. Pasaportes, fechas de nacimiento, placas y valor FOB
    {
        "id": "v2_18_pasaportes_movilidad_comercio",
        "domain": "comercial",
        "title": "Declaración de movilidad y comercio exterior",
        "case_tags": ["passport", "dates", "vehicle_plate", "financial", "address"],
        "blocks": [
            {
                "page_or_section": "1",
                "text": (
                    "Consignatario: Boris Alejandro Vaca Samaniego, Pasaporte Nro. PA7654321, nacido el 11/04/1991.\n"
                    "Co-titular: Clara Inés Bustamante Aguirre, nro. pasaporte B8765432, nacida el 30/10/1984.\n"
                    "Dirección de entrega en Manzana 4 Villa 8 y Calle Las Acacias. "
                    "Transporte autorizado con placa PBC-7890. Valor FOB declarado: $ 3.150,00."
                ),
            }
        ],
        "raw_entities": [
            (0, "PERSON", "Boris Alejandro Vaca Samaniego", "Consignatario principal."),
            (0, "PASSPORT", "PA7654321", "Pasaporte con formato 'Pasaporte Nro.'."),
            (0, "DATE_OF_BIRTH", "11/04/1991", "Fecha de nacimiento (masculino)."),
            (0, "PERSON", "Clara Inés Bustamante Aguirre", "Co-titular."),
            (0, "PASSPORT", "B8765432", "Pasaporte con formato 'nro. pasaporte'."),
            (0, "DATE_OF_BIRTH", "30/10/1984", "Fecha de nacimiento (femenino)."),
            (0, "ADDRESS", "Manzana 4 Villa 8 y Calle Las Acacias", "Dirección de entrega."),
            (0, "VEHICLE_PLATE", "PBC-7890", "Placa vehicular con contexto."),
            (0, "FINANCIAL_DATA", "$ 3.150,00", "Monto FOB declarado."),
        ],
        "raw_preserve": [],
        "raw_ambiguous": [],
    },
]


def _build_entities(doc_id: str, blocks: List[Dict[str, Any]], raw_entities: List[RawEntity]) -> List[Dict[str, Any]]:
    resolved = []
    for item in raw_entities:
        if len(item) == 4:
            b_idx, cat, substr, justification = item
            occ = 0
        else:
            b_idx, cat, substr, occ, justification = item
        blk = blocks[b_idx]
        start, end = _find_span(blk["text"], substr, occ)
        # Algorithmic sanity checks for synthetic test identifiers (except intentional invalid-checksum case)
        if cat == "ECUADOR_CEDULA" and "anómalo" not in justification.lower():
            ok, reason = PIIValidators.validate_ecuador_cedula(substr)
            if not ok:
                raise ValueError(f"{doc_id}: cédula sintética inválida {substr!r} ({reason})")
        if cat == "ECUADOR_RUC":
            ok, reason = PIIValidators.validate_ecuador_ruc(substr)
            if not ok:
                raise ValueError(f"{doc_id}: RUC sintético inválido {substr!r} ({reason})")
        if cat == "CREDIT_CARD":
            ok, reason = PIIValidators.validate_luhn(substr)
            if not ok:
                raise ValueError(f"{doc_id}: tarjeta sintética inválida {substr!r} ({reason})")
        if cat == "IP_ADDRESS":
            ok, reason = PIIValidators.validate_ipv4(substr)
            if not ok:
                raise ValueError(f"{doc_id}: IP sintética inválida {substr!r} ({reason})")

        resolved.append({
            "doc_id": doc_id,
            "block_index": b_idx,
            "page_or_section": str(blk["page_or_section"]),
            "category": cat,
            "text": substr,
            "start_char": start,
            "end_char": end,
            "justification": justification,
        })
    resolved.sort(key=lambda e: (e["block_index"], e["start_char"], e["end_char"]))
    return resolved


def _build_spans(doc_id: str, blocks: List[Dict[str, Any]], raw_spans: List[RawSpan]) -> List[Dict[str, Any]]:
    resolved = []
    for item in raw_spans:
        if len(item) == 3:
            b_idx, substr, justification = item
            occ = 0
        else:
            b_idx, substr, occ, justification = item
        blk = blocks[b_idx]
        start, end = _find_span(blk["text"], substr, occ)
        resolved.append({
            "doc_id": doc_id,
            "block_index": b_idx,
            "page_or_section": str(blk["page_or_section"]),
            "text": substr,
            "start_char": start,
            "end_char": end,
            "justification": justification,
        })
    resolved.sort(key=lambda s: (s["block_index"], s["start_char"], s["end_char"]))
    return resolved


def build_v2_documents(raw_docs: List[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    source = raw_docs if raw_docs is not None else DOCUMENTS_V2
    built: List[Dict[str, Any]] = []
    for raw in source:
        doc_id = raw["id"]
        blocks = [
            {
                "block_index": idx,
                "page_or_section": str(blk["page_or_section"]),
                "text": blk["text"],
            }
            for idx, blk in enumerate(raw["blocks"])
        ]
        built.append({
            "id": doc_id,
            "dataset_version": DATASET_SCHEMA_VERSION,
            "domain": raw["domain"],
            "title": raw["title"],
            "case_tags": list(raw["case_tags"]),
            "blocks": blocks,
            "entities": _build_entities(doc_id, blocks, raw.get("raw_entities", [])),
            "preserve": _build_spans(doc_id, blocks, raw.get("raw_preserve", [])),
            "ambiguous": _build_spans(doc_id, blocks, raw.get("raw_ambiguous", [])),
        })
    validate_documents(built)
    return built


def write_dataset_v2(target_path: Path) -> List[Dict[str, Any]]:
    docs = build_v2_documents()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with open(target_path, "w", encoding="utf-8") as fh:
        for doc in docs:
            fh.write(json.dumps(doc, ensure_ascii=False) + "\n")
    return docs


if __name__ == "__main__":
    out_file = Path(__file__).resolve().parent / "dataset_v2.jsonl"
    docs = write_dataset_v2(out_file)
    total_blocks = sum(len(d["blocks"]) for d in docs)
    total_words = sum(len(b["text"].split()) for d in docs for b in d["blocks"])
    total_gt = sum(len(d["entities"]) for d in docs)
    total_preserve = sum(len(d["preserve"]) for d in docs)
    total_ambiguous = sum(len(d["ambiguous"]) for d in docs)
    print(
        f"dataset_v2.jsonl generado y validado: {len(docs)} docs, {total_blocks} bloques, "
        f"{total_words} palabras, {total_gt} GT, {total_preserve} preserve, {total_ambiguous} ambiguous"
    )
