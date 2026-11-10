"""Publication policy checks without contacting Docker or the registry."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "ci" / "publish.sh"
REPOSITORY = "registry.example.com/group/project"
DIGEST = "sha256:" + "a" * 64
COMMIT = "b" * 40


def _publish(tmp_path, branch, digest=DIGEST):
    docker = tmp_path / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "with open(os.environ['DOCKER_CALLS'], 'a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:4] == ['buildx', 'imagetools', 'inspect']:\n"
        "    print('Name: image\\nMediaType: application/vnd.oci.image.manifest.v1+json')\n"
        "    print('Digest: ' + os.environ['INSPECT_DIGEST'])\n",
    )
    docker.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DOCKER_CALLS": str(tmp_path / "calls.jsonl"),
        "INSPECT_DIGEST": digest,
        "IMAGE_REPOSITORY": REPOSITORY,
        "CI_COMMIT_SHA": COMMIT,
        "CANDIDATE_IMAGE": f"{REPOSITORY}/ci@{DIGEST}",
    }
    env.pop("CI_COMMIT_BRANCH", None)
    if branch is not None:
        env["CI_COMMIT_BRANCH"] = branch
    result = subprocess.run(
        ["sh", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]
    return result, calls


@pytest.mark.parametrize(
    ("branch", "alias"),
    [("develop", "develop"), ("main", "latest"), ("feature/example", None), (None, None)],
)
def test_publish_promotes_digest_and_limits_aliases(tmp_path, branch, alias):
    result, calls = _publish(tmp_path, branch)
    assert result.returncode == 0, result.stderr
    promotions = [call for call in calls if call[2] == "create"]
    expected_tags = [f"{REPOSITORY}:{COMMIT}"]
    if alias:
        expected_tags.append(f"{REPOSITORY}:{alias}")
    assert [call[call.index("--tag") + 1] for call in promotions] == expected_tags
    assert all(call[-1] == f"{REPOSITORY}/ci@{DIGEST}" for call in promotions)
    assert all("--prefer-index=false" in call for call in promotions)
    assert (tmp_path / "publication.env").read_text() == (
        f"PUBLISHED_IMAGE={REPOSITORY}:{COMMIT}\n"
        f"PUBLISHED_IMAGE_DIGEST={REPOSITORY}@{DIGEST}\n"
    )


def test_digest_mismatch_blocks_alias_and_success_artifact(tmp_path):
    result, calls = _publish(tmp_path, "main", digest="sha256:" + "c" * 64)
    assert result.returncode != 0
    assert len([call for call in calls if call[2] == "create"]) == 1
    assert not (tmp_path / "publication.env").exists()
