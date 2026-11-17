import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
POSTGRES = "docker.io/postgres:16-alpine"
VALKEY = "docker.io/valkey/valkey:9-alpine"


class DockerSession:
    def __init__(self, run_id):
        self.run_id = run_id
        self.containers = []
        self.network = None

    def command(self, *args, timeout=120, env=None):
        result = subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=timeout, env=env,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return result.stdout.strip()

    def create(self, name, image, *args, command=(), env=None):
        container = self.command(
            "create", "--name", f"{self.run_id}-{name}",
            "--label", f"lab51.run={self.run_id}",
            "--network", self.network, "--network-alias", name,
            *args, image, *command, env=env,
        )
        self.containers.append(container)
        return container

    def wait(self, container, *probe):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            result = subprocess.run(
                ["docker", "exec", container, *probe],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError("La dependencia efímera no alcanzó readiness en 90 segundos")

    def close(self):
        errors = []
        for container in reversed(self.containers):
            try:
                self.command("rm", "--force", "--volumes", container)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                errors.append(str(error))
        if self.network:
            try:
                self.command("network", "rm", self.network)
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError("No se pudo retirar infraestructura de esta ejecución: " + "; ".join(errors))


def run(args):
    run_id = "lab51-" + secrets.token_hex(6)
    output = (args.artifacts_dir or ROOT / ".artifacts" / "http-51" / run_id).resolve()
    output.mkdir(parents=True, exist_ok=False)
    session = DockerSession(run_id)
    test_container = None
    try:
        image = args.image
        if not image:
            print("Construyendo la imagen desde el checkout actual...", flush=True)
            build = subprocess.run(
                ["docker", "build", "--tag", f"{run_id}:test", "."],
                cwd=ROOT, capture_output=True, text=True, timeout=900,
            )
            output.joinpath("build.log").write_text(build.stdout + build.stderr)
            if build.returncode:
                raise RuntimeError(f"La imagen no se construyó; revisar {output / 'build.log'}")
            image = f"{run_id}:test"
        image_id = session.command("image", "inspect", "--format", "{{.Id}}", image)
        image_version = session.command(
            "image", "inspect", "--format",
            '{{index .Config.Labels "org.opencontainers.image.version"}}', image_id,
        )
        if image_version != "3.2.1":
            raise RuntimeError(f"Se requiere Paperless 3.2.1, no {image_version!r}")
        metadata = {
            "run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat(),
            "image": image, "image_id": image_id, "paperless_version": image_version,
            "postgres_image": POSTGRES, "valkey_image": VALKEY, "seed": args.seed,
            "commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            ).strip(),
            "working_tree": subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=ROOT, text=True,
            ).splitlines(),
            "test_files_sha256": {
                str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted([
                    *(ROOT / "integration_tests").glob("*.py"),
                    ROOT / "ci/http_integration.py", ROOT / "Dockerfile",
                ])
            },
        }
        output.joinpath("environment.json").write_text(json.dumps(metadata, indent=2) + "\n")
        session.network = session.command(
            "network", "create", "--internal", "--label", f"lab51.run={run_id}", run_id,
        )
        password = secrets.token_urlsafe(32)
        environment = {**os.environ, "POSTGRES_PASSWORD": password}
        database = session.create(
            "db", POSTGRES, "--tmpfs", "/var/lib/postgresql/data:rw,size=512m",
            "--env", "POSTGRES_DB=lab51", "--env", "POSTGRES_USER=lab51",
            "--env", "POSTGRES_PASSWORD", env=environment,
        )
        broker = session.create(
            "broker", VALKEY, "--tmpfs", "/data:rw,size=64m",
            command=("valkey-server", "--save", "", "--appendonly", "no"),
        )
        session.command("start", database, broker)
        session.wait(database, "pg_isready", "-h", "127.0.0.1", "-U", "lab51", "-d", "lab51")
        session.wait(broker, "valkey-cli", "ping")
        metadata["dependencies"] = {
            "postgres_version": session.command("exec", database, "postgres", "--version"),
            "valkey_version": session.command("exec", broker, "valkey-server", "--version"),
            "postgres_image_id": session.command("inspect", "--format", "{{.Image}}", database),
            "valkey_image_id": session.command("inspect", "--format", "{{.Image}}", broker),
        }
        output.joinpath("environment.json").write_text(json.dumps(metadata, indent=2) + "\n")
        environment = {
            **os.environ, "PAPERLESS_DBPASS": password,
            "PAPERLESS_SECRET_KEY": secrets.token_urlsafe(48),
        }
        variables = {
            "LAB51_ISOLATED": "1", "LAB51_SEED": str(args.seed),
            "PYTHONPATH": "/opt:/usr/src/paperless/src", "PYTHONDONTWRITEBYTECODE": "1",
            "PAPERLESS_DBHOST": "db", "PAPERLESS_DBNAME": "lab51",
            "PAPERLESS_DBUSER": "lab51", "PAPERLESS_REDIS": "redis://broker:6379/0",
            "PAPERLESS_DEBUG": "false", "PAPERLESS_ACL_SCORE": "0",
            "PAPERLESS_DATA_DIR": "/tmp/lab51/data",
            "PAPERLESS_MEDIA_ROOT": "/tmp/lab51/media",
            "PAPERLESS_CONSUMPTION_DIR": "/tmp/lab51/consume",
            "PAPERLESS_CONVERT_TMPDIR": "/tmp/lab51/scratch",
        }
        flags = ["--env", "PAPERLESS_DBPASS", "--env", "PAPERLESS_SECRET_KEY"]
        for key, value in variables.items():
            flags.extend(("--env", f"{key}={value}"))
        for path in (
            "/tmp", "/usr/src/paperless/data", "/usr/src/paperless/media",
            "/usr/src/paperless/consume", "/usr/src/paperless/export",
        ):
            flags.extend(("--tmpfs", f"{path}:rw"))
        test_container = session.create(
            "http", image_id, *flags, "--entrypoint", "python",
            command=("/opt/integration_tests/run.py",), env=environment,
        )
        session.command("cp", str(ROOT / "integration_tests"), f"{test_container}:/opt/")
        print(f"Ejecutando contratos HTTP reales; seed={args.seed}; reportes: {output}", flush=True)
        result = subprocess.run(
            ["docker", "start", "--attach", test_container],
            capture_output=True, text=True, timeout=900,
        )
        output.joinpath("console.log").write_text(result.stdout + result.stderr)
        print(result.stdout + result.stderr, end="", flush=True)
        status = int(session.command("inspect", "--format", "{{.State.ExitCode}}", test_container))
        copy = subprocess.run(
            ["docker", "cp", f"{test_container}:/artifacts/.", str(output)],
            capture_output=True, text=True, timeout=120,
        )
        if copy.returncode:
            raise RuntimeError(f"No se generaron reportes; revisar {output / 'console.log'}")
        metadata.update(finished_at=datetime.now(timezone.utc).isoformat(), exit_code=status)
        output.joinpath("environment.json").write_text(json.dumps(metadata, indent=2) + "\n")
        return status
    finally:
        try:
            session.close()
        finally:
            if not output.joinpath("junit.xml").exists():
                suite = ElementTree.Element("testsuite", name="HTTP bootstrap", tests="1", failures="1")
                case = ElementTree.SubElement(suite, "testcase", name="infraestructura")
                ElementTree.SubElement(case, "failure", message="La suite no pudo finalizar; revisar logs")
                ElementTree.ElementTree(suite).write(
                    output / "junit.xml", encoding="unicode", xml_declaration=True,
                )
            print(f"Reportes locales: {output}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Contratos HTTP #51 contra Paperless real y datos efímeros")
    parser.add_argument("--image", help="Imagen 3.2.1 ya construida; por defecto construye el checkout")
    parser.add_argument("--seed", type=int, default=secrets.randbelow(1_000_000))
    parser.add_argument("--artifacts-dir", type=Path, help="Directorio nuevo para evidencias")
    args = parser.parse_args()
    try:
        return run(args)
    except (RuntimeError, subprocess.SubprocessError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
