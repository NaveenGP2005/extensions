"""Check the publishing setup card data and write the comment.

publish_setup.py runs on the pull request and saves what it found as
card.json: data only, with no Markdown and no repository, workflow or
environment. publish-setup-card-comment.yml runs this file from the default
branch, never from the pull request, and posts what it writes.

A pull request, also one from a fork, can change publish_setup.py and the card
workflow, so card.json is not trusted. Every value is checked here against a
fixed shape, and only package keys, names, versions and fixed words reach the
comment. Names, keys and versions are shown in code spans, so they never turn
into links or @mentions. The repository comes from the comment workflow, and
the workflow files and environments are the constants below. Data that fails
any check, or a card too long for a comment, gives a short fixed note instead.

card.json:

    {
      "schema": 1,
      "setup": [{"language": "typescript", "name": "@scope/pkg", "version": "0.2.0", "state": "npm-new"}],
      "after": [{"package": "aws-s3", "language": "go", "version": "0.2.0", "latest": "0.1.0", "published": false}]
    }

setup   The npm, PyPI and crates.io packages the merge would publish, each
        with what it needs (see STATES).
after   Every package the merge regenerates, in every language: the version
        after the merge, the newest version its registry has now (null when it
        has none), and whether the registry has that version already.

This file uses only the standard library, so the comment workflow installs
nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER = "<!-- publish-setup-card -->"
NPM_WORKFLOW = "binding-publish-npm.yml"
PYPI_WORKFLOW, PYPI_ENVIRONMENT = "binding-publish-pypi.yml", "pypi"
CRATES_WORKFLOW, CRATES_ENVIRONMENT = "binding-publish-crates.yml", "crates-io"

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

REGISTRIES = {"go": "Go", "python": "PyPI", "typescript": "npm", "java": "Maven Central", "rust": "crates.io"}
LANGUAGE_ORDER = list(REGISTRIES)
# The states each setup language can be in.
STATES = {
    "typescript": {NPM_NEW, NPM_STAGED, NPM_NO_TRUST, READY, PUBLISHED},
    "python": {PYPI_NEW, READY, PUBLISHED},
    "rust": {CRATES_NEW, CRATES_NO_TRUST, READY, PUBLISHED},
}

SCHEMA = 1
MAX_BYTES = 256 * 1024
MAX_ITEMS = 500
# GitHub refuses a comment longer than 65,536 characters; this leaves room to spare.
MAX_COMMENT = 60_000

# Every pattern is ASCII only, so look-alike letters and digits from other scripts never pass, and none of them
# allows a backtick, a pipe, a space or a line break, so a value cannot leave its code span or table cell.
SEMVER = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
PEP440 = (
    r"v?(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*"
    r"(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?"
    r"(?:-[0-9]+|[-_.]?(?:post|rev|r)[-_.]?[0-9]*)?"
    r"(?:[-_.]?dev[-_.]?[0-9]*)?"
    r"(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?"
)
MAVEN = r"[0-9][0-9A-Za-z._-]*"
VERSIONS = {
    language: re.compile(pattern, re.ASCII | re.IGNORECASE)
    for language, pattern in {
        "go": SEMVER, "python": PEP440, "typescript": SEMVER, "java": MAVEN, "rust": SEMVER,
    }.items()
}
MAX_VERSION = 64
NAMES = {
    "typescript": (re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*", re.ASCII), 214),
    "python": (re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", re.ASCII), 100),
    "rust": (re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII), 64),
}
KEY = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", re.ASCII)
REPOSITORY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", re.ASCII)

SETUP_FIELDS = {"language", "name", "version", "state"}
AFTER_FIELDS = {"package", "language", "version", "latest", "published"}


class NotValid(ValueError):
    """The card data does not have the expected shape. The message never holds a value from the data."""


@dataclass(frozen=True)
class Setup:
    """An npm, PyPI or crates.io package the merge would publish, and what it needs."""

    language: str
    name: str
    version: str
    state: str


@dataclass(frozen=True)
class After:
    """What one package's registry looks like now, and the version the merge leads to."""

    package: str  # the key in packages.yaml
    language: str
    version: str  # in packages.yaml after the merge
    latest: str | None  # newest version on the registry now, or None when it has none
    published: bool  # the registry already has this version


@dataclass(frozen=True)
class Card:
    setup: list[Setup]
    after: list[After]


def version_order(version: str) -> tuple:
    return tuple(int(part) if re.fullmatch(r"[0-9]+", part) else -1 for part in re.split(r"[.-]", version))


