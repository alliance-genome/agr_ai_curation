#!/usr/bin/env python3
"""Contract tests for .github/workflows/publish-images.yml multi-arch publishing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "publish-images.yml"
ENV_EXAMPLE_PATH = REPO_ROOT / ".env.example"

EXPECTED_IMAGES = {
    "backend": {
        "context": ".",
        "display_name": "backend",
        "dockerfile": "backend/Dockerfile.prod",
        "manifest_key": "backend",
        "repository": "public.ecr.aws/v4p5b7m9/agr-ai-curation-backend",
    },
    "frontend": {
        "context": "frontend",
        "display_name": "frontend",
        "dockerfile": "frontend/Dockerfile",
        "manifest_key": "frontend",
        "repository": "public.ecr.aws/v4p5b7m9/agr-ai-curation-frontend",
    },
    "trace-review-backend": {
        "context": ".",
        "display_name": "trace-review-backend",
        "dockerfile": "trace_review/backend/Dockerfile.prod",
        "manifest_key": "trace_review_backend",
        "repository": "public.ecr.aws/v4p5b7m9/agr-ai-curation-trace-review-backend",
    },
}

EXPECTED_TARGETS = {
    "amd64": {"platform": "linux/amd64", "runner": "ubuntu-latest"},
    "arm64": {"platform": "linux/arm64", "runner": "ubuntu-24.04-arm"},
}


def load_yaml_document(path: Path) -> dict[str, Any]:
    """Parse a YAML file via PyYAML, falling back to yq or Ruby on minimal CI runners."""
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-untyped]
    except ModuleNotFoundError:
        yaml = None

    if yaml is not None:
        loaded = yaml.safe_load(text)
        assert isinstance(loaded, dict), f"Expected top-level mapping in {path}"
        return loaded

    if shutil.which("yq"):
        try:
            raw = subprocess.check_output(
                ["yq", "-o=json", ".", str(path)],
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except subprocess.CalledProcessError:
            raw = ""
        if raw.strip():
            loaded = json.loads(raw)
            assert isinstance(loaded, dict), f"Expected top-level mapping in {path}"
            return loaded

    if shutil.which("ruby"):
        raw = subprocess.check_output(
            [
                "ruby",
                "-ryaml",
                "-rjson",
                "-e",
                "puts JSON.generate(YAML.safe_load(File.read(ARGV[0])))",
                str(path),
            ],
            text=True,
        )
        loaded = json.loads(raw)
        assert isinstance(loaded, dict), f"Expected top-level mapping in {path}"
        return loaded

    raise RuntimeError(
        "No YAML parser available (tried PyYAML, yq, and ruby) to validate publish-images.yml"
    )


def _step_by_name(job: dict[str, Any], name: str) -> dict[str, Any]:
    for step in job.get("steps", []):
        if step.get("name") == name:
            return step
    raise AssertionError(f"Expected step named {name!r} in job {job.get('name')!r}")


def _workflow_triggers(workflow: dict[str, Any]) -> dict[str, Any]:
    # PyYAML (YAML 1.1) parses bare `on:` as boolean True; Ruby Psych + JSON
    # stringifies that key to "true"; yq (YAML 1.2) keeps "on".
    for key in ("on", True, "true"):
        if key in workflow:
            return workflow[key]
    raise KeyError("Workflow document is missing an 'on' trigger block")


class PublishImagesWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = load_yaml_document(WORKFLOW_PATH)
        cls.jobs = cls.workflow["jobs"]

    def test_workflow_triggers_permissions_and_pr_check_names(self) -> None:
        self.assertEqual(self.workflow["name"], "Publish Runtime Images")
        triggers = _workflow_triggers(self.workflow)
        self.assertIn("pull_request", triggers)
        self.assertIn("push", triggers)
        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertEqual(triggers["push"]["tags"], ["v*"])

        self.assertEqual(self.workflow.get("permissions"), {"contents": "read"})
        self.assertEqual(self.jobs["prepare"]["name"], "Resolve publish lane")
        self.assertEqual(self.jobs["pr-noop"]["name"], "Publish noop (PR)")

    def test_pr_lane_never_exposes_publish_credentials_or_writes(self) -> None:
        pr_noop = self.jobs["pr-noop"]
        self.assertEqual(pr_noop.get("if"), "github.event_name == 'pull_request'")
        self.assertNotIn("permissions", pr_noop)
        for step in pr_noop.get("steps", []):
            uses = str(step.get("uses", ""))
            self.assertNotIn("aws-actions/", uses)
            self.assertNotIn("docker/build-push-action", uses)

        # Every job requesting elevated permissions or publishing artifacts must gate on should_publish.
        for job_id, job in self.jobs.items():
            if job_id in ("prepare", "pr-noop"):
                continue
            self.assertEqual(
                job.get("if"),
                "needs.prepare.outputs.should_publish == 'true'",
                f"Job {job_id!r} must only run when should_publish == 'true'",
            )

        prepare_run = _step_by_name(self.jobs["prepare"], "Resolve publish lane")["run"]
        self.assertIn('should_publish="false"', prepare_run)
        self.assertIn('if [[ "${EVENT_NAME}" == "pull_request" ]]; then', prepare_run)
        self.assertIn(
            '^v[0-9]+\\.[0-9]+\\.[0-9]+([-.][0-9A-Za-z._-]+)?$',
            prepare_run,
        )

    def test_run_blocks_avoid_direct_expression_interpolation(self) -> None:
        for job_id, job in self.jobs.items():
            for step in job.get("steps", []):
                run_block = step.get("run")
                if run_block:
                    self.assertNotIn(
                        "${{",
                        run_block,
                        f"Job {job_id!r} step {step.get('name')!r} must route expressions via env:",
                    )

        package_step = _step_by_name(
            self.jobs["package-core"],
            "Build split package artifacts and pinned env template",
        )
        self.assertEqual(
            package_step.get("env"),
            {
                "PUBLISH_LANE": "${{ needs.prepare.outputs.publish_lane }}",
                "REF_NAME": "${{ needs.prepare.outputs.ref_name }}",
                "SHORT_SHA": "${{ needs.prepare.outputs.short_sha }}",
            },
        )
        self.assertIn('--ref-name "${REF_NAME}"', package_step["run"])

    def test_build_images_covers_all_runtime_images_on_native_amd64_and_arm64(self) -> None:
        build_job = self.jobs["build-images"]
        self.assertEqual(build_job["needs"], "prepare")
        self.assertEqual(build_job["runs-on"], "${{ matrix.target.runner }}")
        self.assertEqual(
            build_job["permissions"],
            {"contents": "read", "id-token": "write"},
        )

        matrix = build_job["strategy"]["matrix"]
        images = {entry["artifact_id"]: entry for entry in matrix["image"]}
        self.assertEqual(set(images.keys()), set(EXPECTED_IMAGES.keys()))
        for artifact_id, expected in EXPECTED_IMAGES.items():
            actual = images[artifact_id]
            for key, value in expected.items():
                self.assertEqual(actual[key], value, f"{artifact_id}.{key}")

        targets = {entry["arch"]: entry for entry in matrix["target"]}
        self.assertEqual(set(targets.keys()), set(EXPECTED_TARGETS.keys()))
        for arch, expected in EXPECTED_TARGETS.items():
            self.assertEqual(targets[arch]["platform"], expected["platform"])
            self.assertEqual(targets[arch]["runner"], expected["runner"])

        # Native runners only: no QEMU emulation step should be configured.
        for step in build_job["steps"]:
            self.assertNotIn("setup-qemu-action", str(step.get("uses", "")))

    def test_build_step_isolates_cache_scopes_and_pushes_by_digest(self) -> None:
        build_job = self.jobs["build-images"]
        build_step = _step_by_name(build_job, "Build and push platform image by digest")
        self.assertEqual(build_step["uses"], "docker/build-push-action@v6")

        with_cfg = build_step["with"]
        self.assertEqual(
            with_cfg["cache-from"],
            "type=gha,scope=${{ matrix.image.artifact_id }}-${{ matrix.target.arch }}",
        )
        self.assertEqual(
            with_cfg["cache-to"],
            "type=gha,mode=max,scope=${{ matrix.image.artifact_id }}-${{ matrix.target.arch }}",
        )
        self.assertEqual(with_cfg["platforms"], "${{ matrix.target.platform }}")
        self.assertEqual(
            with_cfg["outputs"],
            "type=image,name=${{ matrix.image.repository }},push-by-digest=true,name-canonical=true,push=true",
        )
        self.assertNotIn("tags", with_cfg)
        self.assertNotIn("push", with_cfg)
        self.assertIs(with_cfg["provenance"], False)
        self.assertIs(with_cfg["sbom"], False)

        # Verify per-platform verification steps remain present on the native build job.
        step_names = {step.get("name") for step in build_job["steps"]}
        for required_step in (
            "Verify platform image digest and architecture",
            "Verify backend prebuilt package environments offline",
            "Verify frontend compiled mode artifact",
            "Verify frontend runtime configuration boundary",
            "Verify TraceReview image identity",
            "Write platform digest metadata",
            "Upload platform digest metadata",
        ):
            self.assertIn(required_step, step_names)

        upload_step = _step_by_name(build_job, "Upload platform digest metadata")
        self.assertNotIn("retention-days", upload_step["with"])

    def test_publish_images_merges_and_verifies_multiarch_manifest(self) -> None:
        publish_job = self.jobs["publish-images"]
        self.assertEqual(set(publish_job["needs"]), {"prepare", "build-images"})
        self.assertEqual(publish_job["runs-on"], "ubuntu-latest")
        self.assertEqual(
            publish_job["permissions"],
            {"contents": "read", "id-token": "write"},
        )

        include_entries = {
            entry["artifact_id"]: entry
            for entry in publish_job["strategy"]["matrix"]["include"]
        }
        self.assertEqual(set(include_entries.keys()), set(EXPECTED_IMAGES.keys()))
        for artifact_id, expected in EXPECTED_IMAGES.items():
            actual = include_entries[artifact_id]
            for key, value in expected.items():
                self.assertEqual(actual[key], value, f"publish-images {artifact_id}.{key}")

        amd64_dl = _step_by_name(publish_job, "Download amd64 platform digest metadata")
        arm64_dl = _step_by_name(publish_job, "Download arm64 platform digest metadata")
        self.assertEqual(
            amd64_dl["with"],
            {
                "name": "published-image-digest-${{ matrix.artifact_id }}-amd64",
                "path": "image-digests",
            },
        )
        self.assertEqual(
            arm64_dl["with"],
            {
                "name": "published-image-digest-${{ matrix.artifact_id }}-arm64",
                "path": "image-digests",
            },
        )
        for step in publish_job["steps"]:
            if str(step.get("uses", "")).startswith("actions/download-artifact"):
                self.assertNotIn("pattern", step.get("with", {}))

        merge_step = _step_by_name(
            publish_job,
            "Create, push, and verify multi-arch manifest",
        )
        merge_env = merge_step.get("env", {})
        self.assertEqual(
            merge_env.get("MANIFEST_VERIFY_MAX_ATTEMPTS"),
            "${{ vars.MANIFEST_VERIFY_MAX_ATTEMPTS || '12' }}",
        )
        self.assertEqual(
            merge_env.get("MANIFEST_VERIFY_RETRY_DELAY_SECONDS"),
            "${{ vars.MANIFEST_VERIFY_RETRY_DELAY_SECONDS || '5' }}",
        )
        merge_run = merge_step["run"]
        self.assertIn("set -euo pipefail", merge_run)
        self.assertIn("docker buildx imagetools create", merge_run)
        self.assertIn("--metadata-file", merge_run)
        self.assertIn('"${REPOSITORY}@${amd64_digest}"', merge_run)
        self.assertIn('"${REPOSITORY}@${arm64_digest}"', merge_run)
        self.assertIn("docker buildx imagetools inspect --raw", merge_run)
        self.assertNotIn('docker buildx imagetools inspect "${PRIMARY_REF}"', merge_run)
        self.assertIn('.platform.os == "linux" and .platform.architecture == "amd64"', merge_run)
        self.assertIn('.platform.os == "linux" and .platform.architecture == "arm64"', merge_run)
        self.assertIn("(.manifests | length) == 2", merge_run)
        self.assertIn('[[ "${index_digest}" =~ ^sha256:[0-9a-f]{64}$ ]]', merge_run)

        env_example_text = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        self.assertIn("\nMANIFEST_VERIFY_MAX_ATTEMPTS=12\n", f"\n{env_example_text}\n")
        self.assertIn("\nMANIFEST_VERIFY_RETRY_DELAY_SECONDS=5\n", f"\n{env_example_text}\n")
        self.assertIn("vars.MANIFEST_VERIFY_MAX_ATTEMPTS", env_example_text)
        self.assertIn("vars.MANIFEST_VERIFY_RETRY_DELAY_SECONDS", env_example_text)

        metadata_step = _step_by_name(publish_job, "Write image metadata")
        self.assertIn('platforms: ["linux/amd64", "linux/arm64"]', metadata_step["run"])
        self.assertIn('"linux/amd64": $amd64_digest', metadata_step["run"])
        self.assertIn('"linux/arm64": $arm64_digest', metadata_step["run"])

    def test_assemble_manifest_consumes_multiarch_metadata(self) -> None:
        assemble_job = self.jobs["assemble-manifest"]
        self.assertEqual(
            set(assemble_job["needs"]),
            {"package-core", "prepare", "publish-images"},
        )
        generate_step = _step_by_name(assemble_job, "Generate machine-readable manifest")
        self.assertIn("platforms: .platforms", generate_step["run"])
        self.assertIn("platform_digests: .platform_digests", generate_step["run"])


def _manifest_index_bytes(
    amd64_digest: str,
    arm64_digest: str,
    *,
    extra_annotations: dict[str, str] | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": amd64_digest,
                "size": 1234,
                "platform": {"architecture": "amd64", "os": "linux"},
            },
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": arm64_digest,
                "size": 1235,
                "platform": {"architecture": "arm64", "os": "linux"},
            },
        ],
    }
    if extra_annotations:
        payload["annotations"] = extra_annotations
    return (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")


FAKE_DOCKER_SCRIPT = f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE"])
log_path = Path(os.environ["FAKE_DOCKER_LOG"])
args = sys.argv[1:]

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:3] == ["buildx", "imagetools", "create"]:
    metadata_file = None
    idx = 3
    while idx < len(args):
        if args[idx] == "--metadata-file" and idx + 1 < len(args):
            metadata_file = args[idx + 1]
            idx += 2
            continue
        if args[idx].startswith("--metadata-file="):
            metadata_file = args[idx].split("=", 1)[1]
        idx += 1
    if not metadata_file:
        sys.stderr.write("missing --metadata-file on imagetools create\\n")
        sys.exit(1)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    created_digest = state.get("created_index_digest", "")
    Path(metadata_file).write_text(
        json.dumps(
            {{
                "containerimage.descriptor": {{
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": created_digest,
                }}
            }}
        ),
        encoding="utf-8",
    )
    sys.exit(0)

if args[:4] == ["buildx", "imagetools", "inspect", "--raw"] and len(args) == 5:
    ref = args[4]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    responses = state.get("inspect_raw", {{}}).get(ref, [])
    if not responses:
        sys.stderr.write(f"unexpected inspect --raw for {{ref}}\\n")
        sys.exit(1)
    if len(responses) > 1:
        item = responses.pop(0)
        state["inspect_raw"][ref] = responses
        state_path.write_text(json.dumps(state), encoding="utf-8")
    else:
        item = responses[0]
    if item.get("stderr"):
        sys.stderr.write(item["stderr"])
    if item.get("stdout"):
        sys.stdout.write(item["stdout"])
    sys.exit(int(item.get("rc", 0)))

sys.stderr.write(f"unexpected docker invocation: {{args!r}}\\n")
sys.exit(1)
"""

