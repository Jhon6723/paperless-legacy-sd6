import json
import os
import sys
import time
import unittest
from importlib.metadata import version
from pathlib import Path
from xml.etree import ElementTree


def main():
    if os.environ.get("LAB51_ISOLATED") != "1":
        raise RuntimeError("Esta suite solo puede ejecutarse en el entorno efímero de ci/http_integration.py")
    for name in ("PAPERLESS_DATA_DIR", "PAPERLESS_MEDIA_ROOT", "PAPERLESS_CONSUMPTION_DIR"):
        path = Path(os.environ[name])
        if not path.is_relative_to("/tmp/lab51"):
            raise RuntimeError("Los datos de prueba deben vivir en /tmp/lab51")
        path.mkdir(parents=True, exist_ok=True)
    (Path(os.environ["PAPERLESS_DATA_DIR"]) / "log").mkdir(exist_ok=True)
    os.environ["DJANGO_SETTINGS_MODULE"] = "paperless.settings"
    import django
    django.setup()
    from django.conf import settings
    from django.test.runner import DiscoverRunner
    if (
        settings.DATABASES["default"]["HOST"] != "db"
        or settings.DATABASES["default"]["NAME"] != "lab51"
        or settings.CELERY_BROKER_URL != "redis://broker:6379/0"
        or settings.DEBUG
    ):
        raise RuntimeError("Configuración de aislamiento inválida")
    rows = []

    class EvidenceResult(unittest.TextTestResult):
        def startTest(self, test):
            self.started = time.monotonic()
            super().startTest(test)

        def stopTest(self, test):
            if not any(row["test"] == test.id() for row in rows):
                self.record(test, "error")
            super().stopTest(test)

        def record(self, test, outcome):
            rows.append({
                "test": test.id(), "outcome": outcome,
                "seconds": round(time.monotonic() - self.started, 4),
                "requests": getattr(test, "requests", []),
            })

        def addSuccess(self, test):
            self.record(test, "passed")
            super().addSuccess(test)

        def addFailure(self, test, error):
            self.record(test, "failed")
            super().addFailure(test, error)

        def addError(self, test, error):
            self.record(test, "error")
            super().addError(test, error)

        def addSkip(self, test, reason):
            self.record(test, "skipped")
            super().addSkip(test, reason)

    class EvidenceRunner(DiscoverRunner):
        def get_resultclass(self):
            return EvidenceResult

    failures = 1
    try:
        failures = EvidenceRunner(
            verbosity=2, interactive=False, shuffle=int(os.environ["LAB51_SEED"]),
        ).run_tests(["integration_tests.test_api", "integration_tests.test_schemas"])
    finally:
        output = Path("/artifacts")
        output.mkdir(exist_ok=True)
        output.joinpath("results.json").write_text(json.dumps({
            "api_version": "10", "seed": os.environ["LAB51_SEED"],
            "runtime": {
                "python": sys.version.split()[0], "django": version("Django"),
                "jsonschema": version("jsonschema"),
            },
            "scope": "Django LiveServer + PostgreSQL + Valkey; sin navegador ni Worker OCR/Celery",
            "tests": rows,
        }, indent=2) + "\n")
        suite = ElementTree.Element("testsuite", name="Paperless HTTP contracts", tests=str(len(rows)))
        suite.set("failures", str(sum(row["outcome"] != "passed" for row in rows)))
        matrix = [
            "# Matriz ejecutada — Lab E.7 / #51", "",
            "| Caso | Test | Método | Ruta | Precondiciones | Entrada | HTTP esperado | HTTP recibido | Contrato | Resultado |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            case = ElementTree.SubElement(suite, "testcase", name=row["test"], time=str(row["seconds"]))
            if row["outcome"] != "passed":
                ElementTree.SubElement(case, "failure", message=row["outcome"])
            for request in row["requests"]:
                valid = request["validated"] and row["outcome"] == "passed"
                input_summary = request["input"].replace("|", "\\|")
                matrix.append(
                    f'| {request["case"]} | {row["test"].rsplit(".", 1)[-1]} | '
                    f'{request["method"]} | {request["path"]} | {request["preconditions"]} | '
                    f'{input_summary} | {request["expected_status"]} | '
                    f'{request["actual_status"]} | {request["schema"] or "cuerpo vacío"} | '
                    f'{"PASS" if valid else "FAIL"} |',
                )
        output.joinpath("matrix.md").write_text("\n".join(matrix) + "\n")
        ElementTree.ElementTree(suite).write(output / "junit.xml", encoding="unicode", xml_declaration=True)
    required = {200, 201, 204, 400, 401, 404, 500}
    covered = {
        request["actual_status"] for row in rows if row["outcome"] == "passed"
        for request in row["requests"] if request["validated"]
    }
    expected_cases = {f"HTTP-{index:02d}" for index in range(1, 17)}
    executed_cases = {
        request["case"] for row in rows if row["outcome"] == "passed"
        for request in row["requests"] if request["validated"]
    }
    return int(bool(
        failures or not rows or any(row["outcome"] != "passed" for row in rows)
        or not required.issubset(covered) or not expected_cases.issubset(executed_cases)
    ))


if __name__ == "__main__":
    sys.exit(main())
