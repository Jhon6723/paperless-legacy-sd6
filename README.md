# paperless-legacy

Repositorio del subsistema legado del Capstone: la imagen Docker extendida de Paperless-ngx y el plugin parser delgado (AclOcrParser) que delega el reconocimiento OCR en la Capa Anticorrupción (ACL) del microservicio OCR.

Este repositorio contiene el plugin Python, la definición de la imagen del monolito y la configuración del publicador de eventos legados. Los microservicios modernos y la orquestación del sistema se distribuyen en repositorios independientes del mismo grupo: ocr-service (API OCR, Worker, relay del outbox, RabbitMQ, MinIO, Keycloak, Kong y despliegue), acl-service (Capa Anticorrupción), search-service (API de búsqueda e indexador en Elasticsearch) y search-front-end (mini UI de búsqueda), siguiendo 12FA Factor I.

## Estructura

```text
paperless-legacy/
  Dockerfile                    # Paperless-ngx oficial + plugin instalado por pip
  .gitlab-ci.yml                # Build -> test -> publicación en GitLab Registry
  .dockerignore                 # Solo código y metadatos del paquete en el build
  docker-compose.yml            # Paperless-ngx + Valkey/Redis + PostgreSQL legado
  docker-compose.ocr-events.yml  # Integración con OCR y publicador de eventos legados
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

AclOcrParser implementa el contrato ParserProtocol de Paperless-ngx y se registra mediante el entry point paperless_ngx.parsers. No contiene lógica de OCR: traduce la llamada síncrona parse() en una petición HTTP POST /acl/v1/parse contra la ACL, propagando correlation_id (cabecera x-correlation-id y payload) y external_reference para trazabilidad, y devuelve texto, PDF buscable y número de páginas. Los errores de negocio se propagan como `ParseError`. Los fallos de infraestructura descritos en la sección de fallback pueden activar el parser nativo cuando `PAPERLESS_ACL_FALLBACK` está habilitado.

## Pipeline de la imagen

El flujo de `.gitlab-ci.yml` es build -> test -> deploy. Aquí deploy significa publicar una imagen; no despliega Paperless ni crea recursos en Azure.

| Stage | Jobs | Resultado |
| --- | --- | --- |
| build | build_image | Construye para linux/amd64 y sube una candidata al repositorio auxiliar ci del Registry. |
| test | unit_tests, smoke_image, http_integration | Ejecuta pytest, comprueba el plugin instalado y verifica contratos HTTP reales con PostgreSQL y Valkey efímeros. |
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

## Fallback al parser nativo

Si la ACL no está disponible, el plugin puede delegar el documento al parser nativo de Paperless-ngx (RasterisedDocumentParser) para que la ingesta no se detenga. El fallback está habilitado por defecto y se controla con PAPERLESS_ACL_FALLBACK; el valor false (o 0, off, no, none) restaura el comportamiento fail-fast.

Se activa ante fallos de infraestructura: errores de conexión o DNS, timeout, respuestas HTTP 5xx, una respuesta 200 cuyo cuerpo no es JSON válido y fallos del token provider. No se activa con errores de negocio 4xx como ENCRYPTED_PDF o UNSUPPORTED_MEDIA_TYPE, con una URL mal formada en PAPERLESS_ACL_URL ni cuando la ACL no está configurada; en esos casos se mantiene el ParseError actual.

Cada documento procesado por el camino legado deja un marcador en el directorio de scratch del contenedor, en la ruta `<scratch>/acl-legacy-markers/<md5>.json`. El nombre es el MD5 del archivo original (equivalente a Document.checksum) y el JSON contiene correlation_id, filename, error_code, reason, timestamp en UTC, parser y, cuando existe contexto de subida, upload_metadata con título, nombres y permisos. El flujo de publicación legado consume el marcador al asociar el resultado del OCR nativo con el documento guardado; el plugin solo elimina marcadores obsoletos cuando una ACL sana vuelve a procesar el mismo documento.

Para seguir un documento en los logs, usar el correlation_id que aparece tanto en la cabecera X-Correlation-Id enviada a la ACL como en el warning de degradación y en el log de finalización del fallback. Con la ACL caída por timeout, la ingesta espera hasta PAPERLESS_ACL_TIMEOUT antes de que arranque el OCR nativo; si la ACL está apagada por completo, el fallo de conexión es inmediato.

## Publicación de `OcrCompleted` desde el flujo legado

Cuando se guarda un documento procesado por el parser nativo tras un fallback, Paperless usa el marcador para asociar el resultado con el documento y encola `OcrCompleted` en la outbox. El servicio `paperless-ocr-events` publica los eventos pendientes en RabbitMQ. Si el broker está caído, el publicador reintenta y conserva el mismo `message_id`.

En el flujo moderno, el worker completa el OCR y `ocr-relay` publica `OcrCompleted`. Search consume los eventos de ambos flujos.

### Validación local del stack integrado

Con `ocr-service` y `paperless-legacy` en carpetas hermanas y el stack integrado en ejecución, revisa los logs desde `ocr-service`:

```powershell
docker compose -f docker-compose.yml -f ../paperless-legacy/docker-compose.ocr-events.yml logs paperless-webserver paperless-ocr-events
docker compose logs acl ocr-worker ocr-relay
```

Desde `search-service`, consulta el indexador:

```powershell
docker compose -f docker-compose.yml -f docker-compose.capstone.yml logs search-indexer
```

| Escenario | Resultado observado |
| --- | --- |
| Documento 3. Fallback con RabbitMQ detenido | Paperless guardó el documento y encoló `OcrCompleted`. Cuando volvió RabbitMQ, el publicador envió el mismo `message_id` y Search registró `indexed; acknowledged`. |
| Documento 6. OCR remoto con ACL activa | El worker completó el OCR, ACL devolvió el resultado y `ocr-relay` publicó el evento que Search indexó en el primer intento. En la ventana de logs revisada no apareció `Queued legacy OcrCompleted` para ese documento. |

## Variables de entorno del plugin

| Variable | Descripción | Defecto |
| --- | --- | --- |
| PAPERLESS_ACL_URL | URL base de la ACL | (vacío, deshabilita el plugin) |
| PAPERLESS_ACL_OAUTH_TOKEN_URL | Endpoint de tokens OAuth2 de Keycloak para autenticar llamadas a la ACL (ADR-0012) | (vacío) |
| PAPERLESS_ACL_OAUTH_CLIENT_ID / PAPERLESS_ACL_OAUTH_CLIENT_SECRET | Credenciales del cliente confidencial paperless-plugin (scope acl) | paperless-plugin / (vacío) |
| PAPERLESS_ACL_OAUTH_SCOPE / PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S | Scope OAuth2 y margen de renovación anticipada en segundos | acl / 15 |
| PAPERLESS_ACL_TOKEN | Fallback local/desarrollo con bearer estático cuando OAuth2 no está configurado | (vacío) |
| PAPERLESS_ACL_SCORE | Score del parser | 20 |
| PAPERLESS_ACL_FALLBACK | Fallback al parser nativo de Paperless-ngx cuando la ACL/OCR falla; false restaura el comportamiento fail-fast actual | true |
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
4. El texto y el PDF buscable vuelven por la misma llamada síncrona; el worker OCR completa el trabajo y `ocr-relay` publica `OcrCompleted` para el Microservicio de Búsqueda (Search).

## Pruebas de integración HTTP — Laboratorio E.7, ocr-service#51

La suite de `integration_tests/` inicia la aplicación Django real de la imagen 3.2.1 mediante LiveServerTestCase y realiza peticiones HTTP por sockets contra sus rutas, middleware, permisos, serializers y modelos originales. No registra controladores sustitutos ni usa el cliente HTTP interno de Django.

Requisitos del host: Python 3.11 o superior, Git y Docker CLI con acceso al daemon. No requiere instalar Django, pytest ni jsonschema en el host: usa las dependencias incluidas en la imagen fijada por el Dockerfile. La primera ejecución necesita acceso para descargar las imágenes base y de dependencias.

Desde la raíz de este repositorio:

```bash
python3 ci/http_integration.py --seed 51
```

El comando construye la imagen desde el checkout actual. Para reutilizar una imagen ya construida y verificar otro orden de ejecución:

```bash
python3 ci/http_integration.py --image capstone/paperless-ngx-acl:ci-local --seed 2026
```

La opción de reutilización comprueba la versión 3.2.1, pero no certifica que una etiqueta local corresponda al checkout. Para evidencia de entrega, usar la construcción predeterminada o el digest de la candidata de CI. Los reportes registran el ID inmutable de la imagen, el commit, los cambios locales y los hashes del código de pruebas.

### Aislamiento y límites

- Cada ejecución crea una red Docker interna y contenedores propios de PostgreSQL 16, Valkey 9 y Paperless, sin puertos publicados, bind mounts, red compartida del capstone ni lectura de archivos dotenv.
- Los datos y los archivos sintéticos viven en almacenamiento efímero. Django aplica las migraciones reales desde cero en una base de pruebas y aísla las fixtures entre casos.
- Las credenciales son aleatorias y exclusivas de la ejecución. Se prueba la autenticación Token real de Paperless y la denegación por permisos; no se afirma validar Keycloak/JWKS.
- La limpieza retira únicamente los IDs de contenedores y red creados por esa ejecución. No usa prune, no borra imágenes y no toca los volúmenes del Compose habitual.
- El plugin está instalado, pero su score está deshabilitado solo en el contenedor de pruebas. La subida comprueba el envío de una tarea real a Valkey y su identificador; no inicia Celery ni afirma haber terminado OCR. Los documentos usados para lectura y edición se crean como fixtures mediante el ORM.
- No ejecuta la SPA en un navegador ni certifica el recorrido ACL/OCR de las historias #52 y #47. Comprueba los contratos HTTP utilizados por la interfaz existente.

### Inventario y matriz de contratos

API v10 mediante la cabecera Accept. Salvo indicación contraria, las precondiciones son un usuario administrador autenticado, una etiqueta sintética y dependencias efímeras disponibles. Los IDs de documentos y etiquetas son enteros positivos, no UUID; el identificador de tarea de subida sí es UUID.

| Caso | Método y ruta | Precondición particular | Entrada | HTTP | Esquema o comprobación |
| --- | --- | --- | --- | --- | --- |
| HTTP-01 | GET /api/tags/ | Etiqueta existente | Sin cuerpo | 200 | tags, paginación y elementos |
| HTTP-02 | POST /api/tags/ | Nombre nuevo | Nombre, color hexadecimal y propietario | 201 | created_tag y persistencia exacta |
| HTTP-03 | DELETE /api/tags/{id}/ | Etiqueta creada por la suite | ID existente | 204 | Cuerpo vacío, ausencia en DB y GET posterior 404 |
| HTTP-04 | POST /api/tags/ | Usuario autenticado | Nombre vacío | 400 | validation_error y ausencia de inserción |
| HTTP-05 | GET /api/tags/ | Sin credenciales | Sin cuerpo | 401 | detail_error |
| HTTP-06 | GET /api/tags/ | Token no válido | Sin cuerpo | 401 | detail_error |
| HTTP-07 | GET /api/tags/{id}/ | ID inexistente | ID fuera de las fixtures | 404 | detail_error |
| HTTP-08 | GET /api/tags/ | Fallo inducido en consulta SQL de etiquetas | Sin cuerpo | 500 | HTML genérico, sin filtraciones; recuperación posterior 200 |
| HTTP-09 | GET /api/documents/ | Documento sintético existente | Sin cuerpo | 200 | documents, paginación y elementos |
| HTTP-10 | GET /api/documents/{id}/ | Documento sintético existente | ID existente | 200 | document y fecha conocida |
| HTTP-11 | PATCH /api/documents/{id}/ | Documento y etiqueta existentes | Título y lista de etiquetas | 200 | document y persistencia exacta |
| HTTP-12 | GET /api/documents/{id}/ | ID inexistente | ID fuera de las fixtures | 404 | detail_error |
| HTTP-13 | POST /api/documents/post_document/ | Broker disponible | Multipart sin documento | 400 | validation_error, sin tarea encolada |
| HTTP-14 | POST /api/documents/post_document/ | Broker real sin consumidor | PDF sintético multipart | 200 | task_id; mensaje real e ID coincidente en Valkey |
| HTTP-15 | GET /api/tasks/ | Tarea pendiente creada como fixture | Sin cuerpo | 200 | tasks, UUID, estado y fechas |
| HTTP-16 | POST /api/tags/ | Usuario autenticado sin permisos | Nombre nuevo | 403 | detail_error |

Los esquemas de `integration_tests/schemas.py` usan JSON Schema Draft 2020-12, campos obligatorios, tipos, rangos, enum de estados y formatos de fechas/UUID. Las fechas con hora se validan explícitamente para no depender de extras opcionales de jsonschema. Se permiten campos adicionales en respuestas exitosas para no rechazar ampliaciones compatibles; los errores detail tienen un contrato cerrado. Cinco pruebas negativas comprueban que los esquemas rechazan campos ausentes, tipos incorrectos, fechas inválidas, UUID ficticios y errores vacíos.

El 500 se obtiene interceptando una operación SELECT del adaptador de base de datos, no reemplazando la vista ni añadiendo una ruta de fallo. Se comprueban el manejo de errores original de Django y la recuperación al retirar el fallo. Paperless devuelve text/html para ese error inesperado: el esquema server_error valida la representación como cadena y se comprueban el tipo de contenido y la ausencia de trazas, secretos y contenido documental. No se cambia el backend para fabricar un envelope JSON. Esta excepción de formato queda registrada frente al requisito general de JSON del laboratorio.

### Evidencias y CI

Cada ejecución genera un directorio nuevo bajo `.artifacts/http-51/`:

| Archivo | Contenido |
| --- | --- |
| `environment.json` | Versión, imagen, commit, estado del checkout, hashes y seed |
| `results.json` | Resultado por test, peticiones, estados y validación de contratos |
| `matrix.md` | Matriz ejecutada con IDs de casos enlazables al inventario anterior |
| `junit.xml` | Resultado para CI y herramientas de informes |
| `console.log` | Salida completa de migraciones y pruebas; el traceback del fallo inducido es esperado en el servidor, nunca en la respuesta |
| `build.log` | Construcción de la imagen, cuando corresponde |

El comando falla ante errores, tests omitidos, ausencia de casos esperados o falta de cualquiera de los siete códigos requeridos. No existe una opción de éxito sin pruebas. La matriz solo marca PASS cuando la respuesta está validada y el test completo termina correctamente.

El job http_integration de `.gitlab-ci.yml` prueba el mismo digest candidato que smoke_image y bloquea la publicación si falla. Conserva los informes durante una semana. Para el PDF, descargar y preservar esos artifacts junto con el enlace al pipeline y commit antes de su vencimiento; los reportes locales están ignorados por Git y no se publican automáticamente.
