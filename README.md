# paperless-legacy

Repositorio del subsistema legado del Capstone: la imagen Docker extendida de Paperless-ngx y el plugin parser delgado (AclOcrParser) que delega el reconocimiento OCR en la Capa Anticorrupción (ACL) del microservicio OCR.

Este repositorio contiene únicamente código Python y la definición de la imagen del monolito. Los microservicios modernos (ACL, OCR API, OCR Worker, RabbitMQ, MinIO, Keycloak, Kong) viven en el repositorio ocr-service del mismo grupo (12FA Factor I: cada codebase desplegable tiene su propio stack tecnológico).

## Estructura

```text
paperless-legacy/
  Dockerfile                    # Paperless-ngx oficial + plugin instalado por pip
  .gitlab-ci.yml                # Build -> test -> publicación en GitLab Registry
  .dockerignore                 # Solo código y metadatos del paquete en el build
  docker-compose.yml            # Paperless-ngx + Valkey/Redis + PostgreSQL legado
  .env.example                  # Variables de entorno (copiar a .env)
  pyproject.toml                # Paquete Python (entry point paperless_ngx.parsers)
  src/paperless_acl_parser/     # Plugin: config.py + parser.py
  tests/                        # Suite pytest del plugin
  ci/smoke_check.py              # Verificación del plugin en la imagen real
  ci/publish.sh                 # Promoción por digest y política de alias
  docs/decisions.md              # Decisiones y límites del pipeline
  docs/pipeline-ci-cd.md         # Documentación detallada del pipeline
```

## Cómo funciona el plugin

AclOcrParser implementa el contrato ParserProtocol de Paperless-ngx y se registra mediante el entry point paperless_ngx.parsers. No contiene lógica de OCR: traduce la llamada síncrona parse() en una petición HTTP POST /acl/v1/parse contra la ACL, propagando correlation_id (cabecera x-correlation-id y payload) y external_reference para trazabilidad, y devuelve texto, PDF buscable y número de páginas. Todos los códigos de error del contrato (UNSUPPORTED_MEDIA_TYPE, FILE_TOO_LARGE, ENCRYPTED_PDF, OCR_TIMEOUT, ENGINE_UNAVAILABLE, INTERNAL, INVALID_REQUEST) se traducen a ParseError para que el monolito nunca cree documentos vacíos.

## Pipeline de la imagen

El flujo de `.gitlab-ci.yml` es build -> test -> deploy. Aquí deploy significa publicar una imagen; no despliega Paperless ni crea recursos en Azure.

| Stage | Jobs | Resultado |
| --- | --- | --- |
| build | build_image | Construye para linux/amd64 y sube una candidata al repositorio auxiliar ci del Registry. |
| test | unit_tests, smoke_image | Ejecuta pytest con reporte JUnit y comprueba el plugin instalado en la imagen candidata, sin ACL ni base de datos. |
| deploy | publish_image | Publica el mismo digest verificado con el SHA completo del commit y guarda sus referencias en publication.env. No reconstruye la imagen. |

La candidata se identifica por pipeline y job. No es una imagen validada para consumo; se utiliza para compartir las capas entre jobs sin transferir varios GB como artifacts. Si falla un test, no se ejecuta la publicación de tags de consumo. Los artifacts pequeños de referencias y reportes caducan en una semana; esto no elimina imágenes del Registry.

El smoke check inicializa Django, carga el entry point paperless_ngx.parsers, verifica que el plugin usa el ParseError real, comprueba su descubrimiento por el registro de Paperless y los valores de score del plugin. No evalúa la selección entre todos los parsers internos, que requiere consultar la configuración en la base de datos, ni prueba la subida desde la SPA o el OCR remoto.

Los pipelines de ramas y Merge Requests del propio proyecto publican el tag por commit. Cuando existe un MR abierto, los siguientes pushes ejecutan solo su pipeline de MR. No se ejecutan pipelines de tags ni de MRs desde forks.

| Tag | Quién lo publica |
| --- | --- |
| SHA completo del commit | Todo pipeline exitoso de rama o MR del propio proyecto. |
| develop | Solo un pipeline exitoso de la rama develop. |
| latest | Solo un pipeline exitoso de la rama main. |