FAKE_SLEEP_SCRIPT = f"""#!{sys.executable}
import os
import sys
from pathlib import Path

log_path = Path(os.environ["FAKE_SLEEP_LOG"])
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
"""


class PublishImagesManifestRetryTests(unittest.TestCase):
    REPOSITORY = "public.ecr.aws/v4p5b7m9/agr-ai-curation-backend"
    AMD64_DIGEST = "sha256:" + "a" * 64
    ARM64_DIGEST = "sha256:" + "b" * 64
    OLD_AMD64_DIGEST = "sha256:" + "1" * 64
    OLD_ARM64_DIGEST = "sha256:" + "2" * 64

    @classmethod
    def setUpClass(cls) -> None:
        workflow = load_yaml_document(WORKFLOW_PATH)
        merge_step = _step_by_name(
            workflow["jobs"]["publish-images"],
            "Create, push, and verify multi-arch manifest",
        )
        cls.merge_run = merge_step["run"]

    def _run_merge_step(
        self,
        *,
        image_tags: list[str],
        primary_ref: str,
        inspect_raw: dict[str, list[dict[str, Any]]],
        created_index_digest: str = "",
        max_attempts: str = "4",
        retry_delay_seconds: str = "5",
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[list[str]], list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            digests_dir = tmp_path / "image-digests"
            digests_dir.mkdir()
            (digests_dir / "amd64.json").write_text(
                json.dumps(
                    {
                        "repository": self.REPOSITORY,
                        "platform": "linux/amd64",
                        "digest": self.AMD64_DIGEST,
                    }
                ),
                encoding="utf-8",
            )
            (digests_dir / "arm64.json").write_text(
                json.dumps(
                    {
                        "repository": self.REPOSITORY,
                        "platform": "linux/arm64",
                        "digest": self.ARM64_DIGEST,
                    }
                ),
                encoding="utf-8",
            )

            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            docker_bin = bin_dir / "docker"
            docker_bin.write_text(FAKE_DOCKER_SCRIPT, encoding="utf-8")
            docker_bin.chmod(docker_bin.stat().st_mode | stat.S_IXUSR)

            sleep_bin = bin_dir / "sleep"
            sleep_bin.write_text(FAKE_SLEEP_SCRIPT, encoding="utf-8")
            sleep_bin.chmod(sleep_bin.stat().st_mode | stat.S_IXUSR)

            state_path = tmp_path / "docker_state.json"
            state_path.write_text(
                json.dumps(
                    {
                        "created_index_digest": created_index_digest,
                        "inspect_raw": inspect_raw,
                    }
                ),
                encoding="utf-8",
            )
            log_path = tmp_path / "docker_calls.jsonl"
            log_path.write_text("", encoding="utf-8")
            sleep_log_path = tmp_path / "sleep_calls.log"
            sleep_log_path.write_text("", encoding="utf-8")
            github_output = tmp_path / "github_output.txt"
            github_output.write_text("", encoding="utf-8")

            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                    "FAKE_DOCKER_STATE": str(state_path),
                    "FAKE_DOCKER_LOG": str(log_path),
                    "FAKE_SLEEP_LOG": str(sleep_log_path),
                    "GITHUB_OUTPUT": str(github_output),
                    "IMAGE_TAGS": "\n".join(image_tags) + "\n",
                    "PRIMARY_REF": primary_ref,
                    "REPOSITORY": self.REPOSITORY,
                    "MANIFEST_VERIFY_MAX_ATTEMPTS": max_attempts,
                    "MANIFEST_VERIFY_RETRY_DELAY_SECONDS": retry_delay_seconds,
                }
            )

            proc = subprocess.run(
                ["bash", "-c", self.merge_run],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )

            outputs: dict[str, str] = {}
            for line in github_output.read_text(encoding="utf-8").splitlines():
                if "=" in line:
                    key, value = line.split("=", 1)
                    outputs[key] = value

            calls = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            sleeps = [
                line.strip()
                for line in sleep_log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            return proc, outputs, calls, sleeps

    def test_retries_stale_latest_manifest_until_platform_digests_converge(self) -> None:
        fresh_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        stale_raw = _manifest_index_bytes(self.OLD_AMD64_DIGEST, self.OLD_ARM64_DIGEST)
        expected_digest = f"sha256:{hashlib.sha256(fresh_raw).hexdigest()}"

        latest_ref = f"{self.REPOSITORY}:latest"
        sha_ref = f"{self.REPOSITORY}:sha-abc1234"
        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[latest_ref, sha_ref],
            primary_ref=sha_ref,
            created_index_digest=expected_digest,
            inspect_raw={
                sha_ref: [{"rc": 0, "stdout": fresh_raw.decode("utf-8")}],
                latest_ref: [
                    {"rc": 0, "stdout": stale_raw.decode("utf-8")},
                    {"rc": 0, "stdout": stale_raw.decode("utf-8")},
                    {"rc": 0, "stdout": fresh_raw.decode("utf-8")},
                ],
            },
            max_attempts="4",
            retry_delay_seconds="5",
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            outputs,
            {
                "amd64_digest": self.AMD64_DIGEST,
                "arm64_digest": self.ARM64_DIGEST,
                "digest": expected_digest,
            },
        )
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        # PRIMARY_REF (:sha-*) must be verified before mutable :latest, and no extra non-raw inspect call occurs.
        self.assertEqual(raw_inspect_refs, [sha_ref, latest_ref, latest_ref, latest_ref])
        self.assertEqual(len(calls), 1 + len(raw_inspect_refs))
        self.assertEqual(sleeps, ["5", "5"])
        self.assertIn(f"Attempt 1/4 for {latest_ref}: manifest mismatch", proc.stderr)
        self.assertIn(f"Attempt 2/4 for {latest_ref}: manifest mismatch", proc.stderr)
        self.assertIn(self.OLD_AMD64_DIGEST, proc.stderr)
        self.assertIn(self.AMD64_DIGEST, proc.stderr)
        self.assertIn(f"Verified multi-arch manifest index {expected_digest}", proc.stdout)

    def test_retries_transient_inspect_errors_before_converging(self) -> None:
        fresh_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        expected_digest = f"sha256:{hashlib.sha256(fresh_raw).hexdigest()}"

        latest_ref = f"{self.REPOSITORY}:latest"
        sha_ref = f"{self.REPOSITORY}:sha-abc1234"
        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[latest_ref, sha_ref],
            primary_ref=sha_ref,
            created_index_digest=expected_digest,
            inspect_raw={
                sha_ref: [
                    {"rc": 1, "stderr": "ERROR: manifest unknown\n"},
                    {"rc": 0, "stdout": fresh_raw.decode("utf-8")},
                ],
                latest_ref: [
                    {"rc": 1, "stderr": "ERROR: 503 Service Unavailable\n"},
                    {"rc": 0, "stdout": fresh_raw.decode("utf-8")},
                ],
            },
            max_attempts="3",
            retry_delay_seconds="5",
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs["digest"], expected_digest)
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        self.assertEqual(raw_inspect_refs, [sha_ref, sha_ref, latest_ref, latest_ref])
        self.assertEqual(len(calls), 1 + len(raw_inspect_refs))
        self.assertEqual(sleeps, ["5", "5"])
        self.assertIn("inspect exited 1: ERROR: manifest unknown", proc.stderr)
        self.assertIn("inspect exited 1: ERROR: 503 Service Unavailable", proc.stderr)

    def test_retries_stale_primary_ref_until_matching_created_index_digest(self) -> None:
        canonical_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        stale_primary_raw = _manifest_index_bytes(
            self.AMD64_DIGEST,
            self.ARM64_DIGEST,
            extra_annotations={"org.opencontainers.image.revision": "previous-run"},
        )
        canonical_digest = f"sha256:{hashlib.sha256(canonical_raw).hexdigest()}"
        stale_primary_digest = f"sha256:{hashlib.sha256(stale_primary_raw).hexdigest()}"
        self.assertNotEqual(canonical_digest, stale_primary_digest)

        latest_ref = f"{self.REPOSITORY}:latest"
        sha_ref = f"{self.REPOSITORY}:sha-abc1234"
        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[latest_ref, sha_ref],
            primary_ref=sha_ref,
            created_index_digest=canonical_digest,
            inspect_raw={
                sha_ref: [
                    {"rc": 0, "stdout": stale_primary_raw.decode("utf-8")},
                    {"rc": 0, "stdout": canonical_raw.decode("utf-8")},
                ],
                latest_ref: [{"rc": 0, "stdout": canonical_raw.decode("utf-8")}],
            },
            max_attempts="3",
            retry_delay_seconds="5",
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs["digest"], canonical_digest)
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        self.assertEqual(raw_inspect_refs, [sha_ref, sha_ref, latest_ref])
        self.assertEqual(len(calls), 1 + len(raw_inspect_refs))
        self.assertEqual(sleeps, ["5"])
        self.assertIn(
            f"Attempt 1/3 for {sha_ref}: index digest mismatch "
            f"(observed {stale_primary_digest}, expected {canonical_digest})",
            proc.stderr,
        )

    def test_retries_mutable_tag_until_index_digest_matches_created_index(self) -> None:
        canonical_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        different_index_raw = _manifest_index_bytes(
            self.AMD64_DIGEST,
            self.ARM64_DIGEST,
            extra_annotations={"org.opencontainers.image.revision": "older"},
        )
        canonical_digest = f"sha256:{hashlib.sha256(canonical_raw).hexdigest()}"
        different_digest = f"sha256:{hashlib.sha256(different_index_raw).hexdigest()}"
        self.assertNotEqual(canonical_digest, different_digest)

        latest_ref = f"{self.REPOSITORY}:latest"
        sha_ref = f"{self.REPOSITORY}:sha-abc1234"
        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[latest_ref, sha_ref],
            primary_ref=sha_ref,
            created_index_digest=canonical_digest,
            inspect_raw={
                sha_ref: [{"rc": 0, "stdout": canonical_raw.decode("utf-8")}],
                latest_ref: [
                    {"rc": 0, "stdout": different_index_raw.decode("utf-8")},
                    {"rc": 0, "stdout": canonical_raw.decode("utf-8")},
                ],
            },
            max_attempts="3",
            retry_delay_seconds="5",
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs["digest"], canonical_digest)
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        self.assertEqual(raw_inspect_refs, [sha_ref, latest_ref, latest_ref])
        self.assertEqual(len(calls), 1 + len(raw_inspect_refs))
        self.assertEqual(sleeps, ["5"])
        self.assertIn(
            f"Attempt 1/3 for {latest_ref}: index digest mismatch "
            f"(observed {different_digest}, expected {canonical_digest})",
            proc.stderr,
        )

    def test_fails_cleanly_after_exhausting_retry_attempts_on_stale_latest(self) -> None:
        fresh_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        stale_raw = _manifest_index_bytes(self.OLD_AMD64_DIGEST, self.OLD_ARM64_DIGEST)
        expected_digest = f"sha256:{hashlib.sha256(fresh_raw).hexdigest()}"

        latest_ref = f"{self.REPOSITORY}:latest"
        sha_ref = f"{self.REPOSITORY}:sha-abc1234"
        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[latest_ref, sha_ref],
            primary_ref=sha_ref,
            created_index_digest=expected_digest,
            inspect_raw={
                sha_ref: [{"rc": 0, "stdout": fresh_raw.decode("utf-8")}],
                latest_ref: [{"rc": 0, "stdout": stale_raw.decode("utf-8")}],
            },
            max_attempts="3",
            retry_delay_seconds="5",
        )

        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(outputs, {})
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        self.assertEqual(raw_inspect_refs, [sha_ref, latest_ref, latest_ref, latest_ref])
        # Sleep only between attempts 1->2 and 2->3, never after the final failed attempt.
        self.assertEqual(sleeps, ["5", "5"])
        self.assertIn(
            f"Failed to verify multi-arch manifest for {latest_ref} after 3 attempts: manifest mismatch",
            proc.stderr,
        )

    def test_release_lane_single_tag_verifies_once_without_duplication(self) -> None:
        fresh_raw = _manifest_index_bytes(self.AMD64_DIGEST, self.ARM64_DIGEST)
        expected_digest = f"sha256:{hashlib.sha256(fresh_raw).hexdigest()}"
        release_ref = f"{self.REPOSITORY}:v1.2.3"

        proc, outputs, calls, sleeps = self._run_merge_step(
            image_tags=[release_ref],
            primary_ref=release_ref,
            created_index_digest=expected_digest,
            inspect_raw={
                release_ref: [
                    {"rc": 1, "stderr": "temporary error\n"},
                    {"rc": 0, "stdout": fresh_raw.decode("utf-8")},
                ],
            },
            max_attempts="3",
            retry_delay_seconds="5",
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(outputs["digest"], expected_digest)
        raw_inspect_refs = [
            call[4] for call in calls if call[:4] == ["buildx", "imagetools", "inspect", "--raw"]
        ]
        self.assertEqual(raw_inspect_refs, [release_ref, release_ref])
        self.assertEqual(len(calls), 1 + len(raw_inspect_refs))
        self.assertEqual(sleeps, ["5"])

    def test_rejects_invalid_retry_configuration_before_pushing(self) -> None:
        release_ref = f"{self.REPOSITORY}:v1.2.3"
        invalid_cases = [
            ("0", "5", "Invalid MANIFEST_VERIFY_MAX_ATTEMPTS: '0'"),
            ("08", "5", "Invalid MANIFEST_VERIFY_MAX_ATTEMPTS: '08'"),
            ("4", "08", "Invalid MANIFEST_VERIFY_RETRY_DELAY_SECONDS: '08'"),
            ("4", "-1", "Invalid MANIFEST_VERIFY_RETRY_DELAY_SECONDS: '-1'"),
        ]
        for max_attempts, retry_delay_seconds, expected_error in invalid_cases:
            with self.subTest(
                max_attempts=max_attempts,
                retry_delay_seconds=retry_delay_seconds,
            ):
                proc, outputs, calls, sleeps = self._run_merge_step(
                    image_tags=[release_ref],
                    primary_ref=release_ref,
                    inspect_raw={},
                    max_attempts=max_attempts,
                    retry_delay_seconds=retry_delay_seconds,
                )

                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(outputs, {})
                self.assertEqual(calls, [])
                self.assertEqual(sleeps, [])
                self.assertIn(expected_error, proc.stderr)


if __name__ == "__main__":
    unittest.main()
