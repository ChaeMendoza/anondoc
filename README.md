# AnonDoc 🛡️

**AnonDoc ayuda a detectar y anonimizar información personal en documentos PDF y DOCX, manteniendo el procesamiento en tu propio equipo.**

La aplicación analiza el documento, muestra los posibles datos sensibles para que una persona los revise y permite descargar una copia anonimizada. Está pensada para equipos que necesitan reducir la exposición de datos antes de compartir documentos.

## ¿Qué puedes hacer?

- Analizar archivos PDF y DOCX desde una interfaz web.
- Revisar, corregir o agregar detecciones antes de aplicar cambios.
- Anonimizar mediante redacción, seudonimización o enmascaramiento.
- Procesar documentos localmente, sin enviar su contenido a servicios externos.
- Usar OCR local para detectar texto en páginas PDF escaneadas.

La detección automática puede omitir información o señalar coincidencias incorrectas. Revisa siempre los resultados y el documento final; consulta las [limitaciones conocidas](docs/technical-reference.md#-limitaciones-conocidas) antes de procesar documentos importantes.

## Inicio rápido

Requisitos: Python 3.11 o 3.12. Para OCR de PDF escaneados, instala Tesseract OCR 5 con los datos de idioma español.

```bash
git clone https://github.com/ChaeMendoza/anondoc.git
cd anondoc
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m anondoc.main
```

Abre [http://localhost:8000](http://localhost:8000) para usar la aplicación.

También puedes iniciar el proyecto con Docker Compose:

```bash
cp .env.example .env
docker compose up --build
```

## Colaborar

Las contribuciones son bienvenidas. Para preparar el entorno de desarrollo y ejecutar las comprobaciones:

```bash
pip install -r requirements-dev.txt
PYTHONPATH=. pytest
ruff check anondoc tests
```

Abre un issue para conversar sobre cambios grandes y acompaña tus pull requests con una descripción clara y pruebas cuando corresponda. No incluyas documentos reales ni datos personales en issues, pruebas o ejemplos.

## Documentación

- [Referencia técnica](docs/technical-reference.md): arquitectura, configuración avanzada, despliegue, API y pruebas.
- [Seguridad](SECURITY.md): controles, alcance y riesgos conocidos.
