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
STAGE_PLACEHOLDER = "0.0.0-stage"

# What a package needs, from most to least urgent.
PYPI_NEW = "pypi-new"  # add a pending publisher before publishing
NPM_STAGED = "npm-staged"  # approve the staged first release before publishing
NPM_NO_TRUST = "npm-no-trust"  # add a trusted publisher before publishing
NPM_NEW = "npm-new"  # nothing before the merge; approve and add trust after it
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
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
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


def packages(root: Path, base: str, head: str) -> list[Package]:
    """The npm and PyPI packages the pull request would regenerate."""
    chosen, _ = automatic_targets(root, base, head)
    catalog = yaml.safe_load((root / CATALOG_FILE).read_text(encoding="utf-8"))["packages"]
    found = []
    for target in chosen:
        key, language = target.split(":")
        if language in ("python", "typescript"):
            config = catalog[key]["languages"][language]
            found.append(Package(target, language, str(config["coordinate"]), str(config["version"])))
    return found


REGISTRIES = {"go": "Go", "python": "PyPI", "typescript": "npm", "java": "Maven Central"}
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
        if language not in REGISTRIES:
            continue  # Rust crates are published only by hand, with binding-publish-crates.yml, so the card leaves them out.
        config = catalog[key]["languages"][language]
        found.append(Package(target, language, str(config["coordinate"]), str(config["version"])))
    return sorted(found, key=lambda item: (item.target.split(":")[0], LANGUAGE_ORDER.index(item.language)))


def version_order(version: str) -> tuple:
    return tuple(int(part) if part.isdigit() else -1 for part in re.split(r"[.-]", version))


def newest(versions: set[str]) -> str | None:
    return max(versions, key=version_order) if versions else None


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
        staged = ", staged for approval on npmjs.com" if change.language == "typescript" else ""
        return f"first release{staged}"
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


def inspect(found: list[Package], get: Fetch = fetch) -> list[Finding]:
    def state(package: Package) -> Finding:
        return Finding(package, npm_state(package, get) if package.language == "typescript" else pypi_state(package, get))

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


def card(findings: list[Finding], after: list[Change] | None = None) -> str:
    by_state: dict[str, list[str]] = {}
    for finding in findings:
        by_state.setdefault(finding.state, []).append(finding.package.name)
    bold = lambda names: ", ".join(f"**{name}**" for name in names)  # noqa: E731
    lines = [MARKER, "### Publishing setup", ""]
    if not any(state in ACTION for state in by_state):
        lines += ["Nothing to set up on npm or PyPI before these packages are published."]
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
    rest = [
        f"- **{finding.package.name}** {finding.package.version}: "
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
    # The comment also appears when the merge only publishes new versions, so the table is seen.
    needed = any(finding.state in ACTION or finding.state == NPM_NEW for finding in findings) or any(
        not item.published for item in after
    )
    write_outputs(needed=str(needed).lower())
    print(args.output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
