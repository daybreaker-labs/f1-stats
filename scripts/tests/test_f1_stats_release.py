import email.message
import hashlib
import hmac
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import f1_stats_release as release

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
UP = "1" * 40
PKG = "2" * 40
IMAGE = "fra.ocir.io/frsgxpf5mpny/f1-stats@"

DEPLOYMENT = f"""metadata:
  annotations:
    daybreaker.cloud/upstream-sha: "{"3" * 40}"
    daybreaker.cloud/packaging-sha: "{"4" * 40}"
spec:
  initContainers:
    - image: {IMAGE}{OLD}
  containers:
    - image: {IMAGE}{OLD}
"""
MIGRATE = f"""spec:
  containers:
    - image: {IMAGE}{OLD}
      args: [php, artisan, migrate, --force]
"""


class DecideScheduled(unittest.TestCase):
    def decide(self, **overrides):
        values = {
            "switch": "true",
            "head": UP,
            "packaging": PKG,
            "deployed_head": "3" * 40,
            "deployed_packaging": PKG,
            "status": None,
        }
        values.update(overrides)
        return release.decide_scheduled(**values)[0]

    def test_new_commit_releases(self):
        self.assertTrue(self.decide())

    def test_new_packaging_releases_the_same_commit(self):
        self.assertTrue(self.decide(deployed_head=UP, deployed_packaging="4" * 40))

    def test_switch_off_never_releases(self):
        self.assertFalse(self.decide(switch="false"))
        self.assertFalse(self.decide(switch=""))

    def test_deployed_state_does_nothing(self):
        self.assertFalse(self.decide(deployed_head=UP))

    def test_failed_attempt_is_not_retried(self):
        status = release.status_description("failed", PKG)
        self.assertFalse(self.decide(status=status))

    def test_failed_commit_retries_with_new_packaging(self):
        status = release.status_description("failed", "9" * 40)
        self.assertTrue(self.decide(status=status))

    def test_missing_annotations_release(self):
        self.assertTrue(self.decide(deployed_head=None, deployed_packaging=None))


DISPATCHER = "daybreaker-renovate-dispatch[bot]"


class FakeGitHub:
    """Answer the calls resolve makes.

    Anything else fails the test, so a code path that would touch a status, a
    build or a tag cannot pass unnoticed.
    """

    def __init__(self, compare="ahead", main=UP, statuses=(), manifest=None):
        self.compare, self.main, self.statuses = compare, main, list(statuses)
        self.manifest = manifest if manifest is not None else DEPLOYMENT
        self.calls = []

    def __call__(self, path, token, method="GET", body=None):
        self.calls.append((method, path, token))
        if method != "GET":
            raise AssertionError(f"resolve must only read: {method} {path}")
        if "/compare/" in path:
            if isinstance(self.compare, Exception):
                raise self.compare
            return {"status": self.compare}
        if "/commits?sha=" in path:
            return [{"sha": PKG}]
        if path.endswith("/commits/main"):
            return {"sha": self.main}
        if path.endswith("/statuses?per_page=100"):
            return self.statuses
        raise AssertionError(f"unexpected call {path}")


