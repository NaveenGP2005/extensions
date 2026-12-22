"""Check the committed Rust bindings and publish them to crates.io.

crates.io has trusted publishing only for crates that already exist, and only
after a crate owner adds this workflow as the crate's trusted publisher. So the
first version of a new crate is published with the API token in CRATES_IO_TOKEN.
An update is published with the short-lived token the workflow gets from
crates.io for its OIDC identity, passed in CRATES_IO_TRUSTED_TOKEN. When there is
no such token, or crates.io refuses it because the crate has no trusted publisher
yet, the update is published with the API token instead, and the summary says
which trusted publisher to add.

Without --execute the crates are packaged and built as crates.io would get them,
but nothing is uploaded and no token is read.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

import yaml

from generation import Target, of_language, select_targets, summarize, write_outputs

LANGUAGE = "rust"
TOOLING = Path("tooling/extension-bindings")
REGISTRY_ID = "crates-io"
API = "https://crates.io/api/v1/crates"
WORKFLOW, ENVIRONMENT = "binding-publish-crates.yml", "crates-io"
API_TOKEN = "CRATES_IO_TOKEN"
TRUSTED_TOKEN = "CRATES_IO_TRUSTED_TOKEN"
# Never passed on to cargo, except the one token a publish needs, as CARGO_REGISTRY_TOKEN.
TOKENS = (API_TOKEN, TRUSTED_TOKEN, "CARGO_REGISTRY_TOKEN", "CARGO_REGISTRIES_CRATES_IO_TOKEN")
PUBLISHED, UPDATE, NEW = "published", "update", "new"
DEPENDENCY_TABLES = ("dependencies", "build-dependencies")
# crates.io asks automated clients for at most one API request per second.
REQUEST_INTERVAL, RETRIES, MAX_WAIT = 1.0, 3, 60
last_request = float("-inf")


class Crate(NamedTuple):
    key: str
    directory: Path
    name: str
    version: str
    dependencies: tuple[str, ...]


def user_agent(catalog: dict) -> str:
    # crates.io asks automated clients to say who they are and how to reach them.
    return f"runtimeconditions-extensions-ci ({catalog['repositoryUrl']})"


def repository(catalog: dict) -> str:
    """owner/name of the repository, from its URL in the catalog."""
    return "/".join(str(catalog["repositoryUrl"]).rstrip("/").split("/")[-2:])


def dependency_names(manifest: dict) -> tuple[str, ...]:
    """The registry names of a crate's normal and build dependencies."""
    names = set()
    for table in DEPENDENCY_TABLES:
        for name, spec in (manifest.get(table) or {}).items():
            names.add(spec.get("package", name) if isinstance(spec, dict) else name)
    return tuple(sorted(names))


def entry(catalog: dict, key: str) -> dict:
    return catalog["packages"][key.split(":")[0]]["languages"][LANGUAGE]


def on_crates_io(catalog: dict, key: str) -> bool:
    """Whether packages.yaml publishes this target to crates.io."""
    expected = entry(catalog, key)
    return expected.get("publicationMode") == "registry" and expected.get("registryId") == REGISTRY_ID


def read_crate(root: Path, catalog: dict, target: Target) -> Crate:
    """Read a committed Cargo.toml and check it against the catalog entry."""
    key, directory, _ = target
    expected = entry(catalog, key)
    if not on_crates_io(catalog, key):
        raise ValueError(
            f"{key}: packages.yaml does not publish it to crates.io. Switch its rust entry to "
            f"publicationMode: registry and registryId: {REGISTRY_ID}, and let Generate and commit regenerate it."
        )
    manifest = tomllib.loads((root / directory / "Cargo.toml").read_text(encoding="utf-8"))
    package = manifest["package"]
    if package["name"] != expected["coordinate"] or package["version"] != str(expected["version"]):
        raise ValueError(
            f"{key}: {directory}/Cargo.toml is {package['name']}@{package['version']}, but the catalog says "
            f"{expected['coordinate']}@{expected['version']}"
        )
    if package.get("publish") != [REGISTRY_ID]:
        raise ValueError(
            f"{key}: {directory}/Cargo.toml has publish = {json.dumps(package.get('publish', True))}, not "
            f'["{REGISTRY_ID}"]. The committed crate was generated before its entry was switched to '
            f"publicationMode: registry and registryId: {REGISTRY_ID}; wait for Generate and commit to regenerate it."
        )
    return Crate(key, root / directory, package["name"], package["version"], dependency_names(manifest))


