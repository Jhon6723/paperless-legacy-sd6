# Paperless-ngx image with the ACL parser plugin pre-installed via pip.
# The plugin registers itself through the "paperless_ngx.parsers" entry point.
#
# Build:  docker build -t capstone/paperless-ngx-acl:latest .
FROM ghcr.io/paperless-ngx/paperless-ngx:latest

COPY pyproject.toml /opt/paperless-acl-parser/pyproject.toml
COPY src /opt/paperless-acl-parser/src
RUN pip install --no-cache-dir /opt/paperless-acl-parser