class Resolve(unittest.TestCase):
    def resolve(self, fake, event="workflow_dispatch", **env_values):
        values = {
            "GITHUB_EVENT_NAME": event,
            "GITHUB_TOKEN": "t",
            "GITOPS_TOKEN": "g",
            "UPSTREAM_REPO": "up/repo",
            "GITHUB_REPOSITORY": "stack/repo",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": PKG,
            "AUTO_DEPLOY": "true",
            "INPUT_AUTO": "false",
            "INPUT_UPSTREAM_SHA": "",
            "INPUT_TAG_SUFFIX": "",
            "INPUT_PUBLISH": "false",
            "INPUT_DEPLOY": "false",
        }
        values.update(env_values)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            values["GITHUB_OUTPUT"] = str(output)
            with (
                mock.patch.dict(os.environ, values, clear=True),
                mock.patch.object(release, "github", fake),
                mock.patch.object(release, "fetch_file", lambda *a, **k: (fake.manifest, "blob")),  # noqa: PT008 - reads fake.manifest at call time
                mock.patch("sys.stdout", io.StringIO()),
            ):
                release.resolve()
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def live(self):
        return DEPLOYMENT.replace("3" * 40, UP).replace("4" * 40, PKG)

    def test_auto_on_the_live_commit_builds_nothing_and_posts_nothing(self):
        fake = FakeGitHub(manifest=self.live())
        out = self.resolve(fake, INPUT_AUTO="true")
        self.assertEqual((out["run"], out["publish"], out["deploy"]), ("false", "false", "false"))
        self.assertTrue(all(method == "GET" for method, _, _ in fake.calls))

    def test_auto_on_a_new_commit_releases_upstream_main(self):
        out = self.resolve(FakeGitHub(), INPUT_AUTO="true")
        self.assertEqual((out["run"], out["deploy"], out["upstream_sha"]), ("true", "true", UP))

    def test_auto_with_the_switch_off_picks_nothing_up(self):
        fake = FakeGitHub()
        out = self.resolve(fake, INPUT_AUTO="true", AUTO_DEPLOY="false")
        self.assertEqual((out["run"], out["deploy"]), ("false", "false"))

    def test_auto_does_not_retry_an_attempted_release(self):
        statuses = [
            {
                "context": release.STATUS_CONTEXT,
                "description": release.status_description("failed", PKG),
            }
        ]
        out = self.resolve(FakeGitHub(statuses=statuses), INPUT_AUTO="true")
        self.assertEqual(out["run"], "false")

    def test_auto_refuses_every_other_input(self):
        for overrides in (
            {"INPUT_UPSTREAM_SHA": UP},
            {"INPUT_TAG_SUFFIX": "-2"},
            {"INPUT_PUBLISH": "true"},
            {"INPUT_DEPLOY": "true"},
            {"GITHUB_REF": "refs/heads/branch"},
        ):
            fake = FakeGitHub()
            with self.subTest(overrides), self.assertRaises(release.ReleaseError):
                self.resolve(fake, INPUT_AUTO="true", **overrides)
            self.assertEqual(fake.calls[1:], [])

    def test_manual_dispatch_still_ignores_the_switch(self):
        out = self.resolve(FakeGitHub(), AUTO_DEPLOY="false", INPUT_PUBLISH="true", INPUT_DEPLOY="true")
        self.assertEqual((out["run"], out["deploy"]), ("true", "true"))

    def test_dispatcher_identity_may_only_dispatch_auto(self):
        fake = FakeGitHub()
        with self.assertRaises(release.ReleaseError):
            self.resolve(
                fake,
                GITHUB_ACTOR=DISPATCHER,
                INPUT_PUBLISH="true",
                INPUT_DEPLOY="true",
            )
        self.assertFalse([c for c in fake.calls if "/compare/" in c[1]])
        with self.assertRaises(release.ReleaseError):
            self.resolve(
                FakeGitHub(),
                GITHUB_ACTOR="person",
                GITHUB_TRIGGERING_ACTOR=DISPATCHER,
            )
        out = self.resolve(FakeGitHub(), GITHUB_ACTOR=DISPATCHER, INPUT_AUTO="true")
        self.assertEqual(out["upstream_sha"], UP)

    def test_every_app_identity_may_only_dispatch_auto(self):
        for actor in ("some-other-app[bot]", "daybreaker-f1-dispatch[bot]"):
            with self.subTest(actor), self.assertRaises(release.ReleaseError):
                self.resolve(FakeGitHub(), GITHUB_ACTOR=actor)

    def test_commit_on_upstream_main_is_accepted(self):
        for compare in ("ahead", "identical"):
            out = self.resolve(FakeGitHub(compare=compare), INPUT_UPSTREAM_SHA="5" * 40)
            self.assertEqual(out["upstream_sha"], "5" * 40)

    def test_fork_only_commit_is_rejected_before_anything_runs(self):
        for compare in ("diverged", "behind"):
            with self.subTest(compare), self.assertRaises(release.ReleaseError):
                self.resolve(FakeGitHub(compare=compare), INPUT_UPSTREAM_SHA="5" * 40)

    def test_commit_the_comparison_cannot_find_is_rejected(self):
        missing = urllib.error.HTTPError("u", 404, "nf", email.message.Message(), None)
        with self.assertRaises(release.ReleaseError):
            self.resolve(FakeGitHub(compare=missing), INPUT_UPSTREAM_SHA="5" * 40)

    def test_comparison_outage_is_not_read_as_a_verdict(self):
        outage = urllib.error.HTTPError("u", 503, "x", email.message.Message(), None)
        with self.assertRaises(urllib.error.HTTPError):
            self.resolve(FakeGitHub(compare=outage), INPUT_UPSTREAM_SHA="5" * 40)

    def test_malformed_commit_never_reaches_the_api(self):
        fake = FakeGitHub()
        with self.assertRaises(release.ReleaseError):
            self.resolve(fake, INPUT_UPSTREAM_SHA="main/../../x")
        self.assertFalse([c for c in fake.calls if "/compare/" in c[1]])


