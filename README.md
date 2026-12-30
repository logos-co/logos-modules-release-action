# logos-modules-release-action

Versioned, reusable GitHub Actions for publishing Logos modules.

A consumer repo (e.g. `logos-co/logos-modules-v2` or any third-party fork)
holds the module submodules and calls these workflows. The mechanism itself
is version-pinned (`@v1`, `@v2`, ...) so consumers upgrade on their own
cadence.

## What this gives you

For each module in your repo, the `release.yml` workflow:

1. Reads `metadata.json` to pick up `name` and `version`.
2. Builds the module's `.lgx` on a per-variant matrix (Linux + macOS by
   default; Windows opt-in — see [Variants](#variants)).
3. Merges the per-variant artifacts into a single multi-variant `.lgx`
   (via `lgx merge`).
4. `lgx verify` — fails the run if the package is invalid.
5. **Optional signing** (see [Signing](#signing) below).
6. `lgx manifest --json` and `lgx signature` to extract the embedded
   manifest and signature, then build a sidecar JSON capturing
   `releasedAt`, `publisherRef`, `sha256`, `rootHash`, the full
   manifest, and (when signed) the embedded `manifest.sig`.
7. Publishes a per-module GitHub release tagged `<module>-v<version>`
   with the `.lgx` and the sidecar attached.
8. Dispatches `rebuild-index`, which:
   - Walks every release in the repo.
   - Reads each sidecar.
   - Aggregates them into a single `index.json`.
   - Uploads it to the rolling `index` release tag.

Clients (the `lgpd` CLI, the Logos `package_downloader` module) fetch
`logos-repo.json` from the repo root and `index.json` from the rolling
`index` release — that's the entire catalog contract.

## Consumer workflow

```yaml
# .github/workflows/release-chat.yml in your repo
on: { workflow_dispatch: {} }
jobs:
  release:
    uses: logos-co/logos-modules-release-action/.github/workflows/release.yml@v1
    with:
      module_path: submodules/logos-chat-module
      signing_mode: inline                   # or "external" / "none"
    secrets:
      signing_key: ${{ secrets.LOGOS_SIGNING_KEY }}
```

Repeat per module. Bumping the submodule pointer (and thereby its
`metadata.json` `version`) is what triggers a new release.

### Variants

| Variant | Default runner | Flake attribute |
| ------- | -------------- | --------------- |
| `darwin-arm64` | `macos-latest` | `.#lgx-portable` |
| `linux-amd64` | `ubuntu-latest` | `.#lgx-portable` |
| `linux-arm64` | `ubuntu-24.04-arm` | `.#lgx-portable` |
| `windows-x86_64` | `ubuntu-latest` | `.#packages.x86_64-windows.lgx-portable` |

The first three are the default. Windows is opt-in because it is a mingw
**cross** build rather than a native one — the derivation's build platform
is `x86_64-linux`, so an ordinary Linux runner produces the PE, and only a
module whose flake exposes `packages.x86_64-windows` has anything to build:

```yaml
    with:
      module_path: submodules/logos-chat-module
      variants: "darwin-arm64,linux-amd64,linux-arm64,windows-x86_64"
```

These spellings are a contract, not a convention: `lgpm` computes the
running platform's variant string itself (`windows-x86_64`, not
`windows-amd64`) and has no alias fallback, so a mismatch reads to users as
"Not Available" rather than as an error.

`variants` is an upper bound, not an exact list. Before the build matrix
runs, the `setup` job evaluates the module's flake (`nix eval`) and keeps
only the requested variants whose system actually exposes an
`lgx-portable` output; the rest are skipped, not attempted. So you can
list `windows-x86_64` for every module and only the ones that opt in will
build it — requesting a variant a module doesn't define no longer costs a
red leg or a partial release. (A module that exposes _none_ of the
requested variants fails `setup` loudly rather than publishing nothing.)

The matrix is still `fail-fast: false` as a safety net: a variant that is
exposed can nonetheless fail to _build_, and the release step merges
whatever succeeded and ships a partial release rather than dropping the
whole module. Which variants made it is recorded in the sidecar as
`builtVariants` / `missingVariants` (the latter being exposed-but-failed
variants, not ones the module never offered).

### Strict releases with protected inline signing

Set `require_all_variants: true` to reject a requested variant missing at setup, a failed or
cancelled build leg, or a missing/mismatched per-variant artifact before signing or publishing.
The default remains false for existing consumers. In strict mode, signing must preserve the complete
merged manifest. With `expected_signer_did`, a missing or different signer also refuses publication.
On the already-published skip path, the sidecar must describe the complete requested set and expected
signer; callers requiring independent verification of an existing release should also verify its LGX.

For a catalog with a dedicated release key, use `publish_environment` to select a GitHub environment
on the **release** job, not the build runners. Restrict its deployment branch, configure required
approval where available, and store the dedicated JWK as the environment secret `signing_key`.
Declare the secret by name in the caller even if it has no repository-level value.

```yaml
with:
  module_path: submodules/logos-chat-module
  variants: "darwin-arm64,linux-amd64"
  require_all_variants: true
  publish_environment: release
  expected_signer_did: did:jwk:<public-did>
  signing_mode: inline
secrets:
  signing_key: ${{ secrets.signing_key }}
```

Each job builds once, verifies both variants, signs within the approved release job and publishes.
Use a dedicated package-signing key, not a wallet or GitHub login key. Do not pass keys as workflow inputs.

### Runners

Every job runs on a GitHub-hosted runner unless you say otherwise:

| Input | Applies to | Value |
| ----- | ---------- | ----- |
| `build_runners` | the build legs | JSON object: variant → label, or array of labels |
| `runner` | every other job (setup, release, index, unpublish) | a label, or a JSON array of labels |

```yaml
    with:
      build_runners: >-
        {"linux-amd64": ["self-hosted", "Linux", "X64"],
        "darwin-arm64": ["self-hosted", "macOS", "ARM64"]}
```

A variant missing from `build_runners` keeps its runner from the table
above. The exception is `windows-x86_64`, which uses the `linux-amd64`
entry when it has none of its own, because it is a Linux job. Unknown
variant keys fail the run.

`rebuild-index.yml` and `unpublish.yml` take `runner` as well. A
self-hosted build runner needs `git` and `bash`; Nix is installed only
where it is missing. A self-hosted `runner` also needs `jq`, `gh` and
`python3`, plus `docker` if you use `signing_command_image`.

### Nix cache

Nix comes from
[`logos-co/setup-nix-cache-action`](https://github.com/logos-co/setup-nix-cache-action),
so every job reads the Logos Attic caches (`cache.nix.logos.co`). They are
public, so this needs no credentials and works in any fork. The build legs
of `release.yml` and the rebuild job of `rebuild-index.yml` also push what
they build when the caller provides a token:

| Ref | Cache | Token |
| --- | ----- | ----- |
| `main` / `master` | `public` | `ATTIC_TOKEN_PUBLIC` |
| any other | `ci` | `ATTIC_TOKEN_CI` |

Logos keeps `ATTIC_TOKEN_PUBLIC` in each repo's `public-cache`
environment. A caller can't pass an environment secret's value, so name the
environment with `cache_environment`. These jobs then enter it on
`main`/`master`. Still pass `ATTIC_TOKEN_PUBLIC`, even though it is empty
where you call from: a called job only gets an environment secret whose
name its caller passed.

```yaml
    with:
      cache_environment: public-cache
    secrets:
      ATTIC_TOKEN_CI: ${{ secrets.ATTIC_TOKEN_CI }}
      ATTIC_TOKEN_PUBLIC: ${{ secrets.ATTIC_TOKEN_PUBLIC }}
```

Without the tokens the cache is only read, which is the right setup for
everyone outside Logos. Leave `cache_environment` blank there: GitHub creates
any environment a job names that doesn't exist yet.

### Per-commit versions (`version_template`)

`version_template` rewrites the module's version in `metadata.json`
before it is built, giving a catalog that publishes every commit a
distinct version per build:

```yaml
with:
  version_template: "{version}-{commits}.g{short_sha}"   # 0.2.1-130.g3770771
```

Placeholders: `{version}`, `{commits}` (commits reachable from the
module's HEAD), `{sha}`, `{short_sha}`. The rewrite happens in the
module's checkout in both the setup and build jobs, so the manifest
cross-check still holds; nothing is committed.

Unique versions make the default `<name>-v<version>` tag unique too, so
`skip_if_published` becomes "skip unless this commit is new".

Keep the result strict SemVer — `lgx` sorts an unparseable version below
every parseable one. Note the dot before `{commits}`: as its own numeric
identifier it compares numerically, while `git describe`'s
`0.2.1-10-gabc` is one alphanumeric identifier that sorts *below*
`0.2.1-2-gabc`. And a pre-release ranks under its release, so don't mix
a plain `0.2.1` into the same catalog.

### Building a ref other than the submodule pointer

`module_ref` builds the module at a branch, tag or commit sha in the
module's own repository, instead of the commit its submodule pointer
names:

```yaml
with:
  module_path: submodules/logos-chat-module
  module_ref: my-feature-branch
```

The ref is fetched and checked out detached inside the submodule after
it is materialised, and before `version_template` is applied — so the
version reflects the ref that was built. The caller's pointer is not
moved and nothing is committed, which also means two runs of the same
branch can produce different packages as it moves.

### Idempotent releases (skip if already published)

`release.yml` skips the (expensive) Nix build when a release tagged
`<module>-v<version>` already exists **and** carries both a `.lgx` and
a `sidecar.json` asset — i.e. that version is, or will be on the next
index rebuild, in the catalog. Re-running a workflow for an unchanged
submodule is therefore a fast no-op, and the umbrella "release all"
only rebuilds modules whose version actually moved.

- The release (not `index.json`) is the source of truth — the index is
  derived from releases and eventually consistent, so release-existence
  is the correct, race-free gate.
- A release missing either asset is treated as **not** published, so a
  half-finished prior run self-heals on the next trigger.
- On the skip path the action still nudges `rebuild-index`, so
  "already published" promptly implies "in the index".
- Force a rebuild/republish of the same version with
  `skip_if_published: false`.

### Build-only checks (`publish: false`)

`publish: false` turns a release run into a CI build check. Every
exposed variant is built exactly as for a release (same flake-exposed
variant filter, same runners, same Nix-cache push), then merged and
verified — and the merged, **unsigned** `<module>-<version>.lgx` is
uploaded as a workflow artifact, downloadable from the run's summary
page. Signing, the storage-node upload, the sidecar, the GitHub release,
the tag and the index nudge are all skipped: nothing is published.

Pair it with `skip_if_published: false` so a check always builds, even
for a version that already exists:

```yaml
# PR build check for one module — no release
jobs:
  build:
    uses: logos-co/logos-modules-release-action/.github/workflows/release.yml@v1
    with:
      module_path:       submodules/my-module
      publish:           false
      skip_if_published: false
      build_runners:     '{"linux-amd64": ["self-hosted", "Linux", "X64"]}'
    secrets:
      ATTIC_TOKEN_CI: ${{ secrets.ATTIC_TOKEN_CI }}
```

A caller that fans this out over the submodules a PR changed gets a
per-platform "does it still build?" gate without touching releases —
see `logos-modules-release`'s `pr-build.yml`.

### Unpublishing (remove a module or a version)

```yaml
# .github/workflows/unpublish.yml in your repo
on: { workflow_dispatch: { inputs: {
  module:  { required: true, type: string },
  version: { type: string, default: "" },     # blank = ALL versions
  delete_tags: { type: boolean, default: true },
  dry_run: { type: boolean, default: false } } } }
permissions: { contents: write }
jobs:
  unpublish:
    uses: logos-co/logos-modules-release-action/.github/workflows/unpublish.yml@v1
    with:
      module:      ${{ inputs.module }}
      version:     ${{ inputs.version }}
      delete_tags: ${{ inputs.delete_tags }}
      dry_run:     ${{ inputs.dry_run }}
```

Deletes the matching GitHub release(s) (every `<module>-v*` when
`version` is blank, otherwise just `<module>-v<version>`), optionally
their git tags, then rebuilds `index.json` so clients stop offering the
removed package(s). The rolling `index` release is hard-guarded against
deletion. **`dry_run: true` lists what would be removed and stops** —
run that first; deletion is irreversible.

You also need a one-shot workflow that wires up rebuild-index for
automatic triggering, plus a top-level `logos-repo.json` at the repo
root:

```yaml
# .github/workflows/rebuild-index.yml
on:
  workflow_dispatch:
    inputs:
      full_rebuild:
        type: boolean
        default: false
  repository_dispatch:
    types: [rebuild-index]
  schedule:
    - cron: '17 */6 * * *'
jobs:
  rebuild:
    uses: logos-co/logos-modules-release-action/.github/workflows/rebuild-index.yml@v1
    with:
      full_rebuild: ${{ inputs.full_rebuild == true }}
      cache_environment: public-cache
    secrets:                                     # optional
      ATTIC_TOKEN_CI: ${{ secrets.ATTIC_TOKEN_CI }}
      ATTIC_TOKEN_PUBLIC: ${{ secrets.ATTIC_TOKEN_PUBLIC }}
      storage_nodes:    ${{ secrets.STORAGE_NODES }}
      storage_name_key: ${{ secrets.STORAGE_NAME_KEY }}
```

By default `rebuild-index.yml` downloads the published `index` release and
reuses every package whose URL and `sha256` digest are unchanged, so normal
runs only download and verify newly published releases. Scheduled runs (every
6 hours) and runs with `full_rebuild: true` skip reuse and perform a full
rescan.

With both secrets, each run also uploads `index.json` to the Logos
Storage nodes and publishes its CID under the name `catalog`:

- `storage_nodes` has the same format as in `release.yml`.
- `storage_name_key` is the CI's private key for the name. Create it once
  with `openssl rand -hex 32`.
- A name record expires 8 hours after it is signed, so each run signs a
  new one.
- The run log shows the `nameKey`. It doesn't change as long as the key
  stays the same.

## Signing

Three mutually exclusive `signing_mode` values:

| Mode       | What runs                            | Where the key lives                                   |
| ---------- | ------------------------------------ | ----------------------------------------------------- |
| `none`     | nothing                              | n/a (unsigned release)                                |
| `inline`   | `lgx sign` inside the workflow       | GitHub Actions `signing_key` secret (JWK string)      |
| `external` | a user-supplied command (`signing_command`) | Anywhere — Jenkins, HSM, hardware token, ... |

For `signing_mode: external`, the workflow runs `signing_command` with
two env vars set:

- `LGX_PATH` — absolute path to the unsigned `.lgx` produced by the build.
- `LGX_SIGNED_OUT` — destination path; if your command writes the signed
  package here, the workflow picks it up. If you modify `LGX_PATH`
  in-place instead, that's fine too.

Optional `signing_command_image` runs the command inside a Docker image,
useful when the signing toolchain isn't on the default runner.

## `logos-repo.json` in your repo

The client identifies your repository by the URL of a `logos-repo.json`
file. Put one at the root of your default branch (or wherever you prefer
— the URL is opaque to the client). Schema:

```json
{
  "schemaVersion": 1,
  "name": "my-logos-modules",
  "displayName": "My Modules",
  "description": "...",
  "homepage": "https://example.com/modules",
  "indexUrl": "https://github.com/<owner>/<repo>/releases/download/index/index.json",
  "trustedSigners": [
    { "did": "did:jwk:...", "name": "..." }
  ]
}
```

## Versioning

This repo follows the standard "moving-major-tag" pattern:

- `@v1` — moving tag pointing at the latest 1.x release.
- `@v1.2.3` — exact pin (recommended for production).
- `main` — bleeding edge; not for consumers.

Bumping `v2` means a breaking change to the workflow's inputs or output
schema. Stay on `@v1` until you've migrated.

## License

MIT.