def pace() -> None:
    """Keep at least REQUEST_INTERVAL seconds between crates.io API requests."""
    global last_request
    wait = last_request + REQUEST_INTERVAL - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    last_request = time.monotonic()


def found(url: str, agent: str) -> bool:
    """Whether crates.io answers the URL; False when it answers 404. A 429 is tried again after Retry-After."""
    request = urllib.request.Request(url, headers={"User-Agent": agent, "Accept": "application/json"})
    attempt = 1
    while True:
        pace()
        try:
            with urllib.request.urlopen(request, timeout=30):
                return True
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            if error.code != 429 or attempt == RETRIES:
                raise
            after = str((error.headers or {}).get("Retry-After", ""))
            time.sleep(min(int(after), MAX_WAIT) if after.isdigit() else REQUEST_INTERVAL * attempt)
            attempt += 1


def crates_io_state(name: str, version: str, agent: str) -> str:
    """PUBLISHED when crates.io has this version, UPDATE when it has the crate but not the version, else NEW.

    A yanked version counts as published: crates.io never takes a version twice."""
    if found(f"{API}/{name}/{version}", agent):
        return PUBLISHED
    return UPDATE if found(f"{API}/{name}", agent) else NEW


def publication_order(crates: dict[str, Crate]) -> list[str]:
    """Order crate names so every dependency that is published in the same run comes before its dependents."""
    ordered: list[str] = []
    state: dict[str, int] = {}

    def visit(name: str) -> None:
        if state.get(name) == 2:
            return
        if state.get(name) == 1:
            raise ValueError(f"crate dependency cycle at {name}")
        state[name] = 1
        for dependency in crates[name].dependencies:
            if dependency in crates:
                visit(dependency)
        state[name] = 2
        ordered.append(name)

    for name in sorted(crates):
        visit(name)
    return ordered


def check_dependencies(
    catalog: dict, pending: dict[str, Crate], states: dict[tuple[str, str], str], agent: str
) -> None:
    """A dependency on another binding crate must be on crates.io already or be published in the same run."""
    bindings = {
        str(package["languages"][LANGUAGE]["coordinate"]): (key, str(package["languages"][LANGUAGE]["version"]))
        for key, package in catalog["packages"].items()
        if LANGUAGE in package["languages"]
    }
    for crate in pending.values():
        for dependency in crate.dependencies:
            if dependency in pending or dependency not in bindings:
                continue
            key, version = bindings[dependency]
            if (dependency, version) not in states:
                states[dependency, version] = crates_io_state(dependency, version, agent)
            if states[dependency, version] != PUBLISHED:
                raise ValueError(
                    f"{crate.name} depends on {dependency} {version}, which is not on crates.io yet. "
                    f"Publish it first, or select {key}:{LANGUAGE} too so it goes first in the same run."
                )


def cargo_environment(token: str | None = None, target_dir: Path | None = None) -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if name not in TOKENS}
    if token is not None:
        environment["CARGO_REGISTRY_TOKEN"] = token
    if target_dir is not None:
        environment["CARGO_TARGET_DIR"] = str(target_dir)
    return environment