class WorkflowGuards(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/f1-stats-image.yml").read_text()

    def test_auto_dispatch_follows_the_switch_before_any_token(self):
        self.assertIn(
            "if: (github.event_name == 'workflow_dispatch' && !inputs.auto) || vars.F1_STATS_AUTO_DEPLOY == 'true'",
            self.workflow,
        )

    def test_registry_mask_precedes_image_environment(self):
        publish = re.search(r"(?ms)^  publish:\n.*?(?=^  \S|\Z)", self.workflow).group()
        self.assertNotIn("IMAGE:", publish.split("    steps:", 1)[0])
        section = publish.split("      - name: Mask registry account in command output\n", 1)[1]
        program = textwrap.dedent(section.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "env"
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", program],
                cwd=Path(__file__).resolve().parents[2],
                env={**os.environ, "GITHUB_ENV": str(output)},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            namespace = release.REGISTRY_IMAGE.split("/")[1]
            self.assertEqual(result.stdout, f"::add-mask::{namespace}\n")
            self.assertEqual(output.read_text(), f"IMAGE={release.REGISTRY_IMAGE}\n")

    def test_build_masks_registry_account_before_builder_setup(self):
        build = re.search(r"(?ms)^  build:\n.*?(?=^  \S|\Z)", self.workflow).group()
        mask = build.index("      - name: Mask registry account in command output\n")
        self.assertLess(mask, build.index("      - name: Set up Blacksmith builder\n"))
        section = build[mask:]
        program = textwrap.dedent(section.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "stack").symlink_to(Path(__file__).resolve().parents[2], target_is_directory=True)
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", program],
                cwd=directory,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0)
            self.assertTrue(result.stdout == f"::add-mask::{release.REGISTRY_IMAGE.split('/')[1]}\n")

    def test_auto_dispatch_reads_the_deployed_release(self):
        self.assertIn("if: github.event_name == 'schedule' || inputs.auto", self.workflow)

    def test_publish_reads_machine_json_with_old_buildx(self):
        section = self.workflow.split("      - name: Publish an unused tag and verify the index\n", 1)[1]
        program = textwrap.dedent(section.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
        docker = r"""
        docker() {
          if [[ "$*" == 'buildx imagetools inspect '* ]]; then
            if [[ " $* " == *' --raw '* ]]; then
              printf '{"manifests":[{"digest":"%s","platform":{"os":"linux","architecture":"arm64"}}]}\n' "$ARM_DIGEST"
            elif [[ " $* " == *' --format '* ]]; then
              format="${!#}"
              value="$DIGEST"
              if [[ "$4" == *-arm64 ]]; then value="$ARM_DIGEST"; fi
              if [[ "$format" == '{{.Manifest'* ]]; then
                printf 'Name: image\nMediaType: index\nDigest: %s\n' "$value"
              else
                printf '{"digest":"%s","mediaType":"application/vnd.oci.image.index.v1+json"}\n' "$value"
              fi
            else
              echo 'not found' >&2
              return 1
            fi
          elif [[ "$*" == 'tag '* || "$*" == 'push '* || "$*" == 'buildx imagetools create '* ]]; then
            return 0
          else
            return 1
          fi
        }
        """
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            values = {
                **os.environ,
                "IMAGE": IMAGE.removesuffix("@"),
                "TAG": "1111111-2222222",
                "DIGEST": NEW,
                "ARM_DIGEST": OLD,
                "UPSTREAM_SHA": UP,
                "PACKAGING_SHA": PKG,
                "GITHUB_OUTPUT": str(root / "output"),
                "GITHUB_STEP_SUMMARY": str(root / "summary"),
            }
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", textwrap.dedent(docker) + program],
                cwd=root,
                env=values,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "output").read_text(), "digest=" + NEW + "\n")
            self.assertNotIn("frsgxpf5mpny", result.stdout + (root / "summary").read_text())

    def test_only_build_uses_managed_runner_routing(self):
        for job in ["resolve", "build", "publish", "promote", "verify", "report"]:
            section = re.search(rf"(?ms)^  {job}:\n.*?(?=^  \S|\Z)", self.workflow).group()
            if job == "build":
                self.assertIn("    runs-on: ${{ vars.CI_LARGE_RUNNER || 'ubuntu-24.04-arm' }}\n", section)
                self.assertIn("nofallback: ${{ startsWith(vars.CI_LARGE_RUNNER, 'blacksmith-') }}", section)
            else:
                self.assertIn("    runs-on: ubuntu-24.04-arm\n", section)

    def test_credentials_are_main_environment_only_and_absent_from_build(self):
        for job in ["resolve", "publish", "promote", "report"]:
            section = re.search(rf"(?ms)^  {job}:\n.*?(?=^  \S|\Z)", self.workflow)
            self.assertIsNotNone(section)
            self.assertIn("    environment: release", section.group())
        build = re.search(r"(?ms)^  build:\n.*?(?=^  \S|\Z)", self.workflow).group()
        self.assertNotIn("secrets.", build)
        self.assertNotIn("environment:", build)
        self.assertIn("github.repository == 'daybreaker-labs/f1-stats'", self.workflow)

    def test_pull_request_build_has_no_credentials_and_its_own_cache(self):
        check = (Path(__file__).resolve().parents[2] / ".github/workflows/image-check.yml").read_text()
        self.assertNotIn("secrets.", check)
        self.assertNotIn("environment:", check)
        self.assertIn("cache-key: f1-stats-pr-arm64\n", check)
        self.assertNotIn("f1-stats-pr-arm64", self.workflow)

    def test_a_tick_cannot_cancel_a_running_release(self):
        self.assertIn("cancel-in-progress: false", self.workflow)


