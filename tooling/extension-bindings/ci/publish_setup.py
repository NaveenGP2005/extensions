"""Tell maintainers which registry setup a pull request needs before its packages publish.

publish-setup-card.yml runs this on every pull request that can change
generated bindings, and publish-setup-card-comment.yml posts the result as one
comment, which later pushes update in place.

The pull request's packages are the targets a push to main would regenerate
(generation.automatic_targets). Each one whose version is not on its registry
yet will be published after the merge, so it is looked up on that registry:

npm    A package that is not on npm gets its first release staged by the publish
       workflow, and a maintainer approves it on npmjs.com. A package whose only version is
       the staged placeholder is still waiting for that approval. A package
       whose latest version was not published by trusted publishing has no
       trusted publisher yet, so the publish workflow would get a 404; the card
       gives the npm trust command for it.
PyPI   A project that is not on PyPI needs a pending trusted publisher, and the
       card lists the values to type in. The first upload turns it into the
       project's trusted publisher, so a project that exists needs nothing.
crates.io
       Nothing has to be done before the merge. crates.io cannot trust a
       workflow for a crate that does not exist, so the first version of a new
       crate is published with the CRATES_IO_TOKEN secret of the crates-io
       environment, and the card gives the trusted publisher to add after that
       release. crates.io shows on every version whether trusted publishing
       published it, but not a crate's trusted publishers. So a crate whose
       latest version was published another way may have no trusted publisher
       yet; its update then falls back to the token, and the card says to add one.

The card ends with a table of every package the merge regenerates, in every
language: the newest version its registry has now, the version in
packages.yaml after the merge, and whether the merge publishes it.

Go and Maven Central need no setup. Everything here reads public registry
data, so the check needs no token. It parses YAML and runs git, and never runs
code from the pull request's packages.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar

import yaml

from generation import CATALOG_FILE, _yaml_at, automatic_targets, write_outputs

MARKER = "<!-- publish-setup-card -->"
OWNER, REPOSITORY = "runtimeconditions", "extensions"
NPM_WORKFLOW = "binding-publish-npm.yml"
PYPI_WORKFLOW, PYPI_ENVIRONMENT = "binding-publish-pypi.yml", "pypi"
CRATES_WORKFLOW, CRATES_ENVIRONMENT = "binding-publish-crates.yml", "crates-io"
CRATES_REGISTRY_ID = "crates-io"
STAGE_PLACEHOLDER = "0.0.0-stage"
# crates.io asks automated clients to say who they are and how to reach them.
USER_AGENT = f"{OWNER}-{REPOSITORY}-ci (https://github.com/{OWNER}/{REPOSITORY})"

# What a package needs, from most to least urgent.
PYPI_NEW = "pypi-new"  # add a pending publisher before publishing
NPM_STAGED = "npm-staged"  # approve the staged first release before publishing
NPM_NO_TRUST = "npm-no-trust"  # add a trusted publisher before publishing
NPM_NEW = "npm-new"  # nothing before the merge; approve and add trust after it
CRATES_NO_TRUST = "crates-no-trust"  # published with the token until a trusted publisher is added
CRATES_NEW = "crates-new"  # nothing before the merge; add trust after the first release
READY = "ready"
PUBLISHED = "published"  # this version is out already, nothing to publish
ACTION = {PYPI_NEW, NPM_STAGED, NPM_NO_TRUST}

Fetch = Callable[[str], bytes | None]


@dataclass(frozen=True)
class Package:
    target: str
    language: str
    name: str
    version: str


@dataclass(frozen=True)
class Finding:
    package: Package
    state: str


# Registries answered 48 lookups at a time without throttling in a test, so
# lookups start 16 at a time per registry. The ones a registry throttles, or
# that fail on the network, are tried again 8 at a time, then one by one.
WORKER_STEPS = (16, 8, 1)
STEP_PAUSE_SECONDS = 5
RETRY_CODES = {429, 500, 502, 503, 504}

T = TypeVar("T")
R = TypeVar("R")


class Throttled(OSError):
    """A registry answered too many requests or failed for a moment; asking again later can work."""


def fetch(url: str) -> bytes | None:
    """The body of a public URL, or None when it does not exist."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        if error.code in RETRY_CODES:
            raise Throttled(f"{url}: HTTP {error.code}") from error
        raise
    except (urllib.error.URLError, TimeoutError) as error:
        raise Throttled(f"{url}: {error}") from error


