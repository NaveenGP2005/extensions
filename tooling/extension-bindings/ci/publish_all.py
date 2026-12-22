"""Publish binding packages to every registry from one workflow run.

binding-publish-all.yml runs two commands from this script:

preflight  Looks up every selected package on its registry and reports, per
           language, which versions are already published, which are new, and
           which are a package's first release. A first release can need a
           one-time registry setup that this workflow cannot do: npm only lets a
           trusted publisher be added to a package that already exists, and PyPI
           needs a pending trusted publisher for a project that does not exist
           yet. A new crate needs nothing first: its first version is published
           with the CRATES_IO_TOKEN secret, and the plan says which trusted
           publisher to add after it. A real run warns about a PyPI first
           release. When an npm or PyPI package needs setup first, such as an
           npm trust command, the publishing setup card from publish_setup.py
           goes above the plan, and a real run stops there until it is run again
           with --setup-done. Registries do not show a pending PyPI publisher or
           an npm trusted publisher that is still Pending validation, so only
           the maintainer can say the steps are done.

dispatch   Starts one of the per-registry publish workflows (binding-promote.yml,
           binding-publish-pypi.yml, binding-publish-npm.yml,
           binding-publish-maven.yml or binding-publish-crates.yml) with
           workflow_dispatch and waits for it to finish. Each registry is still
           published by its own workflow, so npm, PyPI and crates.io trusted
           publishing keep matching those workflow files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import yaml

from generation import LANGUAGES as GENERATED_LANGUAGES, summarize, write_outputs
import publish_setup

TOOLING = Path("tooling/extension-bindings")
WORKFLOWS = {
    "go": "binding-promote.yml",
    "python": "binding-publish-pypi.yml",
    "typescript": "binding-publish-npm.yml",
    "java": "binding-publish-maven.yml",
    "rust": publish_setup.CRATES_WORKFLOW,
}
REGISTRIES = {"go": "GitHub tags", "python": "PyPI", "typescript": "npm", "java": "Maven Central", "rust": "crates.io"}
# Only the generated languages this workflow publishes.
LANGUAGES = {language: label for language, label in GENERATED_LANGUAGES.items() if language in WORKFLOWS}
PUBLISHED, NEW_VERSION, FIRST_RELEASE = "published", "new version", "first release"


@dataclass(frozen=True)
class Package:
    key: str
    language: str
    coordinate: str
    version: str


@dataclass(frozen=True)
class Finding:
    package: Package
    status: str
    note: str = ""
    blocking: bool = False


def selected_languages(text: str) -> list[str]:
    """Languages from a comma-separated list, in the usual order; empty or all selects every language."""
    names = [item.strip() for item in text.split(",") if item.strip()]
    if not names or names == ["all"]:
        return list(LANGUAGES)
    unknown = [name for name in names if name not in LANGUAGES]
    if unknown:
        raise ValueError(f"unknown language {unknown[0]}; choose from {', '.join(LANGUAGES)}")
    return [language for language in LANGUAGES if language in names]


def selected_keys(catalog: dict, text: str) -> list[str]:
    """Package keys from a comma-separated list; empty or all selects every package."""
    keys = [item.strip() for item in text.split(",") if item.strip()]
    if not keys or keys == ["all"]:
        return sorted(catalog["packages"])
    unknown = [key for key in keys if key not in catalog["packages"]]
    if unknown:
        raise ValueError(f"unknown package {unknown[0]}; packages are listed in packages.yaml")
    return sorted(set(keys))


def packages(catalog: dict, keys: list[str], languages: list[str]) -> list[Package]:
    result = []
    for key in keys:
        for language in languages:
            config = catalog["packages"][key]["languages"].get(language)
            # binding-publish-crates.yml refuses a Rust target that packages.yaml does not publish to crates.io.
            if config is not None and publish_setup.on_registry(language, config):
                result.append(Package(key, language, str(config["coordinate"]), str(config["version"])))
    return result


def child_targets(findings: list[Finding], language: str) -> str:
    """The targets input of one language's publish workflow: only the versions its registry does not have yet,
    so a release of one package does not build every package."""
    return ",".join(
        f"{item.package.key}:{language}"
        for item in findings
        if item.package.language == language and item.status != PUBLISHED
    )


# Registry lookups. Each returns the versions a registry lists for a package, or
# None when the package does not exist there yet.
def _get(url: str) -> bytes | None:
    return publish_setup.fetch(url)


def npm_versions(package: Package) -> set[str] | None:
    body = _get("https://registry.npmjs.org/" + package.coordinate.replace("/", "%2F"))
    return None if body is None else set(json.loads(body).get("versions", {}))


def pypi_versions(package: Package) -> set[str] | None:
    body = _get(f"https://pypi.org/pypi/{package.coordinate}/json")
    return None if body is None else set(json.loads(body).get("releases", {}))


def maven_versions(package: Package) -> set[str] | None:
    group, artifact = package.coordinate.split(":")
    body = _get(f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml")
    if body is None:
        return None
    return {(item.text or "").strip() for item in ET.fromstring(body).findall("./versioning/versions/version")}


def crates_versions(package: Package) -> set[str] | None:
    return publish_setup.crates_versions(package.coordinate, _get)


def go_tags(root: Path) -> list[str]:
    """Every binding tag on the remote, read once for all Go packages."""
    output = subprocess.run(
        ["git", "ls-remote", "--tags", "origin", "refs/tags/bindings/*"],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout
    return [line.split()[1] for line in output.splitlines() if line.strip()]


def go_versions(package: Package, tags: list[str]) -> set[str] | None:
    prefix = f"refs/tags/bindings/{package.key}/go/v"
    versions = {tag[len(prefix):].removesuffix("^{}") for tag in tags if tag.startswith(prefix)}
    return versions or None


def look_up(chosen: list[Package], lookup: Callable[[Package], set[str] | None]) -> list[set[str] | None]:
    """Every package's registry versions, in the order given. Registries are asked side by side, each 16 at a
    time, then 8, then one by one for what a registry throttled (publish_setup.gather)."""
    by_language: dict[str, list[Package]] = {}
    for item in chosen:
        by_language.setdefault(item.language, []).append(item)

    def one_registry(items: list[Package]) -> dict[Package, set[str] | None]:
        return dict(zip(items, publish_setup.gather(items, lookup)))

    answers: dict[Package, set[str] | None] = {}
    with ThreadPoolExecutor(max(len(by_language), 1)) as pool:
        for part in pool.map(one_registry, by_language.values()):
            answers.update(part)
    return [answers[item] for item in chosen]


def inspect(package: Package, versions: set[str] | None, execute: bool) -> Finding:
    """What publishing a package's version would do, and whether it needs setup first."""
    if versions is not None and package.version.removeprefix("v") in {item.removeprefix("v") for item in versions}:
        return Finding(package, PUBLISHED, "already on the registry; skipped")
    if versions is not None:
        return Finding(package, NEW_VERSION, "will be published")
    if package.language == "typescript":
        return Finding(
            package, FIRST_RELEASE,
            "not on npm yet, so this first version is staged with the NPM_STAGE_TOKEN secret. Approve it on "
            "npmjs.com under Staged Packages with 2FA, and before its next release add binding-publish-npm.yml "
            "as its trusted publisher",
        )
    if package.language == "python":
        return Finding(
            package, FIRST_RELEASE,
            "not on PyPI yet. Before approving the pypi environment, add a pending trusted publisher on PyPI "
            f"(Account, Publishing) for project {package.coordinate}, workflow binding-publish-pypi.yml and "
            "environment pypi; the first upload then creates the project",
        )
    if package.language == "java":
        return Finding(package, FIRST_RELEASE, "first version on Maven Central; the verified namespace covers it")
    if package.language == "rust":
        # Not blocking: crates.io takes a new crate's first version from the API token, never from a workflow.
        return Finding(
            package, FIRST_RELEASE,
            f"not on crates.io yet, so this first version is published with the crates.io API token "
            f"of the {publish_setup.CRATES_ENVIRONMENT} environment. After it, add a trusted publisher on "
            f"crates.io (crate Settings, Trusted Publishing): repository {publish_setup.OWNER}/"
            f"{publish_setup.REPOSITORY}, workflow {publish_setup.CRATES_WORKFLOW}, environment "
            f"{publish_setup.CRATES_ENVIRONMENT}",
        )
    return Finding(package, FIRST_RELEASE, "first Go tag; the docs site already serves its module path")