def dry_run(crates: list[Crate]) -> None:
    """Package and build every crate as crates.io would get it, without uploading.

    Copies of the crates go into one temporary workspace, and cargo publish --workspace --dry-run packages
    them in dependency order. A dependent is then built against the packaged .crate of a dependency that is
    not on crates.io yet, through a local registry cargo makes for the run, so the check needs no [patch] and
    does not change any manifest. A crate checked alone cannot resolve a dependency that is not on crates.io
    yet. The copies are outside git, so these packages have no .cargo_vcs_info.json; the real upload has it.
    """
    with tempfile.TemporaryDirectory(prefix="crates-bindings-") as name:
        workspace = Path(name)
        for crate in crates:
            shutil.copytree(
                crate.directory, workspace / crate.name, ignore=shutil.ignore_patterns("target", "Cargo.lock")
            )
        members = ", ".join(json.dumps(crate.name) for crate in crates)
        (workspace / "Cargo.toml").write_text(
            f'[workspace]\nresolver = "3"\nmembers = [{members}]\n', encoding="utf-8"
        )
        subprocess.run(
            ["cargo", "publish", "--workspace", "--dry-run"],
            cwd=workspace,
            check=True,
            text=True,
            env=cargo_environment(target_dir=workspace / "target"),
        )


def upload(crate: Crate, token: str) -> None:
    """Publish one crate from the checkout. cargo returns once the version is in the crates.io index.

    In the git checkout cargo refuses uncommitted changes and records the commit in .cargo_vcs_info.json.
    Build output goes to a temporary directory, so nothing is left in the checkout."""
    with tempfile.TemporaryDirectory(prefix="crates-bindings-") as name:
        subprocess.run(
            ["cargo", "publish"],
            cwd=crate.directory,
            check=True,
            text=True,
            env=cargo_environment(token, Path(name)),
        )