def gather(items: list[T], work: Callable[[T], R]) -> list[R]:
    """work(item) for every item, in order. Each round runs fewer at a time than the one before (WORKER_STEPS),
    and only for the items the last round could not finish because a registry throttled or failed for a moment."""
    results: dict[int, R] = {}
    pending = list(range(len(items)))
    error: Throttled | None = None
    for step, workers in enumerate(WORKER_STEPS):
        if not pending:
            break
        if step:
            time.sleep(STEP_PAUSE_SECONDS)

        def attempt(index: int) -> tuple[int, R | None, Throttled | None]:
            try:
                return index, work(items[index]), None
            except Throttled as failure:
                return index, None, failure

        with ThreadPoolExecutor(workers) as pool:
            outcomes = list(pool.map(attempt, pending))
        pending = []
        for index, value, failure in outcomes:
            if failure is None:
                results[index] = value  # type: ignore[assignment]
            else:
                pending.append(index)
                error = failure
    if pending:
        assert error is not None
        raise error
    return [results[index] for index in range(len(items))]


SETUP_LANGUAGES = ("python", "typescript", "rust")


def on_registry(language: str, config: dict) -> bool:
    """Whether packages.yaml publishes this entry. A Rust entry is published only when it names crates.io."""
    return language != "rust" or (
        config.get("publicationMode") == "registry" and config.get("registryId") == CRATES_REGISTRY_ID
    )


def packages(root: Path, base: str, head: str) -> list[Package]:
    """The npm, PyPI and crates.io packages the pull request would regenerate."""
    chosen, _ = automatic_targets(root, base, head)
    catalog = yaml.safe_load((root / CATALOG_FILE).read_text(encoding="utf-8"))["packages"]
    found = []
    for target in chosen:
        key, language = target.split(":")
        config = catalog[key]["languages"][language]
        if language in SETUP_LANGUAGES and on_registry(language, config):
            found.append(Package(target, language, str(config["coordinate"]), str(config["version"])))
    return found


REGISTRIES = {"go": "Go", "python": "PyPI", "typescript": "npm", "java": "Maven Central", "rust": "crates.io"}
LANGUAGE_ORDER = list(REGISTRIES)


@dataclass(frozen=True)
class Change:
    """What one package's registry looks like now, and the version the merge leads to."""

    target: str
    language: str
    name: str
    version: str  # in packages.yaml after the merge
    latest: str | None  # newest version on the registry now, or None when it has none
    published: bool  # the registry already has this version


def changes(root: Path, base: str, head: str) -> list[Package]:
    """Every package, in every language, that the pull request would regenerate."""
    chosen, _ = automatic_targets(root, base, head)
    catalog = yaml.safe_load((root / CATALOG_FILE).read_text(encoding="utf-8"))["packages"]
    found = []
    for target in chosen:
        key, language = target.split(":")
        config = catalog[key]["languages"][language]
        if language not in REGISTRIES or not on_registry(language, config):
            continue  # Nothing publishes it, so the merge changes no registry.
        found.append(Package(target, language, str(config["coordinate"]), str(config["version"])))
    return sorted(found, key=lambda item: (item.target.split(":")[0], LANGUAGE_ORDER.index(item.language)))


def version_order(version: str) -> tuple:
    return tuple(int(part) if part.isdigit() else -1 for part in re.split(r"[.-]", version))


def newest(versions: set[str]) -> str | None:
    return max(versions, key=version_order) if versions else None


def crates_index_url(name: str) -> str:
    """The crate's file in the crates.io sparse index, which lists every version, yanked ones too."""
    name = name.lower()
    if len(name) <= 2:
        folder = str(len(name))
    elif len(name) == 3:
        folder = f"3/{name[0]}"
    else:
        folder = f"{name[:2]}/{name[2:4]}"
    return f"https://index.crates.io/{folder}/{name}"