def preflight(
    root: Path, keys_text: str, languages_text: str, execute: bool,
    lookup: Callable[[Package], set[str] | None] | None = None,
) -> tuple[list[Finding], list[str], bool]:
    """Inspect every selected package. Returns the findings, the languages with work to do, and whether to stop."""
    catalog = yaml.safe_load((root / TOOLING / "packages.yaml").read_text(encoding="utf-8"))
    keys = selected_keys(catalog, keys_text)
    languages = selected_languages(languages_text)
    chosen = packages(catalog, keys, languages)
    if lookup is None:
        tags = go_tags(root) if "go" in languages else []
        lookups = {"go": lambda item: go_versions(item, tags), "python": pypi_versions,
                   "typescript": npm_versions, "java": maven_versions, "rust": crates_versions}
        lookup = lambda item: lookups[item.language](item)  # noqa: E731
    findings = [inspect(item, versions, execute) for item, versions in zip(chosen, look_up(chosen, lookup))]
    pending = [language for language in languages
               if any(item.package.language == language and item.status != PUBLISHED for item in findings)]
    return findings, pending, any(item.blocking for item in findings)


def setup_card(findings: list[Finding], get: publish_setup.Fetch = publish_setup.fetch) -> str | None:
    """The publishing setup card for the npm, PyPI and crates.io versions this run would publish, when any of
    them need setup first. crates.io never does, but its notes join a card that is shown."""
    chosen = [
        publish_setup.Package(f"{item.package.key}:{item.package.language}", item.package.language,
                              item.package.coordinate, item.package.version)
        for item in findings
        if item.package.language in publish_setup.SETUP_LANGUAGES and item.status != PUBLISHED
    ]
    setup = publish_setup.inspect(chosen, get)
    if not any(item.state in publish_setup.ACTION for item in setup):
        return None
    return publish_setup.card(setup).removeprefix(publish_setup.MARKER + "\n")


