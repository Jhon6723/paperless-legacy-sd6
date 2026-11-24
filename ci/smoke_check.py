"""Check the installed plugin inside the real image, without external services."""

import os
import sys
from pathlib import Path
from importlib import import_module
from importlib.metadata import entry_points

# Preserve the container working directory in Python's import path.
sys.path.insert(0, os.getcwd())

# Configure Django before initializing it.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "paperless.settings")

import django

django.setup()

plugins = list(entry_points(group="paperless_ngx.parsers", name="acl_ocr"))
assert len(plugins) == 1, f"Expected one acl_ocr entry point, found {plugins}"
parser_class = plugins[0].load()

# Paperless imports must happen after Django has initialized its app registry.
real_parse_error = import_module("documents.parsers").ParseError
parser = import_module("paperless_acl_parser.parser")
registry = import_module("paperless.parsers.registry").get_parser_registry()

assert parser.ParseError is real_parse_error, "Plugin is using the standalone fallback"
assert parser_class in registry.all_parsers(), "Paperless did not discover the plugin"

os.environ["PAPERLESS_ACL_URL"] = "http://acl.invalid:3010"
os.environ["PAPERLESS_ACL_SCORE"] = "20"
assert parser_class.score("application/pdf", "smoke.pdf") == 20

os.environ["PAPERLESS_ACL_SCORE"] = "0"
assert parser_class.score("application/pdf", "smoke.pdf") is None

print("OK: installed entry point, real ParseError, registry discovery and score toggle")