def crates_versions(name: str, get: Fetch) -> set[str] | None:
    """Every version crates.io has of a crate, or None when it has no such crate. A yanked version counts,
    because crates.io never takes a version twice. The index is static files, so it is read without
    the crates.io API's limit of one request a second."""
    body = get(crates_index_url(name))
    if body is None:
        return None
    return {json.loads(line)["vers"] for line in body.decode().splitlines() if line.strip()}


def registry_versions(package: Package, get: Fetch) -> set[str]:
    """The versions a package's registry lists, without a leading v; empty when the package is not there."""
    if package.language == "go":
        body = get(f"https://proxy.golang.org/{package.name}/@v/list")
        return {line.strip().removeprefix("v") for line in (body or b"").decode().splitlines() if line.strip()}
    if package.language == "python":
        body = get(f"https://pypi.org/pypi/{package.name}/json")
        return set(json.loads(body).get("releases", {})) if body else set()
    if package.language == "typescript":
        body = get("https://registry.npmjs.org/" + package.name.replace("/", "%2F"))
        return set(json.loads(body).get("versions", {})) - {STAGE_PLACEHOLDER} if body else set()
    if package.language == "rust":
        return crates_versions(package.name, get) or set()
    group, artifact = package.name.split(":")
    body = get(f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml")
    return set(re.findall(r"<version>([^<]+)</version>", body.decode())) if body else set()


def look_up_changes(found: list[Package], get: Fetch = fetch) -> list[Change]:
    def change(package: Package) -> Change:
        versions = registry_versions(package, get)
        return Change(package.target, package.language, package.name, package.version, newest(versions),
                      package.version in versions)

    return gather(found, change)


def older(change: Change) -> bool:
    """The version is not published, but the registry already has a newer one, so the version needs a bump."""
    return not change.published and change.latest is not None and \
        version_order(change.version) < version_order(change.latest)


def what_happens(change: Change) -> str:
    if change.published:
        return "already published; nothing to publish"
    if older(change):
        return f"⚠️ older than {change.latest} on the registry; bump the version in packages.yaml"
    if change.latest is None:
        how = {
            "typescript": ", staged for approval on npmjs.com",
            "rust": f", published with the {CRATES_ENVIRONMENT} environment token",
        }
        return f"first release{how.get(change.language, '')}"
    return f"publishes {change.version}"


def changes_table(found: list[Change]) -> list[str]:
    """New versions in a table; packages whose version is already out are folded away, since a change to shared
    tooling regenerates every package."""
    key = lambda item: item.target.split(":")[0]  # noqa: E731
    lines = ["", "#### After the merge", ""]
    publishing = [item for item in found if not item.published]
    if publishing:
        lines += ["| Package | Registry | Now | After the merge | What happens |", "| --- | --- | --- | --- | --- |"]
        lines += [
            f"| {key(item)} | {REGISTRIES[item.language]} | {item.latest or '—'} | {item.version} | {what_happens(item)} |"
            for item in publishing
        ]
    else:
        lines.append("No new versions: every regenerated package keeps a version its registry already has.")
    same = [item for item in found if item.published]
    if same:
        lines += [
            "",
            f"<details><summary>Regenerated, version already published ({len(same)})</summary>",
            "",
            *[f"- {key(item)} on {REGISTRIES[item.language]}: {item.version}" for item in same],
            "",
            "</details>",
        ]
    return lines


def npm_state(package: Package, get: Fetch) -> str:
    body = get("https://registry.npmjs.org/" + package.name.replace("/", "%2F"))
    if body is None:
        return NPM_NEW
    document = json.loads(body)
    versions = document.get("versions", {})
    if package.version in versions:
        return PUBLISHED
    if set(versions) <= {STAGE_PLACEHOLDER}:
        return NPM_STAGED
    latest = versions.get(document.get("dist-tags", {}).get("latest"), {})
    # npm records the trusted publisher on every version it published through OIDC.
    return READY if (latest.get("_npmUser") or {}).get("trustedPublisher") else NPM_NO_TRUST


def pypi_state(package: Package, get: Fetch) -> str:
    body = get(f"https://pypi.org/pypi/{package.name}/json")
    if body is None:
        return PYPI_NEW
    # The pending publisher that created the project stays its trusted publisher.
    return PUBLISHED if package.version in json.loads(body).get("releases", {}) else READY


# The crates.io API allows automated clients one request a second; the index needs no such pause.
CRATES_API_INTERVAL = 1.0
_crates_api = threading.Lock()
_crates_api_last = float("-inf")


def crates_api(url: str, get: Fetch) -> bytes | None:
    """A crates.io API request, at most one a second across every thread."""
    global _crates_api_last
    with _crates_api:
        wait = _crates_api_last + CRATES_API_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return get(url)
        finally:
            _crates_api_last = time.monotonic()


def crates_state(package: Package, get: Fetch) -> str:
    versions = crates_versions(package.name, get)
    if versions is None:
        return CRATES_NEW
    if package.version in versions:
        return PUBLISHED
    # crates.io records the workflow run on every version that trusted publishing published.
    body = crates_api(f"https://crates.io/api/v1/crates/{package.name}/{newest(versions)}", get)
    data = (json.loads(body).get("version") or {}).get("trustpub_data") if body else None
    trusted = (data or {}).get("provider") == "github" and data.get("repository") == f"{OWNER}/{REPOSITORY}"
    return READY if trusted else CRATES_NO_TRUST


STATES = {"typescript": npm_state, "python": pypi_state, "rust": crates_state}


def inspect(found: list[Package], get: Fetch = fetch) -> list[Finding]:
    def state(package: Package) -> Finding:
        return Finding(package, STATES[package.language](package, get))

    return gather(found, state)


def trust_command(names: list[str]) -> str:
    flags = f"--file {NPM_WORKFLOW} --repo {OWNER}/{REPOSITORY} --allow-publish --allow-stage-publish --yes"
    if len(names) == 1:
        return f"npm trust github {names[0]} {flags}"
    return "\n".join(
        [
            f"for p in {' '.join(names)}; do",
            f'  npm trust github "$p" {flags}',
            "  sleep 2",
            "done",
        ]
    )


def crates_publisher() -> list[str]:
    """The values to type into a crate's Trusted Publishing settings on crates.io."""
    return [
        "| Field | Value |",
        "| --- | --- |",
        f"| Repository owner | {OWNER} |",
        f"| Repository name | {REPOSITORY} |",
        f"| Workflow filename | {CRATES_WORKFLOW} |",
        f"| Environment name | {CRATES_ENVIRONMENT} |",
    ]


def card(findings: list[Finding], after: list[Change] | None = None) -> str:
    by_state: dict[str, list[str]] = {}
    for finding in findings:
        by_state.setdefault(finding.state, []).append(finding.package.name)
    bold = lambda names: ", ".join(f"**{name}**" for name in names)  # noqa: E731
    lines = [MARKER, "### Publishing setup", ""]
    if not any(state in ACTION for state in by_state):
        lines += ["Nothing to set up on npm, PyPI or crates.io before these packages are published."]
    else:
        lines += [
            "For maintainers. Do these steps before these packages are published, or the publish run fails "
            "for them. They need an account with write access to the package.",
        ]
    if names := by_state.get(PYPI_NEW):
        lines += [
            "",
            "#### PyPI: add a pending trusted publisher",
            "",
            f"{bold(names)} {'is' if len(names) == 1 else 'are'} not on PyPI yet. On pypi.org, open the "
            f"**{OWNER}** organization, then **Publishing**, and add a GitHub pending publisher for each project:",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| PyPI Project Name | {' / '.join(names)} (one publisher each) |",
            f"| Owner | {OWNER} |",
            f"| Repository name | {REPOSITORY} |",
            f"| Workflow name | {PYPI_WORKFLOW} |",
            f"| Environment name | {PYPI_ENVIRONMENT} |",
            "",
            "A pending publisher does not reserve the name, so publish soon after adding it.",
        ]
    if names := by_state.get(NPM_STAGED):
        lines += [
            "",
            "#### npm: approve the staged first release",
            "",
            f"{bold(names)} {'has' if len(names) == 1 else 'have'} a staged first release that nobody approved, "
            "so the package does not exist on npm yet. On npmjs.com, open **Staged Packages** and approve "
            f"{'it' if len(names) == 1 else 'each one'} (asks for 2FA). Then add the trusted publisher with the "
            "command in the next step.",
        ]
    trust = by_state.get(NPM_NO_TRUST, []) + by_state.get(NPM_STAGED, [])
    if trust:
        lines += [
            "",
            "#### npm: add a trusted publisher",
            "",
            f"{bold(trust)} {'has' if len(trust) == 1 else 'have'} no trusted publisher, because the latest version "
            "was not published by the publish workflow. Without one, npm answers that workflow with a 404. Run "
            "(asks for 2FA):",
            "",
            "```sh",
            trust_command(trust),
            "```",
            "",
            "npm drops a trusted publisher that is not used within 2 days, so run the publish workflow soon after. "
            "If the package's npm settings already show the publisher as Pending validation, it is set; skip it.",
        ]
    if names := by_state.get(NPM_NEW):
        lines += [
            "",
            "#### npm: new packages, nothing to do before the merge",
            "",
            f"{bold(names)} {'is' if len(names) == 1 else 'are'} not on npm yet. The publish workflow stages the "
            "first release with the stage-only token. After that run, open **Staged Packages** on npmjs.com and "
            f"approve {'it' if len(names) == 1 else 'each one'} (asks for 2FA).",
            "",
            "Do not add the trusted publisher yet: npm drops one that is not used within 2 days. The card on the "
            "pull request with the next release gives the command.",
        ]
    if names := by_state.get(CRATES_NO_TRUST):
        lines += [
            "",
            "#### crates.io: add a trusted publisher, before or after the merge",
            "",
            f"{bold(names)} {'is' if len(names) == 1 else 'are'} on crates.io, but the latest version was not "
            "published by trusted publishing from this repository, so the crate may have no trusted publisher yet. "
            f"Until it has one, the publish workflow uses the crates.io API token of the {CRATES_ENVIRONMENT} "
            "environment instead, which needs the publish-update scope. So that later versions need no stored "
            "token, open the crate on crates.io, then **Settings**, **Trusted Publishing**, and add a GitHub "
            "publisher:",
            "",
            *crates_publisher(),
            "",
            "crates.io does not show a crate's trusted publishers publicly; if the crate's settings already list "
            "this one, skip it.",
        ]
    if names := by_state.get(CRATES_NEW):
        lines += [
            "",
            "#### crates.io: new crates, nothing to do before the merge",
            "",
            f"{bold(names)} {'is' if len(names) == 1 else 'are'} not on crates.io yet. After the merge, the publish "
            f"workflow publishes the first version with the crates.io API token of the {CRATES_ENVIRONMENT} "
            "environment, because crates.io cannot trust a workflow for a crate that does not exist yet.",
            "",
            f"After that first release, open {'the crate' if len(names) == 1 else 'each crate'} on crates.io, then "
            "**Settings**, **Trusted Publishing**, and add a GitHub publisher, so that later versions need no "
            "stored token:",
            "",
            *crates_publisher(),
        ]
    # A PyPI project and a crate can share a name, so each line says its registry.
    rest = [
        f"- **{finding.package.name}** {finding.package.version} on {REGISTRIES[finding.package.language]}: "
        + ("trusted publishing is set" if finding.state == READY else "already published")
        for finding in findings
        if finding.state in (READY, PUBLISHED)
    ]
    if rest:
        lines += ["", f"<details><summary>No setup needed ({len(rest)})</summary>", "", *rest, "", "</details>"]
    lines += ["", "Go and Maven Central need no setup."]
    if after:
        lines += changes_table(after)
    return "\n".join(lines) + "\n"


def needed(findings: list[Finding], after: list[Change]) -> bool:
    """Whether the pull request gets the card. It also appears when the merge only publishes new versions, or a
    package has a step for after the merge, so the table and those steps are seen."""
    return any(finding.state not in (READY, PUBLISHED) for finding in findings) or any(
        not item.published for item in after
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True, help="a checkout of the pull request, read as data")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    findings = inspect(packages(args.root, args.base, args.head))
    after = look_up_changes(changes(args.root, args.base, args.head))
    args.output.write_text(card(findings, after), encoding="utf-8")
    write_outputs(needed=str(needed(findings, after)).lower())
    print(args.output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