def setup_stop(card: str | None, execute: bool, setup_done: bool) -> str | None:
    """Why a real run stops on the setup card, or None when it goes on."""
    if card is None or not execute or setup_done:
        return None
    return (
        "⛔ This run stopped before publishing anything, because the packages above need registry setup first. "
        "Do the steps in the card, then run this workflow again with the same packages and **setup_done** ticked."
    )


def checked_targets(targets: str, language: str) -> str:
    """The targets preflight gave one language. An empty input means every package to the child workflows, so an
    empty or malformed one stops the run instead of being sent."""
    if not re.fullmatch(rf"[a-z0-9-]+:{language}(,[a-z0-9-]+:{language})*", targets):
        raise ValueError(f"no {language} targets from preflight: {targets!r}")
    return targets


def child_inputs(language: str, targets: str, execute: bool, maven_auto_publish: bool) -> dict[str, str]:
    """The workflow_dispatch inputs of one language's publish workflow."""
    inputs = {"targets": checked_targets(targets, language), "dry_run": "false" if execute else "true"}
    if language == "java":
        inputs["auto_publish"] = "true" if maven_auto_publish else "false"
    return inputs


def report(findings: list[Finding], execute: bool) -> str:
    lines = [
        f"## Binding publication plan ({'real run' if execute else 'dry run'})",
        "",
        "| Package | Language | Registry | Version | Status | Note |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in findings:
        mark = " ⛔" if item.blocking else (" ⚠️" if item.status == FIRST_RELEASE else "")
        lines.append(
            f"| {item.package.coordinate} | {LANGUAGES[item.package.language]} | {REGISTRIES[item.package.language]} "
            f"| {item.package.version} | {item.status}{mark} | {item.note} |"
        )
    if not findings:
        lines.append("| | | | | nothing selected | |")
    return "\n".join(lines)


# GitHub's API sometimes answers 502 or 503 for a moment.
GITHUB_ATTEMPTS = 4
GITHUB_RETRY_SECONDS = 10


class GitHub:
    """The few Actions REST calls dispatch needs, authenticated with the job's token."""

    def __init__(self, repository: str, token: str, api: str = "https://api.github.com") -> None:
        self.repository, self.token, self.api = repository, token, api

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"{self.api}/repos/{self.repository}/{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"},
        )
        # A read is asked again when GitHub fails for a moment. A dispatch is not, because asking twice could start
        # two runs; dispatch() checks for its run before it asks again.
        attempts = GITHUB_ATTEMPTS if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    payload = response.read()
                return json.loads(payload) if payload else {}
            except urllib.error.HTTPError as error:
                if error.code not in publish_setup.RETRY_CODES or attempt == attempts:
                    raise
            time.sleep(GITHUB_RETRY_SECONDS * attempt)
        raise AssertionError("unreachable")