Para un despliegue reproducible se debe usar la referencia por digest de publication.env, no un alias mutable. El Dockerfile fija la base oficial de Paperless-ngx 3.2.1 por digest; su actualización requiere un cambio revisado. Las decisiones y el alcance revisado de la issue #2 están en [`docs/decisions.md`](docs/decisions.md), y el detalle completo del flujo, verificaciones, tags y requisitos en [`docs/pipeline-ci-cd.md`](docs/pipeline-ci-cd.md).

### Requisitos de GitLab

- Container Registry habilitado en el proyecto.
- Runners de GitLab.com con tag saas-linux-small-amd64 y minutos disponibles. Los jobs Docker requieren Docker-in-Docker privilegiado con certificados TLS compartidos en /certs/client; los runners hospedados compatibles proporcionan esa configuración.
- Autenticación automática mediante CI_REGISTRY_USER y CI_REGISTRY_PASSWORD del job. No hace falta un PAT ni variables de secretos manuales para publicar en el Registry del propio proyecto.
- La ruta se normaliza a minúsculas porque Docker no acepta mayúsculas en nombres de repositorios.

El repositorio auxiliar ci conserva candidatas, incluso de pruebas fallidas. Una política de limpieza del Registry queda como tarea operativa separada y debe conservar los tags/digests que estén en uso.

### Consumir la imagen publicada

El proyecto es privado. Para descargar desde otra máquina o un futuro servicio de Azure, crear un deploy token del proyecto con scope read_registry y guardar sus credenciales en el gestor de secretos del entorno, nunca en Git ni en el chat.

```bash
# GITLAB_REGISTRY_USER y GITLAB_REGISTRY_TOKEN se suministran de forma segura.
printf '%s' "$GITLAB_REGISTRY_TOKEN" |
  docker login registry.gitlab.com --username "$GITLAB_REGISTRY_USER" --password-stdin

# Copiar PUBLISHED_IMAGE_DIGEST desde publication.env del job publish_image.
export PAPERLESS_IMAGE='registry.gitlab.com/jala-university1/cohort-3/es.cssd-365.ga.t2.26.m2/se/group-01/paperless-legacy@sha256:<digest>'
docker compose pull webserver
docker compose up -d --no-build
```

Antes de levantar el stack se debe preparar `.env` y la red compartida como se indica en la siguiente sección. El pipeline no crea deploy tokens ni configura Azure.

## Construcción local opcional

```bash
docker build -t capstone/paperless-ngx-acl:local .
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
- PAPERLESS_ACL_SCORE: score del parser en el registro. Valor 20 gana al parser interno (10). Con 0, none u off, score() devuelve None y el monolito vuelve a Tesseract local sin reconstruir la imagen.

Cambiar `.env` no modifica el entorno de un contenedor que ya está corriendo. Para aplicar el rollback, establecer PAPERLESS_ACL_SCORE=0 y recrear el servicio; no basta con reiniciar el contenedor existente:

```bash
docker compose up -d --no-build --force-recreate webserver
```

La validación operacional de este rollback y de la ingesta desde la SPA queda fuera del alcance de la issue #2; sus condiciones de cierre son un pipeline verde y la imagen publicada.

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

El paquete se instala con pip install . (o -e para desarrollo); el entry point paperless_ngx.parsers queda registrado y el worker de Celery de Paperless-ngx lo descubre con la misma regla de importlib.metadata + score más alto que usa el monolito para sus parsers internos.

## Relación con el resto del sistema

1. Un documento se sube desde la SPA existente de Paperless-ngx (POST /api/documents/post_document/).
2. El worker de Celery descubre el plugin (score 20) y parse() llama a la ACL.
3. La ACL orquesta el trabajo contra la API OCR (RabbitMQ + PostgreSQL + MinIO + Scribe.js) en el repositorio ocr-service.
4. El texto y el PDF buscable vuelven por la misma llamada síncrona; el Worker OCR además publica el evento OcrCompleted para el futuro Microservicio de Búsqueda.
