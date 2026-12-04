#!/usr/bin/env python3
"""Contract tests for .github/workflows/publish-images.yml multi-arch publishing."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "publish-images.yml"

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
        merge_run = merge_step["run"]
        self.assertIn("set -euo pipefail", merge_run)
        self.assertIn("docker buildx imagetools create", merge_run)
        self.assertIn('"${REPOSITORY}@${amd64_digest}"', merge_run)
        self.assertIn('"${REPOSITORY}@${arm64_digest}"', merge_run)
        self.assertIn("docker buildx imagetools inspect --raw", merge_run)
        self.assertIn('.platform.os == "linux" and .platform.architecture == "amd64"', merge_run)
        self.assertIn('.platform.os == "linux" and .platform.architecture == "arm64"', merge_run)
        self.assertIn("(.manifests | length) == 2", merge_run)
        self.assertIn('[[ "${index_digest}" =~ ^sha256:[0-9a-f]{64}$ ]]', merge_run)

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


if __name__ == "__main__":
    unittest.main()
