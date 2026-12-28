from __future__ import annotations

import ast
import csv
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from scripts.ci import validate_workflows as policy


ROOT = Path(__file__).resolve().parents[2]
CI_TEXT = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
DOCKERFILE_TEXT = (ROOT / "Dockerfile").read_text(encoding="utf-8")
BACKEND_IMAGE_ASSERTION = (
    ROOT / "scripts/ci/assert_backend_image_identity.sh"
).read_bytes()
BACKEND_IMAGE_ASSERTION_PATH = (
    ROOT / "scripts/ci/assert_backend_image_identity.sh"
)
POSTGRES_CLIENT_BOOTSTRAP = (
    ROOT / "scripts/ci/ensure_postgresql_16_client.sh"
).read_bytes()
EXACT_B_TEXT = (ROOT / "scripts/ci/test_exact_b_bridge.sh").read_text(
    encoding="utf-8"
)
DEPLOYMENT_TEXT = (ROOT / "docs/deployment.md").read_text(encoding="utf-8")
RELEASE_CONTROLLER_TEXT = (ROOT / "docs/release-controller.md").read_text(
    encoding="utf-8"
)
SOURCE_SUCCESSOR_TEXT = (
    ROOT / "scripts/adopt_git_permission_source_successor.py"
).read_text(encoding="utf-8")
ADOPT_RUNTIME_PREREQUISITES_TEXT = (
    ROOT / "scripts/adopt_runtime_prerequisites.py"
).read_text(encoding="utf-8")
PULL_DEPLOY_CONTROLLER_TEXT = (
    ROOT / "scripts/pull_deploy_controller.py"
).read_text(encoding="utf-8")


