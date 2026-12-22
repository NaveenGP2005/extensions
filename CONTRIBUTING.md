# Contributing

## Layout

`catalog/` holds the extensions, `tooling/` holds the automation that checks and
turns them into language bindings, and `bindings/` holds the generated
packages. The [README](README.md) describes each part, and
[`EXTENSION_RELEASES.md`](EXTENSION_RELEASES.md) describes how extension
identifiers stay immutable.

`bindings/` is written by `binding-generate.yml`, which commits to `main` as
`chore(bindings): regenerate ...`. Never edit or commit files there by hand; change
the emitter, the catalog entry, or the extension instead.

## Running the checks

CI runs `tests.yml` and the emitter jobs in `extension-binding-normalizer.yml`.
To run the same checks locally, use Python 3.12 with the pinned tooling and Go
as pinned in each `go.mod`:

```sh
pip install --no-deps -r tooling/extension-bindings/ci/python-tooling-requirements.txt
python -m unittest discover -s tooling/common -p 'test_*.py'
python -m unittest discover -s tooling/extension-bindings/ci -p 'test_*.py'
PYTHONPATH=tooling/extension-bindings/emitters/python/src python -m pytest -q \
  tooling/extension-bindings/emitters/python/tests \
  --ignore=tooling/extension-bindings/emitters/python/tests/test_packages.py
go -C tooling/extension-bindings/orchestrator test ./...
go -C tooling/extension-bindings/normalizer test ./...
go -C tooling/extension-bindings/emitters/go test ./...
npm --prefix tooling/extension-bindings/emitters/typescript test
```

The Rust emitter needs [rustup](https://rustup.rs). Run its checks from its own
directory, so rustup reads `rust-toolchain.toml` there and uses Rust 1.100.1.
The tests also build the generated crates with Rust 1.85.0, the oldest release
they support:

```sh
cd tooling/extension-bindings/emitters/rust
rustup toolchain install 1.85.0 --profile minimal
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
RC_RUST_MSRV_TOOLCHAIN=1.85.0 cargo test --locked
```

`binding-generate.yml` generates and commits Rust bindings like the other
languages for every package with a `rust` entry in `packages.yaml`. Every package
has one. Crates whose entry uses `registryId: crates-io` are published to crates.io
by `binding-publish-all.yml` with the other registries, or on their own with
`binding-publish-crates.yml`; see `tooling/extension-bindings/README.md`.

## Pull requests

- Keep one change per pull request, with a short title written as an imperative
  sentence, such as `Add a Java binding emitter`.
- Use the description template: what changed and why, how you tested it, and what
  is not covered. Say plainly when something was not run.
- Mention any change to a published identifier, schema, or generated file layout,
  since consumers depend on them.

## Adding an extension

1. Add `catalog/<namespace>/<name>/` with its release under `releases/<version>/`.
   A published identifier is immutable, so a new semantic definition gets a new
   version.
2. Keep every `kind` in the extension's namespace; `enforce-kind-namespacing.yml`
   rejects the rest.
3. Add the extension to the table in the README and, to generate bindings, to
   `tooling/extension-bindings/packages.yaml`.

The extension PR checklist runs when a pull request opens or is updated with
changes under `catalog/`. It checks only the affected
`catalog/<namespace>/<name>/` folders, including changes to their documentation
or examples. Fully deleted extension folders are skipped.

Each condition field and interface field declaration, and every property in
their JSON Schemas, must have a string `description` of at least five characters
after trimming whitespace. Nested properties are checked through arrays,
compositions and local schema definitions. The newest definition and any
definitions changed by the PR are checked, for both release directories and
legacy top-level definitions. Unchanged historical definitions are preserved.

Each extension folder must also contain a `README.md` with at least two Markdown
code blocks, in usage/output pairs. The total number of blocks must be
even. Authors and reviewers should verify that each usage example matches its
resulting profile; the checklist only checks the block count.

To run the same checklist against a PR branch locally:

```sh
python tooling/common/check_extension_pr.py --base <target-branch> --head HEAD
```

The comparison uses the merge base, so changes made only on the target branch
are excluded. Commit the candidate changes on your local branch before running
this comparison; uncommitted changes are not included in the changed-file list.

## Adding a binding emitter

An emitter lives in `tooling/extension-bindings/emitters/<language>/` and should
bring:

- a `CONTRACT.md` with the package target, generated layout, naming rules, and
  diagnostic codes, plus a `package-target.schema.yaml`;
- `emit`, `verify`, and `api` commands, where `verify` re-renders and compares;
- tests that run the models in `model/conformance/expected` and the committed
  first-party models, check byte-identical output, compile or load the generated
  package, and cover negative inputs with exact diagnostics;
- a verify job in `extension-binding-normalizer.yml` and an entry under
  `languages` in `toolchain.lock.yaml`;
- manifest and release schema support for the new language, and a catalog entry
  in `packages.yaml` once the language is generated in CI.

## Attributed authors

We will only accept commits that are attributed as authored by real humans.
The reason for this is that we can only accept code from those who can be 
responsible and accountable for their work. While it may be tempting, or
default behavior in some environments, to credit a coding agent as a co-
author, an agent has no capacity for accountability, and therefore cannot be
accepted as a commit author.
