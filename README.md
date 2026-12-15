# composite

Shared CI building blocks of the Bulkynaden libraries (`blkndn/composite`):

| File | Kind | Used by |
|---|---|---|
| `.github/workflows/library-release.yml` | reusable workflow | each library's release caller (`package.yml`) |
| `.github/workflows/library-release-built-once.yml` | reusable workflow | the release caller of a multi-module library that moves to building once |
| `.github/workflows/bump-library.yml` | reusable workflow | each library consumer's `bump-library.yml` |
| `.github/workflows/dependabot-auto-merge.yml` | reusable workflow | this repository's `auto-merge.yml` |
| `ci-result/` | composite action | the last job of this repository's `ci.yml` |
| `lint-workflows/` | composite action | this repository's `ci.yml` |
| `setup-java-gradle/` | composite action | a library's or an application's Gradle jobs |
| `owner-branch/` | composite action | the job of a workflow that a ruleset requires, which judges a code owner's own pull requests |
| `check-migrations/` | composite action | the pull-request check of a repository with Flyway migrations |
| `publish-maven-repository/` | composite action | the publishing jobs of `library-release-built-once.yml` |

## Referencing a reusable workflow

Pin the caller to the full commit SHA of a composite release tag, never to a branch or a moving tag, so that every change to how libraries are released is reviewed in the library that adopts it:

```sh
gh api repos/blkndn/composite/git/ref/tags/v1.0.10 --jq .object.sha
```

The `uses:` line then reads `blkndn/composite/.github/workflows/library-release.yml@<that SHA>`, followed by one space, `#`, one space and the tag (`v1.0.10`): the only comment the workspace allows in YAML, which Dependabot keeps up to date. Dependabot's `github-actions` ecosystem proposes new composite pins; they are not auto-merged, because they change how libraries are published.

## `library-release.yml`

Releases a library from its change fragments (ADR-0017), or, with `artifacts`, the modules of a multi-module repository together with one version (see "Several artifacts"). It runs on every push to the library's `main`:

1. **`prepare`** checks out the tip of `main` and decides:
   - no fragment in `.changes/unreleased` with a releasable kind (`Breaking`, `Added`, `Deprecated`, `Fixed`, `Security`, `Dependencies`): nothing is published, and the run summary says `Nothing to publish: N commits since vX.Y.Z` (or `since the seed vX.Y.Z (no release tag yet)` before the first tagged release). `Internal` fragments alone never release, but they stay in the notes of the next release;
   - a fragment with an unknown kind, or a library without a seed version in `.changes`, fails the run;
   - otherwise `changie next auto` gives the version. The job batches the fragments (`changie batch`, `changie merge`), fails if the registry already holds that version of `artifact`, or of any artifact in `artifacts`, naming each one (a wrong seed), builds and tests with `-PreleaseVersion=X.Y.Z`, commits `Release vX.Y.Z` (`CHANGELOG.md` and `.changes/`), tags `vX.Y.Z` and pushes both atomically. A failed build pushes nothing. The run summary states the version and the notes.
2. **`publish`** checks out the tag, then checks the registry for the version's POM (`<artifact>-<version>.pom`) and Gradle module metadata (`<artifact>-<version>.module`), the two files every library publishes whatever its jar is called (spring-common and spring-events publish `<artifact>-<version>-plain.jar`); with `artifacts`, it checks each artifact of the list. With both files of every artifact present it does nothing; an artifact with only one of them fails the job, named, before anything is published, and the message asks to delete the half-uploaded version (see recovery). Otherwise it runs `./gradlew publishToMavenLocal` with the read token, so that every dependency resolution of the publication (the jars, the POM's `versionMapping` and the module metadata) happens with a token that can read the other packages, whatever the publication is called. With `artifacts`, it then checks that the build wrote every listed artifact at that version (see "Several artifacts"). Then it publishes with `GITHUB_TOKEN`: `./gradlew publish -PreleaseVersion=X.Y.Z` without `artifacts`; with `artifacts`, `./gradlew :<artifact>:publish … -PreleaseVersion=X.Y.Z` for the artifacts the registry does not hold yet, in the order of the list, so that a release that stopped part-way through the modules publishes only the rest.
3. **`github-release`** creates the GitHub Release with the batch's notes, unless it exists.
4. **`sync-branches`** merges the release commit into `dev` and `integration` through the merges API.
5. **`notify-consumers`** sends `repository_dispatch` (`library-released`) to each consumer with the App token. The payload carries `group`, `artifact`, `version` (without `v`) and `repository` (the library's repository name).

Pushes and merges made with `GITHUB_TOKEN` start no workflows, so the release commit does not trigger another release. One release runs at a time per repository (concurrency group `library-release-<owner>/<repo>`, never cancelled); a caller must not declare the same group. GitHub keeps only the newest pending run of a group and cancels any older pending one, so start a `resume-tag` or dry run only when no release of that library is running or queued.

### Inputs

| Input | Type | Default | Meaning |
|---|---|---|---|
| `group` | string | required | Maven group id, `es.bulkynaden` or a subgroup |
| `artifact` | string | required | Maven artifact id |
| `artifacts` | string | `''` | newline-separated Gradle project names released together, each also its artifact id under `group`; must include `artifact`. Empty: the single-artifact release (see "Several artifacts") |
| `consumers` | string | `''` | comma- or newline-separated repositories of the same owner to notify |
| `sync-branches` | string | `dev integration` | space-separated branches that receive the release commit |
| `resume-tag` | string | `''` | existing release tag to complete instead of batching (see recovery) |
| `dry-run` | boolean | `false` | show the next version and its notes without releasing |
| `java-version` | string | `25` | JDK version of the build |
| `java-distribution` | string | `corretto` | JDK distribution of the build |
| `changie-version` | string | `v1.26.0` | changie release to install |
| `app-client-id` | string | `''` | client ID of the release GitHub App; required when `consumers` is set |

### Secrets

Pass each one explicitly; never `secrets: inherit`.

| Secret | Meaning |
|---|---|
| `packages-read-token` | token that reads the other Bulkynaden packages while building; `GITHUB_TOKEN` when absent |
| `app-private-key` | private key of the release GitHub App; used only to mint a token for the consumers, with `contents: write` |

The job that reads `app-private-key`, `notify-consumers`, names the environment `release` of the calling repository, without a deployment record. The key is a secret of that environment, `RELEASE_APP_PRIVATE_KEY`, and the caller still passes it by name: a secret that the caller does not pass is empty in a reusable workflow, also when the job names the environment that holds it. The environment's branch rule (`main`) decides which runs receive the key.

Output: `version`, the released version, empty when nothing was released (also in a dry run).

### What the library needs

- `.changie.yaml` with the kinds of ADR-0017 (`Breaking` major; `Added`, `Deprecated` minor; `Fixed`, `Security`, `Dependencies` patch; `Internal` none), `.changes/header.tpl.md` and `.changes/unreleased/.gitkeep`. The releasable kinds are also listed in the workflow's "Decide the release" step: a kind added to or removed from a library's `.changie.yaml` must change there too, in the same task.
- A seed `.changes/v<latest published>.md`, so that changie continues from the published version.
- changie's layout as the workflows read it: `changesDir: .changes`, `unreleasedDir: unreleased`, fragments ending in `.yaml`, `versionExt: md` (so a release's notes are `.changes/vX.Y.Z.md`) and `changelogPath: CHANGELOG.md`.
- `build.gradle` takes its version from `-PreleaseVersion` (`0.0.0-SNAPSHOT` otherwise) and publishes with the `GITHUB_TOKEN` environment variable to the GitHub Packages registry of the repository that runs the release (`https://maven.pkg.github.com/<owner>/<this repository>`), with Gradle module metadata enabled (the default; do not disable `GenerateModuleMetadata`), because the registry checks look for `<artifact>-<version>.pom` and `.module` there. With `artifacts`, every listed project does so, under its project name, and `publishToMavenLocal` writes to the default local Maven repository (`~/.m2/repository`: no `maven.repo.local` and no `<localRepository>`), where `publish` checks each listed artifact before uploading.
- The organisation variable `RELEASE_APP_CLIENT_ID`, an environment `release` in the library's repository that allows the branch `main` and holds the secret `RELEASE_APP_PRIVATE_KEY`, and the App installed on every consumer with Contents and Pull requests write.

