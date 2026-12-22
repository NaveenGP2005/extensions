"""Exercise the one-button publication helper: the preflight plan and the workflow dispatch."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest.mock

import yaml

import publish_all as script

CRATE = {"publicationMode": "registry", "registryId": "crates-io"}
# The repository a crate's trusted publisher names, the same one the setup card gives.
REPOSITORY = f"{script.publish_setup.OWNER}/{script.publish_setup.REPOSITORY}"
CATALOG = {
    "packages": {
        "common": {
            "languages": {
                "go": {"coordinate": "example.com/x/common", "version": "0.4.0"},
                "python": {"coordinate": "example-common", "version": "0.3.0"},
                "typescript": {"coordinate": "@example/common", "version": "0.4.0"},
                "java": {"coordinate": "io.example:common", "version": "0.2.0"},
                "rust": {"coordinate": "example-common", "version": "0.2.0", **CRATE},
            }
        },
        "env": {
            "languages": {
                "python": {"coordinate": "example-env", "version": "0.3.0"},
                "typescript": {"coordinate": "@example/env", "version": "0.4.0"},
                # Not published to crates.io, so it is never sent to binding-publish-crates.yml.
                "rust": {"coordinate": "example-env", "version": "0.1.0", "publicationMode": "github-tag"},
            }
        },
    },
}


class PlanTests(unittest.TestCase):
    def setUp(self) -> None:
        summary = patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": "", "GITHUB_OUTPUT": ""})
        summary.start()
        self.addCleanup(summary.stop)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        catalog = self.root / script.TOOLING / "packages.yaml"
        catalog.parent.mkdir(parents=True)
        catalog.write_text(yaml.safe_dump(CATALOG), encoding="utf-8")

    def test_languages_and_packages_are_parsed_and_unknown_ones_refused(self) -> None:
        self.assertEqual(script.selected_languages("java, go"), ["go", "java"])
        self.assertEqual(script.selected_languages("all"), ["go", "python", "typescript", "java", "rust"])
        self.assertEqual(script.selected_languages("rust,go"), ["go", "rust"])
        with self.assertRaisesRegex(ValueError, "unknown language kotlin"):
            script.selected_languages("kotlin")
        self.assertEqual(script.selected_keys(CATALOG, "env,common,env"), ["common", "env"])
        with self.assertRaisesRegex(ValueError, "unknown package nope"):
            script.selected_keys(CATALOG, "nope")

    def test_each_child_workflow_gets_only_the_versions_its_registry_lacks(self) -> None:
        chosen = script.packages(CATALOG, ["common", "env"], ["python", "typescript"])
        status = {"common": script.PUBLISHED, "env": script.NEW_VERSION}
        findings = [script.Finding(item, status[item.key]) for item in chosen]
        self.assertEqual(script.child_targets(findings, "python"), "env:python")
        self.assertEqual(script.child_targets(findings, "typescript"), "env:typescript")
        self.assertEqual(script.child_targets(findings, "java"), "")

    def test_a_child_workflow_never_gets_an_empty_targets_input(self) -> None:
        self.assertEqual(script.checked_targets("common:java,env:java", "java"), "common:java,env:java")
        for bad in ("", "all", "common:go", "common:java,"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "no java targets"):
                script.checked_targets(bad, "java")
        self.assertEqual(script.checked_targets("common:rust", "rust"), "common:rust")
        with self.assertRaisesRegex(ValueError, "no rust targets"):
            script.checked_targets("", "rust")

    def test_each_child_workflow_gets_its_own_inputs(self) -> None:
        self.assertEqual(script.child_inputs("rust", "common:rust", True, True),
                         {"targets": "common:rust", "dry_run": "false"})
        self.assertEqual(script.child_inputs("java", "common:java", False, True),
                         {"targets": "common:java", "dry_run": "true", "auto_publish": "true"})

    def test_only_rust_entries_published_to_crates_io_are_taken(self) -> None:
        chosen = script.packages(CATALOG, ["common", "env"], ["rust"])
        self.assertEqual(chosen, [script.Package("common", "rust", "example-common", "0.2.0")])

    def test_crates_io_versions_come_from_the_sparse_index(self) -> None:
        index = (b'{"name":"example-common","vers":"0.1.0","yanked":false}\n'
                 b'{"name":"example-common","vers":"0.1.1","yanked":true}\n')
        bodies = {"https://index.crates.io/ex/am/example-common": index}
        crate = script.Package("common", "rust", "example-common", "0.2.0")
        with patch.object(script.publish_setup, "fetch", side_effect=lambda url: bodies.get(url)):
            # A yanked version counts: crates.io never takes a version twice.
            self.assertEqual(script.crates_versions(crate), {"0.1.0", "0.1.1"})
            self.assertIsNone(script.crates_versions(script.Package("x", "rust", "example-missing", "0.1.0")))

    def test_lookups_run_in_parallel_and_keep_their_order(self) -> None:
        chosen = script.packages(CATALOG, ["common", "env"], ["go", "python", "typescript", "java"])
        seen = []

        def lookup(item):
            seen.append(item)
            return {item.version} if item.key == "common" else None

        answers = script.look_up(chosen, lookup)
        self.assertEqual(sorted(seen, key=chosen.index), chosen)
        self.assertEqual(answers, [{item.version} if item.key == "common" else None for item in chosen])

    def test_go_versions_come_from_one_tag_listing(self) -> None:
        tags = [
            "refs/tags/bindings/common/go/v0.4.0",
            "refs/tags/bindings/common/go/v0.4.0^{}",
            "refs/tags/bindings/common-extra/go/v9.0.0",
            "refs/tags/bindings/env/python/v1.0.0",
        ]
        common = script.Package("common", "go", "example.com/x/common", "0.4.0")
        self.assertEqual(script.go_versions(common, tags), {"0.4.0"})
        self.assertIsNone(script.go_versions(script.Package("env", "go", "example.com/x/env", "0.1.0"), tags))

    def test_published_new_and_first_release_versions_are_told_apart(self) -> None:
        go, python, typescript, java, _ = script.packages(CATALOG, ["common"], list(script.LANGUAGES))
        self.assertEqual(script.inspect(go, {"v0.3.0", "v0.4.0"}, True).status, script.PUBLISHED)
        self.assertEqual(script.inspect(python, {"0.2.0"}, True).status, script.NEW_VERSION)
        first_npm = script.inspect(typescript, None, True)
        self.assertEqual(first_npm.status, script.FIRST_RELEASE)
        self.assertFalse(first_npm.blocking, "a first npm release is staged, not refused")
        self.assertIn("NPM_STAGE_TOKEN", first_npm.note)
        self.assertIn("Staged Packages", first_npm.note)
        first_pypi = script.inspect(python, None, True)
        self.assertFalse(first_pypi.blocking)
        self.assertIn("pending trusted publisher", first_pypi.note)
        self.assertIn("example-common", first_pypi.note)
        self.assertFalse(script.inspect(java, None, True).blocking)

    def test_a_first_crate_goes_ahead_with_the_api_token_and_names_its_trusted_publisher(self) -> None:
        (crate,) = script.packages(CATALOG, ["common"], ["rust"])
        first = script.inspect(crate, None, True)
        self.assertEqual(first.status, script.FIRST_RELEASE)
        self.assertFalse(first.blocking, "crates.io takes a first version from the API token")
        self.assertIn("crates.io API token of the crates-io environment", first.note)
        self.assertIn(f"repository {REPOSITORY}, workflow binding-publish-crates.yml, environment crates-io",
                      first.note)
        self.assertEqual(script.inspect(crate, {"0.1.0"}, True).status, script.NEW_VERSION)
        self.assertEqual(script.inspect(crate, {"0.2.0"}, True).status, script.PUBLISHED)

    def test_preflight_lists_only_languages_with_something_new(self) -> None:
        listed = {
            "example.com/x/common": {"0.4.0"},
            "example-common": {"0.2.0"},
            "example-env": {"0.3.0"},
            "@example/common": {"0.4.0"},
            "@example/env": {"0.4.0"},
            "io.example:common": {"0.1.0"},
        }
        crates = {"example-common": None}
        findings, pending, blocked = script.preflight(
            self.root, "all", "all", True,
            lookup=lambda item: crates[item.coordinate] if item.language == "rust" else listed[item.coordinate],
        )
        self.assertEqual(len(findings), 7)
        self.assertEqual(pending, ["python", "java", "rust"])
        self.assertFalse(blocked, "a new crate does not stop a real run")
        self.assertEqual(script.child_targets(findings, "rust"), "common:rust")
        table = script.report(findings, True)
        self.assertIn("| example-common | Python | PyPI | 0.3.0 | new version |", table)
        self.assertIn("| @example/env | TypeScript | npm | 0.4.0 | published |", table)
        self.assertIn("| example-common | Rust | crates.io | 0.2.0 | first release ⚠️ | not on crates.io yet",
                      table)
        self.assertIn(f"repository {REPOSITORY},", table)

    def test_a_real_run_with_a_first_npm_release_goes_ahead_to_stage_it(self) -> None:
        _, pending, blocked = script.preflight(
            self.root, "env", "typescript", True, lookup=lambda item: None
        )
        self.assertEqual(pending, ["typescript"])
        self.assertFalse(blocked)


class FakeGitHub:
    def __init__(self, runs: list[dict], states: list[dict]) -> None:
        self.runs, self.states, self.calls = runs, states, []

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        self.calls.append((method, path, body))
        if method == "POST":
            return {}
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": self.runs}
        return self.states.pop(0)


class DispatchTests(unittest.TestCase):
    def test_the_run_started_by_the_dispatch_is_waited_for(self) -> None:
        start = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
        clock = iter(start + timedelta(seconds=step) for step in range(100))
        bot = {"login": "github-actions[bot]"}
        runs = [
            {"id": 1, "created_at": "2026-11-25T09:00:00Z", "triggering_actor": bot, "status": "completed",
             "html_url": "old"},
            {"id": 2, "created_at": "2026-11-25T10:00:03Z", "triggering_actor": {"login": "someone"},
             "status": "queued", "html_url": "other"},
            {"id": 3, "created_at": "2026-11-25T10:00:04Z", "triggering_actor": bot, "status": "queued",
             "html_url": "mine"},
        ]
        github = FakeGitHub(runs, [{"id": 3, "status": "in_progress", "html_url": "mine"},
                                   {"id": 3, "status": "completed", "conclusion": "success", "html_url": "mine"}])
        run = script.dispatch(
            github, "binding-publish-npm.yml", "main", {"targets": "all", "dry_run": "true"}, timeout=3600,
            now=lambda: next(clock), sleep=lambda _: None,
        )
        self.assertEqual(run["conclusion"], "success")
        self.assertEqual(github.calls[0], (
            "POST", "actions/workflows/binding-publish-npm.yml/dispatches",
            {"ref": "main", "inputs": {"targets": "all", "dry_run": "true"}},
        ))
        self.assertEqual([call[1] for call in github.calls[2:]], ["actions/runs/3", "actions/runs/3"])

    def test_a_run_that_never_starts_times_out(self) -> None:
        start = datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc)
        clock = iter(start + timedelta(minutes=step) for step in range(100))
        with self.assertRaisesRegex(TimeoutError, "did not start a run"):
            script.dispatch(FakeGitHub([], []), "binding-promote.yml", "main", {}, timeout=120,
                            now=lambda: next(clock), sleep=lambda _: None)


    def bad_gateway(self) -> Exception:
        return script.urllib.error.HTTPError("https://api.github.invalid", 502, "Bad Gateway", None, None)

    def test_a_dispatch_that_github_failed_is_asked_again(self) -> None:
        start = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
        clock = iter(start + timedelta(seconds=step) for step in range(100))
        bot = {"login": "github-actions[bot]"}
        mine = {"id": 7, "created_at": "2026-12-02T15:00:30Z", "triggering_actor": bot, "status": "completed",
                "conclusion": "success", "html_url": "mine"}
        posts = []

        class Flaky(FakeGitHub):
            def request(inner, method, path, body=None):
                if method == "POST":
                    posts.append(path)
                    if len(posts) == 1:
                        raise self.bad_gateway()
                    inner.runs = [mine]
                return super().request(method, path, body)

        run = script.dispatch(Flaky([], []), "binding-promote.yml", "main", {}, timeout=3600,
                              now=lambda: next(clock), sleep=lambda _: None)
        self.assertEqual(run["id"], 7)
        self.assertEqual(len(posts), 2)

    def test_a_dispatch_that_started_despite_the_error_is_not_sent_twice(self) -> None:
        start = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
        clock = iter(start + timedelta(seconds=step) for step in range(100))
        mine = {"id": 8, "created_at": "2026-12-02T15:00:02Z", "triggering_actor": {"login": "github-actions[bot]"},
                "status": "completed", "conclusion": "success", "html_url": "mine"}
        posts = []

        class StartedAnyway(FakeGitHub):
            def request(inner, method, path, body=None):
                if method == "POST":
                    posts.append(path)
                    inner.runs = [mine]  # GitHub started the run, then answered 502
                    raise self.bad_gateway()
                return super().request(method, path, body)

        run = script.dispatch(StartedAnyway([], []), "binding-publish-pypi.yml", "main", {}, timeout=3600,
                              now=lambda: next(clock), sleep=lambda _: None)
        self.assertEqual(run["id"], 8)
        self.assertEqual(len(posts), 1)

    def test_reads_are_asked_again_and_dispatches_are_not(self) -> None:
        answer = unittest.mock.MagicMock()
        answer.__enter__.return_value.read.return_value = b'{"ok": true}'
        github = script.GitHub("example/repo", "token")
        with unittest.mock.patch.object(script.urllib.request, "urlopen",
                                        side_effect=[self.bad_gateway(), answer]), \
                unittest.mock.patch.object(script.time, "sleep"):
            self.assertEqual(github.request("GET", "actions/runs/1"), {"ok": True})
        with unittest.mock.patch.object(script.urllib.request, "urlopen", side_effect=[self.bad_gateway()]), \
                self.assertRaises(script.urllib.error.HTTPError):
            github.request("POST", "actions/workflows/x.yml/dispatches", {})

    def test_other_dispatch_errors_stop_at_once(self) -> None:
        refused = script.urllib.error.HTTPError("https://api.github.invalid", 422, "Unprocessable", None, None)

        class Refusing(FakeGitHub):
            def request(inner, method, path, body=None):
                if method == "POST":
                    raise refused
                return super().request(method, path, body)

        with self.assertRaises(script.urllib.error.HTTPError):
            script.dispatch(Refusing([], []), "binding-promote.yml", "main", {}, timeout=60,
                            now=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc), sleep=lambda _: None)


class SetupCardTests(unittest.TestCase):
    def finding(self, key: str, language: str, coordinate: str, status: str) -> script.Finding:
        return script.Finding(script.Package(key, language, coordinate, "0.2.0"), status)

    def test_the_card_lists_setup_for_versions_this_run_publishes(self) -> None:
        npm = json.dumps({"versions": {"0.1.0": {"_npmUser": {"name": "someone"}}}, "dist-tags": {"latest": "0.1.0"}})
        bodies = {"https://registry.npmjs.org/@example%2Fenv": npm.encode()}
        findings = [
            self.finding("env", "typescript", "@example/env", script.NEW_VERSION),
            self.finding("env", "python", "example-env", script.FIRST_RELEASE),
            self.finding("env", "go", "example.com/x/env", script.NEW_VERSION),
            self.finding("common", "typescript", "@example/common", script.PUBLISHED),
        ]
        card = script.setup_card(findings, lambda url: bodies.get(url))
        assert card is not None
        self.assertTrue(card.startswith("### Publishing setup"))
        self.assertIn("npm trust github @example/env", card)
        self.assertIn("| PyPI Project Name | `example-env` (one publisher each) |", card)
        self.assertNotIn("@example/common", card)

    def test_a_real_run_stops_on_the_card_until_setup_is_done(self) -> None:
        self.assertIn("setup_done", script.setup_stop("card", execute=True, setup_done=False))
        self.assertIsNone(script.setup_stop("card", execute=True, setup_done=True))
        self.assertIsNone(script.setup_stop("card", execute=False, setup_done=False))
        self.assertIsNone(script.setup_stop(None, execute=True, setup_done=False))

    def test_no_card_when_nothing_needs_setup(self) -> None:
        findings = [self.finding("env", "typescript", "@example/env", script.FIRST_RELEASE)]
        self.assertIsNone(script.setup_card(findings, lambda url: None))

    def test_a_new_crate_alone_never_stops_a_run_and_joins_a_card_that_is_shown(self) -> None:
        crate = self.finding("common", "rust", "example-common", script.FIRST_RELEASE)
        self.assertIsNone(script.setup_card([crate], lambda url: None))
        python = self.finding("env", "python", "example-env", script.FIRST_RELEASE)
        card = script.setup_card([python, crate], lambda url: None)
        assert card is not None
        self.assertIn("#### crates.io: new crates, nothing to do before the merge", card)
        self.assertIn("**`example-common`** is not on crates.io yet", card)

    def test_an_existing_crate_without_trusted_publishing_gets_the_step_in_a_card_that_is_shown(self) -> None:
        bodies = {
            "https://index.crates.io/ex/am/example-common": b'{"name":"example-common","vers":"0.1.0"}\n',
            # Its latest version was published with the API token, not by trusted publishing.
            "https://crates.io/api/v1/crates/example-common/0.1.0": b'{"version": {"trustpub_data": null}}',
        }
        findings = [
            self.finding("common", "rust", "example-common", script.NEW_VERSION),
            self.finding("env", "python", "example-env", script.FIRST_RELEASE),
        ]
        with patch.object(script.publish_setup, "CRATES_API_INTERVAL", 0):
            card = script.setup_card(findings, lambda url: bodies.get(url))
        assert card is not None
        self.assertIn("#### crates.io: add a trusted publisher", card)
        self.assertIn("**`example-common`** is on crates.io", card)


WORKFLOWS = Path(__file__).parents[3] / ".github/workflows"


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


class WorkflowTests(unittest.TestCase):
    def test_publishing_follows_the_generation_workflow_by_its_exact_name(self) -> None:
        generate = workflow("binding-generate.yml")
        publish = workflow("binding-publish-all.yml")
        # A name with commas inside an unquoted [ ] list is read as several names, and nothing triggers.
        self.assertEqual(publish[True]["workflow_run"]["workflows"], [generate["name"]])

    def test_every_language_has_a_checkbox_that_preflight_reads(self) -> None:
        publish = workflow("binding-publish-all.yml")
        inputs = publish[True]["workflow_dispatch"]["inputs"]
        preflight = publish["jobs"]["preflight"]
        plan = next(step["run"] for step in preflight["steps"] if step.get("id") == "plan")
        for language in script.LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(inputs[language]["type"], "boolean")
                self.assertIs(inputs[language]["default"], True)
                # A run started by generation has no inputs, so it publishes every language.
                self.assertEqual(preflight["env"][language.upper()],
                                 f"${{{{ github.event_name == 'workflow_run' || inputs.{language} }}}}")
                self.assertIn(f'[[ "${language.upper()}" == true ]] && languages+=({language})', plan)

    def test_each_child_workflow_takes_what_dispatch_sends(self) -> None:
        for language, name in script.WORKFLOWS.items():
            child = workflow(name)
            with self.subTest(workflow=name):
                # Dispatched, not called: trusted publishing is tied to the child workflow's own file.
                self.assertIn("workflow_dispatch", child[True])
                self.assertNotIn("workflow_call", child[True])
                accepted = set(child[True]["workflow_dispatch"]["inputs"])
                self.assertLessEqual(set(script.child_inputs(language, f"x:{language}", True, True)), accepted)
                self.assertEqual(child["concurrency"]["cancel-in-progress"], False)


if __name__ == "__main__":
    unittest.main()
