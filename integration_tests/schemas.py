import re
from datetime import datetime

from jsonschema import Draft202012Validator, FormatChecker


IDENTIFIER = {"type": "integer", "minimum": 1}
NULLABLE_IDENTIFIER = {"anyOf": [IDENTIFIER, {"type": "null"}]}
DETAIL_ERROR = {
    "type": "object",
    "required": ["detail"],
    "properties": {"detail": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}
VALIDATION_ERROR = {
    "type": "object",
    "minProperties": 1,
    "additionalProperties": {
        "type": "array",
        "minItems": 1,
        "items": {"type": "string", "minLength": 1},
    },
}
TAG = {
    "$id": "urn:lab51:tag",
    "type": "object",
    "required": [
        "id", "slug", "name", "color", "text_color", "match", "matching_algorithm",
        "is_insensitive", "is_inbox_tag", "document_count", "owner",
    ],
    "properties": {
        "id": IDENTIFIER,
        "slug": {"type": "string", "minLength": 1},
        "name": {"type": "string", "minLength": 1},
        "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
        "text_color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
        "match": {"type": "string"},
        "matching_algorithm": {"type": "integer", "enum": [0, 1, 2, 3, 4, 5, 6]},
        "is_insensitive": {"type": "boolean"},
        "is_inbox_tag": {"type": "boolean"},
        "document_count": {"type": "integer", "minimum": 0},
        "owner": NULLABLE_IDENTIFIER,
        "user_can_change": {"type": "boolean"},
        "parent": NULLABLE_IDENTIFIER,
        "children": {"type": "array", "items": {"$ref": "#"}},
    },
}
DOCUMENT = {
    "type": "object",
    "required": [
        "id", "title", "content", "tags", "created", "added", "modified",
        "correspondent", "document_type", "storage_path", "owner",
    ],
    "properties": {
        "id": IDENTIFIER,
        "title": {"type": "string", "maxLength": 128},
        "content": {"type": "string"},
        "tags": {"type": "array", "uniqueItems": True, "items": IDENTIFIER},
        "created": {"type": "string", "format": "date"},
        "added": {"type": "string", "format": "date-time"},
        "modified": {"type": "string", "format": "date-time"},
        "correspondent": NULLABLE_IDENTIFIER,
        "document_type": NULLABLE_IDENTIFIER,
        "storage_path": NULLABLE_IDENTIFIER,
        "owner": NULLABLE_IDENTIFIER,
        "page_count": {"anyOf": [IDENTIFIER, {"type": "null"}]},
        "original_file_name": {"type": ["string", "null"]},
        "archived_file_name": {"type": ["string", "null"]},
    },
}
TASK_ID = {"type": "string", "format": "uuid"}
TASK = {
    "type": "object",
    "required": [
        "id", "task_id", "task_type", "trigger_source", "status", "date_created",
        "date_started", "date_done", "acknowledged", "owner",
    ],
    "properties": {
        "id": IDENTIFIER,
        "task_id": TASK_ID,
        "task_type": {"enum": [
            "consume_file", "train_classifier", "sanity_check", "index_optimize",
            "mail_fetch", "llm_index", "empty_trash", "check_workflows", "bulk_update",
            "reprocess_document", "build_share_link", "bulk_delete", "apply_ai_suggestions",
        ]},
        "trigger_source": {"enum": [
            "scheduled", "web_ui", "api_upload", "folder_consume", "email_consume", "system", "manual",
        ]},
        "status": {"enum": ["pending", "started", "success", "failure", "revoked"]},
        "date_created": {"type": "string", "format": "date-time"},
        "date_started": {"type": ["string", "null"], "format": "date-time"},
        "date_done": {"type": ["string", "null"], "format": "date-time"},
        "duration_seconds": {"type": ["number", "null"], "minimum": 0},
        "wait_time_seconds": {"type": ["number", "null"], "minimum": 0},
        "acknowledged": {"type": "boolean"},
        "owner": NULLABLE_IDENTIFIER,
        "related_document_ids": {"type": "array", "items": IDENTIFIER},
    },
}
SERVER_ERROR = {
    "type": "string",
    "minLength": 1,
    "pattern": "(?i)server error",
}


def page_of(item):
    return {
        "type": "object",
        "required": ["count", "next", "previous", "results"],
        "properties": {
            "count": {"type": "integer", "minimum": 0},
            "next": {"type": ["string", "null"], "format": "uri"},
            "previous": {"type": ["string", "null"], "format": "uri"},
            "results": {"type": "array", "items": item},
        },
    }


SCHEMAS = {
    "tag": TAG,
    "created_tag": {
        **TAG,
        "$id": "urn:lab51:created-tag",
        "required": [field for field in TAG["required"] if field != "document_count"],
    },
    "tags": page_of(TAG),
    "document": DOCUMENT,
    "documents": page_of(DOCUMENT),
    "detail_error": DETAIL_ERROR,
    "validation_error": VALIDATION_ERROR,
    "task_id": TASK_ID,
    "tasks": page_of(TASK),
    "server_error": SERVER_ERROR,
}
FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time", raises=ValueError)
def is_timestamp(value):
    if not isinstance(value, str):
        return True
    return bool(
        re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value)
        and datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    )


def validate_response(name, payload):
    validator = Draft202012Validator(SCHEMAS[name], format_checker=FORMAT_CHECKER)
    validator.validate(payload)