### Caller

spring-common's `.github/workflows/package.yml`:

```yaml
name: Release

on:
  push:
    branches:
      - main
  workflow_dispatch:
    inputs:
      resume-tag:
        description: Existing release tag to complete, such as v2.0.0
        required: false
        type: string
        default: ''
      dry-run:
        description: Show the next version and its notes without releasing
        required: false
        type: boolean
        default: false

permissions: {}

jobs:
  release:
    uses: blkndn/composite/.github/workflows/library-release.yml@<full SHA of the composite tag>
    permissions:
      contents: write
      packages: write
    with:
      group: es.bulkynaden.spring
      artifact: common
      consumers: spring.events,educontrol
      resume-tag: ${{ inputs.resume-tag || '' }}
      dry-run: ${{ inputs.dry-run == true }}
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

- common: `group: es.bulkynaden`, `artifact: common`, `consumers: spring.common,educontrol`, no `packages-read-token`.
- spring-events: `group: es.bulkynaden.spring`, `artifact: events`, `consumers: educontrol`, with `packages-read-token`.

### Several artifacts

A repository that publishes several Gradle projects with one version lists them in `artifacts`, one per line; each project name is also its artifact id under `group`. They share the release: one version, one tag, one GitHub Release and one changelog.

- `artifact` must be one of them, anywhere in the list. It stays the coordinate that the dispatch announces to the consumers (in `blkndn/libraries`, the BOM); the other artifacts are not announced.
- The names are projects directly under the root project (`:<name>`): a nested project path cannot be listed.
- `prepare` checks every name as it checks `artifact` (a lower-case artifact id, listed once) and fails when the registry already holds the version of any of them, naming each.
- `publish` checks each artifact and publishes only the missing ones, with `./gradlew :<artifact>:publish`, in the order of the list. A project that is not listed is not published.
- Before any upload, `publish` checks that `publishToMavenLocal` wrote `<name>-<version>.pom` and `.module` under `group` in the runner's default local Maven repository for every listed name, and fails naming each one that is missing. That catches a name that is not exactly a project's (Gradle resolves an abbreviation such as `bulkynaden-com` or `b-c` to `bulkynaden-common` and would publish that project instead), a module whose group or artifact id is not `group` and its project name, and a module that ignores `-PreleaseVersion`. The tag is already pushed by then: correct the list through the normal flow and complete the release with `resume-tag`; a module that publishes other coordinates is fixed through the normal flow and released with the next version.
- List the BOM last: Gradle runs the publish tasks in the order of the command line (unless the build runs projects in parallel), so a release that stops part-way does not leave in the registry a BOM whose members are not published yet.
- `resume-tag` takes the list from the caller's workflow at the ref it is dispatched from, not from the tag: resuming an older tag needs the list that tag had.
- Empty, the default, is the single-artifact release: the registry checks cover `artifact`, and `./gradlew publish` publishes the build.

`blkndn/libraries` calls it with the `on:` and `permissions:` of the caller above:

```yaml
jobs:
  release:
    uses: blkndn/composite/.github/workflows/library-release.yml@<full SHA of the composite tag>
    permissions:
      contents: write
      packages: write
    with:
      group: es.bulkynaden
      artifact: bulkynaden-bom
      artifacts: |
        bulkynaden-common
        bulkynaden-spring-common
        bulkynaden-spring-events
        bulkynaden-bom
      consumers: educontrol
      resume-tag: ${{ inputs.resume-tag || '' }}
      dry-run: ${{ inputs.dry-run == true }}
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

