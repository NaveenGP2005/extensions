"""Exercise the crates.io publication script."""

from __future__ import annotations

import io
import os
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import patch

import yaml

from generation import select_targets
from testsupport import RepoTestCase, load_script

script = load_script("publish-crates.py")

API = script.API


class CratesPublicationTests(RepoTestCase):
    def setUp(self) -> None:
        super().setUp()
        for key in ("owner", "addon"):
            self.packages[key]["languages"]["rust"] = {
                "coordinate": f"example-{key}",
                "name": f"example_{key}",
                "version": "0.1.0",
                "sourceDirectory": f"bindings/{key}/rust",
                "languageVersion": "1.100.1",
                "publicationMode": "registry",
                "registryId": "crates-io",
            }
        self.write_catalog_with_repository()
        self.crate("addon")
        self.crate("owner", dependencies={"example-addon": "^0.1.0", "serde": "1"})
        self.targets = select_targets(self.catalog, "owner:rust,addon:rust")
        # Tokens from the test runner's environment must not leak into a test.
        clean = patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        for name in script.TOKENS:
            os.environ.pop(name, None)
        # crates.io requests are paced; the tests record the waits instead of sleeping.
        sleep = patch.object(script.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def write_catalog_with_repository(self) -> None:
        self.catalog.write_text(
            yaml.safe_dump({"repositoryUrl": "https://github.com/example/extensions", "packages": self.packages}),
            encoding="utf-8",
        )

    def crate(self, key: str, version: str = "0.1.0", publish: str = '["crates-io"]', dependencies=None,
              name: str | None = None) -> None:
        lines = [
            "[package]",
            f'name = "{name or "example-" + key}"',
            f'version = "{version}"',
            f"publish = {publish}",
            "",
            "[dependencies]",
            *[f'{dependency} = "{requirement}"' for dependency, requirement in (dependencies or {}).items()],
        ]
        self.write(f"bindings/{key}/rust/Cargo.toml", "\n".join(lines) + "\n")
        self.write(f"bindings/{key}/rust/src/lib.rs", "")

    def catalog_data(self) -> dict:
        return yaml.safe_load(self.catalog.read_text(encoding="utf-8"))

    def read(self, key: str):
        target = next(item for item in self.targets if item[0] == f"{key}:rust")
        return script.read_crate(self.root, self.catalog_data(), target)

    def states(self, mapping: dict[str, str]):
        return lambda name, version, agent: mapping.get(name, script.NEW)

    def cargo_calls(self, run) -> list[tuple[list[str], dict, Path]]:
        return [(call.args[0], call.kwargs["env"], Path(call.kwargs["cwd"])) for call in run.call_args_list]

    def test_the_committed_crate_must_match_the_catalog(self) -> None:
        crate = self.read("owner")
        self.assertEqual((crate.name, crate.version, crate.dependencies), ("example-owner", "0.1.0", ("example-addon", "serde")))
        self.crate("addon", version="0.2.0")
        with self.assertRaisesRegex(ValueError, "example-addon@0.2.0, but the catalog says example-addon@0.1.0"):
            self.read("addon")
        self.crate("addon", name="someone-else")
        with self.assertRaisesRegex(ValueError, "someone-else"):
            self.read("addon")

    def test_a_github_tag_entry_is_refused_with_the_fix(self) -> None:
        config = self.packages["addon"]["languages"]["rust"]
        config["publicationMode"] = "github-tag"
        del config["registryId"]
        self.write_catalog_with_repository()
        self.crate("addon", publish="false")
        with self.assertRaisesRegex(ValueError, "publicationMode: registry and registryId: crates-io"):
            self.read("addon")

    def test_a_crate_that_says_publish_false_is_refused(self) -> None:
        self.crate("addon", publish="false")
        with self.assertRaisesRegex(ValueError, r"publish = false, not \[\"crates-io\"\].*regenerate"):
            self.read("addon")

    def test_renamed_and_build_dependencies_use_their_registry_names(self) -> None:
        manifest = {
            "dependencies": {"local": {"package": "example-addon", "version": "^0.1.0"}},
            "build-dependencies": {"cc": "1"},
            "dev-dependencies": {"tester": "1"},
        }
        self.assertEqual(script.dependency_names(manifest), ("cc", "example-addon"))

    def test_crates_io_answers_tell_published_update_and_new_apart(self) -> None:
        missing = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        asked = []

        def answer(request, timeout):
            asked.append((request.full_url, request.get_header("User-agent")))
            if request.full_url in answers:
                return io.BytesIO(b"{}")
            raise missing

        for answers, expected in (
            ({f"{API}/example-addon/0.1.0", f"{API}/example-addon"}, script.PUBLISHED),
            ({f"{API}/example-addon"}, script.UPDATE),
            (set(), script.NEW),
        ):
            with patch.object(script.urllib.request, "urlopen", side_effect=answer):
                self.assertEqual(script.crates_io_state("example-addon", "0.1.0", "agent (url)"), expected)
        self.assertEqual(asked[0], (f"{API}/example-addon/0.1.0", "agent (url)"))
        broken = urllib.error.HTTPError("u", 503, "Unavailable", {}, None)
        with patch.object(script.urllib.request, "urlopen", side_effect=broken) as urlopen, self.assertRaises(
            urllib.error.HTTPError
        ):
            script.crates_io_state("example-addon", "0.1.0", "agent")
        self.assertEqual(urlopen.call_count, 1)

    def test_crates_io_requests_are_paced_and_a_429_is_tried_again(self) -> None:
        throttled = urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": "7"}, None)
        with patch.object(script, "last_request", float("-inf")), patch.object(
            script.urllib.request, "urlopen", side_effect=[throttled, io.BytesIO(b"{}")]
        ) as urlopen:
            self.assertTrue(script.found(f"{API}/example-addon", "agent"))
        self.assertEqual(urlopen.call_count, 2)
        waits = [call.args[0] for call in self.sleep.call_args_list]
        # The Retry-After wait, then the pause before the next request.
        self.assertEqual(len(waits), 2)
        self.assertEqual(waits[0], 7)
        self.assertTrue(0 < waits[1] <= script.REQUEST_INTERVAL)
        with patch.object(script.urllib.request, "urlopen", side_effect=throttled) as urlopen, self.assertRaises(
            urllib.error.HTTPError
        ):
            script.found(f"{API}/example-addon", "agent")
        self.assertEqual(urlopen.call_count, script.RETRIES)

    def test_the_user_agent_names_the_repository(self) -> None:
        catalog = self.catalog_data()
        self.assertEqual(script.user_agent(catalog), "runtimeconditions-extensions-ci (https://github.com/example/extensions)")
        self.assertEqual(script.repository(catalog), "example/extensions")

    def test_dependencies_are_published_before_their_dependents(self) -> None:
        crate = lambda name, *dependencies: script.Crate(name, Path(name), name, "0.1.0", dependencies)  # noqa: E731
        crates = {"b": crate("b", "a", "serde"), "a": crate("a"), "c": crate("c", "b")}
        self.assertEqual(script.publication_order(crates), ["a", "b", "c"])
        crates["a"] = crate("a", "c")
        with self.assertRaisesRegex(ValueError, "cycle"):
            script.publication_order(crates)

    def test_a_dry_run_checks_the_crates_in_order_and_never_publishes(self) -> None:
        with patch.object(script, "crates_io_state", side_effect=self.states({})), patch.object(
            script.subprocess, "run"
        ) as run:
            self.assertEqual(script.publish(self.root, self.targets, execute=False), (2, 0))
        [(command, environment, cwd)] = self.cargo_calls(run)
        self.assertEqual(command, ["cargo", "publish", "--workspace", "--dry-run"])
        self.assertFalse(set(script.TOKENS) & set(environment))
        self.assertNotEqual(cwd, self.root)

    def test_a_dry_run_ignores_tokens_in_the_environment(self) -> None:
        with patch.dict(os.environ, {script.API_TOKEN: "new", script.TRUSTED_TOKEN: "trusted",
                                     "CARGO_REGISTRY_TOKEN": "ambient"}), patch.object(
            script, "crates_io_state", side_effect=self.states({})
        ), patch.object(script.subprocess, "run") as run:
            script.publish(self.root, self.targets, execute=False)
        [(command, environment, _)] = self.cargo_calls(run)
        self.assertIn("--dry-run", command)
        self.assertFalse(set(script.TOKENS) & set(environment))

    def test_the_dry_run_workspace_holds_only_the_crates_to_publish(self) -> None:
        seen = {}

        def record(command, cwd, **options):
            workspace = Path(cwd)
            seen["manifest"] = (workspace / "Cargo.toml").read_text(encoding="utf-8")
            seen["members"] = sorted(path.name for path in workspace.iterdir() if path.is_dir())
            return subprocess.CompletedProcess(command, 0)

        self.write("bindings/owner/rust/target/debug/junk", "build output")
        states = self.states({"example-addon": script.PUBLISHED})
        with patch.object(script, "crates_io_state", side_effect=states), patch.object(
            script.subprocess, "run", side_effect=record
        ):
            self.assertEqual(script.publish(self.root, self.targets, execute=False), (1, 0))
        self.assertEqual(seen["members"], ["example-owner"])
        self.assertIn('members = ["example-owner"]', seen["manifest"])
        self.assertNotIn("patch", seen["manifest"])

    def test_versions_already_on_crates_io_are_skipped(self) -> None:
        states = self.states({"example-addon": script.PUBLISHED, "example-owner": script.PUBLISHED})
        with patch.object(script, "crates_io_state", side_effect=states), patch.object(script.subprocess, "run") as run:
            self.assertEqual(script.publish(self.root, self.targets, execute=True), (0, 0))
        run.assert_not_called()

    def test_an_unpublished_dependency_that_is_not_selected_is_refused(self) -> None:
        targets = select_targets(self.catalog, "owner:rust")
        with patch.object(script, "crates_io_state", side_effect=self.states({})), patch.object(
            script.subprocess, "run"
        ) as run, self.assertRaisesRegex(
            ValueError, "example-owner depends on example-addon 0.1.0, which is not on crates.io yet.*addon:rust"
        ):
            script.publish(self.root, targets, execute=False)
        run.assert_not_called()

    def test_a_published_dependency_that_is_not_selected_is_fine(self) -> None:
        targets = select_targets(self.catalog, "owner:rust")
        states = self.states({"example-addon": script.PUBLISHED})
        with patch.object(script, "crates_io_state", side_effect=states), patch.object(script.subprocess, "run"):
            self.assertEqual(script.publish(self.root, targets, execute=False), (1, 0))

    def test_new_crates_use_the_api_token_and_updates_the_trusted_token(self) -> None:
        states = self.states({"example-addon": script.UPDATE, "example-owner": script.NEW})
        tokens = {script.API_TOKEN: "new-secret", script.TRUSTED_TOKEN: "trusted-secret", "CARGO_REGISTRY_TOKEN": "x"}
        with patch.dict(os.environ, tokens), patch.object(script, "crates_io_state", side_effect=states), patch.object(
            script.subprocess, "run"
        ) as run:
            self.assertEqual(script.publish(self.root, self.targets, execute=True), (1, 1))
        calls = self.cargo_calls(run)
        self.assertEqual([command for command, _, _ in calls], [["cargo", "publish"], ["cargo", "publish"]])
        # Published from the checkout, so cargo records the commit, with build output outside it.
        self.assertEqual(
            [cwd for _, _, cwd in calls], [self.root / "bindings/addon/rust", self.root / "bindings/owner/rust"]
        )
        self.assertEqual([env["CARGO_REGISTRY_TOKEN"] for _, env, _ in calls], ["trusted-secret", "new-secret"])
        for command, environment, cwd in calls:
            self.assertNotIn(script.API_TOKEN, environment)
            self.assertNotIn(script.TRUSTED_TOKEN, environment)
            self.assertFalse(any("secret" in part for part in command))
            self.assertFalse(Path(environment["CARGO_TARGET_DIR"]).is_relative_to(self.root))

    def test_all_takes_only_the_entries_published_to_crates_io(self) -> None:
        config = self.packages["addon"]["languages"]["rust"]
        config["publicationMode"] = "github-tag"
        del config["registryId"]
        self.write_catalog_with_repository()
        self.crate("addon", publish="false")
        self.crate("owner")
        members = []

        def record(command, cwd, **options):
            members.append(sorted(path.name for path in Path(cwd).iterdir() if path.is_dir()))
            return subprocess.CompletedProcess(command, 0)

        for requested in ("all", ""):
            targets = select_targets(self.catalog, requested)
            with patch.object(script, "crates_io_state", side_effect=self.states({})), patch.object(
                script.subprocess, "run", side_effect=record
            ), patch.object(script, "summarize") as summarize:
                self.assertEqual(script.publish(self.root, targets, execute=False, everything=True), (1, 0))
            self.assertEqual(members.pop(), ["example-owner"])
            messages = " ".join(call.args[0] for call in summarize.call_args_list)
            self.assertIn("Left out, packages.yaml does not publish them to crates.io: addon:rust", messages)
        # Named on its own, the same entry is refused.
        with patch.object(script, "crates_io_state", side_effect=self.states({})), patch.object(
            script.subprocess, "run"
        ) as run, self.assertRaisesRegex(ValueError, "addon:rust: packages.yaml does not publish it to crates.io"):
            script.publish(self.root, select_targets(self.catalog, "addon:rust,owner:rust"), execute=False)
        run.assert_not_called()

    def test_a_missing_token_stops_the_run_before_anything_is_published(self) -> None:
        # A new crate needs the API token; an update needs either token.
        cases = (
            ({"example-addon": script.UPDATE, "example-owner": script.NEW}, {script.TRUSTED_TOKEN: "set"}, script.API_TOKEN),
            ({"example-addon": script.UPDATE, "example-owner": script.UPDATE}, {}, script.TRUSTED_TOKEN),
        )
        for answers, tokens, missing in cases:
            with patch.dict(os.environ, tokens), patch.object(
                script, "crates_io_state", side_effect=self.states(answers)
            ), patch.object(script.subprocess, "run") as run, self.assertRaisesRegex(ValueError, missing):
                script.publish(self.root, self.targets, execute=True)
            run.assert_not_called()

    def test_an_update_without_a_trusted_token_uses_the_api_token(self) -> None:
        states = self.states({"example-addon": script.UPDATE, "example-owner": script.UPDATE})
        with patch.dict(os.environ, {script.API_TOKEN: "api-secret"}), patch.object(
            script, "crates_io_state", side_effect=states
        ), patch.object(script.subprocess, "run") as run, patch.object(script, "summarize") as summarize:
            self.assertEqual(script.publish(self.root, self.targets, execute=True), (0, 2))
        self.assertEqual([env["CARGO_REGISTRY_TOKEN"] for _, env, _ in self.cargo_calls(run)], ["api-secret"] * 2)
        messages = " ".join(call.args[0] for call in summarize.call_args_list)
        self.assertIn("Published with the API token: example-addon, example-owner", messages)
        self.assertIn("workflow binding-publish-crates.yml", messages)

    def test_a_refused_trusted_token_falls_back_to_the_api_token(self) -> None:
        states = self.states({"example-addon": script.UPDATE, "example-owner": script.PUBLISHED})
        failed = subprocess.CalledProcessError(101, ["cargo", "publish"])
        with patch.dict(os.environ, {script.TRUSTED_TOKEN: "trusted", script.API_TOKEN: "api"}), patch.object(
            script, "crates_io_state", side_effect=states
        ), patch.object(script.subprocess, "run", side_effect=[failed, None]) as run, patch.object(
            script, "summarize"
        ) as summarize:
            self.assertEqual(script.publish(self.root, self.targets, execute=True), (0, 1))
        self.assertEqual([env["CARGO_REGISTRY_TOKEN"] for _, env, _ in self.cargo_calls(run)], ["trusted", "api"])
        messages = " ".join(call.args[0] for call in summarize.call_args_list)
        self.assertIn("Published with the API token: example-addon", messages)

    def test_a_version_another_run_published_meanwhile_is_skipped(self) -> None:
        answers = iter([script.NEW, script.NEW, script.PUBLISHED])
        failed = subprocess.CalledProcessError(101, ["cargo", "publish"])
        with patch.dict(os.environ, {script.API_TOKEN: "new"}), patch.object(
            script, "crates_io_state", side_effect=lambda *args: next(answers)
        ), patch.object(script.subprocess, "run", side_effect=[failed, None]) as run:
            self.assertEqual(script.publish(self.root, self.targets, execute=True), (2, 0))
        self.assertEqual(run.call_count, 2)

    def test_a_refused_update_points_at_the_trusted_publisher(self) -> None:
        states = self.states({"example-addon": script.UPDATE, "example-owner": script.UPDATE})
        failed = subprocess.CalledProcessError(101, ["cargo", "publish"])
        with patch.dict(os.environ, {script.TRUSTED_TOKEN: "trusted", script.API_TOKEN: "api"}), patch.object(
            script, "crates_io_state", side_effect=states
        ), patch.object(script.subprocess, "run", side_effect=failed) as run, self.assertRaisesRegex(
            ValueError, "trusted publisher"
        ):
            script.publish(self.root, self.targets, execute=True)
        # Both tokens were tried for the first crate, and nothing after it was published.
        self.assertEqual(run.call_count, 2)

    def test_a_refused_new_crate_points_at_the_new_crate_limit(self) -> None:
        states = self.states({"example-addon": script.NEW, "example-owner": script.NEW})
        failed = subprocess.CalledProcessError(101, ["cargo", "publish"])
        # The first crate is published; crates.io refuses the next one, as it does past its limit for new crates.
        with patch.dict(os.environ, {script.API_TOKEN: "api"}), patch.object(
            script, "crates_io_state", side_effect=states
        ), patch.object(script.subprocess, "run", side_effect=[None, failed]), self.assertRaisesRegex(
            ValueError, "refused example-owner@0.1.0.*run this workflow again.*crates.io/docs/rate-limits"
        ):
            script.publish(self.root, self.targets, execute=True)

    def test_other_languages_are_not_published(self) -> None:
        targets = select_targets(self.catalog, "owner:go")
        with patch.object(script, "crates_io_state") as state, patch.object(script.subprocess, "run") as run:
            self.assertEqual(script.publish(self.root, targets, execute=True), (0, 0))
        state.assert_not_called()
        run.assert_not_called()


if __name__ == "__main__":
    import unittest

    unittest.main()
