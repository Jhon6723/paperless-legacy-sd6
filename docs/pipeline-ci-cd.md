# Pipeline CI/CD de la imagen Paperless-ngx + plugin

Este documento describe el estado completado del repositorio y el funcionamiento detallado del pipeline definido en `.gitlab-ci.yml`. Complementa al README (guía de uso) y a `docs/decisions.md` (decisión CI-001 y sus motivos).

## Estado completado (issue #2)

| Componente | Estado | Evidencia |
| --- | --- | --- |
| Plugin delgado `paperless_acl_parser` | Completo (issue #1) | ParserProtocol completo, mapeo de los 7 códigos de error a ParseError, rollback por score |
| Suite pytest | Completa | 21 tests en verde: 16 del plugin + 5 de la política de publicación |
| Imagen Docker extendida | Completa | Dockerfile sobre Paperless-ngx 3.2.1 fijada por digest, plugin instalado por pip |
| Stack legado local | Completo | docker-compose.yml con Paperless + Valkey + PostgreSQL y doble palanca de habilitación |
| Pipeline build -> test -> deploy | En producción | Primer pipeline de MR en verde (pipeline 3047592164, 2026-11-10) |
| Imagen en el Registry | Publicada | Tag por commit y referencia por digest verificables en el Container Registry del proyecto |
| Validación E2E de Strangler Fig | Fuera de alcance | Retirada de la issue #2 por decisión del usuario |

## Vista general del flujo

```text
push o Merge Request (mismo proyecto)
        │
        ▼
┌─ build ─────────────────────────────────────────────────┐
│ build_image                                             │
│  Dockerfile -> imagen candidata                         │
│  push a <repo>/ci:<pipeline_id>-<job_id>                │
│  emite CANDIDATE_IMAGE=<repo>/ci@sha256:... (dotenv)    │
└──────────────────────────────────────────────────────────┘
        │
        ▼ (dos jobs en paralelo, ambos bloqueantes)
┌─ test ──────────────────────────────────────────────────┐
│ unit_tests        │ smoke_image                         │
│  pytest (21)      │  pull de la candidata por digest    │
│  en python:slim   │  ejecuta ci/smoke_check.py dentro   │
│  sin Docker       │  de la imagen real, sin red         │
└──────────────────────────────────────────────────────────┘
        │ solo si ambos pasan
        ▼
┌─ deploy ────────────────────────────────────────────────┐
│ publish_image -> ci/publish.sh                          │
│  promueve el digest probado (sin reconstruir):          │
│    <repo>:<SHA completo del commit>                     │
│    <repo>:develop  (solo rama develop)                  │
│    <repo>:latest   (solo rama main)                     │
│  emite publication.env con tag y digest                 │
└──────────────────────────────────────────────────────────┘
```

## Reglas de disparo (workflow)

El bloque workflow del archivo define cuándo se crea un pipeline:

1. Eventos de Merge Request cuyo origen es el propio proyecto: ejecutan el pipeline de MR.
2. Eventos de Merge Request desde forks: no crean pipeline (los jobs con Docker-in-Docker tendrían credenciales de push sobre el Registry).
3. Push a una rama que ya tiene un MR abierto: no crea pipeline de rama (evita duplicar corridas sobre el mismo commit).
4. Cualquier otro push a rama: crea pipeline de rama.

No existen pipelines de tags. En la práctica esto significa que cada cambio en una feature corre una sola vez: en el MR si existe, o en la rama si aún no se abrió.

## Stage build: build_image

- Imagen del job docker:27.5.1-cli con servicio docker:27.5.1-dind con TLS en /certs/client.
- Autenticación con CI_REGISTRY_USER y CI_REGISTRY_PASSWORD, credenciales efímeras que GitLab genera por job. No se almacenan tokens personales.
- La ruta del Registry se normaliza a minúsculas (IMAGE_REPOSITORY) porque la ruta del proyecto contiene mayúsculas y Docker no las admite.
- Construye con --platform linux/amd64 y --provenance=false (la imagen se publica como manifiesto simple de una sola arquitectura).
- La etiqueta de la base Paperless-ngx está fijada por digest en el Dockerfile; rebuilds posteriores no arrastran cambios silenciosos de la imagen oficial.
- El contexto de build está limitado por `.dockerignore` a Dockerfile, pyproject.toml y src/, por lo que el `.env` local, tests y demás archivos nunca entran en la imagen.
- Sube la candidata al repositorio auxiliar `<proyecto>/ci` con tag `<pipeline_id>-<job_id>`. Este repositorio es un buffer interno entre jobs: las candidatas no son artefactos de consumo.
- Emite candidate.env como artifact dotenv con CANDIDATE_IMAGE=<repo>/ci@sha256:<digest>. Los jobs posteriores referencian el digest, nunca el tag, para que un tag sobrescrito no pueda cambiar lo que se verifica.

## Stage test: dos verificaciones bloqueantes

### unit_tests

- Corre en python:3.12-slim, sin servicio Docker y con dependencies: [] para no esperar al build.
- Instala el paquete con el extra test y ejecuta pytest con salida JUnit (report.xml) que GitLab muestra en la pestaña de tests del MR.
- Contenido (21 tests):
  - tests/test_config.py: parseo de variables PAPERLESS_ACL_*, reglas de habilitación y valores de rollback.
  - tests/test_parser.py: selección por score, contrato HTTP contra la ACL (con urlopen simulado, sin red), mapeo de todos los códigos de error del contrato y de fallos de red a ParseError.
  - tests/test_publication.py: la lógica de ci/publish.sh con un ejecutable docker simulado. Verifica que la promoción usa el digest exacto, que los alias develop/latest solo se publican desde sus ramas, y que un digest que no coincide aborta sin publicar nada.

### smoke_image

- Descarga la candidata por digest y ejecuta ci/smoke_check.py dentro de la imagen real con --network none (sin ACL, base de datos ni red externa).
- El script realiza, en orden:
  1. django.setup() con una clave de humo fija, para inicializar el monolito empaquetado.
  2. Carga el entry point paperless_ngx.parsers -> acl_ocr vía importlib.metadata: prueba que el pip install del Dockerfile registró el plugin.
  3. Verifica que ParseError del plugin es la clase real de documents.parsers y no el fallback standalone.
  4. Llama a get_parser_registry() del monolito y comprueba que Paperless descubre el plugin por sí mismo.
  5. Con PAPERLESS_ACL_URL y SCORE=20 comprueba que score() devuelve 20; con SCORE=0 comprueba que devuelve None.
- Limitación documentada: no evalúa la resolución entre todos los parsers (los parsers remotos internos consultan la configuración en base de datos) ni la ingesta real desde la SPA. Esa validación E2E quedó fuera del alcance de la issue.

## Stage deploy: publish_image y ci/publish.sh

- Solo corre si unit_tests y smoke_image terminan en verde; ninguno tiene allow_failure.
- dependencies: build_image hereda solo el dotenv CANDIDATE_IMAGE; la imagen no se reconstruye ni se copia como artifact.
- interruptible: false y resource_group: registry-publication serializan las publicaciones para evitar carreras sobre los alias.
- El script hace, en orden:
  1. docker buildx imagetools create --prefer-index=false --tag <repo>:<SHA completo> <candidata por digest>: operación de Registry que etiqueta el mismo manifiesto sin descargar ni reconstruir capas.
  2. docker buildx imagetools inspect del tag publicado y comparación del Digest resultante con el de la candidata. Si difieren, el job falla y no se genera evidencia de publicación.
  3. Alias por rama: develop solo si CI_COMMIT_BRANCH=develop, latest solo si CI_COMMIT_BRANCH=main. En MRs y features no se toca ningún alias.
  4. Escritura de publication.env con PUBLISHED_IMAGE (tag por commit) y PUBLISHED_IMAGE_DIGEST (referencia inmutable por digest), subida como artifact y como dotenv.

## Tags publicados y su semántica

| Referencia | Quién la publica | Uso recomendado |
| --- | --- | --- |
| `<repo>/ci:<pipeline>-<job>` | build_image | Buffer interno entre jobs; no consumir |
| `<repo>:<SHA completo>` | Todo pipeline exitoso (rama o MR del proyecto) | Trazabilidad por commit |
| `<repo>:develop` | Pipeline exitoso de develop | Última build de integración |
| `<repo>:latest` | Pipeline exitoso de main | Última build liberada |
| `<repo>@sha256:<digest>` | publication.env de cada deploy | Referencia inmutable recomendada para despliegues |

El pipeline del MR !2 ya publicó su primer artefacto consumible: tag por commit y digest sha256:f1f7bcd0be2c21e2c3303fc25abf37a9a480dabac58724652a4f554db628c9cb. Como era un MR, no se actualizó ningún alias.

## Seguridad

- Credenciales efímeras por job (CI_REGISTRY_USER/CI_REGISTRY_PASSWORD); nada de PATs ni tokens en el repositorio.
- Pipelines de forks deshabilitados por las reglas de workflow.
- Contexto de build minimizado por `.dockerignore`; los secretos locales (.env) no pueden entrar en la imagen.
- El smoke check corre con --network none y una PAPERLESS_SECRET_KEY de humo, no una clave real.
- Consumo externo: deploy token del proyecto con scope read_registry, creado manualmente en Settings -> Repository. El pipeline no lo crea ni lo necesita.

## Artifacts y ciclo de vida

| Artifact | Emisor | Contenido | Caducidad |
| --- | --- | --- | --- |
| candidate.env (dotenv) | build_image | Digest de la candidata | 1 semana |
| report.xml (junit) | unit_tests | Resultados pytest | 1 semana |
| publication.env | publish_image | Tag y digest publicados | 1 semana |

La caducidad aplica a los artifacts del job, no a las imágenes del Registry. Las candidatas del repositorio ci permanecen hasta configurar una política de limpieza (tarea operativa pendiente, fuera de esta issue).

## Requisitos de infraestructura

- Runners de GitLab.com con tag saas-linux-small-amd64 (declarado en default:tags) y minutos de compute disponibles.
- Docker-in-Docker con TLS para los tres jobs que extienden .docker.
- Container Registry habilitado en el proyecto.
- Una corrida completa tarda unos 4 minutos en los runners compartidos (la descarga inicial de la base de ~3,5 GB domina el build; las capas propias son milimétricas).

## Reproducción local de cada verificación

```bash
# Equivalente a unit_tests
python -m pip install ".[test]" && python -m pytest -v

# Equivalente al build local
docker build -t capstone/paperless-ngx-acl:local .

# Equivalente a smoke_image (sin red ni servicios)
docker run --rm -i --network none --entrypoint python \
  --env DJANGO_SETTINGS_MODULE=paperless.settings \
  --env PAPERLESS_SECRET_KEY=ci-smoke-check-only \
  capstone/paperless-ngx-acl:local - < ci/smoke_check.py

# Equivalente a la política de publish.sh (sin Docker real)
python -m pytest tests/test_publication.py -v
```

## Mapa de archivos del pipeline

| Archivo | Rol |
| --- | --- |
| `.gitlab-ci.yml` | Definición de stages, jobs, reglas de workflow y artifacts |
| `ci/smoke_check.py` | Verificación del plugin instalado dentro de la imagen real |
| `ci/publish.sh` | Promoción por digest, verificación y política de alias |
| `tests/test_publication.py` | Tests unitarios de publish.sh con Docker simulado |
| `.dockerignore` | Contexto de build reducido al paquete del plugin |
| `Dockerfile` | Imagen extendida sobre Paperless-ngx fijada por digest |
| `docs/decisions.md` | Decisión CI-001: motivos, cambio de alcance y límites |
| `README.md` | Guía de uso: pipeline, consumo de la imagen, rollback |
