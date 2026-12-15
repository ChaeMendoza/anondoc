# AnonDoc: referencia técnica

Esta guía reúne la arquitectura, configuración detallada, API, pruebas, seguridad
y limitaciones de AnonDoc. Para entender el propósito del proyecto y empezar a
usarlo o colaborar, consulta el [README principal](../README.md).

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
8. [Configuración mediante `.env` y Ejecución con Docker / Podman](#-configuración-mediante-env-y-ejecución-con-docker--podman)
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

Resumen de controles (detalle, auditoría y riesgos residuales en [SECURITY.md](../SECURITY.md)). Ningún control garantiza seguridad absoluta; revise las limitaciones antes de usar documentos reales.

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

**Motor semántico local (GLiNER, opcional, ejecución en CPU):** por defecto permanece desactivado (`ANONDOC_ENABLE_GLINER=false`). La imagen base incluye `gliner==0.2.30`, `torch==2.15.0+cpu` (solo CPU, sin CUDA/GPU), `transformers==5.22.2` y sus dependencias fijadas en `requirements.txt`, pero **no** empaqueta los pesos del modelo dentro de la imagen. En despliegues con Compose, el servicio one-shot `gliner-init` descarga y valida los pesos en el volumen persistente `anondoc_hf_cache` únicamente cuando `ANONDOC_ENABLE_GLINER=true`; durante la ejecución, `anondoc-app` carga el modelo estrictamente desde la caché local en modo offline (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, volumen montado en `:ro`). Si faltan paquetes o pesos, o si ocurre un fallo en inferencia, `GLiNERDetector` reporta el estado real (`package_missing`, `weights_missing`, `model_corrupted_or_incompatible`, `inference_error`), `/api/v1/health` publica `semantic_engine_enabled: false` y el análisis se marca como **parcial** (`PARTIAL`).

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

## 🐳 Configuración mediante `.env` y Ejecución con Docker / Podman

AnonDoc incluye `Dockerfile`, `docker-compose.yml` endurecidos (compatibles con Docker Compose y `podman-compose 1.0.6+`) y la plantilla [`.env.example`](../.env.example). El puerto se publica únicamente en `127.0.0.1:8000`; para exponerlo use un reverse proxy con TLS y autenticación.

### 1. Preparar `.env` desde `.env.example`

El archivo `.env` real está excluido de Git (`.gitignore`) y se carga en el servicio `anondoc` mediante `env_file` (sin duplicar ni sobrescribir las variables configurables desde `environment:`).

```bash
cp .env.example .env
```

> **Nota de compatibilidad (`podman-compose 1.0.6` y Docker Compose):** `docker-compose.yml` usa `env_file: [.env]` para funcionar sin errores en `podman-compose 1.0.6` y Docker Compose. Cree `.env` con `cp .env.example .env` antes del primer arranque. En ejecución nativa con Python (`python -m anondoc.main`), si no existen variables de entorno ni `.env`, `AppConfig` aplica los mismos valores predeterminados seguros.

### 2. Activar, preparar y verificar GLiNER (CPU, caché persistente y modo offline)

Es importante distinguir las cuatro etapas independientes del ciclo de vida de GLiNER:

1. **Instalación del paquete:** `Dockerfile` instala `requirements.txt` (`gliner==0.2.30`, `torch==2.15.0+cpu`, `transformers==5.22.2`, `huggingface_hub==2.7.0`, `safetensors==0.8.0`, `sentencepiece==0.2.3` y transitivas fijadas). Construir la imagen **no** descarga pesos ni activa GLiNER automáticamente.
2. **Descarga y validación de pesos (`gliner-init`):** el servicio one-shot `gliner-init` (misma imagen `anondoc-app:local`, `HF_HUB_OFFLINE=0`) prepara en el volumen persistente `anondoc_hf_cache` (`/app/.cache/huggingface`) los pesos fijados de `urchade/gliner_multi-v2.1` (revisión `443d26d654e0324125a96bebd8e796c14ff2efe6`, usando `model.safetensors` sin duplicar `pytorch_model.bin`) junto con el tokenizador y configuración de su backbone `microsoft/mdeberta-v3-base` (revisión `a0484667b22365f84929a935b5e50a51f71f159d`), valida la presencia e integridad de archivos esenciales y comprueba la carga real en modo offline antes de salir con código `0`.
   - **Si `ANONDOC_ENABLE_GLINER=false`:** `gliner-init` finaliza inmediatamente con código `0` sin descargar nada.
   - **Si la caché ya está completa:** `gliner-init` omite la descarga y solo verifica los artefactos locales.
   - **Si falla la descarga o verificación (p. ej. sin acceso a Internet):** `gliner-init` termina con código de error `1`.
3. **Carga del modelo en `anondoc-app`:** el contenedor de aplicación monta `anondoc_hf_cache` en solo lectura (`:ro`) con `HF_HUB_OFFLINE=1` y `TRANSFORMERS_OFFLINE=1`. Nunca descarga pesos durante el arranque de FastAPI ni durante solicitudes de análisis.
4. **Ejecución de inferencia:** se ejecuta en CPU (`device=cpu`) con admisión acotada (concurrencia `1`) y timeout configurable (`ANONDOC_GLINER_TIMEOUT`).

**Configuración en `.env`:**

```env
# Desactivado (valor conservador por defecto en .env.example)
ANONDOC_ENABLE_GLINER=false

# Activado con modelo y revisión fijados
ANONDOC_ENABLE_GLINER=true
ANONDOC_GLINER_MODEL=urchade/gliner_multi-v2.1
ANONDOC_GLINER_MODEL_REVISION=443d26d654e0324125a96bebd8e796c14ff2efe6
ANONDOC_GLINER_TIMEOUT=180.0
```

**Requisitos aproximados de recursos (medidos en CPU con `urchade/gliner_multi-v2.1`):**

- **Imagen de contenedor (`anondoc-app:local`):** ~1.67 GB (PyTorch CPU-only ~210 MB, sin CUDA).
- **Volumen persistente de caché (`anondoc_hf_cache`):** ~1.11 GB (`model.safetensors` + tokenizador/config del backbone).
- **Memoria RAM del contenedor:** ~1.69–1.74 GB RSS durante carga e inferencia en CPU (`docker-compose.yml` fija `mem_limit: 4g` para cubrir FastAPI + GLiNER + worker aislado PDF/OCR con margen seguro).
- **Tiempos orientativos en CPU (2 vCPU):** carga inicial ~9–11 s; inferencia en bloque sintético ~1.6–3.1 s.

**Actualizar o reemplazar el modelo GLiNER:**

1. Edite `ANONDOC_GLINER_MODEL` y `ANONDOC_GLINER_MODEL_REVISION` en `.env` (para un repositorio distinto de `urchade/gliner_multi-v2.1`, indique su commit SHA o deje `ANONDOC_GLINER_MODEL_REVISION=` vacío).
2. Ejecute de nuevo `gliner-init` (`docker compose run --rm gliner-init` o `podman-compose run --rm gliner-init`) para poblar el volumen persistente.
3. Recree `anondoc-app` para cargar el nuevo modelo en memoria.

**Comprobar disponibilidad real de GLiNER:**

```bash
# 1. Salud del servicio (`semantic_engine_enabled` solo es true si GLiNER está habilitado Y cargado)
curl -s http://127.0.0.1:8000/api/v1/health

# 2. Logs de arranque (`startup_gliner_check status=ready model=... device=cpu`)
docker compose logs anondoc | grep startup_gliner_check
# o en Podman:
podman logs anondoc-app | grep startup_gliner_check

# 3. Verificación offline de la caché sin descargar
docker compose exec anondoc python -m anondoc.infrastructure.detection.gliner_model_prep --check-only
# o en Podman:
podman exec anondoc-app python -m anondoc.infrastructure.detection.gliner_model_prep --check-only
```

### 3. Activar Ollama e indicar el modelo

Ollama es opcional y permanece desactivado por defecto (`ANONDOC_ENABLE_OLLAMA=false`). AnonDoc **nunca** descarga modelos automáticamente (`/api/pull` no existe en el cliente); el modelo debe estar previamente instalado en su instancia local de Ollama.

```env
ANONDOC_ENABLE_OLLAMA=true
ANONDOC_OLLAMA_MODEL=llama3.2:3b
# Política sobre veredictos NON_PERSONAL autorizados (LOW/MEDIUM): deselect | filter | advisory
ANONDOC_OLLAMA_POLICY=deselect
```

Se mantiene compatibilidad con los nombres de variables anteriores `OLLAMA_BASE_URL` y `OLLAMA_MODEL` cuando las variables `ANONDOC_OLLAMA_*` equivalentes no están definidas o están vacías.

### 4. Conectar AnonDoc en contenedor con Ollama instalado en el host Linux

Dentro de un contenedor, `127.0.0.1` y `localhost` apuntan al **propio contenedor**, no al sistema anfitrión. Para comunicarse con Ollama ejecutándose directamente en el host (sin dockerizar Ollama ni empaquetar modelos en la imagen de AnonDoc):

**En Podman (recomendado en Linux):**

```env
ANONDOC_ENABLE_OLLAMA=true
ANONDOC_OLLAMA_BASE_URL=http://host.containers.internal:11434
ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=true
ANONDOC_OLLAMA_MODEL=llama3.2:3b
```

**En Docker:**

```env
ANONDOC_ENABLE_OLLAMA=true
ANONDOC_OLLAMA_BASE_URL=http://host.docker.internal:11434
ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=true
ANONDOC_OLLAMA_MODEL=llama3.2:3b
```

*(En Docker sobre Linux, si `host.docker.internal` no resuelve automáticamente, puede añadir `extra_hosts: ["host.docker.internal:host-gateway"]` en un override local de Compose.)*

**Política SSRF y requisito operativo en el host:**

- Por defecto `ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=false` restringe la conexión estrictamente a loopback (`127.0.0.1`, `localhost`, `::1`).
- Activar `ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=true` habilita únicamente nombres internos de la lista blanca (`ollama`, `host.docker.internal`, `host.containers.internal`), nombres internos de contenedor de una sola etiqueta sin puntos e IPs privadas RFC1918; los hosts públicos, `0.0.0.0`, enlaces locales (`169.254.0.0/16` / metadatos cloud), redirecciones HTTP y proxies externos siguen bloqueados.
- **Requisito operativo independiente en el host Linux:** por defecto el servicio `ollama` suele escuchar únicamente en `127.0.0.1:11434`, lo cual rechaza conexiones llegadas desde el puente de red del contenedor a través de `host.containers.internal`. Si la conexión es rechazada, configure en el servicio local de Ollama del host (`OLLAMA_HOST`) la dirección de la interfaz de red interna/puente del contenedor (o restrinja el puerto `11434` con el firewall del host como `ufw`/`nftables`/`firewalld` para aceptar solo tráfico local y del puente de Podman/Docker). **Nunca exponga el puerto `11434` de Ollama en interfaces públicas ni a Internet.**

### 5. Iniciar y aplicar cambios recreando el contenedor

Los cambios en `.env` requieren **recrear** el contenedor (un simple `restart` conserva el entorno anterior). Los pesos preparados en el volumen `anondoc_hf_cache` **persisten** entre reinicios y recreaciones (no use `-v` en `down` salvo que desee eliminar la caché descargada).

```bash
# --- Docker Compose ---
# Construir imagen, preparar pesos (gliner-init espera a finalizar) e iniciar anondoc-app
docker compose up -d --build
# Aplicar cambios tras editar .env (vuelve a validar caché sin redescargar si ya existe)
docker compose up -d --force-recreate
# Ver logs
docker compose logs -f anondoc
# Detener conservando el volumen de caché
docker compose down

# --- Podman Compose (recomendado en podman-compose 1.0.6+) ---
# 1. Construir la imagen compartida
podman build -t anondoc-app:local .
# 2. Preparar/validar los pesos de forma síncrona (omite descarga si ya están cacheados o desactivados)
podman-compose run --rm gliner-init
# 3. Iniciar AnonDoc en modo estrictamente offline
podman-compose up -d anondoc
# Aplicar cambios tras editar .env
podman-compose down && podman-compose run --rm gliner-init && podman-compose up -d anondoc
# Ver logs
podman logs -f anondoc-app
# Detener conservando el volumen de caché
podman-compose down
```

> **Nota sobre `podman-compose 1.0.6`:** a diferencia de Docker Compose, `podman-compose 1.0.6` no bloquea `up -d` hasta que `gliner-init` termine (`service_completed_successfully`). Ejecutar `podman-compose run --rm gliner-init` antes de `podman-compose up -d anondoc` garantiza preparación síncrona y salida explícita con error si falla la descarga. Adicionalmente, si se ejecuta `podman-compose up -d` directamente, `GLiNERDetector` espera de forma acotada al bloqueo `.anondoc_gliner_init.lock` antes de cargar el modelo offline.

### 6. Comprobar las variables efectivas dentro del contenedor

```bash
# Docker Compose
docker compose exec anondoc env | grep -E '^(ANONDOC_|OLLAMA_|HF_HUB_OFFLINE)' | sort

# Podman
podman exec anondoc-app env | grep -E '^(ANONDOC_|OLLAMA_|HF_HUB_OFFLINE)' | sort
```

### 7. Diagnóstico de errores de conexión y configuración

- **Diagnóstico de estados de GLiNER:** en los logs de arranque (`startup_gliner_check`) y en `GLiNERDetector.status_report()` se distinguen explícitamente `disabled` (desactivado por `.env`), `package_missing` (falta paquete Python), `weights_missing` (caché ausente o incompleta; ejecute `gliner-init`), `model_corrupted_or_incompatible` (archivos corruptos o incompatibles; recree el volumen `anondoc_hf_cache` y vuelva a ejecutar `gliner-init`), `ready` (cargado offline en CPU) e `inference_error` (error o timeout durante inferencia). Mientras GLiNER no esté en estado `ready`, `/api/v1/health` devolverá `semantic_engine_enabled: false` y el análisis operará en modo determinístico marcando `analysis_partial: true`.
- **Error al iniciar porque falta `.env`:** ejecute `cp .env.example .env` en la raíz del proyecto y vuelva a levantar el servicio.
- **Valores inválidos en `.env`:** `AppConfig` valida booleanos (`true`/`false`/`1`/`0`/`yes`/`no`/`on`/`off`), enteros, flotantes y políticas (`deselect`/`filter`/`advisory`). Ante un valor inválido registra una advertencia en el logger `anondoc.config` (sin exponer datos sensibles) y aplica el valor predeterminado seguro para evitar activaciones accidentales.
- **URL de Ollama rechazada (`event=invalid_ollama_base_url_config` o `event=ollama_config_rejected`):** verifique que usa `http://` o `https://`, sin credenciales ni query, y que `ANONDOC_OLLAMA_ALLOW_INTERNAL_HOST=true` está activo si apunta a `host.containers.internal` o `host.docker.internal`.
- **Ollama no disponible al iniciar (`startup_ollama_check status=unavailable`):**
  1. Confirme que no dejó `http://127.0.0.1:11434` dentro del contenedor.
  2. Verifique que el modelo configurado en `ANONDOC_OLLAMA_MODEL` aparece en `ollama list` en el host.
  3. Pruebe conectividad desde dentro del contenedor (sin exponer Ollama al exterior):
     ```bash
     # Podman
     podman exec anondoc-app python -c "import urllib.request; print(urllib.request.urlopen('http://host.containers.internal:11434/api/tags', timeout=3).status)"
     # Docker
     docker compose exec anondoc python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags', timeout=3).status)"
     ```
  4. Si obtiene `Connection refused`, revise el enlace de escucha (`OLLAMA_HOST`) y las reglas de firewall del host para el puerto `11434`.
  5. Mientras Ollama no esté accesible o la configuración sea rechazada, AnonDoc continúa operando de forma segura con el motor determinista (y degrada con aviso explícito en análisis si corresponde).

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
6. **Pesos de GLiNER gestionados fuera de la imagen base:** aunque la imagen incluye `gliner` y PyTorch CPU-only, los pesos (~1.11 GB) no se incrustan en la imagen; si `ANONDOC_ENABLE_GLINER=false` o no se ejecutó `gliner-init` con acceso a Hugging Face para poblar el volumen persistente, la detección opera únicamente con el motor determinista + contexto lingüístico (marcando `PARTIAL` cuando GLiNER está habilitado pero sin pesos disponibles).
7. **Aislamiento parcial:** el worker tiene límites de recursos pero no aislamiento de red ni sandbox de syscalls; ver [SECURITY.md](../SECURITY.md).
8. **Estado en memoria:** los trabajos viven en un solo proceso; no hay escalado horizontal ni persistencia.
