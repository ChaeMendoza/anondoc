# AnonDoc 🛡️

**Motor Independiente de Detección y Anonimización de Información Personal en Documentos PDF y DOCX.**

AnonDoc es una aplicación web y API REST diseñada para que cualquier persona u organización pueda cargar documentos, identificar automáticamente información personal y sensible (PII), revisar los hallazgos en una interfaz con control humano (*Human-in-the-Loop*) y generar documentos anonimizados de forma irreversible y segura.

---

## 📌 Tabla de Contenidos
1. [Características Principales](#-características-principales)
2. [Arquitectura del Sistema (Clean Architecture)](#-arquitectura-del-sistema)
3. [Motor de Detección Híbrida PII](#-motor-de-detección-híbrida-pii)
4. [Estrategias de Anonimización](#-estrategias-de-anonimización)
5. [Seguridad y Privacidad por Diseño](#-seguridad-y-privacidad-por-diseño)
6. [Requisitos Previos e Instalación](#-requisitos-previos-e-instalación)
7. [Ejecución en Desarrollo](#-ejecución-en-desarrollo)
8. [Ejecución mediante Docker](#-ejecución-mediante-docker)
9. [Especificación de la API REST](#-especificación-de-la-api-rest)
10. [Pruebas Automatizadas](#-pruebas-automatizadas)
11. [Limitaciones Conocidas](#-limitaciones-conocidas)

---

## 🌟 Características Principales

- **Procesamiento 100% Local y Privado:** No envía documentos ni datos a proveedores en la nube o LLMs externos. Todo el análisis (incluido OCR y anonimización visual) se ejecuta localmente en el servidor.
- **OCR Local Selectivo por Página (Fase 1):** Detecta inteligentemente qué páginas PDF contienen texto digital, cuáles ya poseen una capa OCR aprovechable, cuáles están vacías y cuáles requieren OCR local (Tesseract 5 en español), conservando coordenadas en el espacio del PDF original y niveles de confianza.
- **Anonimización Visual Irreversible en PDF Escaneados y Mixtos (Fase 2):** Sobrescribe directamente en los píxeles de las páginas escaneadas/mixtas máscaras opacas con margen conservador, reconstruye el PDF en un documento nuevo sin conservar las imágenes ni capas OCR originales y ejecuta una verificación independiente posterior (estructura, hashes de imagen, píxeles opacos y re-OCR).
- **Redacción Nativa Irreversible en PDF Digital:** En páginas completamente digitales utiliza las corrientes de redacción nativas de PyMuPDF, eliminando físicamente los objetos de texto y caracteres del PDF.
- **Anonimización Estructural en DOCX:** Recorre párrafos, tablas, encabezados, pies de página y limpia los metadatos *core* del documento (autores, comentarios, revisiones).
- **Enfoque Human-in-the-Loop:** Interfaz web minimalista y moderna que permite activar/desactivar detecciones, corregir falsos positivos y añadir datos manualmente antes de compilar el archivo definitivo.
- **Múltiples Estrategias:** Soporta Redacción (`[DATO ANONIMIZADO]`), Seudonimización consistente (`PERSONA_001`, `CEDULA_001`) y Enmascaramiento (`u*****@correo.com`, `********05`).

---

## 🏗 Arquitectura del Sistema

AnonDoc está construido bajo los principios de **Clean Architecture**, asegurando que las reglas de negocio y los motores de procesamiento estén completamente desacoplados del framework web:

```mermaid
flowchart TD
    subgraph Presentation ["Presentation Layer"]
        UI["Interfaz Web (HTML5/CSS3/Vanilla JS)"]
        API["FastAPI REST Endpoints (/api/v1)"]
    end

    subgraph Application ["Application Layer"]
        UC["Use Cases (Upload, Analyze, Anonymize, Download)"]
        JM["JobManager (Sesiones Efímeras en Memoria)"]
    end

    subgraph Domain ["Domain Layer (Pure Business Rules)"]
        Entities["PIIEntity, DocumentJob, OCRResult, ExtractedRegion"]
        Validators["Algoritmos (Módulo 10 Cédula, RUC, Luhn, IPv4)"]
        Interfaces["IDocumentExtractor, IOCRProvider, IPIIDetector, IDocumentAnonymizer"]
    end

    subgraph Infrastructure ["Infrastructure Layer"]
        PDF["PDFEngine (PyMuPDF + Clasificación por Página)"]
        OCR["OCR Local (PageAnalyzer, TesseractOCRProvider, Coordenadas)"]
        DOCX["DOCXEngine (python-docx Surgical Run Replacement)"]
        Detector["HybridPIIDetector / CompositePIIDetector (+ GLiNER opcional)"]
        Storage["SecureStorageService (Magic Bytes, Zip Bomb, Purge)"]
    end

    Presentation --> Application
    Application --> Domain
    Application --> Infrastructure
    Infrastructure --> Domain
    PDF --> OCR
```

---

## 🔍 Motor de Detección Híbrida PII

AnonDoc combina tres capas complementarias para garantizar una alta precisión y minimizar falsos positivos:

1. **Reconocimiento de Patrones y Regex:** Identificación de correos, teléfonos, placas, IPs, etc.
2. **Validación Algorítmica Determinista:**
   - **Cédulas Ecuatorianas:** Validación matemática de provincia (01-24, 30), tercer dígito (< 6) y dígito verificador mediante algoritmo módulo 10.
   - **RUC Ecuatoriano:** Validación de personas naturales (10 dígitos + 001), sociedades privadas (tercer dígito 9, módulo 11) e instituciones públicas (tercer dígito 6, módulo 11).
   - **Tarjetas Bancarias:** Validación de tarjetas Visa, Mastercard, Amex, Diners mediante el algoritmo de Luhn.
   - **Direcciones IPv4:** Validación de rangos numéricos de octetos (0-255).
3. **Análisis de Contexto Lingüístico:**
   - Filtro de frases institucionales comunes para evitar clasificar nombres de leyes, entidades públicas o fechas como personas.
   - Detección de títulos personales (`Dr.`, `Ing.`, `Abg.`, `Sr.`, `compareciente`) para elevar la confianza de nombres propios.

### Niveles de Confianza
- **ALTA (`HIGH`):** Superó validación matemática estricta (ej. Cédula válida, email RFC, tarjeta Luhn).
- **MEDIA (`MEDIUM`):** Coincidencia regex con palabras clave de contexto cercanas (ej. "teléfono: 098...").
- **BAJA (`LOW`):** Coincidencia léxica ambigua. Se presenta al usuario para revisión obligatoria y no se anonimiza silenciosamente.

---

## 🎭 Estrategias de Anonimización

| Estrategia | Descripción | Ejemplo de Entrada | Resultado |
| :--- | :--- | :--- | :--- |
| **Redacción** | Sustituye el texto por etiquetas descriptivas fijas o personalizadas. | `0102030405` | `[CEDULA_ANONIMIZADO]` |
| **Seudonimización** | Asigna identificadores consistentes para cada entidad a lo largo del documento. | `Carlos Pérez` ... `Carlos Pérez` | `PERSONA_001` ... `PERSONA_001` |
| **Enmascaramiento** | Oculta parcialmente los datos conservando los últimos dígitos o iniciales. | `juan@empresa.com`<br>`0987654321` | `j***@empresa.com`<br>`******4321` |

---

## 🔒 Seguridad y Privacidad por Diseño

Resumen de controles (detalle, auditoría y riesgos residuales en [SECURITY.md](SECURITY.md)). Ningún control garantiza seguridad absoluta; revise las limitaciones antes de usar documentos reales.

- **Autorización por trabajo:** cada carga devuelve un `job_id` y un `access_token` secreto (se muestra una sola vez). Todos los endpoints del trabajo exigen `Authorization: Bearer <token>`; sin él (o con otro token) la respuesta es 404 indistinguible.
- **Procesamiento aislado:** el parseo y la redacción corren en un subproceso con entorno mínimo, límites de memoria/CPU/tamaño/tiempo y concurrencia acotada.
- **Validación estricta:** firma real del archivo (magic bytes) coherente con la extensión; límites de tamaño, páginas, objetos, entradas ZIP y ratio de descompresión; rechazo de PDFs cifrados o con JavaScript/Launch/XFA/adjuntos activos, y de DOCX con macros, OLE, ActiveX o relaciones externas; XML parseado con `defusedxml` (sin XXE).
- **Fail-closed:** si la verificación posterior no pasa, el resultado **no** se entrega.
- **Minimización:** al anonimizar se borran el original, las entidades y el mapa de seudónimos; los archivos expiran por TTL y se purgan al iniciar/apagar.
- **Sanitización de contenido oculto:** metadatos, anotaciones, adjuntos, miniaturas, comentarios, notas, cuadros de texto y autores.
- **Web:** CSP sin recursos externos, cabeceras de seguridad, CORS cerrado por defecto, docs OpenAPI desactivadas por defecto, límites de tasa y de tamaño de cuerpo, errores genéricos y logs sin PII.
- **Despliegue:** escucha en `127.0.0.1` por defecto; contenedor no root, `read_only`, `cap_drop: ALL`, `no-new-privileges`, tmpfs para temporales.

---

## 📦 Requisitos Previos e Instalación

### Requisitos del Sistema
- **Python:** 3.11 o 3.12.
- **Motor OCR local (recomendado para PDFs escaneados):** Tesseract OCR 5 con datos de idioma español y OSD (`tesseract-ocr`, `tesseract-ocr-spa`, `tesseract-ocr-osd`).

```bash
# Ubuntu / Debian (opcional en host; ya incluido en el Dockerfile)
sudo apt-get update && sudo apt-get install -y tesseract-ocr tesseract-ocr-spa tesseract-ocr-osd
```

### Instalación Local
```bash
# 1. Clonar el repositorio
git clone https://github.com/ChaeMendoza/anondoc.git
cd anondoc

# 2. Crear y activar entorno virtual
python3 -m venv .venv
source .venv/bin/activate

# 3. Instalar dependencias
pip install -r requirements.txt
```

---

## 🚀 Ejecución en Desarrollo

Para iniciar la aplicación web y la API REST:
```bash
python -m anondoc.main
```
La aplicación estará disponible de inmediato en:
- **Interfaz Web (Dashboard):** [http://localhost:8000](http://localhost:8000)
- **Documentación OpenAPI:** desactivada por defecto; actívela solo en desarrollo con `ANONDOC_ENABLE_DOCS=true` (`/docs`).

**Motor semántico local (GLiNER, opcional):** por defecto solo se usan las reglas deterministas (`ANONDOC_ENABLE_GLINER=false`). La imagen base no incluye `gliner`/`torch` ni pesos de modelo descargados. Para activar el motor híbrido debe instalar `gliner` en su entorno, precargar el modelo en caché local y ejecutar con `ANONDOC_ENABLE_GLINER=true` y `HF_HUB_OFFLINE=1` para impedir descargas externas. Si GLiNER está ocupado, falla o no está disponible, el análisis se marca como **parcial** (`PARTIAL`) y la interfaz lo advierte obligando confirmación antes de anonimizar.

**OCR local (Fase 1, habilitado por defecto cuando Tesseract está instalado):** el análisis clasifica cada página PDF de forma conservadora (agregando franjas horizontales/verticales, escaneos recortados y fondos rasterizados completos) y solo invoca OCR en páginas escaneadas o mixtas (reutilizando capas OCR preexistentes y omitiendo páginas digitales y vacías reales). Variables configurables:
- `ANONDOC_ENABLE_OCR=true` (activar/desactivar OCR local)
- `ANONDOC_OCR_ENGINE=tesseract` (motor por defecto; arquitectura extensible vía `IOCRProvider`)
- `ANONDOC_OCR_LANG=spa` (idioma Tesseract)
- `ANONDOC_OCR_DPI=200` (resolución de renderizado acotada por `ANONDOC_OCR_MAX_PIXELS`)
- `ANONDOC_OCR_PAGE_TIMEOUT=20` (timeout por página en segundos)
- `ANONDOC_OCR_CONFIDENCE_THRESHOLD=0.65` (umbral por debajo del cual las detecciones se marcan como baja confianza / revisión manual)
- `ANONDOC_OCR_THREADS=1` (límite de hilos OpenMP para respetar las cuotas del worker aislado)
- `ANONDOC_OCR_ENABLE_OSD=true` (fallback automático de detección de orientación Tesseract OSD para páginas rotadas 90°/180°/270° con baja confianza)
- `ANONDOC_OCR_BATCH_PAGES=10` y `ANONDOC_MAX_ANALYSIS_TIMEOUT=600` (extracción por lotes acotados de páginas en workers aislados sucesivos y presupuesto global de tiempo para PDFs extensos)
- `ANONDOC_VISUAL_REDACTION_DPI=200` y `ANONDOC_VISUAL_REDACTION_MARGIN_PTS=3.0` (resolución de reconstrucción raster y margen conservador alrededor de cada región redactada en píxeles)
- `ANONDOC_VISUAL_REDACTION_BATCH_PAGES=5` y `ANONDOC_MAX_ANONYMIZE_TIMEOUT=900` (anonimización visual y verificación OCR independiente por lotes acotados de páginas en workers aislados, con ensamblaje limpio final y presupuesto global de tiempo)

**Límites diferenciados de imágenes y recursos en PDFs extensos:**
- `ANONDOC_MAX_IMAGE_PIXELS_PER_IMAGE=40000000` (40 Mpx/imagen; cubre escaneos A4 a 600 DPI bloqueando bombas de descompresión individuales)
- `ANONDOC_MAX_IMAGE_PIXELS_PER_PAGE=50000000` (50 Mpx únicos/página; acota la RAM por página muy por debajo de `WORKER_MEMORY_BYTES`)
- `ANONDOC_MAX_IMAGE_PIXELS=2500000000` (2,500 Mpx únicos/documento deduplicando `xref` compartidos; permite expedientes escaneados extensos como 122–250 páginas a 300 DPI)
- `ANONDOC_MAX_IMAGE_DIMENSION=32768` (rechaza dimensiones extremas por eje)
- **Relación con cuotas del worker:** con lotes de extracción `ANONDOC_OCR_BATCH_PAGES=10` y lotes de anonimización visual `ANONDOC_VISUAL_REDACTION_BATCH_PAGES=5`, cada invocación del worker se mantiene dentro de `ANONDOC_WORKER_TIMEOUT=60 s`, `ANONDOC_WORKER_CPU=60 s`, `ANONDOC_WORKER_MEMORY=1 GB` y `ANONDOC_WORKER_MAX_OUTPUT=20 MB`, mientras `ANONDOC_MAX_ANALYSIS_TIMEOUT=600` y `ANONDOC_MAX_ANONYMIZE_TIMEOUT=900` acotan el tiempo total del documento (`ANONDOC_MAX_PAGES=150`). Si se amplía `ANONDOC_MAX_PAGES` por encima de 150, ajuste proporcionalmente `ANONDOC_MAX_ANALYSIS_TIMEOUT`, `ANONDOC_MAX_ANONYMIZE_TIMEOUT`, `ANONDOC_MAX_IMAGE_PIXELS` y el tamaño de `tmpfs`.

---

## 🐳 Ejecución mediante Docker

AnonDoc incluye `Dockerfile` y `docker-compose.yml` endurecidos (también compatible con `podman-compose`). El puerto se publica solo en `127.0.0.1:8000`; para exponerlo use un reverse proxy con TLS y autenticación.

```bash
# Construir e iniciar el contenedor
docker compose up -d --build

# Ver logs de la aplicación
docker compose logs -f

# Detener el contenedor
docker compose down
```

---

## 📡 Especificación de la API REST

Todos los endpoints se encuentran versionados bajo el prefijo `/api/v1`. Los endpoints de `{job_id}` requieren `Authorization: Bearer <access_token>`:

| Método | Endpoint | Descripción |
| :--- | :--- | :--- |
| `POST` | `/api/v1/documents` | Carga de archivo PDF o DOCX. Retorna `job_id` y `access_token`. |
| `POST` | `/api/v1/documents/{job_id}/analyze` | Extrae bloques y ejecuta la detección de PII. |
| `GET` | `/api/v1/documents/{job_id}/analysis` | Consulta el listado de entidades detectadas y métricas. |
| `PATCH`| `/api/v1/documents/{job_id}/detections` | Modifica selecciones, descarta falsos positivos o añade entidades. |
| `POST` | `/api/v1/documents/{job_id}/anonymize` | Ejecuta la anonimización física según la estrategia elegida. |
| `GET` | `/api/v1/documents/{job_id}/download` | Descarga el archivo anonimizado final. |
| `DELETE`| `/api/v1/documents/{job_id}` | Elimina el trabajo y destruye los archivos temporales asociados. |
| `GET` | `/api/v1/health` | Estado de salud, trabajos activos y límites de carga (`max_file_size_bytes`, `allowed_extensions`, `semantic_engine_enabled`). |

---

## 🧪 Pruebas Automatizadas

La suite de pruebas incluye tests unitarios para validadores algorítmicos, pruebas de motores documentales con verificación residual y tests de integración end-to-end sobre la API REST:

```bash
PYTHONPATH=. pytest -v
```

Las pruebas de seguridad (`tests/test_security.py`) cubren validación de archivos, ZIP bombs, XXE, macros, IDOR/BOLA, cabeceras, límites de tasa, aislamiento del worker, ReDoS, verificación fail-closed y ausencia de PII residual. Herramientas de análisis: `ruff check anondoc tests`, `bandit -r anondoc`, `pip-audit -r requirements.txt` (`pip install -r requirements-dev.txt`).

---

## ⚠️ Limitaciones Conocidas

1. **Páginas Escaneadas con Revisión Requerida (`REVIEW_REQUIRED`):** Cuando un PDF escaneado o mixto contiene páginas de baja confianza OCR, ilegibles, con error/timeout OCR, OCR deshabilitado o imágenes incrustadas no analizadas en páginas digitales de un PDF mixto, AnonDoc bloquea la anonimización automática (*fail-closed*, HTTP `422`) para evitar entregar resultados inseguros.
2. **Textos en Curvas Vectoriales y Escritura Manuscrita (HTR):** Textos convertidos a curvas vectoriales y escritura manuscrita no están cubiertos por el motor OCR impreso.
3. **Entradas manuales en PDFs escaneados:** en páginas escaneadas, la redacción visual requiere coordenadas verificadas en el espacio del PDF; las entidades agregadas manualmente sin coordenadas OCR no se enmascaran automáticamente (fail-closed) y solo aplican a páginas con texto digital nativo.
4. **Imágenes Incrustadas en Páginas Digitales Puras / DOCX:** En PDFs completamente digitales y documentos DOCX, las fotografías, firmas o logotipos incrustados no se someten a OCR ni se alteran visualmente (y se reportan explícitamente en las limitaciones).
5. **Escaneos muy inclinados o con ruido severo:** Sin preprocesamiento pesado de *deskew*/denoising, los escaneos inclinados pueden perder recall y se marcan para revisión manual.
6. **GLiNER opcional no incluido en la imagen base:** Sin instalar `gliner` ni montar pesos locales, la detección opera únicamente con el motor determinista + contexto lingüístico (sin capa semántica neuronal).
7. **Aislamiento parcial:** el worker tiene límites de recursos pero no aislamiento de red ni sandbox de syscalls; ver [SECURITY.md](SECURITY.md).
8. **Estado en memoria:** los trabajos viven en un solo proceso; no hay escalado horizontal ni persistencia.