def same_name(language: str, name: str) -> str:
    """The form under which a registry treats two names as the same package."""
    if language == "python":
        return re.sub(r"[-_.]+", "-", name).lower()
    if language == "rust":
        return name.replace("_", "-").lower()
    return name


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    if len({key for key, _ in pairs}) != len(pairs):
        raise NotValid("a key is there twice")
    return dict(pairs)


def _no_constant(_: str) -> None:
    raise NotValid("NaN and Infinity are not JSON")


def _version(language: str, value: object) -> bool:
    return isinstance(value, str) and len(value) <= MAX_VERSION and bool(VERSIONS[language].fullmatch(value))


def _items(data: dict, field: str) -> list[dict]:
    items = data[field]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise NotValid(f"{field} must be a list of at most {MAX_ITEMS} items")
    return items


def parse(raw: bytes) -> Card:
    """The card in raw, after every check, or NotValid."""
    if len(raw) > MAX_BYTES:
        raise NotValid("the data is too big")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except NotValid:
        raise
    except (ValueError, RecursionError) as error:
        raise NotValid("the data is not JSON") from error
    if not isinstance(data, dict) or set(data) != {"schema", "setup", "after"}:
        raise NotValid("the data must be an object with schema, setup and after only")
    if type(data["schema"]) is not int or data["schema"] != SCHEMA:
        raise NotValid("unknown schema")

    setup, seen = [], set()
    for number, item in enumerate(_items(data, "setup"), 1):
        if not isinstance(item, dict) or set(item) != SETUP_FIELDS:
            raise NotValid(f"setup item {number}: wrong fields")
        language = item["language"]
        if not isinstance(language, str) or language not in STATES:
            raise NotValid(f"setup item {number}: unknown language")
        pattern, longest = NAMES[language]
        name = item["name"]
        if not isinstance(name, str) or len(name) > longest or not pattern.fullmatch(name):
            raise NotValid(f"setup item {number}: name is not a package name")
        if not _version(language, item["version"]):
            raise NotValid(f"setup item {number}: version is not a version")
        if not isinstance(item["state"], str) or item["state"] not in STATES[language]:
            raise NotValid(f"setup item {number}: unknown state")
        if (language, same_name(language, name)) in seen:
            raise NotValid(f"setup item {number}: package is there twice")
        seen.add((language, same_name(language, name)))
        setup.append(Setup(language, name, item["version"], item["state"]))

    after, seen = [], set()
    for number, item in enumerate(_items(data, "after"), 1):
        if not isinstance(item, dict) or set(item) != AFTER_FIELDS:
            raise NotValid(f"after item {number}: wrong fields")
        language = item["language"]
        if not isinstance(language, str) or language not in REGISTRIES:
            raise NotValid(f"after item {number}: unknown language")
        if not isinstance(item["package"], str) or not KEY.fullmatch(item["package"]):
            raise NotValid(f"after item {number}: package is not a packages.yaml key")
        if not _version(language, item["version"]):
            raise NotValid(f"after item {number}: version is not a version")
        if item["latest"] is not None and not _version(language, item["latest"]):
            raise NotValid(f"after item {number}: latest is not a version")
        if type(item["published"]) is not bool or (item["published"] and item["latest"] is None):
            raise NotValid(f"after item {number}: published must be true or false, and true needs latest")
        if (item["package"], language) in seen:
            raise NotValid(f"after item {number}: package is there twice")
        seen.add((item["package"], language))
        after.append(After(item["package"], language, item["version"], item["latest"], item["published"]))
    return Card(setup, after)