class RewriteManifest(unittest.TestCase):
    def test_deployment_changes_pins_and_annotations(self):
        out = release.rewrite_manifest(release.DEPLOYMENT_PATH, DEPLOYMENT, NEW, UP, PKG)
        self.assertEqual(out.count(NEW), 2)
        self.assertNotIn(OLD, out)
        self.assertEqual(release.read_annotation(out, release.UPSTREAM_ANNOTATION), UP)
        self.assertEqual(release.read_annotation(out, release.PACKAGING_ANNOTATION), PKG)

    def test_migrate_job_changes_only_its_pin(self):
        out = release.rewrite_manifest(release.MIGRATE_PATH, MIGRATE, NEW, UP, PKG)
        self.assertEqual(out, MIGRATE.replace(OLD, NEW))

    def test_unexpected_pin_count_stops_the_release(self):
        with self.assertRaises(release.ReleaseError):
            release.rewrite_manifest(release.MIGRATE_PATH, DEPLOYMENT, NEW, UP, PKG)

    def test_missing_annotation_stops_the_release(self):
        text = DEPLOYMENT.replace("packaging-sha", "other")
        with self.assertRaises(release.ReleaseError):
            release.rewrite_manifest(release.DEPLOYMENT_PATH, text, NEW, UP, PKG)

    def test_bad_values_stop_the_release(self):
        with self.assertRaises(release.ReleaseError):
            release.rewrite_manifest(release.MIGRATE_PATH, MIGRATE, "latest", UP, PKG)
        with self.assertRaises(release.ReleaseError):
            release.rewrite_manifest(release.MIGRATE_PATH, MIGRATE, NEW, "main", PKG)

    def test_guard_refuses_any_other_change(self):
        pinned = MIGRATE.replace(OLD, NEW)
        for changed in (
            pinned.replace("--force", "--seed"),
            pinned.replace(IMAGE, "evil.example/f1-stats@"),
            pinned + "extra: line\n",
        ):
            with self.assertRaises(release.ReleaseError):
                release.check_only_pins_changed(MIGRATE, changed)


class WaitForPromotion(unittest.TestCase):
    def wait(self, pulls, clock=(0, 1)):
        with (
            mock.patch.object(release, "github", side_effect=pulls) as github,
            mock.patch.object(release.time, "monotonic", side_effect=clock),
            mock.patch.object(release.time, "sleep") as sleep,
        ):
            release.wait_for_promotion(42, UP, "deploy-token")
        for call in github.call_args_list:
            self.assertEqual(call.args, (f"repos/{release.GITOPS_REPO}/pulls/42", "deploy-token"))
        return sleep.call_count

    def pull(self, **changes):
        return {"head": {"sha": UP}, "merged": False, "state": "open", **changes}

    def test_waits_for_the_trusted_merger_without_writing(self):
        self.assertEqual(self.wait([self.pull(), self.pull(merged=True, state="closed")]), 1)

    def test_changed_head_fails_even_if_merged(self):
        with self.assertRaisesRegex(release.ReleaseError, "branch changed"):
            self.wait([self.pull(head={"sha": PKG}, merged=True)])

    def test_closed_unmerged_pr_fails(self):
        with self.assertRaisesRegex(release.ReleaseError, "without merging"):
            self.wait([self.pull(state="closed")])

    def test_wait_is_bounded(self):
        with self.assertRaisesRegex(release.ReleaseError, "did not finish"):
            self.wait([self.pull()], clock=(0, 901))

    def test_api_failure_does_not_approve_promotion(self):
        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            self.wait([RuntimeError("API unavailable")])