class RunnerRoutingPolicyTests(unittest.TestCase):
    def replace_job(self, name: str, before: str, after: str) -> str:
        body = policy.workflow_job_body(CI_TEXT, name, [])
        self.assertIsNotNone(body)
        self.assertIn(before, body)
        return CI_TEXT.replace(body, body.replace(before, after, 1), 1)

    def test_reviewed_routes_permissions_and_local_controls_are_valid(self) -> None:
        failures: list[str] = []
        policy.validate_runner_routing(CI_TEXT, failures)
        policy.validate_local_runner_controls(CI_TEXT, failures)
        policy.validate_actionlint_config(policy.ACTIONLINT_PATH.read_text(), failures)
        self.assertEqual(failures, [])
        self.assertEqual(len(policy.SELECTABLE_RUNNER_JOBS), 16)
        self.assertEqual(len(policy.HOSTED_RUNNER_JOBS), 4)

    def test_every_selectable_job_requires_the_resolved_runner_route(self) -> None:
        for job in policy.SELECTABLE_RUNNER_JOBS:
            for replacement in (
                policy.HOSTED_RUNNER_LINE,
                policy.LOCAL_RUNNER_LINE,
                "    runs-on: self-hosted",
                "    runs-on: [self-hosted, linux, x64]",
                "    runs-on: [self-hosted, linux, x64, nexpoly-ci-persistent]",
                "    runs-on: ${{ vars.RUNNER }}",
                policy.SELECTABLE_RUNNER_LINE + "\n" + policy.SELECTABLE_RUNNER_LINE,
            ):
                with self.subTest(job=job, replacement=replacement):
                    changed = self.replace_job(job, policy.SELECTABLE_RUNNER_LINE, replacement)
                    failures: list[str] = []
                    policy.validate_runner_routing(changed, failures)
                    self.assertTrue(any(job in failure for failure in failures), failures)

    def test_runner_events_require_full_pr_label_runs_and_main_pushes(self) -> None:
        trigger = policy.CI_TRIGGER_BLOCK
        for replacement in (
            trigger.replace(", labeled", ""), trigger.replace(", unlabeled", ""),
            trigger.replace("opened, synchronize, reopened", "opened"),
            trigger.replace("labeled, unlabeled", "labeled, unlabeled, edited"),
            trigger.replace("  push:\n    branches: [main]", "  push:\n    branches: ['**']"),
            trigger.replace("  pull_request:", "  pull_request_target:"),
            trigger + "\n  workflow_dispatch:",
            trigger + "\n    paths-ignore: ['**']",
        ):
            with self.subTest(trigger=replacement):
                failures: list[str] = []
                policy.validate_runner_routing(CI_TEXT.replace(trigger, replacement, 1), failures)
                self.assertTrue(any("event triggers" in failure for failure in failures), failures)

    def test_resolver_requires_hosted_default_exact_pr_opt_in_and_fixed_json(self) -> None:
        resolver = policy.RESOLVE_SHA_JOB
        mutations = (
            ("runner_labels='[\"ubuntu-24.04\"]'", "runner_labels='[\"self-hosted\"]'"),
            ('if [[ "$EVENT_NAME" == pull_request ]]; then', 'if true; then'),
            ('if "ci:local" in labels else', 'if any("ci:local" in label for label in labels) else'),
            ('"nexpoly-ci-ephemeral"]', '"nexpoly-ci-ephemeral", "gpu"]'),
            ('not isinstance(labels, list)', 'False'),
            ('any(not isinstance(label, str) for label in labels)', 'False'),
            ('PR_LABELS_JSON: ${{ toJSON(github.event.pull_request.labels.*.name) }}',
             'PR_LABELS_JSON: ${{ github.event.pull_request.title }}'),
            ('[[ "$EVENT_REF" == refs/pull/*/merge ]]', 'true'),
            ('^[0-9a-f]{40}$', '^[0-9a-f]{7,40}$'),
            ('runner_labels: ${{ steps.resolve.outputs.runner_labels }}', 'runner_labels: ${{ vars.RUNNER }}'),
            ('echo "runner_labels=$runner_labels"', 'echo "runner_labels=$PR_LABELS_JSON"'),
        )
        for before, after in mutations:
            with self.subTest(before=before):
                self.assertIn(before, resolver)
                changed = CI_TEXT.replace(resolver, resolver.replace(before, after, 1), 1)
                failures: list[str] = []
                policy.validate_runner_routing(changed, failures)
                self.assertTrue(any("resolve-sha must retain" in failure for failure in failures), failures)
        failures = []
        policy.validate_runner_routing(CI_TEXT.replace(resolver, resolver +
            '\n          echo \'runner_labels=["self-hosted"]\' >>"$GITHUB_OUTPUT"', 1), failures)
        self.assertTrue(any("resolve-sha must retain" in failure for failure in failures), failures)

    def test_selectable_jobs_cannot_skip_labels_or_bypass_resolver_needs(self) -> None:
        for job in policy.SELECTABLE_RUNNER_JOBS:
            for before, after in (
                ("    needs: resolve-sha", "    needs: [resolve-sha, ci-gate]"),
                (policy.SELECTABLE_RUNNER_LINE, policy.SELECTABLE_RUNNER_LINE +
                 "\n    if: github.event.action != 'labeled'"),
                (policy.SELECTABLE_RUNNER_LINE, policy.SELECTABLE_RUNNER_LINE +
                 "\n    if: contains(github.event.pull_request.labels.*.name, 'ci:local')"),
            ):
                with self.subTest(job=job, control=after):
                    failures: list[str] = []
                    policy.validate_runner_routing(self.replace_job(job, before, after), failures)
                    self.assertTrue(any(job in failure for failure in failures), failures)

    def test_proxy_cannot_escape_the_self_hosted_buildx_branch(self) -> None:
        for job in policy.SELECTABLE_RUNNER_JOBS:
            with self.subTest(job=job):
                failures: list[str] = []
                policy.validate_runner_routing(self.replace_job(job, policy.SELECTABLE_RUNNER_LINE,
                    policy.SELECTABLE_RUNNER_LINE + "\n    env:\n      HTTPS_PROXY: http://10.0.2.2:27892"), failures)
                self.assertTrue(any(job in failure and "proxy" in failure for failure in failures), failures)

    def test_buildx_paths_are_mutually_exclusive_and_hosted_path_has_no_proxy(self) -> None:
        hosted = "\n".join(policy.CONDITIONAL_HOSTED_BUILDX_SETUP_LINES)
        local = "\n".join(policy.LOCAL_BUILDX_SETUP_LINES)
        for job in ("image-build", "openscience-overlay"):
            for before, after in (
                (hosted, hosted.replace("        if: runner.environment == 'github-hosted'\n", "")),
                (hosted, hosted.replace("'github-hosted'", "'self-hosted'")),
                (local, local.replace("        if: runner.environment == 'self-hosted'\n", "")),
                (local, local.replace("'self-hosted'", "'github-hosted'")),
                (hosted, hosted + "\n        with:\n          driver-opts: env.http_proxy=http://10.0.2.2:27892"),
                (hosted, hosted + "\n" + hosted),
                (local, ""),
            ):
                with self.subTest(job=job, control=after):
                    failures: list[str] = []
                    policy.validate_local_runner_controls(self.replace_job(job, before, after), failures)
                    self.assertTrue(any(job in failure for failure in failures), failures)

    def test_control_and_publishing_jobs_cannot_move_to_local_runners(self) -> None:
        for job in policy.HOSTED_RUNNER_JOBS:
            with self.subTest(job=job):
                changed = self.replace_job(job, policy.HOSTED_RUNNER_LINE, policy.SELECTABLE_RUNNER_LINE)
                failures: list[str] = []
                policy.validate_runner_routing(changed, failures)
                self.assertTrue(any(job in failure for failure in failures), failures)

    def test_added_missing_and_duplicate_jobs_are_rejected(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "frontend", [])
        for changed in (
            CI_TEXT + "\n  future-job:\n    runs-on: ubuntu-24.04\n    steps: []\n",
            CI_TEXT.replace("  frontend:\n" + body, "", 1),
            CI_TEXT + "\n  frontend:\n" + body,
        ):
            with self.subTest(changed=changed[-100:]):
                failures: list[str] = []
                policy.validate_runner_routing(changed, failures)
                self.assertTrue(failures)

    def test_default_and_local_job_token_permissions_cannot_be_elevated(self) -> None:
        cases = [CI_TEXT.replace("permissions:\n  contents: read\n  packages: read",
                                 "permissions: write-all", 1)]
        for job in policy.SELECTABLE_RUNNER_JOBS:
            for value in ("write-all", "{contents: read, packages: write}", "{id-token: write}"):
                cases.append(self.replace_job(job, policy.SELECTABLE_RUNNER_LINE,
                    policy.SELECTABLE_RUNNER_LINE + "\n    permissions: " + value))
        for changed in cases:
            with self.subTest(changed=changed[:80]):
                failures: list[str] = []
                policy.validate_runner_routing(changed, failures)
                self.assertTrue(any("permissions" in failure for failure in failures), failures)
        for job in policy.PUBLISHING_JOBS:
            changed = self.replace_job(job, "      contents: read", "      contents: write")
            failures = []
            policy.validate_runner_routing(changed, failures)
            self.assertTrue(any(job in failure for failure in failures), failures)

    def test_local_builders_require_all_proxy_options_without_extra_overrides(self) -> None:
        step = "\n".join(policy.LOCAL_BUILDX_SETUP_LINES)
        for job in ("image-build", "openscience-overlay"):
            for replacement in (
                "\n".join(policy.BUILDX_SETUP_LINES),
                step.replace("            env.http_proxy=http://10.0.2.2:27892\n", ""),
                step.replace("            env.https_proxy=http://10.0.2.2:27892\n", ""),
                step.replace("env.no_proxy=localhost,127.0.0.1,::1,postgres,backend,lab-postgres", "env.no_proxy=*"),
                step.replace('"env.no_proxy=localhost,127.0.0.1,::1,postgres,backend,lab-postgres"',
                             "env.no_proxy=localhost,127.0.0.1,::1,postgres,backend,lab-postgres"),
                step.replace('"env.no_proxy=localhost,127.0.0.1,::1,postgres,backend,lab-postgres"',
                             'env.no_proxy="localhost,127.0.0.1,::1,postgres,backend,lab-postgres"'),
                step.replace("10.0.2.2:27892", "127.0.0.1:27891"),
                step + "\n            network=host",
                step + "\n        continue-on-error: true",
            ):
                with self.subTest(job=job, replacement=replacement):
                    changed = self.replace_job(job, step, replacement)
                    failures: list[str] = []
                    policy.validate_local_runner_controls(changed, failures)
                    self.assertTrue(any(job in failure for failure in failures), failures)

    @staticmethod
    def action_driver_opts(value: str) -> list[str]:
        # Pinned setup-buildx-action context.ts uses toolkit 0.63.0 getInputList
        # with ignoreComma:true, quote:false. That CSV pass treats quote bytes
        # literally and rejoins each record, preserving them for Buildx.
        records = csv.reader(io.StringIO(value), quoting=csv.QUOTE_NONE)
        return [item.strip() for row in records if (item := ",".join(row)).strip()]

    @staticmethod
    def buildx_driver_map(arguments: list[str]) -> dict[str, str]:
        # Buildx 0.31.1 builder.csvToMap calls go-csvvalue.Fields, then SplitN
        # on '='. For these single-line fields its strict double-quoted CSV
        # syntax matches csv.reader; commas inside values need whole-field quotes.
        options = {}
        for argument in arguments:
            for field in next(csv.reader([argument], strict=True)):
                key, separator, value = field.partition("=")
                if not separator:
                    raise ValueError(f"invalid value {field!r}, expecting k=v")
                options[key] = value
        return options

    def test_local_buildx_proxy_values_survive_both_csv_parsing_layers(self) -> None:
        expected = {
            "env.http_proxy": "http://10.0.2.2:27892",
            "env.https_proxy": "http://10.0.2.2:27892",
            "env.no_proxy": "localhost,127.0.0.1,::1,postgres,backend,lab-postgres",
        }
        for job in ("image-build", "openscience-overlay"):
            with self.subTest(job=job):
                body = policy.workflow_job_body(CI_TEXT, job, [])
                step = next(item for item in policy.workflow_step_blocks(body)
                            if item.startswith("      - name: Set up Buildx for local runner\n"))
                value = "\n".join(line.removeprefix("            ") for line in
                                  step.split("          driver-opts: |\n", 1)[1].splitlines())
                arguments = self.action_driver_opts(value)
                self.assertEqual(len(arguments), 3)
                self.assertEqual(arguments[-1], '"env.no_proxy=' + expected["env.no_proxy"] + '"')
                self.assertEqual(self.buildx_driver_map(arguments), expected)

    def test_buildx_csv_rejects_unquoted_and_inner_quoted_no_proxy_lists(self) -> None:
        value = "localhost,127.0.0.1,::1,postgres,backend,lab-postgres"
        for option in (
            "env.no_proxy=" + value,
            'env.no_proxy="' + value + '"',
            "'env.no_proxy=" + value + "'",
        ):
            with self.subTest(option=option):
                arguments = self.action_driver_opts(option)
                self.assertEqual(arguments, [option])
                with self.assertRaises((ValueError, csv.Error)):
                    self.buildx_driver_map(arguments)

    def test_removing_whole_field_quotes_before_buildx_reproduces_the_failure(self) -> None:
        quoted = '"env.no_proxy=localhost,127.0.0.1,::1,postgres,backend,lab-postgres"'
        self.assertIn("env.no_proxy", self.buildx_driver_map(self.action_driver_opts(quoted)))
        # A CSV pass with its default quote handling would strip these bytes.
        stripped = [",".join(row) for row in csv.reader([quoted])]
        with self.assertRaisesRegex(ValueError, "127.0.0.1.*expecting k=v"):
            self.buildx_driver_map(stripped)

    def test_local_cache_exporter_options_preserve_scope_mode_and_real_image_output(self) -> None:
        scopes = {
            "image-build": "ci-${{ matrix.cache_scope }}-${{ hashFiles(matrix.lock_pattern) }}",
            "openscience-overlay": "ci-openscience-ui-overlay-v1",
        }
        for job, scope in scopes.items():
            with self.subTest(job=job):
                body = policy.workflow_job_body(CI_TEXT, job, [])
                exports = re.findall(r"^          cache-to: (.*)$", body, re.MULTILINE)
                self.assertEqual(len(exports), 1)
                options = dict(field.split("=", 1) for field in next(csv.reader(exports)))
                self.assertEqual(options, {
                    "type": "gha", "mode": "max", "scope": scope,
                    "timeout": "5m", "ignore-error": "true",
                })
                self.assertIn("          cache-from: type=gha,scope=" + scope, body)
                build = next(step for step in policy.workflow_step_blocks(body)
                             if "uses: docker/build-push-action@" in step)
                self.assertIn("          push: false\n", build)
                self.assertIn("          load: true\n", build)
                self.assertNotIn("continue-on-error:", body)

    def test_local_cache_export_policy_cannot_drift_or_be_removed(self) -> None:
        for job in ("image-build", "openscience-overlay"):
            body = policy.workflow_job_body(CI_TEXT, job, [])
            original = re.findall(r"^          cache-to:.*$", body, re.MULTILINE)[0]
            for replacement in (
                "", original.replace(",ignore-error=true", ""),
                original.replace("ignore-error=true", "ignore-error=false"),
                original.replace(",timeout=5m", ""),
                original.replace("timeout=5m", "timeout=0s"),
                original.replace("timeout=5m", "timeout=30m"),
                original.replace("mode=max", "mode=min"),
                original.replace("scope=ci-", "scope=release-"),
                original + "\n" + original,
            ):
                with self.subTest(job=job, replacement=replacement):
                    changed = self.replace_job(job, original, replacement)
                    failures: list[str] = []
                    policy.validate_local_runner_controls(changed, failures)
                    self.assertTrue(any(job in failure and "cache export" in failure
                                        for failure in failures), failures)

    def test_only_cache_exports_may_ignore_errors_and_hosted_cache_policy_stays_strict(self) -> None:
        for job in ("image-build", "openscience-overlay"):
            body = policy.workflow_job_body(CI_TEXT, job, [])
            build = next(step for step in policy.workflow_step_blocks(body)
                         if "uses: docker/build-push-action@" in step)
            for before, after in (
                (policy.SELECTABLE_RUNNER_LINE,
                 policy.SELECTABLE_RUNNER_LINE + "\n    continue-on-error: true"),
                (build, build.splitlines()[0] + "\n        continue-on-error: true\n"
                 + "\n".join(build.splitlines()[1:]) + "\n"),
            ):
                with self.subTest(job=job, control=before.splitlines()[0]):
                    failures: list[str] = []
                    policy.validate_local_runner_controls(self.replace_job(job, before, after), failures)
                    self.assertTrue(any("only cache export errors" in failure
                                        for failure in failures), failures)
            for before, after in (("          load: true", "          load: false"),
                                  ("          push: false", "          push: true")):
                with self.subTest(job=job, control=before):
                    changed = self.replace_job(job, before, after)
                    failures = []
                    policy.validate_backend_image_identity_policy(changed, failures)
                    policy.validate_openscience_release_policy(changed, failures)
                    self.assertTrue(any(job in failure for failure in failures), failures)
        for job in policy.PUBLISHING_JOBS:
            body = policy.workflow_job_body(CI_TEXT, job, [])
            for export in re.findall(r"^          cache-to:.*$", body, re.MULTILINE):
                with self.subTest(job=job, export=export):
                    failures = []
                    policy.validate_local_runner_controls(
                        self.replace_job(job, export, export + ",timeout=5m,ignore-error=true"), failures)
                    self.assertTrue(any(job in failure and "cache export" in failure
                                        for failure in failures), failures)

    def test_hosted_jobs_and_global_environment_cannot_receive_local_proxy(self) -> None:
        for job in policy.PUBLISHING_JOBS:
            changed = self.replace_job(job, "\n".join(policy.BUILDX_SETUP_LINES),
                                       "\n".join(policy.LOCAL_BUILDX_SETUP_LINES))
            failures: list[str] = []
            policy.validate_runner_routing(changed, failures)
            policy.validate_local_runner_controls(changed, failures)
            self.assertTrue(any(job in failure for failure in failures), failures)
        changed = CI_TEXT.replace("env:\n", "env:\n  http_proxy: http://10.0.2.2:27892\n", 1)
        failures = []
        policy.validate_runner_routing(changed, failures)
        self.assertTrue(any("proxy" in failure for failure in failures), failures)

    def test_frontend_worker_limit_cannot_be_removed_or_skip_tests(self) -> None:
        for replacement in (
            "npm test", "npm test -- --maxWorkers=8",
            "npm test -- --maxWorkers=4 --passWithNoTests",
            "npm test -- --maxWorkers=4 || true",
        ):
            with self.subTest(replacement=replacement):
                changed = self.replace_job("frontend", "npm test -- --maxWorkers=4", replacement)
                failures: list[str] = []
                policy.validate_local_runner_controls(changed, failures)
                self.assertTrue(any("frontend" in failure for failure in failures), failures)

    def test_actionlint_cannot_accept_wildcard_labels_or_ignore_checks(self) -> None:
        for changed in (
            "", policy.ACTIONLINT_CONFIG.replace("nexpoly-ci-ephemeral", "'*'"),
            policy.ACTIONLINT_CONFIG + "    - another-runner\n",
            policy.ACTIONLINT_CONFIG + "paths:\n  '**':\n    ignore: ['runner-label']\n",
        ):
            with self.subTest(changed=changed):
                failures: list[str] = []
                policy.validate_actionlint_config(changed, failures)
                self.assertTrue(failures)


