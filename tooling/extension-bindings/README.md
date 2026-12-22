# Extension binding tooling

The shared Go resolver and normalizer feed native Go and Python emitters. Native TypeScript,
Java, and Rust emitters live under `emitters/typescript/`, `emitters/java/`, and `emitters/rust/`.
The Go orchestrator exposes eight commands through Go's standard `flag` package.
GitHub Actions generates and commits Go and Python bindings to `main`, then a
separate manual workflow publishes verified Go module tags and release assets.
Registry publication of Python bindings remains later work.

## Automatic binding generation

`.github/workflows/binding-generate.yml` runs on relevant `main` changes to the
extension catalog, delivery configuration, schemas, generation tooling, and the
workflow or its helper. A push regenerates only the targets it affects
(`generation.py automatic`, compared with the commit before the push):

- a shared input (the normalizer, model schemas, orchestrator, toolchain lock,
  binding tools action, this workflow or `generation.py`) regenerates every target;
- an emitter or its `generate-<language>.py` script regenerates that language;
- a new or changed package entry in `packages.yaml` regenerates that package;
- a changed catalog extension regenerates every package whose root extension is
  that extension or depends on it, so a common-integrations change also
  regenerates env-configuration;
- a hand edit under `bindings/<package>/<language>/` regenerates that target.

Documentation beside an extension and publication scripts select nothing, and a
push that selects nothing skips generation. The run summary lists why each target
was selected. The repository variable `BINDING_GENERATION_TARGETS`, when set,
replaces the automatic choice with a fixed comma-separated list of
`package-key:language` targets, or `all`. Manual dispatch on `main` accepts the
same values; an empty `targets` input regenerates every target. A run needs one
exact version per language, so mixed catalog versions must be generated
separately. The workflow does not silently skip an unresolved selected target or
commit a partial failed generation.

The workflow checks out current `main` and uses `.github/actions/binding-tools`
to select the exact catalog Go compiler, install the checksummed Go profiler
release and core schema artifact, and build workspace `rc`. When a Python target
is selected, the action also builds an isolated tooling environment on the
catalog's exact Python interpreter from the fully pinned
`ci/python-tooling-requirements.txt` and installs the checksummed Python profiler
wheel release into it; the run fails if the runner's interpreter differs from the
catalog. The Python emitter tests run in that environment before generation,
except `test_packages.py`, which builds package archives and requires the
interpreter pinned in `toolchain.lock.yaml` (3.11.16, while `packages.yaml` selects
3.12.10 for generation). The shared Go
tooling tests remain independent of profiler binaries. It runs `rc bindings update`, which
generates and verifies candidates before synchronizing their source directories.
Only changes beneath the selected `bindings/<package-key>/<language>` directories
are staged and committed by `github-actions[bot]`. Unchanged output creates no commit.

Generation is split per language under `ci/`: `generate-go.py` and
`generate-python.py` each select their own targets from the shared list, read
their own tool environment, and run `rc bindings update` for their language
only. Language-neutral selection and commit-back live in `generation.py`, which
the workflow calls once to commit everything the language scripts verified. A
new language adds a `generate-<language>.py` that owns its environment
variables and tooling.

Runs are serialized. The commit helper checks that `main` still points to the
generation input commit and uses an ordinary fast-forward push. If another
commit wins the race, this run fails and must be rerun against current `main`;
it never rebases or forces generated output over newer inputs. Workflow summaries
record selected targets and the generated commit, and verification YAML is in
the step log. Temporary tools and intermediate archives stay outside the checkout.