def publish(root: Path, targets: list[Target], execute: bool, everything: bool = False) -> tuple[int, int]:
    """Check, and with execute publish, every selected crate that crates.io does not have yet.

    With everything (targets all or empty) only the entries that packages.yaml publishes to crates.io are
    taken; a target named on its own must be published to crates.io.
    Returns how many of them are new crates and how many are new versions of existing crates."""
    selected = of_language(targets, LANGUAGE)
    catalog = yaml.safe_load((root / TOOLING / "packages.yaml").read_text(encoding="utf-8"))
    if everything:
        skipped = [target[0] for target in selected if not on_crates_io(catalog, target[0])]
        selected = [target for target in selected if on_crates_io(catalog, target[0])]
        if skipped:
            summarize(f"Left out, packages.yaml does not publish them to crates.io: {', '.join(skipped)}.")
    if not selected:
        summarize("No Rust targets selected for crates.io; nothing to publish.")
        return 0, 0
    agent = user_agent(catalog)
    crates = [read_crate(root, catalog, target) for target in selected]
    states: dict[tuple[str, str], str] = {}
    pending: dict[str, Crate] = {}
    for crate in crates:
        states[crate.name, crate.version] = crates_io_state(crate.name, crate.version, agent)
        if states[crate.name, crate.version] == PUBLISHED:
            summarize(f"{crate.name}@{crate.version} is already on crates.io; skipped.")
        else:
            pending[crate.name] = crate
    check_dependencies(catalog, pending, states, agent)
    order = publication_order(pending)
    new = [name for name in order if states[name, pending[name].version] == NEW]
    updates = [name for name in order if states[name, pending[name].version] == UPDATE]
    if not order:
        summarize("To publish: nothing new.")
        return 0, 0
    if not execute:
        dry_run([pending[name] for name in order])
        for name in order:
            kind = "first release" if name in new else "new version"
            summarize(f"Packaged and built {name}@{pending[name].version} ({kind}); dry run, nothing was published.")
        summarize("To publish, in this order: " + ", ".join(f"{name}@{pending[name].version}" for name in order))
        return len(new), len(updates)
    # Check the tokens before publishing anything, so a missing one stops the run before it has
    # published only some of the crates.
    api_token, trusted_token = os.environ.get(API_TOKEN), os.environ.get(TRUSTED_TOKEN)
    if new and not api_token:
        raise ValueError(
            f"{', '.join(new)} not on crates.io yet. A first release is published with the API token in the "
            f"{API_TOKEN} secret of the {ENVIRONMENT} environment, which is not set."
        )
    if updates and not (trusted_token or api_token):
        raise ValueError(
            f"{', '.join(updates)} already on crates.io, but neither {TRUSTED_TOKEN} nor {API_TOKEN} is set. "
            f"Add a trusted publisher to each of them on crates.io ({trusted_publisher(catalog)}), or set the "
            f"{API_TOKEN} secret of the {ENVIRONMENT} environment."
        )
    published, untrusted = [], []
    for name in order:
        crate = pending[name]
        # An update tries the trusted publishing token first, then the API token.
        tokens = [api_token] if name in new else [token for token in (trusted_token, api_token) if token]
        state, used = publish_with(crate, tokens, agent)
        if state == PUBLISHED and used is None:
            summarize(f"{crate.name}@{crate.version} was published by another run meanwhile; skipped.")
            continue
        if used is None:
            raise ValueError(
                f"crates.io refused {crate.name}@{crate.version}."
                + (
                    f" Add a trusted publisher to it on crates.io ({trusted_publisher(catalog)}), or give "
                    f"{API_TOKEN} the publish-update scope."
                    if name in updates
                    # crates.io takes only a few new crates from one account in a short time.
                    else " If cargo said that too many new crates were published in a short time, run this "
                    "workflow again after the time it gives; it goes on with the crates that are not on crates.io "
                    "yet. See https://crates.io/docs/rate-limits."
                )
            )
        if name in updates and used == api_token:
            untrusted.append(name)
        published.append(f"{crate.name}@{crate.version}")
        summarize(f"Published {crate.name}@{crate.version}" + (" (first release)." if name in new else "."))
    summarize("Published to crates.io: " + (", ".join(published) if published else "nothing new."))
    firsts = [name for name in new if f"{name}@{pending[name].version}" in published]
    if firsts or untrusted:
        summarize(
            "Published with the API token: " + ", ".join(firsts + untrusted) + ". Add a trusted publisher to "
            f"each on crates.io (crate Settings, Trusted Publishing): {trusted_publisher(catalog)}, so that "
            "their next versions need no stored token."
        )
    return len(new), len(updates)


def trusted_publisher(catalog: dict) -> str:
    """The values to type into a crate's trusted publishing settings on crates.io."""
    return f"repository {repository(catalog)}, workflow {WORKFLOW}, environment {ENVIRONMENT}"


def publish_with(crate: Crate, tokens: list[str], agent: str) -> tuple[str | None, str | None]:
    """Publish with the first token crates.io accepts, and return (PUBLISHED, that token).

    Returns (PUBLISHED, None) when another run published the version meanwhile, because crates.io never
    takes a version twice, and (None, None) when crates.io refused every token."""
    for attempt, token in enumerate(tokens, start=1):
        try:
            upload(crate, token)
            return PUBLISHED, token
        except subprocess.CalledProcessError:
            if crates_io_state(crate.name, crate.version, agent) == PUBLISHED:
                return PUBLISHED, None
            if attempt < len(tokens):
                summarize(f"crates.io refused the first token for {crate.name}; trying the next one.")
    return None, None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--targets", default="")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="publish; without it the crates are only packaged and built",
    )
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        targets = select_targets(root / TOOLING / "packages.yaml", args.targets)
        everything = args.targets.strip() in ("", "all")
        new, updates = publish(root, targets, args.execute, everything)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, urllib.error.URLError) as error:
        parser.exit(1, f"crates.io publication failed: {error}\n")
    write_outputs(new=str(new), updates=str(updates))


if __name__ == "__main__":
    main()
