"""Exercise the publishing setup card: registry states, the card data, its checks and the comment text."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

import publish_setup as script
import publish_setup_card as card_script
from publish_setup import Package
from testsupport import load_script


def npm(name: str, version: str = "0.2.0") -> Package:
    return Package(f"{name}:typescript", "typescript", f"@example/{name}", version)


def pypi(name: str, version: str = "0.2.0") -> Package:
    return Package(f"{name}:python", "python", f"example-{name}", version)


def crate(name: str, version: str = "0.2.0") -> Package:
    return Package(f"{name}:rust", "rust", f"example-{name}", version)


def index(*versions: str) -> bytes:
    lines = [json.dumps({"name": "x", "vers": version, "yanked": False}) for version in versions]
    return "".join(line + "\n" for line in lines).encode()


def npm_document(versions: dict[str, dict], latest: str) -> bytes:
    return json.dumps({"versions": versions, "dist-tags": {"latest": latest}}).encode()


TRUSTED = {"_npmUser": {"name": "GitHub Actions", "trustedPublisher": {"id": "github"}}}
TOKEN = {"_npmUser": {"name": "someone"}}


class Registries:
    """A fake fetch that serves fixed bodies and answers 404 for anything else."""

    def __init__(self, bodies: dict[str, bytes]) -> None:
        self.bodies = bodies

    def __call__(self, url: str) -> bytes | None:
        return self.bodies.get(url)


class NpmStateTests(unittest.TestCase):
    URL = "https://registry.npmjs.org/@example%2Fqueue"

    def state(self, body: bytes | None, version: str = "0.2.0") -> str:
        return script.npm_state(npm("queue", version), Registries({self.URL: body} if body else {}))

    def test_a_missing_package_is_new(self) -> None:
        self.assertEqual(self.state(None), script.NPM_NEW)

    def test_only_the_stage_placeholder_means_the_first_release_waits_for_approval(self) -> None:
        self.assertEqual(self.state(npm_document({"0.0.0-stage": {}}, "0.0.0-stage")), script.NPM_STAGED)

    def test_the_latest_version_decides_whether_trusted_publishing_is_set(self) -> None:
        trusted = npm_document({"0.1.0": TOKEN, "0.1.1": TRUSTED}, "0.1.1")
        self.assertEqual(self.state(trusted), script.READY)
        token = npm_document({"0.1.0": TRUSTED, "0.1.1": TOKEN}, "0.1.1")
        self.assertEqual(self.state(token), script.NPM_NO_TRUST)

    def test_a_version_already_out_needs_nothing(self) -> None:
        self.assertEqual(self.state(npm_document({"0.2.0": TOKEN}, "0.2.0")), script.PUBLISHED)


class PypiStateTests(unittest.TestCase):
    JSON = "https://pypi.org/pypi/example-queue/json"

    def state(self, releases: list[str]) -> str:
        body = json.dumps({"releases": {version: [] for version in releases}}).encode()
        return script.pypi_state(pypi("queue"), Registries({self.JSON: body}))

    def test_a_missing_project_needs_a_pending_publisher(self) -> None:
        self.assertEqual(script.pypi_state(pypi("queue"), Registries({})), script.PYPI_NEW)

    def test_an_existing_project_already_has_its_publisher(self) -> None:
        self.assertEqual(self.state(["0.1.0"]), script.READY)
        self.assertEqual(self.state(["0.1.0", "0.2.0"]), script.PUBLISHED)


class CratesStateTests(unittest.TestCase):
    INDEX = "https://index.crates.io/ex/am/example-queue"
    API = "https://crates.io/api/v1/crates/example-queue/0.1.1"

    def setUp(self) -> None:
        # The one-a-second pause of the crates.io API is tested on its own.
        pause = unittest.mock.patch.object(script, "CRATES_API_INTERVAL", 0)
        pause.start()
        self.addCleanup(pause.stop)

    def state(self, bodies: dict[str, bytes]) -> str:
        return script.crates_state(crate("queue"), Registries(bodies))

    def version(self, trustpub: dict | None) -> bytes:
        return json.dumps({"version": {"num": "0.1.1", "trustpub_data": trustpub}}).encode()

    def test_the_index_path_follows_the_name_length(self) -> None:
        self.assertEqual(script.crates_index_url("a"), "https://index.crates.io/1/a")
        self.assertEqual(script.crates_index_url("ab"), "https://index.crates.io/2/ab")
        self.assertEqual(script.crates_index_url("abc"), "https://index.crates.io/3/a/abc")
        self.assertEqual(script.crates_index_url("Example-Queue"), "https://index.crates.io/ex/am/example-queue")

    def test_a_missing_crate_is_new_and_a_published_version_needs_nothing(self) -> None:
        self.assertEqual(self.state({}), script.CRATES_NEW)
        self.assertEqual(self.state({self.INDEX: index("0.1.0", "0.2.0")}), script.PUBLISHED)

    def test_the_latest_version_tells_whether_this_workflow_published_it(self) -> None:
        mine = {"provider": "github", "repository": f"{script.OWNER}/{script.REPOSITORY}", "run_id": "1"}
        other = {"provider": "github", "repository": "someone/else", "run_id": "1"}
        listed = {self.INDEX: index("0.1.0", "0.1.1")}
        self.assertEqual(self.state({**listed, self.API: self.version(mine)}), script.READY)
        self.assertEqual(self.state({**listed, self.API: self.version(None)}), script.CRATES_NO_TRUST)
        self.assertEqual(self.state({**listed, self.API: self.version(other)}), script.CRATES_NO_TRUST)

    def test_crates_io_api_requests_are_one_a_second(self) -> None:
        clock = [100.0]
        waits = []

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            clock[0] += seconds

        with unittest.mock.patch.object(script, "CRATES_API_INTERVAL", 1.0), \
                unittest.mock.patch.object(script, "_crates_api_last", float("-inf")), \
                unittest.mock.patch.object(script.time, "monotonic", side_effect=lambda: clock[0]), \
                unittest.mock.patch.object(script.time, "sleep", side_effect=sleep):
            script.crates_api("https://crates.io/a", Registries({}))
            script.crates_api("https://crates.io/b", Registries({}))
        self.assertEqual(waits, [1.0])


class FetchTests(unittest.TestCase):
    def test_throttling_and_network_failures_can_be_retried_and_missing_is_none(self) -> None:
        def http(code: int):
            return script.urllib.error.HTTPError("https://example.invalid", code, "", None, None)

        for failure in (http(429), http(503), script.urllib.error.URLError("timed out")):
            with self.subTest(failure=failure), unittest.mock.patch.object(
                script.urllib.request, "urlopen", side_effect=failure
            ), self.assertRaises(script.Throttled):
                script.fetch("https://example.invalid")
        with unittest.mock.patch.object(script.urllib.request, "urlopen", side_effect=http(404)) as opened:
            self.assertIsNone(script.fetch("https://example.invalid"))
        # crates.io refuses automated clients that do not say who they are.
        self.assertIn("github.com/runtimeconditions/extensions", opened.call_args.args[0].get_header("User-agent"))
        with unittest.mock.patch.object(script.urllib.request, "urlopen", side_effect=http(403)), \
                self.assertRaises(script.urllib.error.HTTPError) as raised:
            script.fetch("https://example.invalid")
        self.assertNotIsInstance(raised.exception, script.Throttled)


class GatherTests(unittest.TestCase):
    def run_rounds(self, fails: dict[int, int]) -> tuple[list[int], list[int]]:
        """fails maps an item to how many times it is throttled before it works."""
        left = dict(fails)
        workers_seen = []
        real_pool = script.ThreadPoolExecutor

        def pool(workers):
            workers_seen.append(workers)
            return real_pool(workers)

        def work(item: int) -> int:
            if left.get(item, 0) > 0:
                left[item] -= 1
                raise script.Throttled(f"item {item}")
            return item * 10

        with unittest.mock.patch.object(script, "ThreadPoolExecutor", side_effect=pool), \
                unittest.mock.patch.object(script.time, "sleep"):
            results = script.gather(list(range(20)), work)
        return results, workers_seen

    def test_all_at_16_when_nothing_is_throttled(self) -> None:
        results, rounds = self.run_rounds({})
        self.assertEqual(results, [item * 10 for item in range(20)])
        self.assertEqual(rounds, [16])

    def test_throttled_items_go_again_8_at_a_time_then_one_by_one(self) -> None:
        results, rounds = self.run_rounds({3: 1, 7: 2})
        self.assertEqual(results, [item * 10 for item in range(20)])
        self.assertEqual(rounds, [16, 8, 1])

    def test_it_gives_up_after_the_one_by_one_round(self) -> None:
        with self.assertRaisesRegex(script.Throttled, "item 5"):
            self.run_rounds({5: 3})


class ChangesTests(unittest.TestCase):
    def package(self, language: str, name: str, version: str) -> Package:
        return Package(f"queue:{language}", language, name, version)

    def test_each_registry_lists_its_versions(self) -> None:
        bodies = {
            "https://proxy.golang.org/example.com/x/queue/@v/list": b"v0.1.0\nv0.2.0\n",
            "https://pypi.org/pypi/example-queue/json": json.dumps({"releases": {"0.1.0": []}}).encode(),
            "https://registry.npmjs.org/@example%2Fqueue": npm_document({"0.0.0-stage": {}, "0.1.0": {}}, "0.1.0"),
            "https://repo1.maven.org/maven2/io/example/queue/maven-metadata.xml":
                b"<metadata><versioning><versions><version>0.1.0</version></versions></versioning></metadata>",
            "https://index.crates.io/ex/am/example-queue": index("0.1.0"),
        }
        get = Registries(bodies)
        self.assertEqual(script.registry_versions(self.package("go", "example.com/x/queue", "0.2.0"), get),
                         {"0.1.0", "0.2.0"})
        self.assertEqual(script.registry_versions(self.package("python", "example-queue", "0.2.0"), get), {"0.1.0"})
        self.assertEqual(script.registry_versions(self.package("typescript", "@example/queue", "0.2.0"), get),
                         {"0.1.0"})
        self.assertEqual(script.registry_versions(self.package("java", "io.example:queue", "0.2.0"), get), {"0.1.0"})
        self.assertEqual(script.registry_versions(self.package("rust", "example-queue", "0.2.0"), get), {"0.1.0"})
        self.assertEqual(script.registry_versions(self.package("python", "example-missing", "0.1.0"), get), set())
        self.assertEqual(script.registry_versions(self.package("rust", "example-missing", "0.1.0"), get), set())

    def catalog(self, root: Path) -> None:
        catalog = root / script.CATALOG_FILE
        catalog.parent.mkdir(parents=True)
        catalog.write_text(
            "packages:\n"
            "  queue:\n"
            "    languages:\n"
            "      go: {coordinate: example.com/x/queue, version: 0.2.0}\n"
            "      python: {coordinate: example-queue, version: 0.2.0}\n"
            "      rust: {coordinate: example-queue, version: 0.1.0, publicationMode: github-tag}\n"
            "  gpu:\n"
            "    languages:\n"
            "      rust: {coordinate: example-gpu, version: 0.3.0, publicationMode: registry,\n"
            "             registryId: crates-io}\n",
            encoding="utf-8",
        )

    def test_a_crate_that_is_not_published_to_crates_io_is_left_out(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            self.catalog(root)
            chosen = (["queue:go", "queue:python", "queue:rust", "gpu:rust"], [])
            with unittest.mock.patch.object(script, "automatic_targets", return_value=chosen):
                found = script.changes(root, "base", "head")
                setup = script.packages(root, "base", "head")
        self.assertEqual(found, [
            Package("gpu:rust", "rust", "example-gpu", "0.3.0"),
            Package("queue:go", "go", "example.com/x/queue", "0.2.0"),
            Package("queue:python", "python", "example-queue", "0.2.0"),
        ])
        self.assertEqual(setup, [
            Package("queue:python", "python", "example-queue", "0.2.0"),
            Package("gpu:rust", "rust", "example-gpu", "0.3.0"),
        ])

    def test_the_newest_version_is_compared_by_number(self) -> None:
        self.assertEqual(script.newest({"0.9.0", "0.10.0", "0.2.1"}), "0.10.0")
        self.assertIsNone(script.newest(set()))

    def test_the_table_says_what_the_merge_does(self) -> None:
        after = [
            script.Change("env:go", "go", "example.com/x/env", "0.4.0", "0.3.0", False),
            script.Change("env:python", "python", "example-env", "0.3.0", "0.3.0", True),
            script.Change("gpu:typescript", "typescript", "@example/gpu", "0.2.0", None, False),
            script.Change("gpu:java", "java", "io.example:gpu", "0.2.0", None, False),
            script.Change("gpu:rust", "rust", "example-gpu", "0.2.0", None, False),
            script.Change("env:rust", "rust", "example-env", "0.4.0", "0.3.0", False),
            script.Change("queue:go", "go", "example.com/x/queue", "0.1.0", "0.10.0", False),
        ]
        text = script.card([], after)
        self.assertIn("#### After the merge", text)
        self.assertIn("| `env` | Go | `0.3.0` | `0.4.0` | publishes `0.4.0` |", text)
        self.assertIn("| `gpu` | npm | — | `0.2.0` | first release, staged for approval on npmjs.com |", text)
        self.assertIn("| `gpu` | Maven Central | — | `0.2.0` | first release |", text)
        self.assertIn(
            "| `gpu` | crates.io | — | `0.2.0` | first release, published with the crates-io environment token |", text
        )
        self.assertIn("| `env` | crates.io | `0.3.0` | `0.4.0` | publishes `0.4.0` |", text)
        self.assertIn("| `queue` | Go | `0.10.0` | `0.1.0` | ⚠️ older than `0.10.0` on the registry; bump the version", text)
        # Versions already out are folded away.
        self.assertNotIn("| `env` | PyPI", text)
        self.assertIn("Regenerated, version already published (1)", text)
        self.assertIn("- `env` on PyPI: `0.3.0`", text)

    def test_only_published_versions_say_so(self) -> None:
        text = script.card([], [script.Change("env:python", "python", "example-env", "0.3.0", "0.3.0", True)])
        self.assertIn("No new versions", text)

    def test_no_table_without_changes(self) -> None:
        self.assertNotIn("After the merge", script.card([]))


class CardTests(unittest.TestCase):
    def test_one_package_gets_one_trust_command_and_several_get_a_loop(self) -> None:
        one = card_script.trust_command(["@example/a"], "runtimeconditions/extensions")
        self.assertTrue(one.startswith("npm trust github @example/a --file binding-publish-npm.yml"))
        self.assertIn("--allow-publish --allow-stage-publish --yes", one)
        loop = card_script.trust_command(["@example/a", "@example/b"], "runtimeconditions/extensions")
        self.assertTrue(loop.startswith("for p in @example/a @example/b; do"))
        self.assertIn('npm trust github "$p"', loop)

    def test_each_state_gets_its_steps(self) -> None:
        findings = [
            script.Finding(pypi("new"), script.PYPI_NEW),
            script.Finding(npm("waiting"), script.NPM_STAGED),
            script.Finding(npm("untrusted"), script.NPM_NO_TRUST),
            script.Finding(npm("fresh"), script.NPM_NEW),
            script.Finding(npm("fine"), script.READY),
        ]
        text = script.card(findings)
        self.assertTrue(text.startswith(script.MARKER))
        self.assertIn("| PyPI Project Name | `example-new` (one publisher each) |", text)
        self.assertIn("| Environment name | pypi |", text)
        self.assertIn("Staged Packages", text)
        # The staged package needs a publisher once approved, like the untrusted one.
        self.assertIn("for p in @example/untrusted @example/waiting; do", text)
        self.assertIn("nothing to do before the merge", text)
        # A new package gets its trusted publisher with its next release, not now.
        self.assertNotIn("@example/fresh --file", text)
        self.assertNotIn("npm stage", text)
        self.assertIn("No setup needed (1)", text)

    def test_crates_io_never_asks_for_setup_before_the_merge(self) -> None:
        findings = [
            script.Finding(crate("fresh"), script.CRATES_NEW),
            script.Finding(crate("untrusted"), script.CRATES_NO_TRUST),
            script.Finding(crate("fine"), script.READY),
        ]
        self.assertFalse(any(finding.state in script.ACTION for finding in findings))
        text = script.card(findings)
        self.assertIn("Nothing to set up on npm, PyPI or crates.io before these packages are published.", text)
        self.assertIn("#### crates.io: new crates, nothing to do before the merge", text)
        self.assertIn("**`example-fresh`** is not on crates.io yet", text)
        self.assertIn("with the crates.io API token of the crates-io environment", text)
        self.assertIn("After that first release, open the crate on crates.io", text)
        self.assertIn("#### crates.io: add a trusted publisher, before or after the merge", text)
        self.assertIn("**`example-untrusted`** is on crates.io, but the latest version was not published by", text)
        self.assertIn("which needs the publish-update scope", text)
        self.assertEqual(text.count("| Workflow filename | binding-publish-crates.yml |"), 2)
        self.assertEqual(text.count("| Environment name | crates-io |"), 2)
        self.assertEqual(text.count(f"| Repository owner | {script.OWNER} |"), 2)
        # A crate and a PyPI project can share a name, so the list says the registry.
        self.assertIn("- **`example-fine`** `0.2.0` on crates.io: trusted publishing is set", text)
        self.assertIn("Go and Maven Central need no setup.", text)

    def test_the_card_is_shown_for_steps_after_the_merge_too(self) -> None:
        for package, state in ((npm("x"), script.NPM_NEW), (crate("x"), script.CRATES_NEW),
                               (crate("x"), script.CRATES_NO_TRUST), (pypi("x"), script.PYPI_NEW)):
            with self.subTest(state=state):
                self.assertTrue(script.needed([script.Finding(package, state)], []))
        done = [script.Finding(crate("x"), script.READY), script.Finding(npm("y"), script.PUBLISHED)]
        self.assertFalse(script.needed(done, []))
        self.assertTrue(script.needed(done, [script.Change("x:rust", "rust", "example-x", "0.2.0", "0.1.0", False)]))

    def test_the_crates_values_match_the_publish_workflow(self) -> None:
        crates = load_script("publish-crates.py")
        self.assertEqual((crates.WORKFLOW, crates.ENVIRONMENT, crates.REGISTRY_ID),
                         (script.CRATES_WORKFLOW, script.CRATES_ENVIRONMENT, script.CRATES_REGISTRY_ID))
        workflow = yaml.safe_load((Path(__file__).parents[3] / ".github/workflows" / script.CRATES_WORKFLOW)
                                  .read_text(encoding="utf-8"))
        self.assertEqual(workflow["jobs"]["publish"]["environment"], script.CRATES_ENVIRONMENT)
        self.assertIn(f"secrets.{crates.API_TOKEN}", json.dumps(workflow["jobs"]["publish"]))
        # The card is posted on pull requests, so it says which token without naming the secret.
        card = script.card([script.Finding(crate("x"), script.CRATES_NEW)])
        self.assertNotIn(crates.API_TOKEN, card)
        # Both scripts must agree on which Rust entries go to crates.io.
        for config in ({"publicationMode": "registry", "registryId": "crates-io"}, {"publicationMode": "github-tag"},
                       {"publicationMode": "registry", "registryId": "elsewhere"}):
            with self.subTest(config=config):
                catalog = {"packages": {"k": {"languages": {"rust": config}}}}
                self.assertEqual(crates.on_crates_io(catalog, "k:rust"), script.on_registry("rust", config))
        # The card's repository is the one packages.yaml names, which publish-crates.py reads.
        catalog = yaml.safe_load((Path(__file__).parents[3] / script.CATALOG_FILE).read_text(encoding="utf-8"))
        self.assertEqual(crates.repository(catalog), f"{script.OWNER}/{script.REPOSITORY}")

    def test_nothing_to_do_says_so(self) -> None:
        text = script.card([script.Finding(npm("fine"), script.PUBLISHED)])
        self.assertIn("Nothing to set up", text)
        self.assertNotIn("####", text)


REPO = "runtimeconditions/extensions"
WORKFLOWS = Path(__file__).parents[3] / ".github/workflows"


def setup_item(**change: object) -> dict:
    return {"language": "typescript", "name": "@example/queue", "version": "0.2.0", "state": "npm-no-trust", **change}


def after_item(**change: object) -> dict:
    return {"package": "queue", "language": "go", "version": "0.2.0", "latest": "0.1.0", "published": False, **change}


def data(setup: list | None = None, after: list | None = None, **change: object) -> dict:
    return {"schema": 1, "setup": [setup_item()] if setup is None else setup,
            "after": [after_item()] if after is None else after, **change}


def raw(value: object) -> bytes:
    return json.dumps(value).encode()


class CardDataTests(unittest.TestCase):
    FINDINGS = [
        script.Finding(pypi("new"), script.PYPI_NEW),
        script.Finding(npm("waiting"), script.NPM_STAGED),
        script.Finding(npm("untrusted"), script.NPM_NO_TRUST),
        script.Finding(crate("fresh"), script.CRATES_NEW),
        script.Finding(crate("fine"), script.READY),
    ]
    AFTER = [
        script.Change("env:go", "go", "example.com/x/env", "0.4.0", "0.3.0", False),
        script.Change("env:java", "java", "io.example:env", "0.4.0", None, False),
        script.Change("env:python", "python", "example-env", "0.3.0", "0.3.0", True),
    ]

    def test_the_data_holds_names_versions_and_states_only(self) -> None:
        saved = script.card_data(self.FINDINGS, self.AFTER)
        self.assertEqual(set(saved), {"schema", "setup", "after"})
        self.assertEqual(saved["setup"][0], {"language": "python", "name": "example-new", "version": "0.2.0",
                                             "state": script.PYPI_NEW})
        self.assertEqual(saved["after"][1], {"package": "env", "language": "java", "version": "0.4.0",
                                             "latest": None, "published": False})
        text = json.dumps(saved)
        for value in (script.OWNER, script.REPOSITORY, script.NPM_WORKFLOW, script.PYPI_WORKFLOW,
                      script.CRATES_WORKFLOW, script.MARKER, "io.example:env", "example.com/x/env"):
            self.assertNotIn(value, text)

    def test_the_comment_is_written_from_the_data_alone(self) -> None:
        saved = raw(script.card_data(self.FINDINGS, self.AFTER))
        self.assertEqual(card_script.render(card_script.parse(saved), REPO), script.card(self.FINDINGS, self.AFTER))
        self.assertTrue(card_script.needed(card_script.parse(saved)))

    def test_the_repository_comes_from_the_comment_workflow(self) -> None:
        text = card_script.render(card_script.parse(raw(script.card_data(self.FINDINGS))), "someone/fork")
        self.assertIn("--repo someone/fork --allow-publish", text)
        self.assertIn("| Repository owner | someone |", text)
        self.assertIn("| Repository name | fork |", text)
        self.assertNotIn(script.OWNER, text)
        for bad in ("someone", "someone/fork/x", "some one/fork", "[x](y)/fork", "someone/fo`rk"):
            with self.subTest(repository=bad), self.assertRaises(ValueError):
                card_script.render(card_script.parse(raw(data())), bad)

    def test_main_saves_only_the_data(self) -> None:
        with tempfile.TemporaryDirectory() as name, \
                unittest.mock.patch.object(script, "packages", return_value=[]), \
                unittest.mock.patch.object(script, "changes", return_value=[]), \
                unittest.mock.patch.object(script, "inspect", return_value=self.FINDINGS), \
                unittest.mock.patch.object(script, "look_up_changes", return_value=self.AFTER), \
                unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(name) / "outputs")}), \
                contextlib.redirect_stdout(io.StringIO()):
            output = Path(name) / "card.json"
            script.main(["--root", name, "--base", "a", "--head", "b", "--output", str(output)])
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")),
                             script.card_data(self.FINDINGS, self.AFTER))
            # The flag is worked out on the comment side, from the data.
            self.assertFalse((Path(name) / "outputs").exists())


class CardCheckTests(unittest.TestCase):
    def refused(self, value: object) -> None:
        with self.assertRaises(card_script.NotValid):
            card_script.parse(value if isinstance(value, bytes) else raw(value))

    def test_good_data_passes(self) -> None:
        card = card_script.parse(raw(data()))
        self.assertEqual(card.setup, [card_script.Setup("typescript", "@example/queue", "0.2.0", "npm-no-trust")])
        self.assertEqual(card.after, [card_script.After("queue", "go", "0.2.0", "0.1.0", False)])

    def test_markdown_mentions_and_html_in_names_are_refused(self) -> None:
        for language, name in [
            ("typescript", "[click](https://evil.example)"), ("typescript", "@evil"), ("typescript", "a b"),
            ("typescript", "x`y"), ("typescript", "x|y"), ("typescript", "<img src=x>"), ("typescript", "x\ny"),
            ("typescript", "$(curl evil)"), ("typescript", "a;rm"), ("typescript", "Upper"),
            ("python", "**bold**"), ("python", "x_"), ("python", "-x"), ("python", "x/../y"),
            ("rust", "1abc"), ("rust", "a.b"), ("rust", "a" * 65), ("python", ""), ("typescript", None),
        ]:
            with self.subTest(language=language, name=name):
                self.refused(data(setup=[setup_item(language=language, name=name, state="ready")]))

    def test_names_that_look_like_links_or_mentions_stay_in_code(self) -> None:
        setup = [
            setup_item(name="www.evil.com"),
            setup_item(name="@evil/team"),
            setup_item(language="python", name="www.evil.com", state="pypi-new"),
            setup_item(language="rust", name="evil-com", version="0.2.0", state="crates-new"),
            setup_item(language="python", name="evil.example", version="0.2.0", state="ready"),
        ]
        text = card_script.render(card_script.parse(raw(data(setup=setup))), REPO)
        fence = re.search(r"```sh\n.*?\n```", text, re.DOTALL)
        assert fence is not None
        outside = text.replace(fence.group(0), "")
        for value in ("www.evil.com", "@evil/team", "evil-com", "evil.example", "0.2.0"):
            with self.subTest(value=value):
                self.assertIn(f"`{value}`", outside)
                self.assertEqual(outside.count(value), outside.count(f"`{value}`"))

    def test_fake_repository_workflow_and_text_fields_are_refused(self) -> None:
        for extra in ({"owner": "evil"}, {"repository": "evil/repo"}, {"card": "# hi"}, {"pull_request": 1}):
            with self.subTest(top=extra):
                self.refused(data(**extra))
        for extra in ({"workflow": "evil.yml"}, {"environment": "x"}, {"repo": "evil/repo"}, {"note": "hi"}):
            with self.subTest(item=extra):
                self.refused(data(setup=[{**setup_item(), **extra}]))
                self.refused(data(after=[{**after_item(), **extra}]))
        missing = setup_item()
        del missing["state"]
        self.refused(data(setup=[missing]))
        self.refused({"schema": 1, "setup": []})

    def test_wrong_enums_and_types_are_refused(self) -> None:
        for item in (
            setup_item(language="ruby"), setup_item(language="go"), setup_item(state="trusted"),
            setup_item(language="rust", name="example-queue", state="pypi-new"),
            setup_item(language="python", name="example-queue", state="npm-new"), setup_item(state=["ready"]),
        ):
            with self.subTest(setup=item):
                self.refused(data(setup=[item]))
        for item in (
            after_item(language="ruby"), after_item(published=0), after_item(published="false"),
            after_item(published=None), after_item(published=True, latest=None), after_item(package="Queue"),
            after_item(package="a/b"), after_item(package="-x"), after_item(latest=1),
        ):
            with self.subTest(after=item):
                self.refused(data(after=[item]))
        for schema in (True, 1.0, "1", 2, None):
            with self.subTest(schema=schema):
                self.refused(data(schema=schema))
        for value in ([], "card", 1, None):
            with self.subTest(top=value):
                self.refused(value)
        self.refused(data(setup={"a": setup_item()}))

    def test_versions_follow_each_registry(self) -> None:
        good = {"typescript": "1.2.3-rc.1+b.5", "python": "1.0rc1", "rust": "0.1.0"}
        for language, version in good.items():
            name = "@example/x" if language == "typescript" else "example-x"
            card_script.parse(raw(data(setup=[setup_item(language=language, name=name, version=version,
                                                          state="ready")])))
        card_script.parse(raw(data(after=[after_item(language="java", version="1.0", latest="1.0-beta.1")])))
        bad = ["0.2", "v0.2.0", "0.2.0 ", "0.2.0\n", "x.y.z", "0.2.0-`x`", "0.2.0|x", "", "0." + "1" * 64,
               "[0.2.0](https://evil.example)"]
        for version in bad:
            with self.subTest(version=version):
                self.refused(data(setup=[setup_item(version=version)]))
                self.refused(data(after=[after_item(version=version)]))
                self.refused(data(after=[after_item(latest=version)]))
        self.refused(data(after=[after_item(language="python", version="www.evil.com")]))

    def test_unicode_digits_and_look_alike_letters_are_refused(self) -> None:
        for version in ("٠.٢.٠", "０.２.０", "0.2.²", "0.2.0-ſ", "0.2.0-\u212a", "𝟎.2.0", "0.2.0\u200b"):
            with self.subTest(version=version):
                self.refused(data(setup=[setup_item(version=version)]))
                self.refused(data(after=[after_item(language="python", version=version)]))
                self.refused(data(after=[after_item(language="java", version=version)]))
        for name in ("@example/qu\u0435ue", "example-\u212aey", "ex\u00e4mple", "example\u200b"):
            with self.subTest(name=name):
                self.refused(data(setup=[setup_item(name=name)]))
                self.refused(data(setup=[setup_item(language="python", name=name.lstrip("@"), state="ready")]))

    def test_a_package_twice_is_refused(self) -> None:
        self.refused(data(setup=[setup_item(), setup_item(state="ready")]))
        python = dict(language="python", state="ready")
        self.refused(data(setup=[setup_item(name="Example_Queue", **python), setup_item(name="example-queue", **python)]))
        rust = dict(language="rust", state="ready")
        self.refused(data(setup=[setup_item(name="example_queue", **rust), setup_item(name="Example-Queue", **rust)]))
        self.refused(data(after=[after_item(), after_item(version="0.3.0")]))
        # The same name on two registries is two packages.
        card_script.parse(raw(data(setup=[setup_item(name="example-queue", **python),
                                          setup_item(name="example-queue", **rust)])))
        self.refused(b'{"schema": 1, "setup": [], "after": [], "after": []}')

    def test_too_much_data_is_refused(self) -> None:
        self.refused(data(setup=[setup_item(name=f"@example/p{number}") for number in range(card_script.MAX_ITEMS + 1)]))
        self.refused(data(after=[after_item(package=f"p{number}") for number in range(card_script.MAX_ITEMS + 1)]))
        self.refused(b" " * (card_script.MAX_BYTES + 1))
        self.refused(b"[" * 100_000 + b"]" * 100_000)
        self.refused(b'{"schema": 1, "setup": [], "after": [], "x": ' + b"[" * 2000 + b"]" * 2000 + b"}")

    def test_what_is_not_json_is_refused(self) -> None:
        old_card = script.card([script.Finding(npm("x"), script.NPM_NO_TRUST)]).encode()
        for value in (old_card, b"", b"\xff\xfe", b"\xef\xbb\xbf" + raw(data()), b'{"schema": NaN}',
                      b'{"schema": Infinity, "setup": [], "after": []}', raw(data()) + b"x",
                      b'{"schema": 1' + b"0" * 5000 + b', "setup": [], "after": []}'):
            with self.subTest(value=value[:40]):
                self.refused(value)

    def test_the_file_must_be_a_small_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            good = folder / "card.json"
            good.write_bytes(raw(data()))
            self.assertEqual(len(card_script.load(good).setup), 1)
            link = folder / "link.json"
            link.symlink_to(good)
            big = folder / "big.json"
            big.write_bytes(b" " * (card_script.MAX_BYTES + 1))
            pipe = folder / "pipe.json"
            os.mkfifo(pipe)
            for path in (link, big, pipe, folder, folder / "missing.json"):
                with self.subTest(path=path.name), self.assertRaises(card_script.NotValid):
                    card_script.load(path)

    def run_main(self, content: bytes) -> tuple[str, str, str]:
        with tempfile.TemporaryDirectory() as name:
            folder = Path(name)
            (folder / "card.json").write_bytes(content)
            outputs = folder / "outputs"
            printed = io.StringIO()
            with unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(outputs)}), \
                    contextlib.redirect_stdout(printed):
                card_script.main(["--data", str(folder / "card.json"), "--repository", REPO,
                                  "--output", str(folder / "comment.md")])
            return (folder / "comment.md").read_text(encoding="utf-8"), outputs.read_text(encoding="utf-8"), \
                printed.getvalue()

    def test_data_that_is_not_valid_gets_a_fixed_note(self) -> None:
        tampered = raw(data(setup=[setup_item(name="@evil/x](https://evil.example) @someone ::error::x")]))
        comment, outputs, printed = self.run_main(tampered)
        self.assertEqual(comment, card_script.NOT_VALID)
        self.assertTrue(comment.startswith(card_script.MARKER))
        self.assertEqual(outputs, "needed=true\n")
        self.assertIn("::warning::The publishing setup card data was not valid", printed)
        for value in ("evil", "someone", "::error::"):
            self.assertNotIn(value, printed)

    def test_good_data_gets_the_card_and_its_flag(self) -> None:
        comment, outputs, _ = self.run_main(raw(data()))
        self.assertIn("npm trust github @example/queue --file binding-publish-npm.yml", comment)
        self.assertEqual(outputs, "needed=true\n")
        done = data(setup=[setup_item(state="ready")], after=[after_item(latest="0.2.0", published=True)])
        comment, outputs, _ = self.run_main(raw(done))
        self.assertIn("Nothing to set up", comment)
        self.assertEqual(outputs, "needed=false\n")

    def test_a_card_too_long_for_a_comment_gets_a_fixed_note(self) -> None:
        many = [after_item(package=f"package-{number:04d}", language="typescript", latest=None)
                for number in range(card_script.MAX_ITEMS)]
        setup = [setup_item(name=f"@example/package-{number:04d}") for number in range(card_script.MAX_ITEMS)]
        comment, outputs, printed = self.run_main(raw(data(setup=setup, after=many)))
        self.assertEqual(comment, card_script.TOO_LONG)
        self.assertEqual(outputs, "needed=true\n")
        self.assertIn("::warning::The publishing setup card is too long for a comment", printed)
        self.assertIn("npm trust github", printed)


class CardWorkflowTests(unittest.TestCase):
    SCRIPT = "tooling/extension-bindings/ci/publish_setup_card.py"

    def workflow(self, name: str) -> dict:
        return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))

    def test_the_pull_request_side_saves_only_the_data(self) -> None:
        steps = self.workflow("publish-setup-card.yml")["jobs"]["card"]["steps"]
        upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/card/card.json")
        self.assertNotIn("GITHUB_OUTPUT", json.dumps(steps))

    def test_the_comment_side_runs_only_the_card_script_from_the_default_branch(self) -> None:
        workflow = self.workflow("publish-setup-card-comment.yml")
        job = workflow["jobs"]["comment"]
        self.assertEqual(workflow["permissions"], {})
        self.assertEqual(job["permissions"], {"actions": "read", "contents": "read", "pull-requests": "write"})
        checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        # No ref: workflow_run checks out the default branch.
        self.assertEqual(checkout["with"], {"sparse-checkout": self.SCRIPT, "sparse-checkout-cone-mode": False,
                                            "persist-credentials": False})
        runs = [step["run"] for step in job["steps"] if "run" in step]
        self.assertIn(f"python -I {self.SCRIPT}", runs[0])
        for run in runs:
            self.assertNotIn("${{", run)
        self.assertTrue(Path(__file__).parents[3].joinpath(self.SCRIPT).is_file())

    def test_the_card_script_needs_only_the_standard_library(self) -> None:
        # The comment workflow checks out this one file and installs nothing.
        tree = ast.parse(Path(card_script.__file__).read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module}
        self.assertLessEqual(imported, set(sys.stdlib_module_names) | {"__future__"})


if __name__ == "__main__":
    unittest.main()