class Promote(unittest.TestCase):
    def test_opens_reserved_branch_and_waits_without_merging_or_deleting(self):
        calls = []
        head, base = "5" * 40, "6" * 40
        branch = "f1-stats-promotion/test-release"
        responses = iter([
            {"head": {"sha": head}, "state": "open", "merged": False},
            {"head": {"sha": head}, "state": "closed", "merged": True},
        ])

        def github(path, token, method="GET", body=None):
            calls.append((method, path, body))
            self.assertEqual(token, "deploy-token")
            prefix = f"repos/{release.GITOPS_REPO}"
            if (method, path) == ("GET", f"{prefix}/git/ref/heads/main"):
                return {"object": {"sha": base}}
            if (method, path) == ("POST", f"{prefix}/git/refs"):
                self.assertEqual(body, {"ref": f"refs/heads/{branch}", "sha": base})
                return {}
            if method == "PUT" and path in [f"{prefix}/contents/{p}" for p in release.EXPECTED_IMAGE_PINS]:
                self.assertEqual(body["branch"], branch)
                return {}
            if (method, path) == ("GET", f"{prefix}/compare/{base}...{branch}"):
                return {"files": [{"filename": p} for p in release.EXPECTED_IMAGE_PINS]}
            if (method, path) == ("GET", f"{prefix}/git/ref/heads/{branch}"):
                return {"object": {"sha": head}}
            if (method, path) == ("POST", f"{prefix}/pulls"):
                self.assertEqual((body["head"], body["base"]), (branch, "main"))
                return {"number": 42, "html_url": "https://example.test/pull/42"}
            if (method, path) == ("GET", f"{prefix}/pulls/42"):
                return next(responses)
            raise AssertionError(f"Unexpected promotion API request: {method} {path}")

        values = {
            "GITOPS_TOKEN": "deploy-token", "DIGEST": NEW, "TAG": "test-release",
            "UPSTREAM_SHA": UP, "PACKAGING_SHA": PKG, "UPSTREAM_REPO": "up/repo",
            "GITHUB_REPOSITORY": "daybreaker-labs/f1-stats", "RUN_URL": "https://example.test/run",
        }
        with (
            mock.patch.dict(os.environ, values, clear=True),
            mock.patch.object(release, "github", side_effect=github),
            mock.patch.object(release, "fetch_file", side_effect=[(DEPLOYMENT, "blob1"), (MIGRATE, "blob2")]),
            mock.patch.object(release, "write_outputs") as outputs,
            mock.patch.object(release.time, "monotonic", side_effect=[0, 1]),
            mock.patch.object(release.time, "sleep") as sleep,
        ):
            release.promote()
        self.assertEqual(len(calls), 9)
        sleep.assert_called_once_with(15)
        outputs.assert_called_once_with(pull_url="https://example.test/pull/42")


