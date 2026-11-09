# paperless-legacy

Repositorio del subsistema legado del Capstone: la imagen Docker extendida de Paperless-ngx y el plugin parser delgado (AclOcrParser) que delega el reconocimiento OCR en la Capa Anticorrupción (ACL) del microservicio OCR.

Este repositorio contiene únicamente código Python y la definición de la imagen del monolito. Los microservicios modernos (ACL, OCR API, OCR Worker, RabbitMQ, MinIO, Keycloak, Kong) viven en el repositorio ocr-service del mismo grupo (12FA Factor I: cada codebase desplegable tiene su propio stack tecnológico).

## Estructura

```text
paperless-legacy/
  Dockerfile                    # Paperless-ngx oficial + plugin instalado por pip
  docker-compose.yml            # Paperless-ngx + Valkey/Redis + PostgreSQL legado
  .env.example                  # Variables de entorno (copiar a .env)
  pyproject.toml                # Paquete Python (entry point paperless_ngx.parsers)
  src/paperless_acl_parser/     # Plugin: config.py + parser.py
  tests/                        # Suite pytest del plugin
  demo/run_poc.py               # Harness standalone de descubrimiento por entry points
```

## Cómo funciona el plugin

AclOcrParser implementa el contrato ParserProtocol de Paperless-ngx y se registra mediante el entry point paperless_ngx.parsers. No contiene lógica de OCR: traduce la llamada síncrona parse() en una petición HTTP POST /acl/v1/parse contra la ACL, propagando correlation_id (cabecera x-correlation-id y payload) y external_reference para trazabilidad, y devuelve texto, PDF buscable y número de páginas. Todos los códigos de error del contrato (UNSUPPORTED_MEDIA_TYPE, FILE_TOO_LARGE, ENCRYPTED_PDF, OCR_TIMEOUT, ENGINE_UNAVAILABLE, INTERNAL, INVALID_REQUEST) se traducen a ParseError para que el monolito nunca cree documentos vacíos.

## Construcción de la imagen

```bash
docker build -t capstone/paperless-ngx-acl:latest .
```

## Levantar el subsistema legado

```bash
cp .env.example .env     # completar PAPERLESS_SECRET_KEY y credenciales
docker network create capstone-network   # solo la primera vez
docker compose up -d --build
docker compose logs -f webserver
```

La red capstone-network es la que comparte este stack con los servicios del repositorio ocr-service (la ACL debe ser alcanzable en el hostname acl o el configurado en PAPERLESS_ACL_URL).

## Habilitación y rollback (Strangler Fig)

Dos palancas independientes controlan si el plugin procesa documentos:

- PAPERLESS_REMOTE_OCR_MODE=always: habilita los parsers con uses_remote_service=True para todos los documentos (sin esto solo los flujos marcados por workflow llegan al plugin).
- PAPERLESS_ACL_SCORE: score del parser en el registro. Valor 20 gana al parser interno (10). Con 0, none u off, score() devuelve None y el monolito vuelve a Tesseract local sin reiniciar ni reconstruir la imagen — rollback en caliente.

## Variables de entorno del plugin

| Variable | Descripción | Defecto |
| --- | --- | --- |
| PAPERLESS_ACL_URL | URL base de la ACL | (vacío, deshabilita el plugin) |
| PAPERLESS_ACL_TOKEN | Bearer token hacia la ACL (será sustituido por client credentials de Keycloak) | (vacío) |
| PAPERLESS_ACL_SCORE | Score del parser | 20 |
| PAPERLESS_ACL_TIMEOUT | Timeout de la llamada síncrona (segundos) | 60 |

## Pruebas del plugin

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[test]"
pytest
```

El harness standalone demo/run_poc.py replica el mecanismo real de descubrimiento de parsers de Paperless-ngx (importlib.metadata + regla del score más alto) y sirve para depurar fuera del monolito.

## Relación con el resto del sistema

1. Un documento se sube desde la SPA existente de Paperless-ngx (POST /api/documents/post_document/).
2. El worker de Celery descubre el plugin (score 20) y parse() llama a la ACL.
3. La ACL orquesta el trabajo contra la API OCR (RabbitMQ + PostgreSQL + MinIO + Scribe.js) en el repositorio ocr-service.
4. El texto y el PDF buscable vuelven por la misma llamada síncrona; el Worker OCR además publica el evento OcrCompleted para el futuro Microservicio de Búsqueda.
