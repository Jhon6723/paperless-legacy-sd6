import json
import secrets
import uuid
from datetime import date
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.db.backends.utils import CursorWrapper
from django.test import LiveServerTestCase, override_settings
from documents.models import Document, PaperlessTask, Tag
from redis import Redis
from rest_framework.authtoken.models import Token

from integration_tests.schemas import validate_response


def synthetic_pdf():
    stream = b"BT /F1 12 Tf 20 100 Td (LAB51 SYNTHETIC DOCUMENT) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode(),
    )
    return bytes(pdf)


@override_settings(DEBUG=False, DEBUG_PROPAGATE_EXCEPTIONS=False)
class PaperlessHttpContracts(LiveServerTestCase):
    def setUp(self):
        self.assertEqual(settings.DATABASES["default"]["HOST"], "db")
        self.assertEqual(settings.DATABASES["default"]["NAME"], "test_lab51")
        self.assertEqual(settings.CELERY_BROKER_URL, "redis://broker:6379/0")
        self.broker = Redis.from_url(settings.CELERY_BROKER_URL)
        self.broker.flushdb()
        self.addCleanup(self.broker.close)
        self.user = get_user_model().objects.create_superuser(
            username="lab51-user", password=secrets.token_urlsafe(32),
        )
        self.token = Token.objects.create(user=self.user).key
        self.tag = Tag.objects.create(name="Lab 51", color="#123456", owner=self.user)
        self.requests = []
        self.opener = build_opener(ProxyHandler({}))

    def request(self, case, method, path, status, schema=None, body=None, token=True,
                content_type="application/json"):
        headers = {"Accept": "application/json; version=10"}
        input_summary = "Sin cuerpo"
        if token:
            headers["Authorization"] = f"Token {self.token if token is True else token}"
        if body is not None:
            headers["Content-Type"] = content_type
            if content_type == "application/json":
                input_summary = json.dumps(body, ensure_ascii=False)
                body = json.dumps(body).encode()
            else:
                input_summary = "Multipart: PDF sintético lab51.pdf" if case == "HTTP-14" else "Multipart sin documento"
        request = Request(self.live_server_url + path, data=body, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=20)
        except HTTPError as error:
            response = error
        with response:
            actual_status = response.status
            raw = response.read()
            actual_type = response.headers.get_content_type()
        record = {
            "case": case, "method": method, "path": path, "expected_status": status,
            "actual_status": actual_status, "schema": schema, "validated": False,
            "content_type": actual_type,
            "input": input_summary,
            "preconditions": {
                "HTTP-05": "Sin credenciales",
                "HTTP-06": "Token inválido",
                "HTTP-08": "Administrador; fallo SQL inducido en etiquetas",
                "HTTP-08-recovered": "Administrador; fallo SQL retirado",
                "HTTP-16": "Usuario autenticado sin permisos",
            }.get(case, "Administrador autenticado; fixtures aisladas del caso"),
        }
        self.requests.append(record)
        self.assertEqual(actual_status, status)
        if status == 204:
            self.assertEqual(raw, b"")
            payload = None
        else:
            if schema == "server_error":
                self.assertEqual(actual_type, "text/html")
                payload = raw.decode()
            else:
                self.assertEqual(actual_type, "application/json")
                payload = json.loads(raw)
            validate_response(schema, payload)
        if status >= 400:
            for forbidden in (
                self.token, settings.SECRET_KEY, "lab51-injected-db-failure",
                "Traceback (most recent call last)", "django.db.utils",
                'name="traceback"', 'id="traceback"', "SYNTHETIC_PRIVATE_CONTENT",
            ):
                self.assertNotIn(forbidden.encode(), raw)
        record["validated"] = True
        return payload

    def document(self):
        return Document.objects.create(
            title="Documento de prueba", content="SYNTHETIC_PRIVATE_CONTENT",
            checksum=secrets.token_hex(32), mime_type="application/pdf",
            created=date(2026, 1, 15), owner=self.user,
        )

    def test_01_list_tags(self):
        data = self.request("HTTP-01", "GET", "/api/tags/", 200, "tags")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["id"], self.tag.pk)

    def test_02_create_tag(self):
        data = self.request(
            "HTTP-02", "POST", "/api/tags/", 201, "created_tag",
            body={"name": "Nueva etiqueta", "color": "#abcdef", "owner": self.user.pk},
        )
        persisted = Tag.objects.get(pk=data["id"])
        self.assertEqual((persisted.name, data["name"]), ("Nueva etiqueta", "Nueva etiqueta"))
        self.assertEqual(data["color"], "#abcdef")
        self.assertEqual(data["owner"], self.user.pk)

    def test_03_delete_tag(self):
        path = f"/api/tags/{self.tag.pk}/"
        self.request("HTTP-03", "DELETE", path, 204)
        self.assertFalse(Tag.objects.filter(pk=self.tag.pk).exists())
        self.request("HTTP-03-after", "GET", path, 404, "detail_error")

    def test_04_invalid_tag(self):
        data = self.request(
            "HTTP-04", "POST", "/api/tags/", 400, "validation_error", body={"name": ""},
        )
        self.assertIn("name", data)
        self.assertEqual(Tag.objects.count(), 1)

    def test_05_missing_credentials(self):
        self.request("HTTP-05", "GET", "/api/tags/", 401, "detail_error", token=False)

    def test_06_invalid_credentials(self):
        self.request("HTTP-06", "GET", "/api/tags/", 401, "detail_error", token="0" * 40)

    def test_07_missing_tag(self):
        self.request("HTTP-07", "GET", "/api/tags/2147483647/", 404, "detail_error")

    def test_08_database_failure(self):
        execute = CursorWrapper.execute
        failures = []

        def fail_tag_query(cursor, sql, params=None):
            if sql.lstrip().upper().startswith("SELECT") and '"documents_tag"' in sql:
                failures.append(True)
                raise OperationalError("lab51-injected-db-failure")
            return execute(cursor, sql, params)

        with patch.object(CursorWrapper, "execute", fail_tag_query):
            self.request("HTTP-08", "GET", "/api/tags/", 500, "server_error")
        self.assertTrue(failures)
        self.request("HTTP-08-recovered", "GET", "/api/tags/", 200, "tags")

    def test_09_list_documents(self):
        document = self.document()
        data = self.request("HTTP-09", "GET", "/api/documents/", 200, "documents")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["id"], document.pk)

    def test_10_get_document(self):
        document = self.document()
        data = self.request(
            "HTTP-10", "GET", f"/api/documents/{document.pk}/", 200, "document",
        )
        self.assertEqual(data["content"], document.content)
        self.assertEqual(data["created"], "2026-01-15")

    def test_11_update_document(self):
        document = self.document()
        data = self.request(
            "HTTP-11", "PATCH", f"/api/documents/{document.pk}/", 200, "document",
            body={"title": "Título actualizado", "tags": [self.tag.pk]},
        )
        document.refresh_from_db()
        self.assertEqual(data["title"], document.title)
        self.assertEqual(data["title"], "Título actualizado")
        self.assertEqual(data["tags"], [self.tag.pk])
        self.assertEqual(list(document.tags.values_list("pk", flat=True)), [self.tag.pk])

    def test_12_missing_document(self):
        self.request("HTTP-12", "GET", "/api/documents/2147483647/", 404, "detail_error")

    def test_13_invalid_upload(self):
        boundary = uuid.uuid4().hex
        body = f"--{boundary}--\r\n".encode()
        data = self.request(
            "HTTP-13", "POST", "/api/documents/post_document/", 400, "validation_error",
            body=body, content_type=f"multipart/form-data; boundary={boundary}",
        )
        self.assertIn("document", data)
        self.assertEqual(self.broker.llen("celery"), 0)

    def test_14_upload_enqueues_real_task(self):
        boundary = uuid.uuid4().hex
        pdf = synthetic_pdf()
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
            f"filename=\"lab51.pdf\"\r\nContent-Type: application/pdf\r\n\r\n".encode()
            + pdf + f"\r\n--{boundary}--\r\n".encode()
        )
        task_id = self.request(
            "HTTP-14", "POST", "/api/documents/post_document/", 200, "task_id",
            body=body, content_type=f"multipart/form-data; boundary={boundary}",
        )
        self.assertEqual(self.broker.llen("celery"), 1)
        message = json.loads(self.broker.lindex("celery", 0))
        self.assertEqual(message["headers"]["id"], task_id)
        self.assertEqual(message["headers"]["task"], "documents.tasks.consume_file")
        self.assertEqual(Document.objects.count(), 0)

    def test_15_tasks(self):
        task = PaperlessTask.objects.create(
            task_id=str(uuid.uuid4()), task_type=PaperlessTask.TaskType.CONSUME_FILE,
            trigger_source=PaperlessTask.TriggerSource.WEB_UI, owner=self.user,
        )
        data = self.request("HTTP-15", "GET", "/api/tasks/", 200, "tasks")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["task_id"], task.task_id)
        self.assertEqual(data["results"][0]["status"], "pending")

    def test_16_insufficient_permissions(self):
        user = get_user_model().objects.create_user(
            username="lab51-restricted", password=secrets.token_urlsafe(32),
        )
        token = Token.objects.create(user=user).key
        self.request(
            "HTTP-16", "POST", "/api/tags/", 403, "detail_error",
            body={"name": "No autorizada"}, token=token,
        )
