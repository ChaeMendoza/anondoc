# AnonDoc Benchmark Suite (Fase 0)

Este directorio contiene el arnés de evaluación científica y el dataset de referencia para medir con rigor cuantitativo el rendimiento de los detectores de PII en AnonDoc.

## 1. Estructura de archivos

- `build_dataset.py`: Generador y validador de integridad del dataset. Garantiza que cada entidad anotada coincide exactamente carácter por carácter (`text[start_char:end_char] == item["text"]`) y que no existen solapamientos en la verdad de referencia (*ground truth*).
- `dataset.jsonl`: Archivo de datos estandarizado en formato JSONL con documentos y anotaciones exactas.
- `run_benchmark.py`: Arnés ejecutable que corre cualquier implementación de `IPIIDetector` contra el dataset y calcula Precision, Recall, F1, Falsos Positivos, Falsos Negativos, latencia y consumo de memoria (RSS).
- `baseline_results.json`: Registro congelado de la medición basal del motor v2.0 determinista actual, utilizado para pruebas de regresión.

## 2. Procedencia y diseño del dataset

El dataset contiene documentos administrativos, judiciales, de salud, laborales y municipales contextualizados en el ámbito hispanohablante y ecuatoriano, además de controles negativos explícitos:

1. **Documentos judiciales y notariales:** Actas de comparecencia, demandas laborales y poderes especiales.
2. **Documentos clínicos y médicos:** Epicrisis cardiológicas y certificados oncológicos.
3. **Documentos laborales y de RRHH:** Roles individuales de pago de haberes y contratos de servicios profesionales.
4. **Documentos municipales y de tránsito:** Citaciones por infracción vehicular y licencias metropolitanas de construcción.
5. **Documentos financieros y telemáticos:** Solicitudes de crédito con tarjetas y reportes de incidentes CSIRT.
6. **Controles negativos (trampas de falsos positivos):**
   - Textos normativos saturados de mayúsculas (nombres de leyes, códigos orgánicos, instituciones públicas como *"Asamblea Nacional"*, *"Corte Constitucional"*, *"Defensoría del Pueblo"*).
   - Registros de metadatos con códigos numéricos que no son cédulas ni teléfonos válidos.
7. **Desafíos semánticos:** Comparecencias con nombres en minúsculas accidentales o sin tratamientos honoríficos (`Mateo Sebastián Morales de la Torre`, `Andrea Belén del Pozo Carrión`).

## 3. Criterios de anotación y resolución de discrepancias

- **Identificadores directos:** Se anotan con sus límites exactos (`start_char`, `end_char`).
- **Nombres propios (`PERSON`):** Se anota el nombre completo excluyendo tratamientos honoríficos (*Sr.*, *Dr.*, *Abg.*) salvo que formen parte inseparable del texto de la entidad según la categoría.
- **Direcciones (`ADDRESS`):** Se anota la expresión geográfica o vial completa.
- **Ausencia de solapamientos en Ground Truth:** Si una entidad aparece dentro de otra (ej. una ciudad dentro de una dirección), se anota la entidad de mayor especificidad contextual para evitar ambigüedades en la evaluación estricta.

## 4. Ejecución del benchmark

Para ejecutar la evaluación y contrastar contra la línea base:

```bash
PYTHONPATH=. .venv/bin/python tests/benchmark/run_benchmark.py
```

## Fase 2 — Falsos positivos institucionales/administrativos

- `build_fp_datasets.py` genera `dataset_fp_tuning.jsonl` (ajuste de reglas) y `dataset_fp_holdout.jsonl` (evaluación, no se usa para ajustar). Cada documento incluye `entities` (Ground Truth), `preserve` (expresiones que deben conservarse) y `ambiguous` (informativo, excluido de TP/FP/FN).
- `run_fp_benchmark.py run --label X [--gliner] --out FILE` evalúa fp_tuning, fp_holdout, fase 0 y fase 1 con los mismos criterios, con procedencia de cada FP (determinista / semántico / dual). `compare BEFORE AFTER [-v]` muestra deltas, casos corregidos y regresiones.
- `fp_results_before_*.json` son la referencia inmutable previa a los cambios; `fp_results_after_*.json` los resultados posteriores. No se sobrescriben (`--out` rechaza archivos existentes).
- Los datasets y resultados de Fase 0 y Fase 1 no se modifican.