def read(path: Path) -> bytes:
    """The bytes of a regular file, read without following a link and without waiting on a pipe."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise NotValid("the data is not a regular file")
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise NotValid("the data is too big")
    return raw


def load(path: Path) -> Card:
    try:
        raw = read(path)
    except NotValid:
        raise
    except OSError as error:
        raise NotValid("the data file cannot be read") from error
    return parse(raw)


def code(value: str) -> str:
    return f"`{value}`"


def older(item: After) -> bool:
    """The version is not published, but the registry already has a newer one, so the version needs a bump."""
    return not item.published and item.latest is not None and \
        version_order(item.version) < version_order(item.latest)


def what_happens(item: After) -> str:
    if item.published:
        return "already published; nothing to publish"
    if older(item):
        return f"⚠️ older than {code(item.latest or '')} on the registry; bump the version in packages.yaml"
    if item.latest is None:
        how = {
            "typescript": ", staged for approval on npmjs.com",
            "rust": f", published with the {CRATES_ENVIRONMENT} environment token",
        }
        return f"first release{how.get(item.language, '')}"
    return f"publishes {code(item.version)}"


def changes_table(found: list[After]) -> list[str]:
    """New versions in a table; packages whose version is already out are folded away, since a change to shared
    tooling regenerates every package."""
    lines = ["", "#### After the merge", ""]
    publishing = [item for item in found if not item.published]
    if publishing:
        lines += ["| Package | Registry | Now | After the merge | What happens |", "| --- | --- | --- | --- | --- |"]
        lines += [
            f"| {code(item.package)} | {REGISTRIES[item.language]} | {code(item.latest) if item.latest else '—'} "
            f"| {code(item.version)} | {what_happens(item)} |"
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
            *[f"- {code(item.package)} on {REGISTRIES[item.language]}: {code(item.version)}" for item in same],
            "",
            "</details>",
        ]
    return lines


def trust_command(names: list[str], repository: str) -> str:
    flags = f"--file {NPM_WORKFLOW} --repo {repository} --allow-publish --allow-stage-publish --yes"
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


def crates_publisher(owner: str, name: str) -> list[str]:
    """The values to type into a crate's Trusted Publishing settings on crates.io."""
    return [
        "| Field | Value |",
        "| --- | --- |",
        f"| Repository owner | {owner} |",
        f"| Repository name | {name} |",
        f"| Workflow filename | {CRATES_WORKFLOW} |",
        f"| Environment name | {CRATES_ENVIRONMENT} |",
    ]


def render(data: Card, repository: str) -> str:
    """The comment for checked data. repository is owner/name of the repository the publish workflows run in."""
    if not REPOSITORY.fullmatch(repository):
        raise ValueError("the repository is not owner/name")
    owner, name = repository.split("/")
    by_state: dict[str, list[str]] = {}
    for item in data.setup:
        by_state.setdefault(item.state, []).append(item.name)
    bold = lambda names: ", ".join(f"**{code(item)}**" for item in names)  # noqa: E731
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
            f"**{owner}** organization, then **Publishing**, and add a GitHub pending publisher for each project:",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| PyPI Project Name | {' / '.join(map(code, names))} (one publisher each) |",
            f"| Owner | {owner} |",
            f"| Repository name | {name} |",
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
            trust_command(trust, repository),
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
            *crates_publisher(owner, name),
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
            *crates_publisher(owner, name),
        ]
    # A PyPI project and a crate can share a name, so each line says its registry.
    rest = [
        f"- **{code(item.name)}** {code(item.version)} on {REGISTRIES[item.language]}: "
        + ("trusted publishing is set" if item.state == READY else "already published")
        for item in data.setup
        if item.state in (READY, PUBLISHED)
    ]
    if rest:
        lines += ["", f"<details><summary>No setup needed ({len(rest)})</summary>", "", *rest, "", "</details>"]
    lines += ["", "Go and Maven Central need no setup."]
    if data.after:
        lines += changes_table(data.after)
    return "\n".join(lines) + "\n"


def needed(data: Card) -> bool:
    """Whether the pull request gets the card. It also appears when the merge only publishes new versions, or a
    package has a step for after the merge, so the table and those steps are seen."""
    return any(item.state not in (READY, PUBLISHED) for item in data.setup) or any(
        not item.published for item in data.after
    )


NOT_VALID = (
    f"{MARKER}\n### Publishing setup\n\n"
    "The card data was not valid, so there is no card. The log of the Publishing setup card comment workflow "
    "says why.\n"
)
TOO_LONG = (
    f"{MARKER}\n### Publishing setup\n\n"
    "The card is too long for a comment. The log of the Publishing setup card comment workflow shows it.\n"
)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, required=True, help="card.json from the card workflow, not trusted")
    parser.add_argument("--repository", required=True, help="owner/name of this repository")
    parser.add_argument("--output", type=Path, required=True, help="where to write the comment")
    args = parser.parse_args(argv)
    if not REPOSITORY.fullmatch(args.repository):
        sys.exit("The repository is not owner/name.")
    try:
        data = load(args.data)
    except NotValid as error:
        # Only fixed text here: the reasons never quote the data.
        print("::warning::The publishing setup card data was not valid, so the comment says so instead.")
        print(f"Why: {error}")
        text, show = NOT_VALID, True
    else:
        text, show = render(data, args.repository), needed(data)
        print(text)
        if len(text) > MAX_COMMENT:
            print("::warning::The publishing setup card is too long for a comment, so the comment says so instead.")
            text = TOO_LONG
    args.output.write_text(text, encoding="utf-8")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(f"needed={'true' if show else 'false'}\n")


if __name__ == "__main__":
    main()
