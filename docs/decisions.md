# Decisiones de entrega de paperless-legacy

## CI-001: Pipeline y publicación de la imagen

- Estado: aceptado por solicitud del usuario para la issue #2.
- Flujo: build -> test -> deploy mediante GitLab CI/CD.
- Alcance de deploy: publicación en el GitLab Container Registry del proyecto, no despliegue de aplicaciones en Azure.

### Cambio de alcance

La issue #2 pedía inicialmente construir la imagen y validar Strangler Fig desde la SPA y Celery. El usuario limitó la aceptación a un pipeline verde y la imagen publicada. Se conservan pytest y un smoke check bloqueantes; la ingesta E2E y el rollback operacional no son condiciones de cierre. El backlog local y la issue remota reflejan este cambio.

### Transferencia entre jobs

La imagen base local ocupa aproximadamente 3,5 GB sin comprimir. Pasarla como artifact implicaría transferencias grandes y depender de límites de tamaño de GitLab. Por ello, build publica una candidata en el repositorio auxiliar ci, identificada por pipeline y job. Los jobs siguientes usan su digest, no el tag mutable.

El stage test ejecuta pytest y verifica el plugin instalado dentro de la candidata. Deploy promueve exactamente el digest probado mediante operaciones de Registry, sin recompilar ni descargar toda la imagen. Una candidata no es una imagen validada; solo los tags publicados por deploy se destinan al consumo.

### Versionado y permisos

- La imagen base oficial de Paperless-ngx 3.2.1 queda fijada por digest.
- El tag de consumo utiliza el SHA completo del commit; para fijar un artefacto exacto se recomienda el digest registrado en publication.env.
- El alias develop solo se publica desde develop; latest solo desde main. Esto corrige la propuesta anterior de compartir latest entre ambas ramas, que permitiría sobrescribir una release con una build de integración.
- Las publicaciones se serializan con un resource group; los alias siguen siendo referencias mutables, no una garantía de orden cronológico ante reintentos.
- Los jobs usan las credenciales efímeras del Registry proporcionadas por GitLab. El consumo externo privado usa un deploy token con alcance read_registry.
- No se ejecutan pipelines de MRs desde forks; el pipeline admite ramas y MRs del propio proyecto.

### Límites operativos

Se requieren runners compatibles con Docker-in-Docker privilegiado y TLS. No se modifican runners, permisos, cuotas ni políticas de limpieza automáticamente. Las candidatas deben gestionarse después mediante una política de retención acordada; no se borran imágenes como parte de esta implementación.

La conmutación de configuración no exige reconstruir la imagen, pero cambiar `.env` requiere recrear el contenedor para actualizar sus variables de entorno. La documentación anterior que prometía aplicar ese cambio sin reiniciar el proceso se corrige en `README.md`.

## CI-002: Contratos HTTP del legado para ocr-service#51

- La historia se sigue en ocr-service, pero la suite específica vive en paperless-legacy porque ejercita la API Django que consume la SPA existente. No se incorpora código del legado dentro del servicio OCR.
- Se usa LiveServerTestCase con HTTP real, PostgreSQL y Valkey efímeros. No se sustituyen las vistas, autenticación ni serializers del monolito; el fallo 500 se induce únicamente en una operación del adaptador de base de datos dentro del test.
- Se respeta la API v10 de Paperless 3.2.1: la subida devuelve 200 con un UUID de tarea; los 201/204 proceden de crear y eliminar etiquetas. El contrato OCR continúa devolviendo 202 y no se inventa un DELETE de jobs.
- El requisito general de esquemas JSON se adapta al 500 inesperado del legado: Django devuelve HTML genérico con DEBUG deshabilitado. Se valida esa representación y la ausencia de información sensible, sin modificar el contrato de producción para obtener un JSON artificial.
- El plugin permanece instalado y deshabilitado solo en la suite para aislar SPA/API del pipeline OCR. Se comprueba el encolado real, no la ejecución Celery/OCR. La autenticación nativa de Paperless no acredita Keycloak.
- El nuevo job HTTP es bloqueante en el stage test y usa la candidata por digest. Los reportes, límites, inventario de endpoints y comando reproducible están documentados en `README.md`.

## RES-001: Fallback al parser nativo del legado

- Estado: propuesto, pendiente de confirmación del equipo.
- La restricción del Product Owner sobre el uso de Tesseract aplica al servicio OCR nuevo y no a este fallback del subsistema legado, que reutiliza el parser nativo de Paperless-ngx.
- El índice de búsqueda de Paperless 3.2.1 es Tantivy; los documentos procesados por el camino legado siguen siendo buscables por el índice del monolito.
- Los documentos procesados por el camino legado no pasan por el contrato ADR-0015 hacia ocr-service ni search-service. El evento de compatibilidad debe usar el marcador para completar metadatos y permisos.
- Una URL mal formada en PAPERLESS_ACL_URL no activa el fallback; se trata como un error de configuración.
- El marcador guarda upload_metadata (títulos, nombres y permisos) en el directorio de scratch del contenedor y debe borrarlo quien lo consuma.