class StructuredWorkflowPolicyTests(unittest.TestCase):
    def test_candidate_and_published_images_require_isolation_smoke(self) -> None:
        failures: list[str] = []
        policy.validate_isolation_image_smoke(CI_TEXT, failures)
        self.assertEqual(failures, [])
        for job in ("image-build", "release"):
            with self.subTest(job=job):
                body = policy.workflow_job_body(CI_TEXT, job, [])
                changed = CI_TEXT.replace(body, body.replace(
                    "scripts/ci/test_isolated_backend_image.sh", "# omitted isolation smoke"
                ))
                failures = []
                policy.validate_isolation_image_smoke(changed, failures)
                self.assertTrue(any(job in failure for failure in failures), failures)

    def test_lightweight_backend_tests_have_a_locked_pytest_job_and_gate(self) -> None:
        failures: list[str] = []
        policy.validate_lightweight_backend_tests(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_affected_python_setups_omit_optional_cache_without_changing_other_jobs(self) -> None:
        for job in ("lightweight-backend-tests", "worker-tests"):
            with self.subTest(job=job):
                body = policy.workflow_job_body(CI_TEXT, job, [])
                setup = [step.rstrip() for step in policy.workflow_step_blocks(body)
                         if "uses: actions/setup-python@" in step]
                self.assertEqual(setup, [policy.UNCACHED_PYTHON311_STEP])
                self.assertNotIn("cache:", setup[0])
                self.assertNotIn("cache-dependency-path:", setup[0])
        for job in ("backend-tests", "dft-worker-tests", "property-filter-mcp-tests"):
            with self.subTest(job=job):
                other = policy.workflow_job_body(CI_TEXT, job, [])
                self.assertIn("          cache: pip\n", other)

    def test_lightweight_python_setup_rejects_cache_reintroduction_or_weakened_execution(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "lightweight-backend-tests", [])
        setup = policy.UNCACHED_PYTHON311_STEP
        for replacement in (
            setup + "\n          cache: pip",
            setup + "\n          cache-dependency-path: server_monitoring/requirements.lock",
            setup.replace('python-version: "3.11"', 'python-version: "3.12"'),
            setup.replace("a26af69be951a213d495a4c3e4e4022e16d87065", "0" * 40),
            setup.replace("        with:", "        continue-on-error: true\n        with:"),
            setup.replace("        with:", "        if: false\n        with:"),
        ):
            with self.subTest(replacement=replacement):
                failures: list[str] = []
                policy.validate_lightweight_backend_tests(
                    CI_TEXT.replace(body, body.replace(setup, replacement, 1), 1), failures)
                self.assertTrue(any("without pip cache" in failure for failure in failures), failures)
        for before, after in (
            ("    timeout-minutes: 10", "    timeout-minutes: 20"),
            ("--require-hashes", ""),
            ("-r server_monitoring/requirements.lock", ""),
        ):
            with self.subTest(control=before):
                failures = []
                policy.validate_lightweight_backend_tests(
                    CI_TEXT.replace(body, body.replace(before, after, 1), 1), failures)
                self.assertTrue(failures)

    def test_worker_python_setup_rejects_cache_reintroduction_or_changed_python(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "worker-tests", [])
        setup = policy.UNCACHED_PYTHON311_STEP
        for replacement in (
            setup + "\n          cache: pip",
            setup + "\n          cache-dependency-path: workers/monomer_md_worker/requirements.lock",
            setup.replace('python-version: "3.11"', 'python-version: "3.12"'),
            setup.replace("a26af69be951a213d495a4c3e4e4022e16d87065", "0" * 40),
            setup.replace("        with:", "        continue-on-error: true\n        with:"),
            setup.replace("        with:", "        if: false\n        with:"),
        ):
            with self.subTest(replacement=replacement):
                failures: list[str] = []
                policy.validate_local_runner_controls(
                    CI_TEXT.replace(body, body.replace(setup, replacement, 1), 1), failures)
                self.assertTrue(any("worker-tests" in failure and "without pip cache" in failure
                                    for failure in failures), failures)

    def test_lightweight_tests_cannot_leak_into_unittest_or_skip_pytest(self) -> None:
        for pattern in (
            "test_*_poc_*.py", "test_lightweight_*.py",
            "test_server_monitoring_*.py", "test_verify_server_monitoring_*.py",
        ):
            for needle in (f"! -name '{pattern}'", f"-name '{pattern}'"):
                with self.subTest(needle=needle):
                    job_name = "script-tests" if needle.startswith("!") else "lightweight-backend-tests"
                    job = policy.workflow_job_body(CI_TEXT, job_name, [])
                    self.assertIsNotNone(job)
                    self.assertIn(needle, job)
                    changed = CI_TEXT.replace(job, job.replace(needle, "", 1), 1)
                    failures: list[str] = []
                    policy.validate_lightweight_backend_tests(changed, failures)
                    self.assertTrue(failures)

    def test_lightweight_test_failure_must_block_ci_gate(self) -> None:
        changed = CI_TEXT.replace("      - lightweight-backend-tests\n", "", 1)
        failures: list[str] = []
        policy.validate_lightweight_backend_tests(changed, failures)
        self.assertTrue(any("ci-gate" in failure for failure in failures), failures)

    def test_new_lightweight_modules_are_collected_once_without_editing_ci(self) -> None:
        names = {
            "test_future_poc_routes.py", "test_lightweight_future.py", "test_regular_script.py",
            "test_server_monitoring_future.py", "test_verify_server_monitoring_future.py",
        }
        with tempfile.TemporaryDirectory() as directory:
            tests = Path(directory) / "scripts/tests"
            tests.mkdir(parents=True)
            for name in names:
                (tests / name).touch()
            selected = {}
            for job_name in ("script-tests", "lightweight-backend-tests"):
                job = policy.workflow_job_body(CI_TEXT, job_name, [])
                command = re.search(r"find scripts/tests.*?-print \| sort", job, re.DOTALL)
                self.assertIsNotNone(command)
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", command.group()],
                    cwd=directory, check=True, capture_output=True, text=True,
                )
                selected[job_name] = {Path(path).name for path in result.stdout.splitlines()}
            self.assertEqual(selected["lightweight-backend-tests"], names - {"test_regular_script.py"})
            self.assertEqual(selected["script-tests"], {"test_regular_script.py"})

    def test_server_monitoring_suite_requires_its_locked_runtime_and_complete_collection(self) -> None:
        job = policy.workflow_job_body(CI_TEXT, "lightweight-backend-tests", [])
        for before, after in (
            ("-r server_monitoring/requirements.lock", ""),
            ("python -m pytest server_monitoring/tests -q", "python -m unittest discover server_monitoring/tests"),
            ("python -m pytest server_monitoring/tests -q", "python -m pytest server_monitoring/tests -q -k api"),
            ("      - name: Run standalone server monitoring tests\n",
             "      - name: Run standalone server monitoring tests\n        if: false\n"),
        ):
            with self.subTest(before=before, after=after):
                self.assertIn(before, job)
                changed = CI_TEXT.replace(job, job.replace(before, after, 1), 1)
                failures: list[str] = []
                policy.validate_lightweight_backend_tests(changed, failures)
                self.assertTrue(failures)

    def test_polymer_md_operator_tests_use_the_locked_offline_pytest_runtime(self) -> None:
        failures: list[str] = []
        policy.validate_polymer_md_script_tests(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_polymer_md_operator_tests_cannot_leak_into_unittest_or_lose_coverage(self) -> None:
        for name in policy.POLYMER_MD_OPERATOR_TESTS:
            for marker in (f"! -name '{name}'", f"              scripts/tests/{name} \\\n"):
                with self.subTest(name=name, marker=marker):
                    self.assertEqual(CI_TEXT.count(marker), 1)
                    failures: list[str] = []
                    policy.validate_polymer_md_script_tests(CI_TEXT.replace(marker, "", 1), failures)
                    self.assertTrue(failures)
            marker = f"              scripts/tests/{name} \\\n"
            failures = []
            policy.validate_polymer_md_script_tests(CI_TEXT.replace(marker, marker * 2, 1), failures)
            self.assertTrue(failures)

    def test_polymer_md_operator_tests_require_locked_dependencies_isolation_and_gate(self) -> None:
        backend = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        for marker in (
            "python -m pip install --require-hashes -r backend/requirements-ci.lock",
            "-r workers/polymer_md_analysis/requirements-ci.lock",
            "              workers/polymer_md_analysis/tests \\\n",
            "        if: matrix.shard == 0\n",
            "          env -i \\\n",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "python -m pytest --assert=plain --tb=short",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, backend)
                if marker == "        if: matrix.shard == 0\n":
                    selected = next(step for step in policy.workflow_step_blocks(backend)
                                    if step.startswith("      - name: Install locked trajectory analysis test dependencies\n"))
                    changed_backend = backend.replace(selected, selected.replace(marker, "", 1), 1)
                else:
                    changed_backend = backend.replace(marker, "", 1)
                changed = CI_TEXT.replace(backend, changed_backend, 1)
                failures: list[str] = []
                policy.validate_polymer_md_script_tests(changed, failures)
                self.assertTrue(failures)
        failures = []
        policy.validate_polymer_md_script_tests(CI_TEXT.replace("      - backend-tests\n", "", 1), failures)
        self.assertTrue(any("ci-gate" in failure for failure in failures))

    def test_every_script_test_module_has_exactly_one_compatible_runner(self) -> None:
        selections = {}
        for job_name in ("script-tests", "lightweight-backend-tests"):
            job = policy.workflow_job_body(CI_TEXT, job_name, [])
            command = re.search(r"find scripts/tests.*?-print \| sort", job, re.DOTALL)
            self.assertIsNotNone(command)
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", command.group()],
                cwd=ROOT, check=True, capture_output=True, text=True,
            )
            selections[job_name] = [Path(path).name for path in result.stdout.splitlines()]
        for job_name in ("backend-tests", "worker-tests", "property-filter-mcp-tests"):
            job = policy.workflow_job_body(CI_TEXT, job_name, [])
            selections[job_name] = re.findall(r"\bscripts/tests/(test_[A-Za-z0-9_]+\.py)\b", job)
        paths = sorted((ROOT / "scripts/tests").glob("test_*.py"))
        assigned = [name for names in selections.values() for name in names]
        self.assertCountEqual(assigned, [path.name for path in paths])
        pytest_modules = set(assigned) - set(selections["script-tests"])
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports_pytest = any(
                (isinstance(node, ast.Import) and any(alias.name == "pytest" for alias in node.names))
                or (isinstance(node, ast.ImportFrom) and node.module == "pytest")
                for node in ast.walk(tree)
            )
            functions = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            if imports_pytest or (any(name.startswith("test_") for name in functions) and "load_tests" not in functions):
                with self.subTest(pytest_module=path.name):
                    self.assertIn(path.name, pytest_modules)

    def test_mcp_tests_have_an_independent_locked_database_job_and_gate(self) -> None:
        failures: list[str] = []
        policy.validate_independent_mcp_tests(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_mcp_suite_cannot_leak_into_script_tests_or_lose_coverage(self) -> None:
        for marker in (
            "              ! -name 'test_verify_property_filter_mcp.py' \\\n",
            "      - property-filter-mcp-tests\n",
            "          python -m pytest -c backend/mcp_tests/pytest.ini backend/mcp_tests -q\n",
            "          python -m unittest -v scripts/tests/test_verify_property_filter_mcp.py\n",
        ):
            with self.subTest(marker=marker):
                self.assertEqual(CI_TEXT.count(marker), 1)
                failures: list[str] = []
                policy.validate_independent_mcp_tests(CI_TEXT.replace(marker, "", 1), failures)
                self.assertTrue(failures)

    def test_mcp_database_and_dependency_contract_cannot_be_replaced_or_skipped(self) -> None:
        job = policy.workflow_job_body(CI_TEXT, "property-filter-mcp-tests", [])
        for before, after in (
            ("backend/requirements-property-filter-mcp-test.lock", "backend/requirements-ci.lock"),
            ("--require-hashes", ""),
            (policy.EXPECTED_POSTGRES_IMAGE, "postgres:latest"),
            ("POSTGRES_USER: mcp_test_admin", "POSTGRES_USER: application_admin"),
            ("127.0.0.1:5432/mcp_test_admin", "production.invalid:5432/nexpoly"),
            ("umask 077", "umask 022"),
            ("    timeout-minutes: 20", "    if: false\n    timeout-minutes: 20"),
            ("python -m pytest -c backend/mcp_tests/pytest.ini backend/mcp_tests -q",
             "python -m pytest -c backend/mcp_tests/pytest.ini backend/mcp_tests -q -k server_unit"),
        ):
            with self.subTest(before=before):
                self.assertIn(before, job)
                failures: list[str] = []
                changed = CI_TEXT.replace(job, job.replace(before, after, 1), 1)
                policy.validate_independent_mcp_tests(changed, failures)
                self.assertTrue(failures)

    def test_mcp_lock_cannot_be_installed_into_the_scientific_backend_job(self) -> None:
        job = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        changed = CI_TEXT.replace(job, job + "\n        run: pip install -r backend/requirements-property-filter-mcp-test.lock\n", 1)
        failures: list[str] = []
        policy.validate_independent_mcp_tests(changed, failures)
        self.assertTrue(any("backend-tests" in failure for failure in failures))

    def test_development_overlay_suite_requires_the_locked_browser_and_all_node_tests(self) -> None:
        for marker in (
            "          ops/openscience-ui-overlay/node_modules/.bin/playwright install --with-deps chromium\n",
            "          node --test ops/openscience-mcp-dev/*.test.mjs\n",
        ):
            with self.subTest(marker=marker):
                self.assertEqual(CI_TEXT.count(marker), 1)
                failures: list[str] = []
                policy.validate_independent_mcp_tests(CI_TEXT.replace(marker, "", 1), failures)
                self.assertTrue(failures)

    def test_adopted_git_permission_documentation_is_complete(self) -> None:
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            DEPLOYMENT_TEXT,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertEqual(failures, [])

    def test_adopted_git_permission_docs_require_both_confirmations(self) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            "  --confirm-permission-impact-sha256 sha256:<reviewed-impact-digest>\n",
            "",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("plan and impact confirmations" in failure for failure in failures),
            failures,
        )

    def test_source_successor_docs_require_both_confirmations(self) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            "  --confirm-source-successor-impact-sha256 "
            "sha256:<reviewed-impact-digest>\n",
            "",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any(
                "source-successor apply and abort" in failure
                for failure in failures
            ),
            failures,
        )

    def test_source_successor_docs_bind_candidate_nonexecution(self) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            "standard-library-only",
            "candidate-powered",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("standard-library-only" in failure for failure in failures),
            failures,
        )

    def test_source_successor_docs_keep_old_and_current_trust_separate(
        self,
    ) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            "separate evidence and must not be compared for equality",
            "interchangeable evidence that may be compared for equality",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("must not be compared for equality" in failure for failure in failures),
            failures,
        )

    def test_source_successor_docs_pin_the_fixed_13_file_manifest(
        self,
    ) -> None:
        changed = RELEASE_CONTROLLER_TEXT.replace(
            "fixed 13-file manifest",
            "dynamically discovered manifest",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            DEPLOYMENT_TEXT,
            changed,
            failures,
        )
        self.assertTrue(
            any("fixed 13-file manifest" in failure for failure in failures),
            failures,
        )

    def test_source_successor_docs_require_unit_schema_v2_and_v4_v3(
        self,
    ) -> None:
        mutations = (
            (
                "`state/adopted-unit-permissions.json` authority must all use "
                "schema v2",
                "`state/adopted-unit-permissions.json` authority may use "
                "schema v1",
            ),
            ("descriptor v4", "descriptor v3"),
            ("current-state v3", "current-state v2"),
        )
        for old, new in mutations:
            with self.subTest(contract=old):
                changed = DEPLOYMENT_TEXT.replace(old, new, 1)
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    changed,
                    RELEASE_CONTROLLER_TEXT,
                    failures,
                )
                self.assertTrue(failures)

    def test_source_successor_docs_pin_all_eight_lineage_anchors(
        self,
    ) -> None:
        for anchor in (
            "`source_successor_authority_sha256`",
            "`source_successor_completed_journal_sha256`",
            "`unit_permission_authority_sha256`",
            "`unit_permission_completed_journal_sha256`",
            "`unit_permission_transaction_inventory_sha256`",
            "`production_git_snapshot_authority_sha256`",
            "`bootstrap_router_intent_sha256`",
            "`bootstrap_router_authority_sha256`",
        ):
            with self.subTest(anchor=anchor):
                changed = RELEASE_CONTROLLER_TEXT.replace(
                    anchor,
                    "`removed_lineage_anchor`",
                    1,
                )
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    DEPLOYMENT_TEXT,
                    changed,
                    failures,
                )
                self.assertTrue(
                    any(anchor in failure for failure in failures),
                    failures,
                )

    def test_source_successor_docs_make_written_lineage_permanent(
        self,
    ) -> None:
        mutations = (
            (
                "Historical current-state v3 records may\nomit",
                "Historical current-state v3 records must\ninvent",
            ),
            (
                "once written, all eight\nanchors are permanent",
                "all eight anchors may later be\nremoved",
            ),
        )
        for old, new in mutations:
            with self.subTest(contract=old):
                changed = DEPLOYMENT_TEXT.replace(old, new, 1)
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    changed,
                    RELEASE_CONTROLLER_TEXT,
                    failures,
                )
                self.assertTrue(
                    any(old.split()[0] in failure for failure in failures),
                    failures,
                )

    def test_first_deployment_commands_are_strictly_ordered(self) -> None:
        rehearsal_plan = policy.ORDINARY_DEPLOYMENT_COMMANDS[2]
        rehearsal_apply = policy.ORDINARY_DEPLOYMENT_COMMANDS[3]
        for label, deployment, controller in (
            (
                "deployment",
                DEPLOYMENT_TEXT,
                RELEASE_CONTROLLER_TEXT,
            ),
            (
                "release-controller",
                DEPLOYMENT_TEXT,
                RELEASE_CONTROLLER_TEXT,
            ),
        ):
            with self.subTest(document=label):
                original = deployment if label == "deployment" else controller
                changed = original.replace(rehearsal_plan, "ORDER-TOKEN", 1)
                changed = changed.replace(rehearsal_apply, rehearsal_plan, 1)
                changed = changed.replace("ORDER-TOKEN", rehearsal_apply, 1)
                self.assertEqual(changed.count(rehearsal_plan), 1)
                self.assertEqual(changed.count(rehearsal_apply), 1)
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    changed if label == "deployment" else deployment,
                    changed if label == "release-controller" else controller,
                    failures,
                )
                self.assertTrue(
                    any(
                        "must order one exact direct plan" in failure
                        for failure in failures
                    ),
                    failures,
                )

    def test_successor_and_unit_authorities_precede_first_deployment(
        self,
    ) -> None:
        successor_apply = policy.SOURCE_SUCCESSOR_APPLY_COMMAND
        unit_plan = policy.UNIT_PERMISSION_PLAN_COMMAND
        for label, original in (
            ("deployment", DEPLOYMENT_TEXT),
            ("release-controller", RELEASE_CONTROLLER_TEXT),
        ):
            with self.subTest(document=label):
                changed = original.replace(successor_apply, "ORDER-TOKEN", 1)
                changed = changed.replace(unit_plan, successor_apply, 1)
                changed = changed.replace("ORDER-TOKEN", unit_plan, 1)
                self.assertEqual(changed.count(successor_apply), 1)
                self.assertEqual(changed.count(unit_plan), 1)
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    changed if label == "deployment" else DEPLOYMENT_TEXT,
                    (
                        changed
                        if label == "release-controller"
                        else RELEASE_CONTROLLER_TEXT
                    ),
                    failures,
                )
                self.assertTrue(
                    any(
                        "must order one exact snapshot"
                        in failure
                        for failure in failures
                    ),
                    failures,
                )

    def test_source_successor_docs_freeze_main_until_first_current_state(
        self,
    ) -> None:
        for label, original in (
            ("deployment", DEPLOYMENT_TEXT),
            ("release-controller", RELEASE_CONTROLLER_TEXT),
        ):
            for marker in policy.SOURCE_SUCCESSOR_MAIN_FREEZE_MARKERS:
                with self.subTest(document=label, marker=marker):
                    marker_pattern = r"\s+".join(
                        re.escape(token) for token in marker.split()
                    )
                    changed, replacements = re.subn(
                        marker_pattern,
                        "removed-source-successor-main-freeze-contract",
                        original,
                    )
                    self.assertGreaterEqual(replacements, 1)
                    failures: list[str] = []
                    policy.validate_adopted_permission_documentation_text(
                        changed if label == "deployment" else DEPLOYMENT_TEXT,
                        (
                            changed
                            if label == "release-controller"
                            else RELEASE_CONTROLLER_TEXT
                        ),
                        failures,
                    )
                    self.assertTrue(
                        any(marker in failure for failure in failures),
                        failures,
                    )

    def test_control_chain_only_docs_do_not_authorize_mutating_commands(
        self,
    ) -> None:
        for label, original in (
            ("deployment", DEPLOYMENT_TEXT),
            ("release-controller", RELEASE_CONTROLLER_TEXT),
        ):
            for marker in policy.CONTROL_CHAIN_ONLY_COMMAND_MARKERS:
                with self.subTest(document=label, marker=marker):
                    self.assertEqual(original.count(marker), 1)
                    changed = original.replace(
                        marker,
                        "removed-control-chain-only-command-warning",
                        1,
                    )
                    failures: list[str] = []
                    policy.validate_adopted_permission_documentation_text(
                        changed if label == "deployment" else DEPLOYMENT_TEXT,
                        (
                            changed
                            if label == "release-controller"
                            else RELEASE_CONTROLLER_TEXT
                        ),
                        failures,
                    )
                    self.assertTrue(
                        any(marker in failure for failure in failures),
                        failures,
                    )

    def test_mutable_role_precedes_first_deployment(self) -> None:
        for label, original, role_marker in (
            (
                "deployment",
                DEPLOYMENT_TEXT,
                policy.MUTABLE_ROLE_PLAN_COMMAND,
            ),
            (
                "release-controller",
                RELEASE_CONTROLLER_TEXT,
                policy.CONTROLLER_MUTABLE_ROLE_MARKER,
            ),
        ):
            with self.subTest(document=label):
                unit_apply = policy.UNIT_PERMISSION_APPLY_COMMAND
                changed = original.replace(unit_apply, "ORDER-TOKEN", 1)
                changed = changed.replace(role_marker, unit_apply, 1)
                changed = changed.replace("ORDER-TOKEN", role_marker, 1)
                failures: list[str] = []
                policy.validate_adopted_permission_documentation_text(
                    changed if label == "deployment" else DEPLOYMENT_TEXT,
                    (
                        changed
                        if label == "release-controller"
                        else RELEASE_CONTROLLER_TEXT
                    ),
                    failures,
                )
                self.assertTrue(
                    any("must order one exact snapshot" in failure for failure in failures),
                    failures,
                )

    def test_unit_permission_docs_require_exact_abort(self) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            policy.UNIT_PERMISSION_ABORT_COMMAND,
            "removed-unit-permission-abort",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any(
                "deployment runbook also carrying exact abort" in failure
                for failure in failures
            ),
            failures,
        )

    def test_successor_implementation_contract_is_cross_checked(self) -> None:
        failures: list[str] = []
        policy.validate_successor_authority_contract_source_text(
            SOURCE_SUCCESSOR_TEXT,
            ADOPT_RUNTIME_PREREQUISITES_TEXT,
            PULL_DEPLOY_CONTROLLER_TEXT,
            failures,
        )
        self.assertEqual(failures, [])

    def test_successor_implementation_rejects_manifest_drift(self) -> None:
        mutations = (
            (
                SOURCE_SUCCESSOR_TEXT.replace(
                    '    "scripts/bridge_deploy_core.py",\n',
                    '    "scripts/unreviewed_dynamic_file.py",\n',
                    1,
                ),
                ADOPT_RUNTIME_PREREQUISITES_TEXT,
                PULL_DEPLOY_CONTROLLER_TEXT,
            ),
            (
                SOURCE_SUCCESSOR_TEXT,
                ADOPT_RUNTIME_PREREQUISITES_TEXT.replace(
                    '    "scripts/bridge_deploy_core.py",\n',
                    '    "scripts/unreviewed_dynamic_file.py",\n',
                    1,
                ),
                PULL_DEPLOY_CONTROLLER_TEXT,
            ),
            (
                SOURCE_SUCCESSOR_TEXT,
                ADOPT_RUNTIME_PREREQUISITES_TEXT,
                PULL_DEPLOY_CONTROLLER_TEXT.replace(
                    '+ ("scripts/bridge_deploy_core.py",)',
                    '+ ("scripts/unreviewed_dynamic_file.py",)',
                    1,
                ),
            ),
        )
        for successor, prerequisites, controller in mutations:
            with self.subTest(
                changed_source=(
                    "publisher"
                    if successor != SOURCE_SUCCESSOR_TEXT
                    else "adopter"
                    if prerequisites != ADOPT_RUNTIME_PREREQUISITES_TEXT
                    else "controller"
                )
            ):
                failures: list[str] = []
                policy.validate_successor_authority_contract_source_text(
                    successor,
                    prerequisites,
                    controller,
                    failures,
                )
                self.assertTrue(
                    any(
                        "fixed 13-file manifest" in failure
                        for failure in failures
                    ),
                    failures,
                )

    def test_successor_implementation_rejects_equal_trust_proofs(self) -> None:
        changed = SOURCE_SUCCESSOR_TEXT.replace(
            "sha256:ba12709eb87ebc3ca51ac6ebcaca425be50487420c3529b80ec8696cb8602a3b",
            "sha256:dd8c493199fd02daf621e7ffbcd51ca35ebf7da0e6f77fefd0759137c7a408d4",
            1,
        )
        failures: list[str] = []
        policy.validate_successor_authority_contract_source_text(
            changed,
            ADOPT_RUNTIME_PREREQUISITES_TEXT,
            PULL_DEPLOY_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("two distinct digest proofs" in failure for failure in failures),
            failures,
        )

    def test_successor_implementation_rejects_unit_schema_drift(self) -> None:
        changed = ADOPT_RUNTIME_PREREQUISITES_TEXT.replace(
            "        schema_version = (\n"
            "            2\n"
            "            if \"adopted_git_permission_source_successor_sha256\" "
            "in context\n",
            "        schema_version = (\n"
            "            3\n"
            "            if \"adopted_git_permission_source_successor_sha256\" "
            "in context\n",
            1,
        )
        failures: list[str] = []
        policy.validate_successor_authority_contract_source_text(
            SOURCE_SUCCESSOR_TEXT,
            changed,
            PULL_DEPLOY_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any(
                "final authority must use schema v2" in failure
                for failure in failures
            ),
            failures,
        )

    def test_successor_implementation_rejects_descriptor_or_lineage_drift(
        self,
    ) -> None:
        mutations = (
            (
                "DESCRIPTOR_SCHEMA_VERSION = 4",
                "DESCRIPTOR_SCHEMA_VERSION = 3",
                "descriptor v4",
            ),
            (
                '\nADOPTION_SUCCESSOR_LINEAGE_FIELDS = {\n'
                '    "schema_version",\n'
                '    "source_successor_authority_sha256",\n'
                '    "source_successor_completed_journal_sha256",\n',
                '\nADOPTION_SUCCESSOR_LINEAGE_FIELDS = {\n'
                '    "schema_version",\n'
                '    "source_successor_authority_sha256",\n'
                '    "removed_completed_journal_anchor",\n',
                "eight permanent raw-authority anchors",
            ),
            (
                '    "unit_permission_transaction_inventory_sha256",\n'
                '    "production_git_snapshot_authority_sha256",\n',
                '    "removed_unit_transaction_inventory_anchor",\n'
                '    "production_git_snapshot_authority_sha256",\n',
                "eight permanent raw-authority anchors",
            ),
            (
                'if unit is None or unit.get("schema_version") != 2:',
                'if unit is None or unit.get("schema_version") != 1:',
                "reject a non-v2 unit authority",
            ),
        )
        for old, new, expected_failure in mutations:
            with self.subTest(contract=old):
                changed = PULL_DEPLOY_CONTROLLER_TEXT.replace(old, new, 1)
                self.assertNotEqual(changed, PULL_DEPLOY_CONTROLLER_TEXT)
                failures: list[str] = []
                policy.validate_successor_authority_contract_source_text(
                    SOURCE_SUCCESSOR_TEXT,
                    ADOPT_RUNTIME_PREREQUISITES_TEXT,
                    changed,
                    failures,
                )
                self.assertTrue(
                    any(expected_failure in failure for failure in failures),
                    failures,
                )

    def test_adopted_git_permission_docs_reject_legacy_execution(self) -> None:
        insertion = "./scripts/install_legacy_takeover_prerequisites.py \\\n"
        marker = "Next provision the dedicated mutable-data audit login."
        changed = DEPLOYMENT_TEXT.replace(marker, insertion + marker, 1)
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("must not execute" in failure for failure in failures),
            failures,
        )

    def test_adopted_git_permission_docs_bind_exact_chmod_scope(self) -> None:
        changed = DEPLOYMENT_TEXT.replace(".git/**", ".git/*", 1)
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("checkout root and `.git/**`" in failure for failure in failures),
            failures,
        )

    def test_adopted_git_permission_docs_forbid_old_controller_probe(
        self,
    ) -> None:
        changed = DEPLOYMENT_TEXT.replace(
            "does not invoke that old controller",
            "may invoke that old controller",
            1,
        )
        failures: list[str] = []
        policy.validate_adopted_permission_documentation_text(
            changed,
            RELEASE_CONTROLLER_TEXT,
            failures,
        )
        self.assertTrue(
            any("does not invoke" in failure for failure in failures),
            failures,
        )

    def test_complete_history_is_bound_to_all_consuming_jobs(self) -> None:
        failures: list[str] = []
        policy.validate_complete_history_checkouts(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_global_fetch_depth_count_cannot_mask_the_wrong_job(self) -> None:
        script_job = CI_TEXT.index("  script-tests:\n")
        script_fetch = CI_TEXT.index("fetch-depth: 0", script_job)
        changed = (
            CI_TEXT[:script_fetch]
            + "fetch-depth: 1"
            + CI_TEXT[script_fetch + len("fetch-depth: 0") :]
        )
        policy_job = changed.index("  policy:\n")
        policy_credentials = changed.index(
            "persist-credentials: false",
            policy_job,
        )
        insertion = policy_credentials + len("persist-credentials: false")
        changed = changed[:insertion] + "\n          fetch-depth: 0" + changed[insertion:]
        self.assertEqual(
            changed.count("fetch-depth: 0"),
            CI_TEXT.count("fetch-depth: 0"),
        )

        failures: list[str] = []
        policy.validate_complete_history_checkouts(changed, failures)
        self.assertTrue(
            any(
                "script-tests must have one exact candidate checkout" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_matrix_uses_the_reviewed_job_budget(self) -> None:
        failures: list[str] = []
        policy.validate_backend_tests_budget(CI_TEXT, failures)
        policy.validate_script_tests_budget(CI_TEXT, failures)
        self.assertEqual(failures, [])
        body = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        self.assertIn("        shard: [0, 1, 2]\n", body)
        self.assertIn("          cache: pip\n", body)
        self.assertIn("          cache-dependency-path: backend/requirements-ci.lock\n", body)

    def test_backend_budget_rejects_old_unreviewed_and_host_watchdog_values(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        for value in ("0", "40", "74", "76", "105", "106", "180", '"75"',
                      "${{ matrix.timeout }}"):
            with self.subTest(value=value):
                changed = CI_TEXT.replace(body, body.replace(
                    "    timeout-minutes: 75\n", f"    timeout-minutes: {value}\n", 1), 1)
                failures: list[str] = []
                policy.validate_backend_tests_budget(changed, failures)
                self.assertTrue(any("75-minute job budget" in failure for failure in failures), failures)

    def test_backend_budget_requires_one_real_job_level_field(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        for replacement in (
            "", "    # timeout-minutes: 75\n", "        timeout-minutes: 75\n",
            "    timeout-minutes: 75\n    timeout-minutes: 75\n",
            "    timeout-minutes: 75\n    timeout-minutes: 106\n",
        ):
            with self.subTest(replacement=replacement):
                changed = CI_TEXT.replace(body, body.replace(
                    "    timeout-minutes: 75\n", replacement, 1), 1)
                failures: list[str] = []
                policy.validate_backend_tests_budget(changed, failures)
                self.assertTrue(any("75-minute job budget" in failure for failure in failures), failures)

    def test_workflow_policy_cli_rejects_the_old_backend_budget(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "backend-tests", [])
        changed = CI_TEXT.replace(body, body.replace(
            "    timeout-minutes: 75\n", "    timeout-minutes: 40\n", 1), 1)
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory) / "ci.yml"
            candidate.write_text(changed)
            with mock.patch.object(policy, "CI_PATH", candidate), mock.patch("builtins.print") as printed:
                self.assertEqual(policy.main(), 1)
        self.assertTrue(any("75-minute job budget" in str(call) for call in printed.call_args_list))

    def test_frontend_retains_reviewed_budget_and_npm_cache(self) -> None:
        failures: list[str] = []
        policy.validate_frontend_budget(CI_TEXT, failures)
        self.assertEqual(failures, [])
        body = policy.workflow_job_body(CI_TEXT, "frontend", [])
        self.assertIn("          cache: npm\n", body)
        self.assertIn("          cache-dependency-path: frontend/package-lock.json\n", body)

    def test_frontend_budget_rejects_old_and_unreviewed_values(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "frontend", [])
        for value in ("0", "25", "30", "34", "36", "40", "75", "105", "106", '"35"',
                      "${{ matrix.timeout }}"):
            with self.subTest(value=value):
                changed = CI_TEXT.replace(body, body.replace(
                    "    timeout-minutes: 35\n", f"    timeout-minutes: {value}\n", 1), 1)
                failures: list[str] = []
                policy.validate_frontend_budget(changed, failures)
                self.assertTrue(any("35-minute job budget" in failure for failure in failures), failures)

    def test_frontend_budget_requires_one_real_job_level_field(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "frontend", [])
        for replacement in (
            "", "    # timeout-minutes: 35\n", "        timeout-minutes: 35\n",
            "    timeout-minutes: 35\n    timeout-minutes: 35\n",
            "    timeout-minutes: 35\n    timeout-minutes: 75\n",
        ):
            with self.subTest(replacement=replacement):
                changed = CI_TEXT.replace(body, body.replace(
                    "    timeout-minutes: 35\n", replacement, 1), 1)
                failures: list[str] = []
                policy.validate_frontend_budget(changed, failures)
                self.assertTrue(any("35-minute job budget" in failure for failure in failures), failures)

    def test_workflow_policy_cli_rejects_the_old_frontend_budget(self) -> None:
        body = policy.workflow_job_body(CI_TEXT, "frontend", [])
        changed = CI_TEXT.replace(body, body.replace(
            "    timeout-minutes: 35\n", "    timeout-minutes: 25\n", 1), 1)
        with tempfile.TemporaryDirectory() as directory:
            candidate = Path(directory) / "ci.yml"
            candidate.write_text(changed)
            with mock.patch.object(policy, "CI_PATH", candidate), mock.patch("builtins.print") as printed:
                self.assertEqual(policy.main(), 1)
        self.assertTrue(any("35-minute job budget" in str(call) for call in printed.call_args_list))

    def test_script_tests_keep_fault_injection_budget(self) -> None:
        script_job = CI_TEXT.index("  script-tests:\n")
        timeout = CI_TEXT.index("    timeout-minutes: 40\n", script_job)
        changed = (
            CI_TEXT[:timeout]
            + "    timeout-minutes: 20\n"
            + CI_TEXT[timeout + len("    timeout-minutes: 40\n") :]
        )
        failures: list[str] = []
        policy.validate_script_tests_budget(changed, failures)
        self.assertTrue(
            any("40-minute fault-injection" in failure for failure in failures),
            failures,
        )

    def test_script_tests_cannot_exclude_successor_contracts(self) -> None:
        marker = "              ! -name 'test_dev_gpu_session.py' \\\n"
        changed = CI_TEXT.replace(
            marker,
            marker
            + "              ! -name "
            "'test_adopt_git_permission_source_successor.py' \\\n",
            1,
        )
        failures: list[str] = []
        policy.validate_script_tests_budget(changed, failures)
        self.assertTrue(
            any(
                "must not exclude successor deployment contract tests"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_exact_b_job_steps_are_structurally_ordered(self) -> None:
        failures: list[str] = []
        policy.validate_exact_b_job(CI_TEXT, failures)
        self.assertEqual(failures, [])

        login = "Log in for the exact private B images"
        transition = (
            "Run real B-schema through F/0013 and F/0014 through F/0016 transition smoke"
        )
        changed = CI_TEXT.replace(login, "TEMPORARY", 1)
        changed = changed.replace(transition, login, 1)
        changed = changed.replace("TEMPORARY", transition, 1)
        failures = []
        policy.validate_exact_b_job(changed, failures)
        self.assertTrue(
            any("missing or reorders" in failure for failure in failures),
            failures,
        )

    def test_openscience_jobs_are_structurally_governed(self) -> None:
        failures: list[str] = []
        policy.validate_openscience_release_policy(CI_TEXT, failures)
        self.assertEqual(failures, [])

        changed = CI_TEXT.replace(
            "      - name: Verify both trusted parents and rejected browser bridge cases\n",
            "      - name: Browser bridge verification removed\n",
            1,
        )
        failures = []
        policy.validate_openscience_release_policy(changed, failures)
        self.assertTrue(
            any(
                "openscience-overlay must retain the exact reviewed step sequence"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_openscience_release_cannot_publish_on_pull_requests(self) -> None:
        changed = CI_TEXT.replace(
            "github.event_name == 'push'",
            "github.event_name != 'schedule'",
        )
        failures: list[str] = []
        policy.validate_openscience_release_policy(changed, failures)
        self.assertTrue(
            any("openscience-release job is missing" in failure for failure in failures),
            failures,
        )

    def test_postgres_client_bootstrap_is_fast_and_bounded(self) -> None:
        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            CI_TEXT,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertEqual(failures, [])

        controls = (
            '[[ -x "$POSTGRES_BIN/$tool" ]] || return 1',
            "readonly MAX_INSTALL_ATTEMPTS=3",
            "-o Acquire::Retries=2",
            "-o Acquire::http::Timeout=15",
            "-o Acquire::https::Timeout=15",
            "-o DPkg::Lock::Timeout=30",
            "/usr/bin/sudo --non-interactive",
            "/usr/bin/timeout --signal=TERM --kill-after=10s 60s",
            "/usr/bin/timeout --signal=TERM --kill-after=10s 90s",
            "/usr/bin/env DEBIAN_FRONTEND=noninteractive",
            '/usr/bin/sleep "$((attempt * 5))"',
        )
        for control in controls:
            with self.subTest(control=control):
                changed = POSTGRES_CLIENT_BOOTSTRAP.replace(
                    control.encode(),
                    b"removed-reviewed-control",
                    1,
                )
                failures = []
                policy.validate_postgres_client_bootstrap(
                    CI_TEXT,
                    changed,
                    failures,
                )
                self.assertTrue(failures)

    def test_postgres_client_bootstrap_cannot_be_moved_to_another_job(
        self,
    ) -> None:
        helper_line = "          scripts/ci/ensure_postgresql_16_client.sh"
        changed = CI_TEXT.replace(helper_line, "          true", 1)
        insertion = (
            "          go run github.com/rhysd/actionlint/cmd/actionlint@v1.7.7"
        )
        changed = changed.replace(
            insertion,
            insertion + "\n" + helper_line,
            1,
        )
        self.assertEqual(
            changed.count(helper_line),
            CI_TEXT.count(helper_line),
        )

        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            changed,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertTrue(
            any("production-alias-integration" in failure for failure in failures),
            failures,
        )

    def test_backend_backup_tests_require_governed_postgres_client(self) -> None:
        changed = CI_TEXT.replace(
            "      - name: Install PostgreSQL 16 backup and restore client\n"
            "        timeout-minutes: 9\n"
            "        run: scripts/ci/ensure_postgresql_16_client.sh\n", "", 1,
        )
        failures = []
        policy.validate_postgres_client_bootstrap(changed, POSTGRES_CLIENT_BOOTSTRAP, failures)
        self.assertTrue(any("backend-tests" in failure for failure in failures), failures)

    def test_postgres_client_bootstrap_requires_each_step_timeout(self) -> None:
        changed = CI_TEXT.replace("        timeout-minutes: 9\n", "", 1)
        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            changed,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertTrue(
            any("exact active" in failure for failure in failures),
            failures,
        )

    def test_postgres_client_bootstrap_rejects_dead_code(self) -> None:
        changed_bootstrap = POSTGRES_CLIENT_BOOTSTRAP.replace(
            b"set -euo pipefail\n",
            b"set -euo pipefail\nexit 0\n",
            1,
        )
        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            CI_TEXT,
            changed_bootstrap,
            failures,
        )
        self.assertTrue(failures)

        helper_line = "          scripts/ci/ensure_postgresql_16_client.sh"
        changed_workflow = CI_TEXT.replace(
            helper_line,
            "          exit 0\n" + helper_line,
            1,
        )
        failures = []
        policy.validate_postgres_client_bootstrap(
            changed_workflow,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertTrue(failures)

    def test_postgres_client_bootstrap_rejects_alternate_duplicate(self) -> None:
        helper_line = "          scripts/ci/ensure_postgresql_16_client.sh"
        changed = CI_TEXT.replace(
            helper_line,
            helper_line
            + "\n          bash scripts/ci/ensure_postgresql_16_client.sh",
            1,
        )
        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            changed,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertTrue(failures)

    def test_postgres_client_bootstrap_rejects_commented_timeout(self) -> None:
        changed = CI_TEXT.replace(
            "        timeout-minutes: 9\n",
            "        # timeout-minutes: 9\n",
            1,
        )
        failures: list[str] = []
        policy.validate_postgres_client_bootstrap(
            changed,
            POSTGRES_CLIENT_BOOTSTRAP,
            failures,
        )
        self.assertTrue(failures)

    def test_gpu_session_compose_render_is_governed(self) -> None:
        failures: list[str] = []
        policy.validate_gpu_session_compose_policy(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_gpu_session_compose_render_requires_exact_inputs(self) -> None:
        controls = (
            (
                'NEXPOLY_DEV_FRONTEND_PORT: "9001"',
                'NEXPOLY_DEV_FRONTEND_PORT: "9002"',
                "fixed 9001 development frontend port",
            ),
            (
                'NEXPOLY_DEV_GPU_SESSION_ID: "dddddddddddddddddddddddddddddddd"',
                'NEXPOLY_DEV_GPU_SESSION_ID: "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"',
                "fixed development GPU session identity",
            ),
            (
                "NEXPOLY_GPU_STATE_ROOT: /tmp/nexpoly-gpu-state",
                "NEXPOLY_GPU_STATE_ROOT: /tmp/other-gpu-state",
                "isolated development GPU state root",
            ),
            (
                "docker compose -f docker-compose.yml -f docker-compose.dev.yml "
                "-f docker-compose.dev-gpu-launcher.yml config --quiet",
                "docker compose -f docker-compose.yml -f docker-compose.dev.yml "
                "config --quiet",
                "9001-only GPU-launcher Compose render",
            ),
            (
                "docker compose -f docker-compose.yml -f docker-compose.dev.yml "
                "-f docker-compose.dev-gpu-session.yml config --quiet",
                "docker compose -f docker-compose.yml -f docker-compose.dev.yml "
                "config --quiet",
                "base, development, and GPU-session Compose render",
            ),
        )
        for marker, replacement, expected_failure in controls:
            with self.subTest(marker=marker):
                changed = CI_TEXT.replace(marker, replacement, 1)
                failures: list[str] = []
                policy.validate_gpu_session_compose_policy(changed, failures)
                self.assertTrue(
                    any(expected_failure in failure for failure in failures),
                    failures,
                )

    def test_gpu_session_compose_render_rejects_commented_controls(self) -> None:
        controls = (
            '          NEXPOLY_DEV_FRONTEND_PORT: "9001"',
            '          NEXPOLY_DEV_GPU_SESSION_ID: "dddddddddddddddddddddddddddddddd"',
            "          NEXPOLY_GPU_STATE_ROOT: /tmp/nexpoly-gpu-state",
            "          docker compose -f docker-compose.yml -f docker-compose.dev.yml "
            "-f docker-compose.dev-gpu-launcher.yml config --quiet",
            "          docker compose -f docker-compose.yml -f docker-compose.dev.yml "
            "-f docker-compose.dev-gpu-session.yml config --quiet",
        )
        changed = CI_TEXT
        for line in controls:
            changed = changed.replace(line, "          # " + line.strip(), 1)

        failures: list[str] = []
        policy.validate_gpu_session_compose_policy(changed, failures)

        self.assertTrue(
            any(
                "active fixed 9001 development frontend port" in failure
                for failure in failures
            ),
            failures,
        )
        self.assertTrue(
            any("active fixed development GPU session identity" in failure for failure in failures),
            failures,
        )
        self.assertTrue(
            any("active isolated development GPU state root" in failure for failure in failures),
            failures,
        )
        self.assertTrue(
            any("active base, development, and GPU-session Compose render" in failure for failure in failures),
            failures,
        )

    def test_gpu_session_compose_render_rejects_disabled_step(self) -> None:
        marker = "      - name: Validate Compose configurations\n"
        changed = CI_TEXT.replace(
            marker,
            marker + "        if: ${{ false }}\n",
            1,
        )

        failures: list[str] = []
        policy.validate_gpu_session_compose_policy(changed, failures)

        self.assertTrue(
            any("must not define an if condition" in failure for failure in failures),
            failures,
        )

    def test_backend_image_identity_is_structurally_governed(self) -> None:
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(CI_TEXT, failures)
        self.assertEqual(failures, [])

    def test_backend_image_identity_rejects_changed_hash_inputs(self) -> None:
        changed = CI_TEXT.replace(
            "              backend/requirements-legacy.lock \\\n",
            "              backend/requirements-system.lock \\\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_changed_hash_algorithm(self) -> None:
        changed = CI_TEXT.replace(
            "              sha256sum | awk '{print $1}'\n",
            "              md5sum | awk '{print $1}'\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_deleted_output(self) -> None:
        changed = CI_TEXT.replace(
            '            echo "build_config_sha256=${build_config_sha256}"\n',
            "",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_empty_output(self) -> None:
        changed = CI_TEXT.replace(
            '            echo "source_tree=${source_tree}"\n',
            '            echo "source_tree="\n',
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_release_backend_image_identity_rejects_deleted_output(self) -> None:
        marker = '            echo "build_config_sha256=${build_config_sha256}"\n'
        release_start = CI_TEXT.index("  release:\n")
        marker_start = CI_TEXT.index(marker, release_start)
        changed = CI_TEXT[:marker_start] + CI_TEXT[marker_start + len(marker) :]
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "release Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_disabled_step(self) -> None:
        changed = CI_TEXT.replace(
            "        name: Resolve Backend image identity\n",
            "        name: Resolve Backend image identity\n"
            "        if: ${{ false }}\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_commented_step(self) -> None:
        changed = CI_TEXT.replace(
            "      - id: backend-identity\n",
            "      # - id: backend-identity\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity step must use the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_step_in_wrong_job(self) -> None:
        identity_step = policy.BACKEND_IMAGE_IDENTITY_STEP + "\n"
        changed = CI_TEXT.replace(identity_step, "", 1)
        policy_job = changed.index("  policy:\n")
        assertion = (
            '        run: scripts/ci/assert_candidate_sha.sh '
            '"${{ needs.resolve-sha.outputs.candidate_sha }}"\n'
        )
        insertion = changed.index(assertion, policy_job) + len(assertion)
        changed = changed[:insertion] + identity_step + changed[insertion:]
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build must contain exactly one active Backend image "
                "identity step" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_step_after_build(self) -> None:
        identity_step = policy.BACKEND_IMAGE_IDENTITY_STEP + "\n"
        changed = CI_TEXT.replace(identity_step, "", 1)
        cache_marker = (
            "          cache-to: type=gha,mode=max,scope=ci-"
            "${{ matrix.cache_scope }}-${{ hashFiles(matrix.lock_pattern) }},"
            + policy.LOCAL_CACHE_EXPORT_OPTIONS + "\n"
        )
        changed = changed.replace(
            cache_marker,
            cache_marker + identity_step,
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity must be immediately adjacent"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_unbound_build_argument(self) -> None:
        changed = CI_TEXT.replace(
            (
                "            DEPENDENCY_LOCK_SHA256="
                "${{ steps.backend-identity.outputs.dependency_lock_sha256 }}\n"
            ),
            "            DEPENDENCY_LOCK_SHA256=unknown\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend build must use the exact governed action"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_build_condition(self) -> None:
        changed = CI_TEXT.replace(
            "      - name: Build image\n"
            "        uses: docker/build-push-action@",
            "      - name: Build image\n"
            "        if: ${{ matrix.name == 'web' }}\n"
            "        uses: docker/build-push-action@",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend build must use the exact governed action"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_release_backend_identity_rejects_continue_on_error(self) -> None:
        changed = CI_TEXT.replace(
            "        name: Build and push Backend once\n"
            "        uses: docker/build-push-action@",
            "        name: Build and push Backend once\n"
            "        continue-on-error: true\n"
            "        uses: docker/build-push-action@",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "release Backend build must use the exact governed action"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_alternate_context(self) -> None:
        changed = CI_TEXT.replace(
            policy.REVIEWED_GIT_CONTEXT_LINE + "\n",
            "          context: ./alternate\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend build must use the exact governed action"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_hidden_context_injection(
        self,
    ) -> None:
        marker = (
            "      - name: Assert immutable checkout\n"
            "        run: scripts/ci/assert_candidate_sha.sh "
            '"${{ needs.resolve-sha.outputs.candidate_sha }}"\n'
        )
        image_job = CI_TEXT.index("  image-build:\n")
        insertion = CI_TEXT.index(marker, image_job) + len(marker)
        changed = (
            CI_TEXT[:insertion]
            + "      - name: Hide an unreviewed Backend source\n"
            "        run: |\n"
            "          printf 'payload\\n' > backend/app/unreviewed.py\n"
            "          printf 'backend/app/unreviewed.py\\n' >> .git/info/exclude\n"
            + CI_TEXT[insertion:]
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "exact reviewed step sequence" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_intervening_mutation(self) -> None:
        marker = "      - name: Build image\n"
        changed = CI_TEXT.replace(
            marker,
            "      - name: Mutate Backend build context\n"
            "        run: printf 'FROM scratch\\n' > Dockerfile\n"
            + marker,
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image identity must be immediately adjacent"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_disabled_verification(self) -> None:
        changed = CI_TEXT.replace(
            "      - name: Verify Backend image identity\n"
            "        if: matrix.name == 'backend'\n",
            "      - name: Verify Backend image identity\n"
            "        if: ${{ false }}\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "image-build Backend image verification must inspect the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_release_backend_identity_rejects_unbound_digest_inspection(
        self,
    ) -> None:
        changed = CI_TEXT.replace(
            (
                "          BACKEND_IMAGE: ghcr.io/lzq390/nexpoly-backend@"
                "${{ steps.backend.outputs.digest }}\n"
            ),
            "          BACKEND_IMAGE: ghcr.io/lzq390/nexpoly-backend:latest\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "release Backend image verification must inspect the exact"
                in failure
                for failure in failures
            ),
            failures,
        )

    def test_release_rejects_tag_rewrite_after_final_digest_seal(
        self,
    ) -> None:
        seal = "\n".join(policy.RELEASE_TAG_SEAL_STEP_LINES) + "\n"
        changed = CI_TEXT.replace(
            seal,
            seal
            + "      - name: Rewrite reviewed SHA tag\n"
            "        run: |\n"
            "          image=ghcr.io/lzq390/nexpoly-backend\n"
            "          docker tag local:unreviewed "
            '"${image}:sha-${{ needs.resolve-sha.outputs.candidate_sha }}"\n'
            "          docker push "
            '"${image}:sha-${{ needs.resolve-sha.outputs.candidate_sha }}"\n',
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "exact reviewed step sequence" in failure
                or "digest seal must be the final step" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_identity_rejects_changed_matrix_backend(
        self,
    ) -> None:
        changed = CI_TEXT.replace(
            "          - name: backend\n"
            "            file: Dockerfile\n",
            "          - name: backend\n"
            "            file: frontend/Dockerfile\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_image_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "exact active Backend/Web matrix" in failure
                for failure in failures
            ),
            failures,
        )

    def test_release_rejects_enabling_production_subscription_or_registration(self) -> None:
        for feature in ("SUBSCRIPTION", "REGISTRATION"):
            with self.subTest(feature=feature):
                changed = CI_TEXT.replace(f"VITE_{feature}_ENABLED=false", f"VITE_{feature}_ENABLED=true", 1)
                failures: list[str] = []
                policy.validate_backend_image_identity_policy(changed, failures)
                self.assertTrue(failures)

    def test_backend_dockerfile_identity_is_structurally_governed(self) -> None:
        failures: list[str] = []
        policy.validate_backend_dockerfile_identity_policy(
            DOCKERFILE_TEXT,
            failures,
        )
        self.assertEqual(failures, [])

    def test_backend_dockerfile_rejects_unbound_label(self) -> None:
        changed = DOCKERFILE_TEXT.replace(
            '      com.nexpoly.source.tree="$SOURCE_TREE" \\\n',
            '      com.nexpoly.source.tree="unknown" \\\n',
            1,
        )
        failures: list[str] = []
        policy.validate_backend_dockerfile_identity_policy(changed, failures)
        self.assertTrue(
            any("ARG-to-LABEL-and-ENV" in failure for failure in failures),
            failures,
        )

    def test_backend_dockerfile_rejects_unbound_environment(self) -> None:
        changed = DOCKERFILE_TEXT.replace(
            "    BUILD_CONFIG_SHA256=${BUILD_CONFIG_SHA256}\n",
            "    BUILD_CONFIG_SHA256=unknown\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_dockerfile_identity_policy(changed, failures)
        self.assertTrue(
            any("ARG-to-LABEL-and-ENV" in failure for failure in failures),
            failures,
        )

    def test_backend_dockerfile_rejects_late_identity_override(self) -> None:
        changed = DOCKERFILE_TEXT.replace(
            "WORKDIR /app/backend\n",
            "ENV BUILD_SOURCE_TREE=unknown\n\nWORKDIR /app/backend\n",
            1,
        )
        failures: list[str] = []
        policy.validate_backend_dockerfile_identity_policy(changed, failures)
        self.assertTrue(
            any(
                "must not override Backend image identity" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_assertion_script_is_pinned(self) -> None:
        failures: list[str] = []
        policy.validate_backend_image_assertion_script(
            BACKEND_IMAGE_ASSERTION,
            failures,
        )
        self.assertEqual(failures, [])

        failures = []
        policy.validate_backend_image_assertion_script(
            BACKEND_IMAGE_ASSERTION + b"\nexit 0\n",
            failures,
        )
        self.assertTrue(
            any(
                "assertion script differs" in failure
                for failure in failures
            ),
            failures,
        )

    def test_backend_image_assertion_checks_labels_and_environment(self) -> None:
        revision = "a" * 40
        tree = "b" * 40
        dependency_lock = "sha256:" + "c" * 64
        build_config = "sha256:" + "d" * 64
        config = {
            "Labels": {
                "org.opencontainers.image.revision": revision,
                "com.nexpoly.source.tree": tree,
                "com.nexpoly.backend.dependency-lock": dependency_lock,
                "com.nexpoly.backend.build-config": build_config,
            },
            "Env": [
                f"BUILD_REVISION={revision}",
                f"BUILD_SOURCE_TREE={tree}",
                f"BUILD_DEPENDENCY_LOCK_SHA256={dependency_lock}",
                f"BUILD_CONFIG_SHA256={build_config}",
            ],
        }
        environment = dict(os.environ)
        environment["FAKE_BACKEND_CONFIG"] = json.dumps(
            config,
            separators=(",", ":"),
        )
        harness = (
            "docker() { printf '%s\\n' \"$FAKE_BACKEND_CONFIG\"; }\n"
            "export -f docker\n"
            f'exec "{BACKEND_IMAGE_ASSERTION_PATH}" "$@"\n'
        )
        arguments = (
            "fake:image",
            revision,
            tree,
            dependency_lock,
            build_config,
        )
        valid = subprocess.run(
            ("bash", "-c", harness, "identity-test", *arguments),
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)

        invalid = subprocess.run(
            (
                "bash",
                "-c",
                harness,
                "identity-test",
                *arguments[:-1],
                "sha256:" + "e" * 64,
            ),
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn(
            "label com.nexpoly.backend.build-config differs",
            invalid.stderr,
        )


class ExactBTransitionPolicyTests(unittest.TestCase):
    def test_current_transition_and_mutable_digest_are_complete(self) -> None:
        failures: list[str] = []
        policy.validate_exact_b_transition(EXACT_B_TEXT, failures)
        self.assertEqual(failures, [])

    def test_0013_prefix_extracts_exact_committed_manifest_and_sql(self) -> None:
        section = EXACT_B_TEXT.split("prepare_f_0013_migrations() {", 1)[1]
        program = section.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        migration_path = "backend/migrations/postgres"

        def committed(name: str) -> bytes:
            return subprocess.check_output(
                ["git", "show", f"d9e9d2246aa2ab29c74d4b99f06f7e6afa1afa58:{migration_path}/{name}"], cwd=ROOT
            )

        original = json.loads(committed("manifest.json"))
        records = original["migrations"]
        checkpoint = next(
            index for index, record in enumerate(records)
            if record["version"] == "0013_monomer_dft_jobs"
        ) + 1
        sql = {
            f"{record['version']}.sql": committed(f"{record['version']}.sql")
            for record in records
        }
        cases = {
            "current": records,
            "missing_0016": records[:-1],
            "unexpected_0017": [*records, {"version": "0017_unreviewed"}],
            "reordered_suffix": [*records[:checkpoint], *reversed(records[checkpoint:])],
        }
        for name, migrations in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary) / "source"
                destination = Path(temporary) / "prefix"
                source.mkdir()
                destination.mkdir()
                (source / "manifest.json").write_text(
                    json.dumps({**original, "migrations": migrations}), encoding="utf-8"
                )
                for filename, content in sql.items():
                    (source / filename).write_bytes(content)
                result = subprocess.run(
                    [sys.executable, "-", str(source), str(destination)],
                    input=program,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                if name != "current":
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse((destination / "manifest.json").exists())
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = {**original, "migrations": records[:checkpoint]}
                self.assertEqual(
                    json.loads((destination / "manifest.json").read_text()), expected
                )
                expected_sql = {f"{record['version']}.sql" for record in records[:checkpoint]}
                self.assertEqual(
                    {path.name for path in destination.iterdir()},
                    expected_sql | {"manifest.json"},
                )
                for filename in expected_sql:
                    self.assertEqual((destination / filename).read_bytes(), sql[filename])

    def test_prefix_policy_rejects_omitted_0016(self) -> None:
        changed = EXACT_B_TEXT.replace('    "0016_monomer_polymerization_batch",\n', "", 1)
        failures: list[str] = []
        policy.validate_exact_b_transition(changed, failures)
        self.assertTrue(any("complete canonical 0014/0015/0016 suffix" in failure for failure in failures), failures)

    def test_final_ledger_requires_exact_0016_and_checksum(self) -> None:
        final_ledger = (
            "0016_monomer_polymerization_batch:"
            "c79b22540864ee3d7cbfb66d63870da1a65dff22250cf85acf47b688dbd9c976"
        )
        for replacement in (
            "0015_property_filter_performance:"
            "e0159576c09d31de8a7da46f728d36553f67aa75adba344f93cdc302cf000732",
            "0016_monomer_polymerization_batch:" + "0" * 64,
        ):
            with self.subTest(replacement=replacement):
                failures: list[str] = []
                policy.validate_exact_b_transition(EXACT_B_TEXT.replace(final_ledger, replacement, 1), failures)
                self.assertTrue(any("exact final 0016 ledger" in failure for failure in failures), failures)

    def test_0016_transition_keeps_b_rejection_and_mutable_digest(self) -> None:
        rejection = 'if run_backend_command "$B_BACKEND_IMAGE" "$B_DATABASE"'
        digest = '[[ "$(pre_dft_mutable_digest "$B_DATABASE")" == "$b_transition_before" ]]'
        final_start = EXACT_B_TEXT.index('b_transition_final_name=')
        for control in (rejection, digest):
            with self.subTest(control=control):
                suffix = EXACT_B_TEXT[final_start:].replace(control, "removed-control", 1)
                changed = EXACT_B_TEXT[:final_start] + suffix
                failures: list[str] = []
                policy.validate_exact_b_transition(changed, failures)
                self.assertTrue(failures)

    def test_deleted_b_to_f_transition_cannot_pass_on_legacy_markers(self) -> None:
        start_marker = (
            'b_transition_before="$(pre_dft_mutable_digest "$B_DATABASE")"'
        )
        end_marker = (
            'run_backend_command "$F_BACKEND_IMAGE" "$F_DATABASE" \\\n'
            "  python -m app.postgres_migrations --mode bootstrap"
        )
        start = EXACT_B_TEXT.index(start_marker)
        end = EXACT_B_TEXT.index(end_marker, start)
        changed = EXACT_B_TEXT[:start] + EXACT_B_TEXT[end:]
        self.assertIn('business_digest "$F_DATABASE"', changed)
        self.assertIn("schema_not_ready", changed)

        failures: list[str] = []
        policy.validate_exact_b_transition(changed, failures)
        self.assertTrue(
            any("one exact start and end boundary" in failure for failure in failures),
            failures,
        )

    def test_mutable_digest_cannot_drop_a_governed_relation(self) -> None:
        start = EXACT_B_TEXT.index("pre_dft_mutable_digest() {")
        end = EXACT_B_TEXT.index("business_digest() {", start)
        section = EXACT_B_TEXT[start:end]
        changed_section = section.replace("'lab_sample_measurements'", "'removed'", 1)
        changed = EXACT_B_TEXT[:start] + changed_section + EXACT_B_TEXT[end:]

        failures: list[str] = []
        policy.validate_exact_b_transition(changed, failures)
        self.assertTrue(
            any("lab_sample_measurements" in failure for failure in failures),
            failures,
        )


class Dev9001CoveragePolicyTests(unittest.TestCase):
    def test_require_browser_tls_and_real_forest_regressions(self) -> None:
        failures: list[str] = []
        policy.validate_dev9001_coverage(CI_TEXT, failures)
        self.assertEqual(failures, [])
        for marker in (
            'DEV9001_DISPOSABLE_CI: "1"',
            *policy.DEV9001_REQUIRED_CASES,
            "scripts/tests/test_dev9001_cutover.py",
            "scripts/tests/test_dev9001_candidates.py",
            "scripts/tests/test_dev9001_direct.py",
            "scripts/tests/test_dev9001_workspace.py",
            "scripts/tests/test_dev9001_gpu.py",
            "ops/openscience-per-user-dev/dev9001/test_rollback_bridge.py",
            "ops/openscience-per-user-dev/dev9001/test_edge.py",
            "ops/openscience-per-user-dev/dev9001/test_authority_db.py",
            "ops/openscience-per-user-dev/dev9001/test_direct_roles.py",
            "ops/openscience-per-user-dev/dev9001/test_runtime_db.py",
            "PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_db_pg16.py",
            "PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_rf.py\n",
            "PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_rf.py --http-dev\n",
            "scripts/tests/dev9001_*.test.mjs",
            "ops/openscience-per-user-dev/dev9001/*.test.mjs",
            "grep -Fx '# skipped 0'",
        ):
            with self.subTest(marker=marker):
                failures = []
                policy.validate_dev9001_coverage(CI_TEXT.replace(marker, "", 1), failures)
                self.assertTrue(failures)

    def test_report_rejects_missing_skipped_and_failed_cases(self) -> None:
        step = CI_TEXT.split("      - name: Run dev9001 script regressions", 1)[1]
        script = step.split('python - "$RUNNER_TEMP/dev9001.xml" <<\'PY\'\n', 1)[1].split("\n          PY\n", 1)[0]
        script = "\n".join(line.removeprefix("          ") for line in script.splitlines())
        required = policy.DEV9001_REQUIRED_CASES
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.xml"
            for outcome in ("ok", "missing", "skipped", "failure", "error"):
                with self.subTest(outcome=outcome):
                    names = required[1:] if outcome == "missing" else required
                    cases = "".join(f'<testcase name="{name}"/>' for name in names)
                    if outcome not in ("ok", "missing"):
                        cases += f'<testcase name="other"><{outcome}/></testcase>'
                    report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf-8")
                    result = subprocess.run([sys.executable, "-", str(report)], input=script,
                                            text=True, capture_output=True)
                    self.assertEqual(result.returncode == 0, outcome == "ok", result.stderr)
                    if outcome != "ok":
                        self.assertIn("Incomplete dev9001 coverage", result.stderr)


class OpenScienceAuthorityIntegrationPolicyTests(unittest.TestCase):
    STEP = policy.OPENSCIENCE_AUTHORITY_STEP + "\n"
    SCRIPT = policy.OPENSCIENCE_AUTHORITY_SCRIPT_PATH.read_text(encoding="utf-8")

    def failures(self, ci_text: str = CI_TEXT, script_text: str | None = None) -> list[str]:
        failures: list[str] = []
        policy.validate_openscience_authority_integration(
            ci_text, self.SCRIPT if script_text is None else script_text, failures
        )
        return failures

    def test_reviewed_step_and_script_pass(self) -> None:
        self.assertEqual(self.failures(), [])
        self.assertEqual(CI_TEXT.count(self.STEP), 1)

    def test_removed_or_weakened_step_is_rejected(self) -> None:
        for replacement in (
            "",
            self.STEP.replace("        if: matrix.shard == 0\n", ""),
            self.STEP.replace("        timeout-minutes: 10\n", "        continue-on-error: true\n"),
            self.STEP.replace(".sh", ".sh || true"),
            self.STEP + self.STEP,
        ):
            with self.subTest(replacement=replacement):
                failures = self.failures(CI_TEXT.replace(self.STEP, replacement, 1))
                self.assertTrue(any("M2/M3 authority integration" in f for f in failures), failures)

    def test_script_must_run_both_suites_and_reject_skips(self) -> None:
        for marker in policy.OPENSCIENCE_AUTHORITY_SCRIPT_MARKERS:
            with self.subTest(marker=marker):
                failures = self.failures(script_text=self.SCRIPT.replace(marker, "", 1))
                self.assertTrue(any(marker in f for f in failures), failures)
        failures = self.failures(script_text=self.SCRIPT + "\nfalse || true\n")
        self.assertTrue(any("cannot ignore" in f for f in failures), failures)


if __name__ == "__main__":
    unittest.main()