It passes no `packages-read-token`, because its build resolves no Bulkynaden package from GitHub Packages. A caller pinned to a composite tag older than the one that added `artifacts` fails when it passes the input.

### Dry run

Run the caller by hand (**Actions → Release → Run workflow**) with `dry-run` ticked. The run summary shows the version the next release would get and its batched notes, and whether the registry already holds that version (of each artifact, with `artifacts`). Nothing is built, committed, tagged, pushed, published, released, merged or sent: every job after `prepare` is skipped. `dry-run` together with `resume-tag` is an error.

A dry run reads `main`, so it shows what is already promoted. To preview what promoting `integration` would release, run on an up-to-date checkout of the library's `integration`:

```sh
changie next auto
changie batch "$(changie next auto)" --dry-run
```

### Recovery

- **The build or the tests fail in `prepare`:** nothing was pushed. Fix it through the normal flow; the next push to `main` releases.
- **A job after `prepare` fails** (`publish`, `github-release`, `sync-branches`, `notify-consumers`): use **Re-run failed jobs**. GitHub keeps `prepare`'s outputs, and every later job is idempotent: `publish` skips what the registry already holds (with `artifacts`, artifact by artifact, so that it publishes only the missing modules), the GitHub Release is not created twice, a merge with nothing to merge does nothing, and a repeated dispatch finds the bump already open.
- **The run was re-run with "Re-run all jobs", or the re-run window has passed:** `prepare` finds no fragments and does nothing. Run the caller by hand with `resume-tag: vX.Y.Z`. It checks that the value looks like `vX.Y.Z`, that the tag exists and is on `main`, and that its commit is named `Release vX.Y.Z`, and then runs the same idempotent jobs for that tag.
- **A half-uploaded package version:** `publish` fails with "only partly published" when the registry holds the POM or the module metadata (`.module`) but not both, because GitHub Packages rejects a second upload of a version (HTTP 409). The message names the artifact; with `artifacts`, it names every half-uploaded artifact and publishes nothing until each one is deleted. Delete that version in the package's settings (**Packages → the package → Manage versions**), then re-run the failed jobs or use `resume-tag`.
- **A re-run fails with HTTP 409 although the registry holds neither the POM nor the module metadata of an artifact:** an earlier upload of that artifact stopped after its jars. Delete that package version, then re-run the failed jobs or use `resume-tag`.
- **`sync-branches` reports a conflict:** a released fragment or `CHANGELOG.md` was edited on `dev` or `integration`. Merge `origin/main` into a `chore/sync-release-vX.Y.Z` task branch from that branch and close it like any task.
- **The seed guard fails** (the registry already holds the computed version of an artifact): the seed in `.changes` is behind the registry. Correct the seed through the normal flow.

## `library-release-built-once.yml`

Releases the modules of a multi-module library with one version, from its change fragments (ADR-0017), building once: the files that the build job staged are the bytes that the publishing job uploads. No job that runs the repository's code (its build, its tests, its dependencies, its scripts) holds a credential that can write, and the jobs that tag, publish, propose the changelog and notify run none of it. The release pushes no commit to `main` and merges into no other branch: the tag marks the commit that was built, and the changelog, with the change fragments it consumed, is proposed as a pull request. `library-release.yml` stays as it is, in use by the callers that pin it until they move.

| Job | Permissions of `GITHUB_TOKEN` | Environment | Runs the repository's code | What it does |
|---|---|---|---|---|
| `prepare` | `contents: read`, `packages: read`, `pull-requests: read` | none | yes | decides the version, asks the refusal script, builds, tests and stages once |
| `verify` | `packages: read` | none | no | checks that the staged files arrived unchanged and shows what would be uploaded |
| `tag` | `contents: write` | none | no | tags the commit that was built |
| `publish` | `packages: write` | none | no | checks the staged files again and uploads them |
| `github-release` | `contents: write` | none | no | creates the GitHub Release |
| `changelog` | none | `release` | no (changie only) | proposes the changelog with the App's token |
| `notify-consumers` | none | `release` | no | sends `library-released` to the consumers with the App's token |

Every job runs on `ubuntu-24.04`. No job but `prepare` and `changelog` checks out the repository.

