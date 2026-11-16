from copy import deepcopy
from unittest import TestCase

from jsonschema import ValidationError

from integration_tests.schemas import SCHEMAS, validate_response


class SchemaRegressionTests(TestCase):
    def tag(self):
        return {
            "id": 1, "slug": "tag", "name": "Tag", "color": "#abcdef",
            "text_color": "#000000", "match": "", "matching_algorithm": 1,
            "is_insensitive": True, "is_inbox_tag": False, "document_count": 0,
            "owner": 1, "children": [],
        }

    def test_nested_tags_validate_inside_pagination(self):
        tag = self.tag()
        tag["children"] = [self.tag()]
        page = {"count": 1, "next": None, "previous": None, "results": [tag]}
        validate_response("tags", page)
        tag["children"][0]["id"] = "not-an-integer"
        with self.assertRaises(ValidationError):
            validate_response("tags", page)

    def test_missing_and_wrong_fields_are_rejected(self):
        for field in SCHEMAS["tag"]["required"]:
            with self.subTest(field=field):
                tag = self.tag()
                del tag[field]
                with self.assertRaises(ValidationError):
                    validate_response("tag", tag)
        for field, value in (("id", True), ("color", "red"), ("owner", "user")):
            with self.subTest(field=field):
                tag = self.tag()
                tag[field] = value
                with self.assertRaises(ValidationError):
                    validate_response("tag", tag)

    def test_invalid_dates_and_timestamps_are_rejected(self):
        document = {
            "id": 1, "title": "Test", "content": "", "tags": [],
            "created": "2026-01-15", "added": "2026-01-15T12:00:00Z",
            "modified": "2026-01-15T12:00:00Z", "correspondent": None,
            "document_type": None, "storage_path": None, "owner": 1,
        }
        validate_response("document", document)
        for field, value in (("created", "2026-02-30"), ("added", "not-a-date"), ("modified", "")):
            with self.subTest(field=field):
                invalid = deepcopy(document)
                invalid[field] = value
                with self.assertRaises(ValidationError):
                    validate_response("document", invalid)

    def test_invalid_task_identifiers_are_rejected(self):
        for value in ("", "job-uuid-5678", 123):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                validate_response("task_id", value)

    def test_error_payloads_require_messages(self):
        for name, payload in (
            ("detail_error", {}), ("detail_error", {"detail": ""}),
            ("validation_error", {}), ("validation_error", {"name": []}),
        ):
            with self.subTest(schema=name, payload=payload), self.assertRaises(ValidationError):
                validate_response(name, payload)