The workflow uses the repository `GITHUB_TOKEN` with `contents: write` in its
generation job. Repository branch rules must permit that bot to push to `main`.
GitHub does not start another push workflow for a commit made with `GITHUB_TOKEN`,
so the generated commit does not recursively run this automation. See
[GitHub's workflow triggering documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).

This is development generation with actual workspace tool identities. It does
not create package tags, publish releases, or contact a registry. The pinned core
schema snapshot supplies version 0.2.0 while the default website URL is unavailable;
both it and the independently released Go and Python profiler artifacts are
checked before use. The helper runtime that selects targets and commits is
separate from the Python tooling environment used for generation. After a successful generation run,
the workflow explicitly dispatches the existing docs build using
`DOCS_REPO_DISPATCH_TOKEN`, including when no generated commit was needed.

## Go binding publication

Go bindings are public modules, installable without credentials or private-module
configuration. The package catalog separates the public Go module coordinate from its source
directory. Current generated modules are `runtimeconditions.io/x/rc/common`
(package `common`) and `runtimeconditions.io/x/rc/env` (package `env`). The other
catalog targets also have public coordinates, but get discovery pages only when
their generated source exists. This does not enable their generation by itself.

The site builder reads the same catalog and writes `/x/<provider>/<extension>/index.html`
with an early `go-import` meta tag containing the public module prefix, GitHub
repository URL, and source subdirectory. It also writes a `/x/` package index.
It rejects stale module/package names and duplicate discovery prefixes. Major
versions retain discovery at the base prefix and get a versioned page as well.
The subdirectory metadata requires Go 1.25 or later. The existing docs workflow
already runs this builder; no docs-repository source changes are needed.

First publication follows this order:

1. Merge these changes into `main` and let **Generate and commit Go bindings**
   finish. Generation and publication share one concurrency group. The generator
   records actual workspace-tool identities; production packages are not required
   to wait for a separate tooling release under the owner's standing override.
2. Wait for the existing docs deployment to publish the discovery pages. The
   notification workflow handles catalog/configuration changes; the generation
   workflow explicitly dispatches it after its bot commit, because `GITHUB_TOKEN`
   commits do not trigger other push workflows.
3. Dispatch **Publish Go bindings** (`binding-promote.yml`) on `main`, initially
   with `dry_run: true`. An empty target selection uses the generation target
   variable/default. Selecting a dependent package includes its native providers.
   Selecting `all` requires generated, valid source for every configured Go target.
4. After the dry run passes, dispatch it with `dry_run: false`.

Publication uses the same tools and pins as generation. A read-only build job
runs `rc bindings package` and `rc bindings plan-release`. It requires regenerated
source to match the committed trees, verifies those trees, and checks versions
against previous releases. A separate publication job downloads those exact
artifacts and preflights their digests, both archive inventories and bytes, the
live discovery metadata, current `main`, every module tag, and any existing
release asset before its first mutation. It does not rebuild packages.

New module tags are pushed atomically. For example, module version `v0.1.0` uses
`bindings/common-integrations/go/v0.1.0`. Each module tag has a GitHub Release with
its source archive, Go module archive, four YAML metadata assets, and `SHA256SUMS`.
Draft releases become public only after all assets are uploaded. The existing
release planner supports these module-tag releases and uses their source archives
for subsequent compatibility comparisons.

Published tags and assets are immutable. An existing tag is reusable when its
complete module tree is unchanged, even if an unrelated commit advanced `main`.
Different module bytes or asset bytes require a new version and stop publication.
Interrupted uploads can resume from identical existing tags/assets. A successful
publication fetches each module into fresh consumer caches through both direct
retrieval and the default public proxy configuration, with publishing tokens
removed and public checksum verification enabled, then compiles imports without
aliases. These consumers need no local `replace` directives.

For local checks:

```sh
python3 -m unittest discover -s tooling/common -p 'test_*.py'
python3 -m unittest discover -s tooling/extension-bindings/ci -p 'test_*.py'
(cd tooling/extension-bindings/emitters/typescript && npm ci --ignore-scripts && npm test)
(cd tooling/extension-bindings/emitters/java && gradle test)
python3 tooling/common/build_extensions_site.py --output /tmp/extension-site
python3 tooling/extension-bindings/ci/publish.py configure --targets env-configuration:go
```

## Publishing to every registry at once

**Publish bindings to every registry** (`binding-publish-all.yml`) releases the
selected packages to Go, PyPI, npm, Maven Central and crates.io from one dispatch on
`main`.
It takes package keys (or `all`), a checkbox per language, `dry_run`, and
`maven_auto_publish`.

It also runs by itself after **Generate and commit** succeeds on `main`: every
package and language, a real run, with `setup_done` and `maven_auto_publish`
on, because the pull request card asked maintainers to do any registry setup
before the merge. If another generation run is queued or running, it publishes
nothing and leaves the job to the run that finishes last, so many merges at once
lead to one publication. Preflight only sends each registry the versions it does
not have, so a run with nothing new ends after the lookups. Nobody has to press
anything: the `pypi`, `maven-central` and `crates-io` environments have no required
reviewers.
Only a new npm package still waits for approval on npmjs.com. To add a manual
gate later, set required reviewers on those environments in the repository
settings; the run then waits for one of them.

Go tags go on the commit that was packaged. Main may move on during the run, for
example with a docs change, as long as that commit stays on main and none of the
published modules changed since; otherwise the Go publish stops and asks for a
new run.

1. A preflight job looks each selected package up on its registry and writes a
   table to the run summary: already published (skipped), new version, or first
   release. A first release can need a one-time setup that the workflow cannot do:
   - **PyPI:** add a pending trusted publisher on PyPI (Account, Publishing) for
     the project name, workflow `binding-publish-pypi.yml` and environment
     `pypi`. The first upload then creates the project; no placeholder upload is
     needed. A pending publisher does not reserve the name, so publish soon after.
   - **npm:** a trusted publisher can only be added to a package that exists, so
     the first version is staged once with an npm token and approved on
     npmjs.com. Afterwards add `binding-publish-npm.yml` as the package's trusted
     publisher.
   - **crates.io:** nothing before the run. crates.io cannot trust a workflow for a
     crate that does not exist, so the first version is published with the
     `CRATES_IO_TOKEN` secret of the `crates-io` environment. After that release, add
     the trusted publisher that the plan and the run summary name (see
     [Publishing Rust crates](#publishing-rust-crates)). crates.io takes only a few
     new crates from one account in a short time
     ([rate limits](https://crates.io/docs/rate-limits)), so a run with many new
     crates can stop after some of them; a later run goes on with the rest.
   - **Maven Central and Go** need no setup for a new package.
   When an npm or PyPI package needs setup first, the summary starts with the
   same publishing setup card that pull requests get, with the values and
   commands to use, and a real run stops there before publishing anything. Do
   the steps, then run it again with `setup_done` ticked. The registries do not
   show a pending PyPI publisher, or an npm trusted publisher that is still
   Pending validation, so the workflow cannot see that the steps are done.
2. One job per language with something new starts that registry's own workflow
   (`binding-promote.yml`, `binding-publish-pypi.yml`, `binding-publish-npm.yml`,
   `binding-publish-maven.yml`, `binding-publish-crates.yml`) and waits for it.
   Because each registry is still published by its own workflow, trusted
   publishing keeps matching those files, and the `pypi`, `maven-central` and
   `crates-io` environments still apply (they ask for approval only if required
   reviewers are set on them). The per-registry workflows also stay usable on
   their own.

Before the merge, **Publishing setup card** (`publish-setup-card.yml`)
comments on every pull request that can change bindings with the npm, PyPI and
crates.io setup its packages need: a pending PyPI publisher for a new project, with
the values to type in; the approval of a staged npm release; or the `npm trust`
command for packages that have no trusted publisher yet. A new crate needs nothing
before the merge: the card says it is published with the `crates-io` environment
token and gives the trusted publisher to add after its first release. It also
lists a crate on crates.io whose latest version was not published by trusted
publishing from this repository, since it may have no trusted publisher yet;
crates.io does not show a crate's trusted publishers publicly. It reads public
registry data only, and later pushes update the same comment. A second
workflow, `publish-setup-card-comment.yml`, posts it, so pull requests from
forks get the comment too. The pull request side saves only data (package
names, versions and states). The comment workflow checks that data with
`ci/publish_setup_card.py` from main and writes the card itself, with the
repository, workflow files and environments from main. So a pull request can
change which packages the card lists, but not the repository, workflow or
environment it names.

The card ends with an **After the merge** table: for each package and registry
the merge regenerates, the newest version on the registry now, the version in
packages.yaml after the merge, and what happens: it publishes the new version,
it is a first release, or the version is older than the registry's newest and
needs a bump. Packages whose version is already published are folded into a
list below it. The comment also appears when the merge only publishes new
versions, so the table is seen.

Maven Central uploads are published by hand in the Portal unless
`maven_auto_publish` (or `auto_publish` on `binding-publish-maven.yml`) is set.
Then each upload is published once it passes validation, and the workflow waits
until Maven Central serves it before uploading a package that depends on it, so
`common-integrations` and `env-configuration` go out in one run.

## Java emitter quickstart

The Java emitter is a standalone program under `emitters/java/`. It needs JDK 21 and
Gradle 8.14.2, the version pinned in `toolchain.lock.yaml` and used by CI; install
both before you start (the build selects its JDK through a Gradle toolchain).

The committed `bindings/<package>/java` trees are generated like the TypeScript ones:
`ci/generate-java.py` normalizes the model with `rc bindings normalize`, runs the emitter,
adds the model and the root extension definition next to the manifest, and writes the file
manifests. The `Generate and commit` workflow runs it, and `ci/generate-java.py check`
compares a clean generation with the committed tree. A package carries its resources in the
`runtimeconditions` directory of its jar, with a file manifest that lists the digest of each:

```sh
gradle -p tooling/extension-bindings/emitters/java installDist
python tooling/extension-bindings/ci/generate-java.py update --targets common-integrations:java \
  --rc /tmp/rc --core-schema /tmp/core-schema.yaml
```

To run the emitter by hand, supply the three inputs the generation script otherwise supplies:

- the normalized binding model, which the shared normalizer writes. The committed
  conformance models under `model/conformance/expected/` are ready-made examples;
- a package target, which selects the Maven coordinates and the Java package. Start
  from `emitters/java/testdata/package-target.yaml`;
- `emitterSha256`, the SHA-256 of the emitter build, which is recorded in the
  generated binding manifest. For a local run any digest of your emitter build will
  do; the orchestrator will supply the pinned one.

```sh
cd tooling/extension-bindings/emitters/java
gradle installDist
EMITTER=build/install/runtimeconditions-binding-emitter-java/bin/runtimeconditions-binding-emitter-java
SHA=$(sha256sum build/install/runtimeconditions-binding-emitter-java/lib/runtimeconditions-binding-emitter-java-*.jar | cut -d' ' -f1)
MODEL=../../model/conformance/expected/01-owned-kind-interface/runtimeconditions.binding-model.yaml
{ cat testdata/package-target.yaml; echo "emitterSha256: $SHA"; } > /tmp/target.yaml

$EMITTER emit   --model $MODEL --package-config /tmp/target.yaml --output /tmp/java-package
$EMITTER verify --model $MODEL --package-config /tmp/target.yaml --input  /tmp/java-package
```

`emit` writes a Maven project (`pom.xml`, `src/main/java/...`, and the binding
manifest under `src/main/resources/runtimeconditions/`) into a new empty directory.
`verify` checks its API, `pom.xml`, and manifest against the same model and target
and prints the API surface as JSON. `api --input DIR` prints just that surface. A
dependency that provides another extension's declarations must be listed in the
target's `dependencies`, together with the owner of any imported declaration, even
when that owner is only a transitive dependency.

A consuming project adds the generated package as a Maven dependency and calls the
generated function with the generated field types:

```java
import io.runtimeconditions.bindings.conformance.ownedkindinterface.Bindings;
import io.runtimeconditions.bindings.conformance.ownedkindinterface.Http;
import io.runtimeconditions.bindings.conformance.ownedkindinterface.Region;

var declaration = Bindings.service(new Http("https://api.example.com"), new Region("eu-west-1"));
```

`publish.py build` takes `--rc`, `--core-schema`, and a new `--output` directory.
`publish.py promote --dry-run` validates those packaged artifacts against a clean
checkout and the live discovery pages. It takes `GH_TOKEN` or `GITHUB_TOKEN` for
GitHub API access. The Git remote supplies the tag-push credentials; the Actions
job uses its checkout credential with `contents: write`.

## Rust emitter quickstart

The Rust emitter is a standalone program under `emitters/rust/`, written in Rust. Its
rules (package target, crate layout, naming, and diagnostic codes) are in
[`emitters/rust/CONTRACT.md`](emitters/rust/CONTRACT.md). It needs
[rustup](https://rustup.rs): `rust-toolchain.toml` in that directory selects Rust 1.100.1,
the version pinned under `languages.rust` in `toolchain.lock.yaml`. The generated crates
support Rust 1.85 and later.

Rust bindings are generated and committed by CI like the other languages, for every package
with a `rust` entry in `packages.yaml`. Every package has one. A crate whose entry uses
`publicationMode: registry` and `registryId: crates-io` is published to crates.io (see
[Publishing Rust crates](#publishing-rust-crates)); the others are not published.
`ci/generate-rust.py` normalizes the model with `rc bindings normalize`, runs and
verifies the emitter, adds the model and the root extension definition beside the binding
manifest in `runtimeconditions/`, and writes two file manifests: one in
`runtimeconditions/` for the resources, which a consumer can check inside a packaged
`.crate`, and one at the crate root for the whole tree. The `Generate and commit` workflow
runs it, and `ci/generate-rust.py check` compares a clean generation with the committed
tree. `RC_RUST_EMITTER` points it at an emitter binary; by default it uses
`emitters/rust/target/release/runtimeconditions-binding-emitter-rust`. Build the emitter
from its own directory, so rustup picks Rust 1.100.1 from `rust-toolchain.toml`. For a
package with a `rust` entry:

```sh
(cd tooling/extension-bindings/emitters/rust && cargo build --release --locked)
python tooling/extension-bindings/ci/generate-rust.py update --targets common-integrations:rust \
  --rc /tmp/rc --core-schema /tmp/core-schema.yaml
```

A `rust` entry in `packages.yaml` looks like this (see `emitters/rust/CONTRACT.md`).
`publicationMode: registry` with `registryId: crates-io` writes `publish = ["crates-io"]`
into `Cargo.toml`. `publicationMode: github-tag` writes `publish = false`; no workflow
tags or publishes those crates:

```yaml
rust:
  coordinate: runtimeconditions-common-integrations
  name: runtimeconditions_common_integrations
  version: 0.1.0
  sourceDirectory: bindings/common-integrations/rust
  languageVersion: 1.100.1
  publicationMode: registry
  registryId: crates-io
```

To run the emitter by hand, supply the normalized binding model, a package target, and
`emitterSha256`. The target names the crate (`crateName`, the
catalog `coordinate`) and the library (`libName`, the catalog `name`). Start from
`emitters/rust/testdata/package-target.yaml`:

```sh
cd tooling/extension-bindings/emitters/rust
cargo build --release --locked
EMITTER=target/release/runtimeconditions-binding-emitter-rust
SHA=$(sha256sum $EMITTER | cut -d' ' -f1)
MODEL=../../model/conformance/expected/01-owned-kind-interface/runtimeconditions.binding-model.yaml
{ cat testdata/package-target.yaml; echo "emitterSha256: $SHA"; } > /tmp/target.yaml

$EMITTER emit   --model $MODEL --package-config /tmp/target.yaml --output /tmp/rust-crate
$EMITTER verify --model $MODEL --package-config /tmp/target.yaml --input  /tmp/rust-crate
$EMITTER api    --input /tmp/rust-crate
```

`emit` writes a crate (`Cargo.toml`, `src/lib.rs`, `src/bindings.rs`, the binding
manifest under `runtimeconditions/`, and a `README.md` when the extension has a
description) into a new empty directory. `verify` checks its files, `Cargo.toml`,
manifest, and API against the same model and target, and prints the API surface as
JSON. `api --input DIR` prints just that surface. As with the other emitters, every
direct dependency that provides another extension's declarations must be listed in
the target's `dependencies`.

A consuming crate adds the generated crate as a dependency and passes the generated
field types to the generated function:

```rust
use runtimeconditions_conformance_owned_kind_interface::{Http, Region, service};

let declaration = service(&[
    &Http { endpoint: "https://api.example.com".to_owned() },
    &Region { value: "eu-west-1".to_owned() },
]);
```

## Publishing Rust crates

**Publish Rust bindings** (`binding-publish-crates.yml`) publishes the committed crates
to crates.io. It runs on `main`, started by `binding-publish-all.yml` (by hand or after
**Generate and commit** succeeds) with only the crates crates.io does not have yet, or by
hand on its own. It takes `targets` and `dry_run`, which is on by default. `targets`
lists `package-key:rust` targets; empty or `all` takes every Rust entry with
`registryId: crates-io` and leaves out the others.

1. A check job reads each selected `Cargo.toml` and checks its name and version against
   `packages.yaml`. A target named on its own whose entry is not published to crates.io,
   or whose crate still says `publish = false`, is refused: switch its entry to
   `publicationMode: registry` and `registryId: crates-io`, and let **Generate and
   commit** regenerate it first. Versions already on crates.io are skipped. A crate that
   depends on another binding crate needs that crate on crates.io already, or selected
   in the same run.
2. The check job then runs `cargo publish --workspace --dry-run` on the remaining crates in
   one temporary workspace. cargo packages them in dependency order and builds each one
   against the packaged `.crate` of its dependencies, so `env-configuration` is checked
   against `common-integrations` before either is on crates.io.
3. A real run publishes in a second job, in the `crates-io` environment, one crate at a
   time with `cargo publish` in the checkout, dependencies first. cargo waits until a
   version is in the crates.io index before the next crate is published.

crates.io has no organisations, and trusted publishing works only for a crate that already
exists. So the first version of a new crate is published with an API token, and later
versions with trusted publishing, or with the API token when the crate has no trusted
publisher yet. One-time setup:

- Create the `crates-io` environment in the repository settings. Under deployment
  branches, allow only `main`. Add the secret `CRATES_IO_TOKEN`: a crates.io API token
  with the `publish-new` and `publish-update` scopes, limited to crates matching
  `runtimeconditions-*`, with an expiry date.
- After a crate's first release, add a trusted publisher in its crates.io settings
  (Trusted Publishing): repository `runtimeconditions/extensions`, workflow
  `binding-publish-crates.yml`, environment `crates-io`. Its next versions then use
  the short-lived token from `rust-lang/crates-io-auth-action`. Until it has one, its new
  versions are published with `CRATES_IO_TOKEN`, and the run summary names the trusted
  publisher to add.

Run it with `dry_run` first, then again with `dry_run` off. Locally, with the toolchain
from `packages.yaml`, `python tooling/extension-bindings/ci/publish-crates.py --targets
common-integrations:rust,env-configuration:rust` runs the same check; it never publishes
without `--execute`.

## `rc bindings`

Build from the repository root:

```sh
go -C tooling/extension-bindings/orchestrator build -o /tmp/rc ./cmd/rc
/tmp/rc bindings --help
```

Every command shares the same catalog, resolution, model, emission, verification,
and packaging pipeline. Target selection uses repeatable
`--target <package-key>:<language>` flags and defaults to all catalog targets.
Adding an extension requires delivery metadata in `packages.yaml`; vocabulary,
schema shapes, and dependency edges come from its definition. Production code
does not dispatch on extension identifiers or vocabulary values.

| Command | Operation and retained output |
| --- | --- |
| `resolve` | Validated semantic closure and dependency lock on stdout; requested `--closure-output` and `--dependency-lock-output` files only. |
| `normalize` | Normalized model on stdout; optional `--output` model and `--dependency-lock-output` files. |
| `generate` | Selected package trees beneath the required new or empty `--output` directory. |
| `verify` | Package structure, native tooling, and reproducibility checks against `--input`, or committed selected trees; YAML on stdout and an optional `--report` file. |
| `package` | Clean generation must match committed source; verifies and packages committed trees into the required `--output` directory. |
| `plan-release` | Automatically finds previous GitHub target assets and compares schemas, native AST APIs, behavior, dependencies, and language minimums; YAML on stdout and optional `--output`. |
| `check` | Clean generation, package verification, and exact comparison with committed selected trees; optional `--report`. |
| `update` | Clean generation and package verification, followed by synchronization of selected committed trees, including stale file removal. |

All commands accept `--packages`, `--toolchain-lock`, `--cache`, and `--work-dir`.
Configuration defaults to the nearest ancestor containing both configuration
files. An explicit configuration path determines the sibling default for the
other file. Supplied relative paths resolve against the current directory.
`--tooling-dir` locates the schema bundle and development tools when needed.

No persistent cache or work directory is created by default. Subprocess inputs,
native package consumers, and build artifacts use one temporary workspace that
is cleaned on return. Explicit `--work-dir` retains required intermediates;
explicit `--cache` enables verified content-addressed extension reuse. Output
paths must be new files or empty directories outside committed `bindings/`.
`update` is the sole command that synchronizes committed generated source.

Resolution accepts exact `--extension-root <id>`, development-only
`--extension-override <id>=<path>`, and optional `--catalog-root <directory>`.
The repository catalog is discovered by default. Development HTTPS resolution
records the fetched bytes in the dependency lock; released resolution requires
an existing `--dependency-lock`. HTTPS redirects and unsupported identifier
schemes fail resolution.

### Native tools and independent profilers

Development builds the normalizer and Go emitter from workspace source and uses
the workspace Python emitter. Their actual artifact or source snapshot digests
enter generated provenance. A released lock requires installed tools matching
its digests. Verification requires the catalog's exact Go compiler or Python
interpreter; use `--go` and `--python` to select them.

Install the profilers independently and provide their paths:

```sh
export RC_GO_PROFILER_BIN=/path/to/go-rc-profiler
export RC_BINDINGS_PYTHON=/path/to/tooling-venv/bin/python
export RC_PYTHON_PROFILER_BIN=/path/to/tooling-venv/bin/runtimeconditions-python-profiler
export RC_PYTHON_PROFILER_ARTIFACT=/path/to/runtimeconditions_profiler-version-py3-none-any.whl

/tmp/rc bindings generate --packages tooling/extension-bindings/packages.yaml \
  --target source-control:go --output /tmp/generated-bindings
/tmp/rc bindings verify --packages tooling/extension-bindings/packages.yaml \
  --target source-control:go --input /tmp/generated-bindings
```

The Python tooling environment needs the emitter's declared build and analysis
dependencies. The profiler wheel is checked against its independently installed
distribution, then installed with generated binding wheels into an isolated
native consumer. Go uses an isolated module proxy and module cache.
The generator never imports a profiler source repository, and conformance
declarations are compiled or parsed without executing application code.

The current development catalog uses Go 1.25.0 and Python 3.12.10. Go 1.25
matches the source analysis supported by the independently released Go profiler.
The existing
development toolchain lock remains a development input. Go publication uses
verified workspace tools and records their actual identities. A separately
released tooling lock is optional future work.

## Phase 5 verification scope

The generation mechanism is tested against the existing 13 synthetic cases for
schema shapes, naming, dependencies, unsupported input, and determinism. Native
API exercises are temporary test consumers. Network and previous-release
responses are mocked or served by test servers. These tests require no profiler
binary, profiler wheel, or profiler repository checkout.

Profiler-dependent integration suites and their fixture assembly tooling have
been removed from this repository. Cross-repository compatibility tests belong
in a separate integration repository. Generation still records profiler artifact
identity in release provenance; that requirement is separate from the test suites.

Delivered packages contain native source, package metadata, the four fixed YAML
resources, and the file manifest. They contain no generated conformance trees,
expected-profile files, or `_conformance.py`. New regressions belong in the
shared tooling tests.

`verify`, `check`, `package`, and `update` check the model, exact manifest-to-model
mappings, source and tool identities, dependency installation, native formatting,
compilation and static analysis, deterministic regeneration, archive inventory,
and file digests. YAML reports identify `scope: package-structure` and mark gates
7–11 `not-applicable`; they do not claim those checks ran for each package.

Real-extension package generation is an explicit use of these commands. The
automatic workflow currently commits the Go and Python common/env pairs. The
workflow uses the released, checksummed Python profiler wheel from GitHub; PyPI
publication is not required for generation. Publishing the generated Python
packages to a registry remains later work.

## Local verification

From `normalizer/`, run:

```text
go test -count=1 ./...
go vet ./...
```

The tests normalize every extension definition discovered under the repository
catalog, verify all resolver backends, compare the 12 committed conformance
cases with their exact expected models or diagnostics, and run the required
100-iteration determinism checks. The repository workflow runs the same suite
on Linux.

From `emitters/go/`, run:

```text
go test -count=1 ./...
go vet ./...
```

The Go suite emits every positive conformance model, validates the model and
binding manifest schemas, parses `go.mod`, runs `gofmt`, compiles and tests the
generated modules, runs `go vet`, checks conformance coverage, verifies
deterministic archives, and compares the exported source API with the API
derived from the normalized model through Go ASTs. It also verifies local
additive and transitive package composition through the generated exported
marker contracts.

From `orchestrator/`, run:

```text
go test -count=1 ./...
```

These tests cover project discovery, resolution, release planning, file manifests,
and workspace updates without installing either profiler.

## Model generation

`rc-binding-model` writes a semantic binding model and, when requested, a
separate dependency lock:

```text
go run ./cmd/rc-binding-model \
  --root <extension-id> \
  --extension-root <catalog-directory> \
  --semantic-schema ../model/runtimeconditions.extension-semantic.schema.yaml \
  --model-schema ../model/runtimeconditions.binding-model.schema.yaml \
  --core-profile-id <core-schema-id> \
  --core-profile-version <core-schema-version> \
  --core-profile-semantic-sha256 <64-lowercase-hex-digest> \
  --normalizer-sha256 <locked-normalizer-release-digest> \
  --output <new-model-path> \
  --dependency-lock-output <new-lock-path>
```

Output paths must not already exist. HTTPS retrieval requires a dependency lock
with an exact source digest and the URL derived from the requested identifier:
`https://<domain>/extensions/<provider>/<service>/<version>/runtimeconditions.extension.yaml`.
Providerless identities use provider `rc` for retrieval while retaining their
declared identity. HTTPS redirects are rejected; `file:` and `oci:` retrieval
are unsupported. A previously written lock is supplied with `--dependency-lock`.

The extension cache is content-addressed. Each extension entry must be named
`<lowercase-sha256>`, `<lowercase-sha256>.yaml`, or
`<lowercase-sha256>.yml`. The resolver hashes the exact bytes and rejects an
entry whose digest differs from its filename before the entry can be resolved.

The model intentionally excludes source-byte digests, source backends, and
source locators. Those values remain in the dependency lock and do not affect
model bytes or the model digest.

## Go package generation

`rc-go-bindings` consumes only a normalized model and one Go package target:

```text
go run ./cmd/rc-go-bindings \
  --model <runtimeconditions.binding-model.yaml> \
  --package-config <go-package-target.yaml> \
  --output <new-or-empty-directory>
```

Phase 2 keeps its conformance-only package targets under
`emitters/go/testdata/package-targets/`. They are temporary test configuration,
not the production package catalog; Phase 5 introduces the permanent catalog
and generated package locations. The generated `runtimeconditions.bindings.yaml`
uses the structural v1alpha2 schema in `model/`.

## Phase 5 configuration contracts

Step 1 is complete for Go and Python. The normalizer and Go emitter build
directly from this checkout without overlays. Fresh fixtures for all fourteen
package roots in each language have passed independent installed-profiler
verification. The command pipeline above supplies production assembly.

The shared schemas in `model/` define the inputs for the production generation
mechanism:

- `runtimeconditions.package-catalog.schema.yaml` describes arbitrary extension
  roots and language delivery targets: native coordinates and names, package
  versions, exact compiler or interpreter versions, source directories, and
  publication settings. Extension vocabulary, shapes, and dependency edges
  come from extension definitions and the normalized model.
- `runtimeconditions.toolchain-lock.schema.yaml` accepts development workspace
  tools and requires versions and artifact SHA-256 values for the normalizer,
  orchestrator, emitters, and independent profilers in a released lock. It also
  pins the native language build tools. The existing `phase3-development` lock
  remains valid; it is not a released toolchain lock.
- `runtimeconditions.file-manifest.schema.yaml` defines a complete mapping of
  generated relative POSIX file paths to SHA-256 values, excluding the manifest
  itself. Producers sort paths by UTF-8 bytes. Consumers check exact inventory
  and file bytes.

These are generic contracts. The orchestrator checks relationships
that JSON Schema cannot compare: a target directory against its containing
package/language keys, selected language coverage in the lock, and actual tool
and generated-file digests. The catalog contains delivery metadata; the model
contains extension meaning.

Both native emitters require `emitterSha256` in the package target when emitting
package resources. The caller supplies the lowercase SHA-256 of the emitter
artifact it executes. Released generation uses the exact artifact from the
toolchain lock; development can use an actual workspace tool. Loading a target
for source planning does not require this field. Missing or malformed values
fail before a package output tree is written.

The binding manifest records the digest in its existing string field:

```yaml
generated:
  nonEditable: true
  emitter: <emitter-name>@sha256:<64-lowercase-hex-digest>
  version: <emitter-version>
```

The API version remains `runtimeconditions.io/bindings/v1alpha2`, with the same
field structure. The producer schema requires the checksummed identity. Each
profiler remains an independent installed consumer; these configuration schemas
are owned by the generation tooling and require no profiler repository changes.