1. **`prepare`** checks the inputs; a release that is not a dry run runs only on `refs/heads/main` (a dry run runs on any branch) and needs `app-client-id`. It checks out the commit of the run (`github.sha`) with its history and tags and without a stored credential, and then:
   - **writes the change fragments of Dependabot's merges**: for every merge commit on the first-parent history since the latest release tag (`vX.Y.Z`, reachable from the commit) whose merged branch tip was authored by `dependabot[bot]` and whose merge added no file under `.changes/unreleased/`, one fragment `.changes/unreleased/Dependencies-dependabot-<merge SHA>.yaml` with kind `Dependencies` and the body `all: <subject of Dependabot's commit>`. They are kept as the artifact `generated-fragments` when there is at least one. Before the first release tag, none is written;
   - **decides** as `library-release.yml` does (the seed check, the fragments must parse, `Nothing to publish: N commits since vX.Y.Z` when no fragment has a releasable kind), with the version from `changie next auto`, or, in a rehearsal, from `changie next patch` (see "Dry run and rehearsal");
   - **gathers the facts and runs the refusal script** (below); a refusal fails the job with the script's reasons in the run summary;
   - **writes the notes** with `changie batch vX.Y.Z --dry-run`, shows them in the run summary and keeps them as the artifact `release-notes`;
   - **builds once**: sets up the JDK and Gradle with `setup-java-gradle`, runs `./gradlew build <staging-task> -PreleaseVersion=X.Y.Z` with `GITHUB_TOKEN` (read-only) in the environment, fails if the build changed or deleted a tracked file, checks that `<staging-directory>/<group path>/<artifact>/<version>/` holds `<artifact>-<version>.pom` and `.module` for every listed artifact, writes the sorted `sha256sum` list of every file under the staging directory next to it (`<staging-directory>.sha256`) and keeps both as the artifact `staged-repository`. The SHA-256 of that list is the job's output `digest`.
2. **`verify`** runs whenever a version was built (a release, a dry run or a rehearsal). It downloads `staged-repository`, recomputes the list and fails when its SHA-256 differs from `digest`, then runs `publish-maven-repository` with `dry-run: true`. The run summary states the version, the commit, the digest, that the artifacts arrived unchanged, and the table of what would be uploaded; a dry run or a rehearsal ends with `Nothing was tagged, published, proposed or sent.`
3. **`tag`** creates the annotated tag `vX.Y.Z` on the commit that was built, through the API (a tag object, then the ref). A tag that already points at that commit is accepted; one that points elsewhere fails the job.
4. **`publish`** downloads `staged-repository`, checks the digest again and runs `publish-maven-repository` with `dry-run: false`: the artifacts in the order of `artifacts`, a file the registry already holds with the same content skipped, a file it holds with another content failing the job, nothing written over.
5. **`github-release`** creates the GitHub Release of the tag with the notes of `release-notes`, unless it exists.
6. **`changelog`** mints a token of the release GitHub App for the calling repository only, with `contents: write` and `pull-requests: write`, checks out the commit that was built with it, puts back `generated-fragments`, runs `changie batch vX.Y.Z` and `changie merge`, commits `.changes` and `CHANGELOG.md` as `Changelog of vX.Y.Z` on the branch `release/vX.Y.Z-changelog`, pushes it and opens a pull request into `main` with that title and the notes as its body. It does nothing when a pull request of that branch exists (open or closed), and opens the pull request without committing when the branch exists. The workflow's own token is not used because it cannot open pull requests in this organisation and a push made with it starts no workflow, so the pull request's checks would not run.
7. **`notify-consumers`** sends `library-released` to each consumer with the App's token, as `library-release.yml` does. The payload's `artifact` is the last artifact of `artifacts` (the BOM, when it is listed last).

One release runs at a time per repository, in the same concurrency group as `library-release.yml` (`library-release-<owner>/<repo>`, never cancelled), so a release by either workflow excludes the other; a caller must not declare the same group. GitHub keeps only the newest pending run of a group and cancels any older pending one.

### Inputs

| Input | Type | Default | Meaning |
|---|---|---|---|
| `group` | string | required | Maven group id, `es.bulkynaden` or a subgroup |
| `artifacts` | string | required | newline-separated Gradle project names, each also its artifact id under `group`, uploaded in this order; list a BOM last |
| `consumers` | string | `''` | comma- or newline-separated repositories of the same owner to notify |
| `dry-run` | boolean | `false` | build and show what would be uploaded, without tagging, publishing, proposing or notifying |
| `rehearse` | string | `''` | `patch`, only with `dry-run`: rehearse a patch release when no fragment is pending |
| `refusals` | string | required | path, in the calling repository, of the refusal script |
| `staging-task` | string | `publishAllPublicationsToStagingRepository` | Gradle task that writes every listed artifact to `staging-directory` |
| `staging-directory` | string | `build/staging-repository` | directory, relative to the repository root, that `staging-task` fills |
| `java-version` | string | `25` | JDK version of the build |
| `java-distribution` | string | `corretto` | JDK distribution of the build |
| `changie-version` | string | `v1.26.0` | changie release to install |
| `app-client-id` | string | `''` | client ID of the release GitHub App; required for a release that is not a dry run |

| Secret | Meaning |
|---|---|
| `app-private-key` | private key of the release GitHub App; needed for a release that is not a dry run. Only `changelog` and `notify-consumers` read it, both in the environment `release` |

Pass it explicitly, never `secrets: inherit`; it is the secret `RELEASE_APP_PRIVATE_KEY` of the environment `release`, as for `library-release.yml`.

Output: `version`, the released version, empty when nothing was released (also in a dry run or a rehearsal).

### The refusal script

`prepare` runs `python3 <refusals>` from the root of the checked-out repository, before the build, without the workflow's token in its environment, and with one JSON object on standard input:

```json
{
  "ref": "refs/heads/main",
  "dry_run": false,
  "tag": "v1.2.3",
  "tag_exists": false,
  "open_changelog_pull_requests": [],
  "published": []
}
```

- `ref`: the ref of the run; `dry_run`: whether it is a dry run (also in a rehearsal); `tag`: the version to release, with `v`;
- `tag_exists`: whether the repository already has that tag;
- `open_changelog_pull_requests`: the numbers of the open pull requests whose head branch matches `release/*-changelog`, a changelog that is not merged yet;
- `published`: the artifacts of `artifacts` whose POM the registry already holds at that version.

The script prints its reasons and exits `0` to let the release go on, or any other code to refuse it; whatever it prints goes to the log, and to the run summary when it refuses. It does not run when there is nothing to publish. It belongs to the calling repository, which decides what each fact means for it; this workflow only gathers them.

### What the library needs

- changie as `library-release.yml` needs it (see its "What the library needs").
- A build that takes its version from `-PreleaseVersion` and a Gradle task (`staging-task`) that writes every listed project, under its project name and with its Gradle module metadata, into `staging-directory` as a Maven repository layout, as `maven-publish` writes to a `file:` repository: nothing else may be in that directory (`publish-maven-repository` refuses a stray file). The build must not change a tracked file.
- An environment `release` that allows the branch `main` and holds `RELEASE_APP_PRIVATE_KEY`, the organisation variable `RELEASE_APP_CLIENT_ID`, and the App installed on the library itself (Contents and Pull requests write, for the changelog) and on every consumer.
- Rules of the repository that let the workflow's token create the tag `vX.Y.Z` and the App push `release/*-changelog` branches and open pull requests into `main`.

The caller grants the job the union of the jobs' permissions:

```yaml
jobs:
  release:
    uses: blkndn/composite/.github/workflows/library-release-built-once.yml@<full SHA of the composite tag>
    permissions:
      contents: write
      packages: write
      pull-requests: read
    with:
      group: es.bulkynaden
      artifacts: |
        core
        bom
      refusals: .github/release-refusals.py
      consumers: <consumer repository>
      dry-run: ${{ inputs.dry-run == true }}
      rehearse: ${{ inputs.rehearse || '' }}
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

### Dry run and rehearsal

A dry run (`dry-run: true`) runs on any branch. It decides the version, asks the refusal script, builds, tests and stages exactly as a release does, and `verify` shows what would be uploaded; `tag`, `publish`, `github-release`, `changelog` and `notify-consumers` are skipped. With no releasable fragment pending, a dry run ends with `Nothing to publish`, unless `rehearse: patch` is set: then the version is `changie next patch`, the summary says that the run rehearses a patch release with no fragment pending, and the notes say so when changie has nothing to batch. `rehearse` without `dry-run` is an error.

### Recovery

- **`prepare` fails** (a refusal, the build, the tests, the staged repository): nothing was tagged, published or proposed. Fix it through the normal flow.
- **A job after `prepare` fails:** use **Re-run failed jobs**. GitHub keeps `prepare`'s outputs, and the re-run jobs reuse the stored artifacts, so the same bytes are checked and uploaded: the tag is accepted when it already points at the commit, `publish` skips every file the registry already holds with the same content, the GitHub Release is not created twice, `changelog` finds its branch or pull request, and a repeated dispatch finds the bump already open. The artifacts are kept 14 days: after that, a re-run fails at the download, and the release cannot be completed by this workflow. There is no `resume-tag` input.
- **"Re-run all jobs"** decides and builds again: the refusal script then sees the tag that may already exist and the changelog pull request that may already be open, and a new build may differ in bytes, so that `publish` fails on the first file the registry holds with another content, writing nothing over. Use "Re-run failed jobs" instead.

## `bump-library.yml`

Runs in a library consumer when it receives `library-released`. It:

1. **validates the payload** before using or printing it: `group` must be `es.bulkynaden` or a subgroup, `artifact` a lower-case artifact id, `version` exactly `X.Y.Z`, `repository` a repository name, and `group:artifact` one of the caller's `accepted` coordinates. Anything else fails the run;
2. does nothing, with a notice, if an open pull request already bumps the same library to a higher version (a late dispatch or a `resume-tag` of an older release); stops if a pull request for the bump branch already exists; and opens one if the branch exists without it, recomputing the previous version (and so the major-upgrade advice) from the commit the branch started from, or saying in the body that it is unknown;
3. creates the branch from `base-branch` and replaces every quoted literal `'<group>:<artifact>:<version>'` in the tracked `*.gradle` and `*.gradle.kts` files. The match starts at the opening quote, so `es.bulkynaden:common` never touches `es.bulkynaden.spring:common` and vice versa. No declaration fails the run; a declared version newer than the release (a downgrade) or equal to it ends the run with nothing to do;
4. in a library (`library: true`), adds a `Dependencies` change fragment;
5. commits as the App, pushes and opens the pull request into `base-branch`. On a major jump the body asks to adapt the code and, in a library, to change the fragment's kind to `Breaking` if the dependency is part of the repository's API;
6. closes every open pull request of an older bump of the same library, with a comment that names the new one. Their branches are kept.

| Coordinate | Branch |
|---|---|
| `es.bulkynaden:common` | `chore/bump-common-<version>` |
| `es.bulkynaden.spring:common` | `chore/bump-spring-common-<version>` |
| `es.bulkynaden.spring:events` | `chore/bump-spring-events-<version>` |

`repository_dispatch` only starts workflows on the consumer's default branch (`main`). Until the consumer's caller has reached `main`, a dispatch is accepted and nothing runs; the fallback is the manual consumer upgrade.

### Inputs and secrets

| Input | Type | Default | Meaning |
|---|---|---|---|
| `group` | string | required | from the payload |
| `artifact` | string | required | from the payload |
| `version` | string | required | from the payload |
| `source-repository` | string | `''` | from the payload; links the release notes |
| `accepted` | string | required | newline-separated `group:artifact` coordinates this repository upgrades |
| `library` | boolean | `false` | whether this repository is a library and needs a fragment |
| `base-branch` | string | `integration` | branch the bump starts from and the pull request targets |
| `app-client-id` | string | required | client ID of the release GitHub App |

| Secret | Meaning |
|---|---|
| `app-private-key` | private key of the release GitHub App; used only to mint a token for this repository with `contents: write` and `pull-requests: write` |

The job names the environment `release` of the calling repository, without a deployment record: the key is the secret `RELEASE_APP_PRIVATE_KEY` of that environment, which allows the branch `main` (a `repository_dispatch` runs there), and the caller still passes it by name.

### Caller

Educontrol's `.github/workflows/bump-library.yml`:

```yaml
name: Bump library

on:
  repository_dispatch:
    types:
      - library-released

permissions: {}

jobs:
  bump:
    uses: blkndn/composite/.github/workflows/bump-library.yml@<full SHA of the composite tag>
    with:
      group: ${{ github.event.client_payload.group }}
      artifact: ${{ github.event.client_payload.artifact }}
      version: ${{ github.event.client_payload.version }}
      source-repository: ${{ github.event.client_payload.repository }}
      accepted: |
        es.bulkynaden:common
        es.bulkynaden.spring:common
        es.bulkynaden.spring:events
      app-client-id: ${{ vars.RELEASE_APP_CLIENT_ID }}
    secrets:
      app-private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}
```

- spring-common: `accepted: es.bulkynaden:common` and `library: true`.
- spring-events: `accepted: es.bulkynaden.spring:common` and `library: true`.

## `ci-result`

The last job of a CI workflow, the one a repository requires before a merge, judges the jobs before it: it fails when one of them failed or was cancelled, and a job that did not run (skipped by its `if:`) counts as passed. The job runs always and needs every job it judges; a job that it does not need is not judged.

```yaml
  ci:
    if: always()
    needs:
      - lint
      - build
    runs-on: ubuntu-latest
    steps:
      - uses: blkndn/composite/ci-result@<full SHA of the composite tag>
        with:
          needs: ${{ toJSON(needs) }}
```

Input: `needs` (**required**), the `needs` context of the calling job as JSON. An input that is not that JSON, or that names no job, fails the job.

## `lint-workflows`

Lints every workflow of the checked-out repository with actionlint 1.7.12 (its Docker image, pinned by digest, which bundles shellcheck). It takes no input and needs the repository checked out. Dependabot does not see that digest: update it by hand (`docker buildx imagetools inspect rhysd/actionlint:<version>` gives the index digest).

```yaml
      - uses: actions/checkout@<full SHA of the action's tag>
        with:
          persist-credentials: false
      - uses: blkndn/composite/lint-workflows@<full SHA of the composite tag>
```

## `setup-java-gradle`

One JDK and Gradle setup with one cache configuration: `actions/setup-java` followed by `gradle/actions/setup-gradle` with the basic cache provider. It does nothing else, and needs the repository checked out only if the caller's later steps do.

| Input | Default | |
|---|---|---|
| `java-version` | `'25'` | the JDK version |
| `java-distribution` | `corretto` | the JDK distribution |

```yaml
      - uses: blkndn/composite/setup-java-gradle@<full SHA of the composite tag>
```

Dependabot watches the folder of this action, because it pins the two third-party actions.

## `owner-branch`

Refuses a pull request that changes a file with an owner in `.github/CODEOWNERS` when that file's owner opened it, unless it comes from a branch of the repository under the owner prefix whose creation and update the rules reserve (see "This repository's CI" for how the check judges, what it reads and what it cannot read). It is the script of this repository's `owner-branch` job, held as an action.

Input: `owner-prefix` (default `owner/`), the prefix of the reserved branches.

The calling job must:

- check out the commit under test, the merge of the pull request into its base, with `fetch-depth: 2` (`persist-credentials: false`);
- grant `contents: read` and `pull-requests: read`.

```yaml
  owner-branch:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    steps:
      - uses: actions/checkout@<full SHA of the action's tag>
        with:
          persist-credentials: false
          fetch-depth: 2
      - uses: blkndn/composite/owner-branch@<full SHA of the composite tag>
```

The job runs on `pull_request` and `merge_group`. The action takes the token, the event, the pull request and the queue's data from the `github` context.

## `check-migrations`

Judges the Flyway schema migrations that a change adds or edits, by comparing a base snapshot with a head snapshot of one or more migration folders. Versioned files (`V<version>__<description>.sql`) are judged; repeatable files (`R__<description>.sql`) and anything else in the folders are ignored. A version is digits separated by dots or underscores, compared as a tuple of integers (trailing zeros do not count: `1.0` is `1`).

| Input | Default | |
|---|---|---|
| `directories` | required | the migration folders, relative to the repository root, one per line |
| `versions` | required | `sequential` or `timestamp` |
| `base` | | the commit of the base snapshot (git mode) |
| `base-directory`, `head-directory` | | two trees that each contain the folders (directory mode, for rehearsals) |
| `markers` | `.contracting-migrations` | the markers file, relative to the head |
| `classify-only` | `false` | report the classes and never fail |

Output `report`: the JSON of the table, a list of objects with `path`, `version`, `class`, `reasons` and `marker`.

The calling job must check out the code; in git mode the base commit must be in the clone (`fetch-depth: 0`, or a fetch of the base) and, for the markers' releases, so must the tags. The snapshot of the head is the working tree.

```yaml
      - uses: actions/checkout@<full SHA of the action's tag>
        with:
          persist-credentials: false
          fetch-depth: 0
      - uses: blkndn/composite/check-migrations@<full SHA of the composite tag>
        with:
          directories: src/main/resources/db/migration
          versions: sequential
          base: ${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}
```

`fetch-depth: 0` makes the base commit available on a pull request and on an entry of the merge queue; the `base` expression takes the pull request's base on one and the queue's base on the other, so the job works in a workflow that runs on both events.

### Folders

Each `directories` entry is normalised (`./db/migration/` is `db/migration`) and must be relative and without `..`, otherwise the check exits 2. A folder is read recursively, as Flyway reads its locations; versions and duplicates are judged per entry across its subfolders. A folder that exists in neither snapshot fails (a typo must not pass), exit 2 even with `classify-only`; one that exists only at the head, the first migration of a repository, is fine. A repository therefore adds the check together with its first migration, or commits the folder with a placeholder file first.

### Not detected

The check reads statements, not their effect. It does not see:

- SQL run through `EXECUTE` or `format(…)` inside a `DO` block or a function;
- `MERGE`;
- new constraints that restrict existing rows (`CHECK`, `PRIMARY KEY`, a unique index).

Known false alarms, which a marker passes: an identity column added `NOT NULL`, a view dropped and recreated, `ALTER INDEX … RENAME`.

### Rules

Every violation is reported with a `::error::` line naming the file and the rule, and a line in the job summary; the script evaluates everything and then exits 1.

| Rule | A violation when |
|---|---|
| `applied-migration-changed` | a versioned migration of the base is missing at the head or its bytes differ (a rename shows as missing) |
| `duplicate-version` | two versioned migrations of a folder have one version at the head |
| `version-not-above-base` | `sequential`: a new migration's version is not greater than the highest version of the base in its folder |
| `version-not-a-timestamp` | `timestamp`: a new migration's version is not exactly 14 digits forming a valid `yyyyMMddHHmmss` (it may sort below the base's versions) |
| `blocks-a-delete` | a new migration creates a table, or adds a column or constraint (`ALTER TABLE … ADD`) to any table, with `REFERENCES` another table that it does not create and neither `ON DELETE CASCADE` nor `ON DELETE SET NULL`; a reference to the table being created or altered is never one, and a line for the migration in the markers file lets it through, as it does a contracting migration |
| `contracting-without-marker` | a new contracting migration has no line in the markers file (a marker is only required for a new migration: one that is not new, or is additive, is never judged against it) |
| `stale-marker` | a markers line names a file that does not exist at the head; a line for an existing file is accepted whatever its class |
| `invalid-marker` | a markers line is not `<path> <release>` with a release like `v1.2.3` or `v2026.12.14.2` |
| `unknown-release` | in git mode, a marker's release is not an existing tag |

A new migration is *contracting* when one of its statements drops a table, column, schema, view, type or sequence; renames anything (`ALTER ... RENAME ...`); changes a column's type; sets `NOT NULL` on a column; adds a `NOT NULL` column without a `DEFAULT`; rewrites data (`UPDATE`, `DELETE FROM`, `TRUNCATE`); drops a function, procedure, policy or trigger, unless the same migration creates an object of the same kind and name (and, for a policy or trigger, table) in a later statement, which is a replacement (`create or replace function` never contracts); drops a domain or an extension; moves an object with `ALTER … SET SCHEMA`; drops a type's attribute; or drops anything with `CASCADE`, even when the object is recreated, because it removes dependants that the migration does not name. Otherwise it is *additive*. A statement on a table that the same migration creates (`CREATE TABLE IF NOT EXISTS` does not count: the table may already exist), including a policy or trigger of such a table, is additive. SQL is read case-insensitively; comments and single-quoted literals trigger nothing; the bodies of dollar-quoted strings are read as SQL, because a `DO` block or a function executes them.

### Markers file

One line per contracting migration, or per migration that a `blocks-a-delete` reference should not stop (the line is how a deliberate reference passes): `<path of the migration relative to the repository root> <release>`, for example `src/main/resources/db/migration/V7__drop_legacy.sql v1.2.3`. A release is `v` followed by three or four numbers separated by dots (`v1.2.3`, `v2026.12.14.2`); two, five or non-numeric parts are refused. The release is the one in which the code stopped using what the migration removes, or after which the migration may be applied; in git mode it must be an existing tag, in directory mode only its format is checked. Blank lines are ignored; nothing else is allowed in the file.

### Classifying a repository

`--classify-only` reports the classes and exits 0 whatever it finds (violations become warnings). With Git's empty tree as the base it classifies every migration of a repository:

```sh
python3 check-migrations/check_migrations.py --directory <folder> --versions sequential --base 4b825dc642cb6eb9a060e54bf8d69288fbee4904 --classify-only
```

### Tests

Standard library only, Python 3.9 and later:

```sh
python3 -m unittest discover -s check-migrations/tests -t check-migrations
```

The cases are the folders of `check-migrations/tests/fixtures/` (a `base` and a `head` tree each), the classifier's statements, and a run on a temporary Git repository with a tag. CI runs them in the job `scripts`.

## `publish-maven-repository`

Uploads a Maven repository that is already built and staged on disk, as Gradle's `maven-publish` writes it to a `file:` repository, to a Maven registry. It builds nothing and runs nothing of the repository it publishes: the bytes on disk are the bytes it sends.

```yaml
      - uses: blkndn/composite/publish-maven-repository@<full SHA of the composite tag>
        with:
          directory: staged/staging-repository
          group: org.example
          version: 1.2.3
          artifacts: |
            core
            bom
```

1. **It refuses a stray file before sending anything.** For each artifact, the version folder `<group path>/<artifact>/<version>/` must exist and hold files, and the artifact-level `maven-metadata.xml` must exist. Any other file under `directory` (another version, an artifact that is not listed, a subfolder, a checksum file without its file) fails the run, naming each one.
2. **It reads every file from the registry before the first upload.** Present with the same content: skipped, "already there" (a checksum file is compared by its value, whatever its case or trailing text). Present with another content: the run fails and nothing is sent; no file of a version is ever written over. Absent (HTTP 404): uploaded with `PUT`. Any other answer fails the run; a 5xx answer or a connection error (also a connection dropped mid-answer) is tried four times in all.
3. **It uploads artifact by artifact, in the order of `artifacts`.** Inside an artifact: every file that is neither `.pom` nor `.module`, each followed by its checksum files, then the `.module`, then the `.pom`, so that a version whose POM the registry holds is complete; then the artifact-level `maven-metadata.xml`. List a BOM last.
4. **`maven-metadata.xml` is merged, not copied.** When the registry holds one, the version is added to its `<versions>` (never twice), `<latest>` and `<release>` become the highest version by the numbers of its dotted parts (`5.10.0` above `5.9.0`) and `<lastUpdated>` is refreshed; when it already lists the version with `<latest>` and `<release>` right, it is left alone, and each of its four checksum files that the registry lacks or that does not match it is uploaded, replacing the registry's, which repairs an earlier run that stopped among them. When the registry holds none, the staged one is used, and it must list the version. It is uploaded with freshly computed `.md5`, `.sha1`, `.sha256` and `.sha512`: these four files and `maven-metadata.xml` are the only ones written over. The run prints the list of versions after the merge.
5. **A dry run** reads the registry the same way and sends no `PUT`, and it still fails on what would fail a real run (a file with another content, a stray file).

It ends with a Markdown table, on standard output and in the run summary: each file, its SHA-256 and "uploaded", "already there" or "would upload" (or "not sent" and "different in the registry" when the run fails).

| Input | Default | Meaning |
|---|---|---|
| `directory` | required | root of the Maven repository layout on disk |
| `registry` | `https://maven.pkg.github.com/<owner>/<repository>` of the calling repository | base URL of the registry |
| `group` | required | Maven group id |
| `version` | required | version to upload |
| `artifacts` | required | space- or newline-separated artifact ids, uploaded in this order |
| `dry-run` | `false` | read the registry and show what would be uploaded, without uploading |
| `token` | `github.token` | token of the registry |

Every input reaches the script, `publish_maven_repository.py` (Python 3.9 and later, standard library only), through the environment; it authenticates with HTTP Basic, the actor's name and `token`, never prints the token and does not send it on a redirect to another host. The calling job needs `packages: write` for a real run and `packages: read` for a dry run.

### Tests

```sh
python3 -m unittest discover -s publish-maven-repository/tests -t publish-maven-repository
```

The script is unit-tested against a fake registry in memory and a repository layout in a temporary directory, not against a real registry. CI runs the tests in the job `scripts`.

## `dependabot-auto-merge.yml`

Enables auto-merge, with a merge commit, on a pull request that Dependabot opened and whose update is minor or patch. It does nothing on any other pull request, or when the run was not started by Dependabot. The caller runs on `pull_request` and grants the job `contents: write` and `pull-requests: write`; the repository needs **Settings → General → Allow auto-merge**.

```yaml
jobs:
  auto-merge:
    permissions:
      contents: write
      pull-requests: write
    uses: blkndn/composite/.github/workflows/dependabot-auto-merge.yml@<full SHA of the composite tag>
```

## This repository's CI

`main` is the only long-lived branch. A change is a task branch created from `main` and a pull request into `main`, which the merge queue merges with a merge commit once the entry's `ci` is green; a pull request that changes a file of `CODEOWNERS` also needs its owner's review on its last commit, or, when the owner opened it, has to come from a branch under `owner/`. `dev` and `integration` are frozen: nothing is merged into them any more.

- `ci.yml`: on every pull request and on every entry of the merge queue, `lint` lints the workflows with `lint-workflows`, `owner-branch` judges a code owner's own pull requests (below), `scripts` runs the unit tests of the scripts of `check-migrations/` and `publish-maven-repository/`, and the last job, `ci`, judges the jobs before it with `ci-result`. It takes both actions from a release of this repository, pinned to its commit, never from the branch under test; and the run that the organisation's ruleset requires takes `ci.yml` itself from `main`: a pull request cannot change the jobs that judge it. A change to `ci-result` or `lint-workflows` is therefore exercised only when a later pull request moves the pin to its release, by hand: Dependabot ignores this repository's own actions, or every release would bring a pull request that makes the next release. Every job is written in `ci.yml` itself: when a ruleset requires the workflow, a call to another workflow of the repository by its local path is read from the pull request, not from `main`.
- `release.yml`: on every push to `main`, which is every merge the queue makes, or started by hand on `main`, creates the next patch release (`gh release create` on the head of `main`, with generated notes) after the highest `vX.Y.Z` tag. Started on any other branch, it does nothing.
- `merge-to-main.yml`: the old path, which merged `dev` into `main` on every push to `dev`. It has no trigger but a start by hand any more, and the rules of `main` refuse its merge.
- `auto-merge.yml`: calls `dependabot-auto-merge.yml` for Dependabot's updates of the workflows into `main`.
- `dependabot.yml`: daily `github-actions` updates into `main`, except of this repository's own actions.
- `CODEOWNERS`: the workflows, the actions and the file itself belong to the repository's owner. GitHub asks nobody to review a pull request that the owner of the changed files opened, whoever pushes to its branch afterwards. The job `owner-branch` of `ci.yml` therefore refuses a pull request that changes a file of `CODEOWNERS` and was opened by that file's owner, unless it comes from a branch of this repository under `owner/` whose creation and update a ruleset reserves to the organisation's owners, so that everything on it was put there by an owner. The job reads that the two rules apply to the branch; it cannot read who may bypass them, so that ruleset's bypass list must name the owners only. It judges the commit under test, which must be the merge of the pull request's last commit into its base: the changed files are the difference between the two, and `CODEOWNERS` is read from the base, not from the pull request. It reads only paths from the root without wildcards and owners that are accounts: any other line fails the job. Pull requests of every other author are left to the rule that asks for the owner's review.

Every third-party action is pinned to a full commit SHA, followed by its version tag.

The action `get-and-set-new-version`, the version step of the releases before `library-release.yml`, was removed after `v1.0.17`. A workflow that still names it pinned to that release or an earlier one keeps resolving it there.