class PublicOutput(unittest.TestCase):
    def test_status_links_to_the_public_run(self):
        run_url = "https://github.com/daybreaker-labs/f1-stats/actions/runs/123"
        values = {
            "STATE": "success",
            "UPSTREAM_REPO": "up/repo",
            "UPSTREAM_SHA": UP,
            "STATUS_TOKEN": "status-token",
            "PACKAGING_SHA": PKG,
            "RUN_URL": run_url,
        }
        with mock.patch.dict(os.environ, values, clear=True), mock.patch.object(release, "github") as github:
            release.post_status()
        body = github.call_args.args[3]
        self.assertEqual(body["target_url"], run_url)
        self.assertEqual(body["context"], "daybreaker/f1-stats-release")

    def test_http_failure_hides_the_request_url(self):
        error = urllib.error.HTTPError("https://private.example/path", 403, "forbidden", {}, None)
        with (
            mock.patch.dict(release.COMMANDS, {"resolve": mock.Mock(side_effect=error)}),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            self.assertEqual(release.main(["release", "resolve"]), 1)
        self.assertIn("403", stderr.getvalue())
        self.assertNotIn("private.example", stderr.getvalue())

    def test_failure_issue_logs_no_private_link(self):
        with (
            mock.patch.dict(
                os.environ, {"LINEAR_TEAM_ID": "team", "LINEAR_PROJECT_ID": "project", "LINEAR_LABEL_ID": "label"}
            ),
            mock.patch.object(
                release,
                "linear",
                return_value={"issueCreate": {"success": True, "issue": {"url": "https://private.example/issue"}}},
            ),
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            release.create_linear_issue("failure", "details")
        self.assertEqual(stdout.getvalue(), "opened failure issue\n")


class StartHeal(unittest.TestCase):
    values = {
        "T3_HEAL_WEBHOOK_URL": "https://hook.example/private",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "UPSTREAM_SHA": UP,
        "PACKAGING_SHA": PKG,
    }

    def heal(self, values):
        with (
            mock.patch.dict(os.environ, values, clear=True),
            mock.patch.object(release, "request") as request,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            release.start_heal()
        return request, stdout.getvalue()

    def sent(self, request):
        request.assert_called_once()
        (url,), kwargs = request.call_args
        self.assertEqual(url, "https://hook.example/private")
        self.assertEqual(kwargs["method"], "POST")
        return kwargs["body"], kwargs["headers"]

    def test_sends_identifiers_and_hides_the_url(self):
        request, output = self.heal(self.values)
        data, _ = self.sent(request)
        self.assertEqual(
            json.loads(data),
            {
                "route": "f1-stats-release",
                "run_id": "123",
                "run_attempt": "1",
                "upstream_sha": UP,
                "packaging_sha": PKG,
            },
        )
        self.assertNotIn("hook.example", output)

    def test_signs_the_exact_bytes_it_sends(self):
        request, output = self.heal({**self.values, "T3_HEAL_WEBHOOK_SECRET": "test-secret"})
        data, headers = self.sent(request)
        self.assertIsInstance(data, bytes)
        expected = hmac.new(b"test-secret", data, hashlib.sha256).hexdigest()
        self.assertEqual(headers, {"X-Hub-Signature-256": f"sha256={expected}"})
        self.assertNotIn("test-secret", output)
        self.assertEqual(output, "started the repair agent\n")

    def test_known_signature(self):
        # GitHub's published example for validating webhook deliveries.
        self.assertEqual(
            release.heal_signature("It's a Secret to Everybody", b"Hello, World!"),
            "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        )

    def test_without_the_signing_secret_sends_unsigned(self):
        request, output = self.heal(self.values)
        _, headers = self.sent(request)
        self.assertEqual(headers, {})
        self.assertIn("unsigned", output)

    def test_request_sends_bytes_unchanged(self):
        with mock.patch.object(release.urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.status = 200
            release.request("https://hook.example/private", method="POST", body=b'{"a": 1}')
        sent = urlopen.call_args.args[0]
        self.assertEqual(sent.data, b'{"a": 1}')
        self.assertEqual(sent.get_header("Content-type"), "application/json")

    def test_missing_url_sends_nothing(self):
        request, _ = self.heal({**self.values, "T3_HEAL_WEBHOOK_URL": ""})
        request.assert_not_called()

    def test_only_the_repair_step_gets_the_signing_secret(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/f1-stats-image.yml").read_text()
        self.assertEqual(workflow.count("secrets.T3_HEAL_WEBHOOK_SECRET"), 1)
        step = re.search(r"(?ms)^      - name: Start the repair agent\n.*?(?=^      - |^  \S|\Z)", workflow).group()
        self.assertIn("T3_HEAL_WEBHOOK_SECRET: ${{ secrets.T3_HEAL_WEBHOOK_SECRET }}", step)


class ReleaseTag(unittest.TestCase):
    def test_names_both_sources(self):
        self.assertEqual(release.release_tag(UP, PKG), "1111111-2222222")
        self.assertEqual(release.release_tag(UP, PKG, "-2"), "1111111-2222222-2")

    def test_rejects_a_bad_suffix(self):
        with self.assertRaises(release.ReleaseError):
            release.release_tag(UP, PKG, "; rm -rf /")


if __name__ == "__main__":
    unittest.main()