## Fase 3 — Falsos positivos PERSON (casos reportados)

- `build_person_fp_dataset.py` genera `dataset_person_fp.jsonl` (8 documentos con los 12 falsos positivos reportados, nombres reales, encabezados apilados, identificadores documentales y fragmentos truncados). Se escribió a partir de los casos reportados: mide la corrección, **no es un holdout independiente** (el holdout sigue siendo `dataset_fp_holdout.jsonl`).
- `person_fix_before_*.json` / `person_fix_after_*.json` son los resultados (determinista e híbrido) sobre los cinco datasets, capturados con el código de Fase 2 y con el de Fase 3, y comparables con `run_fp_benchmark.py compare`. Los resultados de Fases 0, 1 y 2 no se modifican.

## Fase 2B — Benchmark v2 (evaluación reproducible multimotor)

Ubicado en `tests/benchmark/v2/`, sin modificar datasets ni resultados históricos:

- `v2/schema.py`: Esquema multi-bloque v2 (`dataset_version: "2.0.0"`), adaptador de solo lectura para datasets históricos v1 y validador estricto de Ground Truth (`doc_id`, `block_index`, `page_or_section`, `category`, `text`, `start_char`, `end_char`, `justification`, cero solapamientos en GT y cero colisiones con `preserve`/`ambiguous`).
- `v2/build_dataset_v2.py` y `v2/dataset_v2.jsonl`: Dataset sintético versionado (18 documentos, 28 bloques, 1.417 palabras, 95 entidades GT, 61 `preserve`, 4 `ambiguous`) que cubre nombres compuestos con partículas (`de`, `del`, `de la`, `de los`), nombres en MAYÚSCULAS, instituciones dentro/fuera del lexicón, colisiones numéricas ecuatorianas, correos personales vs institucionales, direcciones con tildes, documentos extensos multipágina, celdas DOCX multipárrafo, ruido OCR y controles negativos. **Alcance:** los casos son 100% sintéticos y controlados para comparación reproducible y detección de regresiones entre motores; no constituyen evidencia de rendimiento sobre documentos reales de producción.
- `v2/evaluator.py`: Evalúa y reporta **por separado** dos políticas de coincidencia sin mezclarlas:
  - `exact`: mismo bloque, misma categoría y offsets `(start_char, end_char)` idénticos (biyección 1-a-1).
  - `partial`: mismo bloque, misma categoría y solapamiento > 0 (biyección 1-a-1 por mejor IoU).
  - Incluye diagnóstico de errores de offsets (`out_of_bounds`, `text_mismatch`, `boundary_mismatches`), `preservation_violations`, exclusión transparente de `ambiguous`, duplicados, desajustes de categoría, desglose por categoría/etiqueta/dataset/global y latencia (media, P50, P95).
- `v2/engines.py`: Registro extensible de motores (`deterministic`, `gliner`, `hybrid_gliner`, preparado para añadir `ollama` en Fase 3 vía `register(...)`). Si GLiNER no está disponible o carece de pesos offline, informa explícitamente `status: "not_evaluated"` sin simular resultados.
- `v2/run_benchmark_v2.py`: CLI reproducible que guarda `run_id`, fecha UTC, commit Git, entorno, manifiesto SHA-256 de datasets y matriz comparativa sin sobrescribir archivos existentes (`--out`).

Ejemplos de ejecución:

```bash
# Evaluar los 3 motores sobre dataset v2
PYTHONPATH=. .venv/bin/python tests/benchmark/v2/run_benchmark_v2.py run \
  --engines deterministic,gliner,hybrid_gliner \
  --datasets v2 \
  --label phase2b_v2 \
  --out /tmp/bench_v2.json

# Evaluar sobre v2 + todos los datasets históricos (en modo solo lectura)
PYTHONPATH=. .venv/bin/python tests/benchmark/v2/run_benchmark_v2.py run \
  --engines deterministic,gliner,hybrid_gliner \
  --datasets all \
  --label phase2b_all

# Comparar dos corridas v2
PYTHONPATH=. .venv/bin/python tests/benchmark/v2/run_benchmark_v2.py compare \
  /tmp/run_a.json /tmp/run_b.json --engine-a deterministic --engine-b deterministic
```