def dispatch(
    github: GitHub, workflow: str, ref: str, inputs: dict[str, str], timeout: float,
    poll: float = 30, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Start a workflow_dispatch run and wait for it to finish. Returns the finished run."""
    started = now() - timedelta(seconds=5)

    def started_run() -> dict | None:
        listing = github.request("GET", f"actions/workflows/{workflow}/runs?event=workflow_dispatch&branch={ref}&per_page=20")
        mine = [
            item for item in listing.get("workflow_runs", [])
            if datetime.fromisoformat(item["created_at"].replace("Z", "+00:00")) >= started
            and item.get("triggering_actor", {}).get("login") == "github-actions[bot]"
        ]
        return min(mine, key=lambda item: item["created_at"]) if mine else None

    run = None
    for attempt in range(1, GITHUB_ATTEMPTS + 1):
        try:
            github.request("POST", f"actions/workflows/{workflow}/dispatches", {"ref": ref, "inputs": inputs})
            break
        except urllib.error.HTTPError as error:
            if error.code not in publish_setup.RETRY_CODES or attempt == GITHUB_ATTEMPTS:
                raise
            # A failed answer can still have started the run; only ask again when it did not.
            sleep(GITHUB_RETRY_SECONDS * attempt)
            if run := started_run():
                break
            print(f"{workflow}: GitHub answered HTTP {error.code}; asking again.", flush=True)
    deadline = now() + timedelta(seconds=timeout)
    while run is None:
        run = started_run()
        if run:
            break
        if now() > deadline:
            raise TimeoutError(f"{workflow} did not start a run")
        sleep(5)
    print(f"{workflow}: {run['html_url']}", flush=True)
    while run.get("status") != "completed":
        if now() > deadline:
            raise TimeoutError(f"{workflow} did not finish in time: {run['html_url']}")
        sleep(poll)
        run = github.request("GET", f"actions/runs/{run['id']}")
    return run


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("preflight", help="report what each registry would receive")
    check.add_argument("--root", type=Path, default=Path.cwd())
    check.add_argument("--packages", default="all", help="comma-separated package keys, or all")
    check.add_argument("--languages", default="all", help="comma-separated " + ", ".join(LANGUAGES) + ", or all")
    check.add_argument("--execute", action="store_true", help="a real run, which stops on blocking findings")
    check.add_argument("--setup-done", action="store_true", help="the steps in the publishing setup card are done")
    start = commands.add_parser("dispatch", help="run one language's publish workflow and wait for it")
    start.add_argument("--root", type=Path, default=Path.cwd())
    start.add_argument("--language", required=True, choices=list(WORKFLOWS))
    start.add_argument("--targets", required=True, help="this language's targets, from the preflight output")
    start.add_argument("--ref", default="main")
    start.add_argument("--execute", action="store_true")
    start.add_argument("--maven-auto-publish", action="store_true")
    start.add_argument("--timeout", type=float, default=3 * 3600)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.command == "preflight":
            findings, pending, blocked = preflight(root, args.packages, args.languages, args.execute)
            # Setup a maintainer must do first goes above the plan, where it is seen.
            card = setup_card(findings)
            if card:
                summarize(card)
            if stop := setup_stop(card, args.execute, args.setup_done):
                summarize(stop)
                summarize(report(findings, args.execute))
                write_outputs(languages="[]", blocked="true")
                sys.exit(1)
            if card and args.execute:
                summarize("setup_done is ticked, so the run goes on with the steps above taken as done.")
            summarize(report(findings, args.execute))
            if blocked:
                summarize("⛔ A real run cannot publish these first releases. Nothing was published.")
            targets = {language: child_targets(findings, language) for language in pending}
            write_outputs(languages=json.dumps(pending), targets=json.dumps(targets), blocked=str(blocked).lower())
            if blocked:
                sys.exit(1)
            return
        inputs = child_inputs(args.language, args.targets, args.execute, args.maven_auto_publish)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
        github = GitHub(os.environ["GITHUB_REPOSITORY"], token)
        run = dispatch(github, WORKFLOWS[args.language], args.ref, inputs, args.timeout)
        conclusion = run.get("conclusion")
        summarize(f"{LANGUAGES[args.language]}: [{WORKFLOWS[args.language]}]({run['html_url']}) finished: {conclusion}.")
        if conclusion != "success":
            sys.exit(1)
    except (ValueError, KeyError, OSError, TimeoutError, subprocess.CalledProcessError, ET.ParseError) as error:
        parser.exit(1, f"Binding publication failed: {error}\n")


if __name__ == "__main__":
    main()
