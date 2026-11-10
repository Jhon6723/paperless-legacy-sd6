# Paperless-ngx image with the ACL parser plugin pre-installed via pip.
# The plugin registers itself through the "paperless_ngx.parsers" entry point.
#
# Build:  docker build -t capstone/paperless-ngx-acl:local .
# Paperless-ngx 3.2.1; pin the digest so rebuilding does not silently change it.
FROM ghcr.io/paperless-ngx/paperless-ngx@sha256:5fa76604a81df6945086e0837b14b56543d137e8ce4f311cc5d9ebe907e74e79

COPY pyproject.toml /opt/paperless-acl-parser/pyproject.toml
COPY src /opt/paperless-acl-parser/src
# The pinned base already supplies setuptools >= 68; no build-time download needed.
RUN pip install --no-cache-dir --no-build-isolation /opt/paperless-acl-parser
