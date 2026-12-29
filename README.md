# coderaxis/ci-workflows

Shared **reusable composite actions** and **reusable workflows** for the coderaxis
platform CI/CD.

Reference an action by its subfolder and a major-version tag:

```yaml
- uses: coderaxis/ci-workflows/module-auth@v1
 with:
 app-id: ${{ secrets.CODERAXIS_APP_ID }}
 private-key: ${{ secrets.CODERAXIS_APP_PRIVATE_KEY }}
```

This repo is **public** so workflows in every owner (`coderaxis`, `InboxxHQ-CoderAxis`,
`a-second-client`) can consume the actions. The actions contain **no secrets** — callers pass
credentials as inputs at call time.

## Actions

| Action | Purpose |
| ------ | ------- |
| [`module-auth`](module-auth/action.yaml) | Mint a short-lived GitHub App installation token (`coderaxis-module-reader`) and configure git for private module reads. Replaces long-lived `CROSS_REPO_TOKEN` / `WORKFLOW_GH_PAT`. |
| [`go-build-cache/restore`](go-build-cache/restore/action.yaml) + [`go-build-cache/save`](go-build-cache/save/action.yaml) | Persist `GOCACHE` across runs of one lane on **GitHub-hosted** runners (no-ops on the self-hosted pools, whose cache is node-local). Restore by go.sum then Go version; save only on pushes to the default branch, trimmed to the entries this run read, so a cache restored through many generations stays one run's working set. Used by service-ci's Integration and Docker-backed tests lanes on hosted runners (Build and test runs on the self-hosted `inboxxhq-ci-heavy` pool, where GOCACHE is node-local). |
| [`test-postgres`](test-postgres/action.yaml) | Start a throwaway PostgreSQL 18 + pgvector for one job as a plain process on the runner, and output its port. Replaces a `services:` Postgres container on the self-hosted `inboxxhq-ci` pools, which run no Docker daemon. Same server, locale (en_US.UTF-8, `english` text search), timezone and `postgres`/`postgres` credentials the container gave; durability is off. Needs the pool image's binaries (`inboxxhq-infra` `ci-workflows-runner/runner-image/Dockerfile.gha`) and stops with an error on a runner without them. |
| [`setup-buildx`](setup-buildx/action.yaml) | A Docker Buildx builder that pulls Docker Hub through the mirror this machine's Docker daemon has (a builder has a resolver of its own and would go around it), and an output that says whether Docker Hub is the place to take official images from here. Used by the web image build and the End-to-end job. |

Future actions (e.g. `docker-login`, `slack-notify`, `aws-login`) live as sibling folders.

## Reusable workflows

Whole workflows (job-level OIDC, `permissions`, `concurrency`, multi-job orchestration)
live under `.github/workflows/` and are consumed via `uses:` at the **job** level.

| Workflow | Purpose |
| -------- | ------- |
| [`deploy-reusable.yaml`](.github/workflows/deploy-reusable.yaml) | InboxxHQ GitOps delivery — CI orchestrates the central canonical build (`inboxxhq-build`), reads back the signed image **digest**, and pins it into the `dev` overlay (first consumer). staging/preprod/prod promote the same digest via the Promotion Controller. **Build once, deploy the digest.** |
| [`seed-contract-check.yaml`](.github/workflows/seed-contract-check.yaml) | Language-agnostic seeding-contract gate (seeding standard §6b) — Dockerfile seed-binary marker + `seed/data` copy, canonical `system/dev/staging/preprod/prod` tree, placeholder-only qualified envs, no `SEED_COMMAND=""` override. Runs the pinned [`scripts/check-seed-contract.py`](scripts/check-seed-contract.py) (SSOT) against the caller; stateless services self-skip. |
| [`frontend-sdk-contract.yaml`](.github/workflows/frontend-sdk-contract.yaml) | Consumer pin for browser apps that generate an HTTP SDK. Checks out `inboxxhq-api-contracts` and runs [`scripts/check-frontend-sdk-contract.py`](scripts/check-frontend-sdk-contract.py) so `api-contract.lock.json` + the committed OpenAPI snapshot are the published `<service>/<version>.json`, byte for byte. Then regenerates the Angular SDK from that pin (`generate-from-lock.js --check`) so adapters cannot keep importing a stale client. Runtime `/api/docs-json` is not a contract source (ADR-0067). Thin-called from each app's `ci.yaml`. |
| [`schema-compatibility.yaml`](.github/workflows/schema-compatibility.yaml) | Schema-**path/layout** + schema-migration + canonical-outbox-conformance gate for every `*-core-postgres` repo. First, `check_schema_layout` fails fast (before touching any DB) if the repo carries a `.sql` file anywhere other than `schema/migrations/` (the migration chain), `sql/queries/` (sqlc query source), `schema/seed*.sql` (dev/role seed data), `seed/` (the platform seeding-standard tree), or `testdata/` (Go test fixtures) — or if `schema/migrations/` does not start with a baseline pair: `000001_init`, or the `NNNNNN_baseline` fold that replaced the chain (additional forward migrations are always welcome and never capped). On a pull request that folds the chain, [`scripts/fold-migrations.py`](scripts/fold-migrations.py) `check` then proves that the one base file creates the same database. It then starts a throwaway PostgreSQL 18 + pgvector on the self-hosted pool runner ([`test-postgres`](test-postgres/action.yaml)), applies the repo's migrations to HEAD via an auto-detecting ladder (goose round-trip test → `schema.GooseUpDSN` → embedded `schema.Migrate` → static lint; fixes the old "goose gap" where pure-goose repos never actually migrated), then runs the centrally-pinned canonical **outbox verifier** (RFC-0032 / ADR-0069) and fails closed on ANY semantic drift (columns/types/defaults/domain/PK/unique/checks/partitioning). Runs the SSOT [`scripts/schema-compat.sh`](scripts/schema-compat.sh) against the caller. The same layout rule is enforced locally/offline, fleet-wide at once, by `inboxxhq-infra`'s `scripts/check-migration-filename-consistency.py --only-core-postgres-init`. |
| [`dockerfile-standard.yaml`](.github/workflows/dockerfile-standard.yaml) | Enterprise Dockerfile Standard gate (ADR-0073) — static analysis only, never runs `docker build`/pushes an image (keeps ADR-0051 DM-0001 intact). Every caller declares its `capabilities` (comma list from `dockerfile-capability-matrix.yaml`: `http-api`, `db-owner`, `seed`, `backfill`, `canary`, `kafka-producer-dk`, `worker`, `gateway`, `stateless`). Checks the canonical two-stage layout, centrally pinned base-image versions, a numeric non-root `USER`, required OCI labels, exec-form `CMD`, `STOPSIGNAL`, a `db-owner` repo shipping a `dbtool` binary, capability-declaration-matches-repo-reality, no build-time codegen, no `ADD`, no freeform version ARGs, the BuildKit secret-mount pattern for private-module credentials, and an `apk add` package allow-list. Deliberately does not duplicate `seed-contract-check.yaml`'s hard enforcement (its seed check here is advisory-only). Runs the SSOT [`scripts/check-dockerfile-standard.py`](scripts/check-dockerfile-standard.py) against the caller's own Dockerfile + repo structure. |
| [`event-handling-compliance.yaml`](.github/workflows/event-handling-compliance.yaml) | Event-handling compliance gate — the executable form of the outbox-only publication rules in `coderaxis/core-docs` (`standards/events/event-standards.md`, `standards/messaging/messaging-standards.md`, `architecture/messaging/OUTBOX_PATTERN.md`). Every caller declares its messaging `role` (`P`\|`H`\|`DK`\|`Hybrid`\|`E`\|`Bridge`, the `messaging.role` vocabulary of the catalog schema): `P`/`H` (owns Postgres) may **never** construct a raw Kafka producer — domain events must flow exclusively through the transactional outbox (`platform-shared-go/outbox`) + Debezium CDC; `DK`/`Hybrid` may produce directly but only via the canonical `platform-shared-go/messaging/kafka` envelope, and every topic string found must be in the declared `allowed_topics`; `E`/`Bridge` are unrestricted (true exception / the sanctioned CDC-polling canonicalizer). Also reports (advisory, non-blocking) any raw `sarama.NewConsumerGroup` not wrapped by the shared `events.EnterpriseConsumer` (retry/DLQ/tracing/health). Pure static analysis via the SSOT [`scripts/event-compliance.sh`](scripts/event-compliance.sh) — no DB/broker needed. |
| [`runner-toolbox-contract.yaml`](.github/workflows/runner-toolbox-contract.yaml) | Runner toolbox contract — runs [`scripts/runner-toolbox-contract.sh`](scripts/runner-toolbox-contract.sh), the executable list of every tool the reusable workflows assume of a runner (the `ubuntu-latest` tool set, python3 + yaml, `gh`, `shellcheck`, `envsubst`, a C toolchain that compiles and links, cgo enabled as Go itself reports it, PostgreSQL 18 + pgvector starting unprivileged in en_US.UTF-8 for `test-postgres`, the scale-set layout), on a **live** `inboxxhq-ci` runner. `workflow_call` only: this repository is public and a runner group does not admit public repositories, so the check is run by thin callers in private repositories, one per organization (`inboxxhq-infra` runs it daily and on demand for the InboxxHQ-CoderAxis pool; the CoderAxis pool needs the same caller in a private CoderAxis repository). The image build (`inboxxhq-infra` `ci-workflows-runner/runner-image/build.sh`) runs the identical script inside the image before pushing, so a tool the fleet needs cannot go missing from the image, and cannot drift out of the deployed pool, without a red run naming it. Adding a tool to the image means adding its probe to the script in the same change. |
| [`go-lint.yaml`](.github/workflows/go-lint.yaml) | The lint job of the Go concurrency standard (CT-14): `golangci-lint` with `errcheck` (blank assignments included), `contextcheck`, `bodyclose`, `noctx`, `rowserrcheck`, `sqlclosecheck`, `gosec` G112/G114 and `lostcancel` ([`config/go-lint/golangci.yaml`](config/go-lint/golangci.yaml)). A ratchet: [`scripts/go-lint-ratchet.py`](scripts/go-lint-ratchet.py) lints the commit a change goes into and then the change, and fails a check whose count rises, so main's own count is the frozen one, a fall holds as soon as it merges, and there is no baseline file to keep. `service-ci.yaml` calls it for every service and core module; a Go repository with a pipeline of its own calls it as a job of its `ci.yaml`. |
| [`docs-governance.yaml`](.github/workflows/docs-governance.yaml) | Documentation-governance gate (ADR-0081) — the generic contract every governed docs repo shares: well-formed/complete frontmatter, `OWNER_DIRECTORY.md`-registered ownership, controlled vocabulary, `related_*` block-list style + Related-Docs links, ADR/RFC supersession reciprocity, a freshness SLA, and single-client scope isolation (only where `governance/CLIENT_SCOPE.md` is present). Machine-readable catalog schema + generated-artifact drift (DOC-0010) is **delegated** to the repo's own `scripts/build_catalog.py --check` (domain logic stays local), never duplicated centrally. Shared logic, per-repo data; auto-detects catalog/client-scope capabilities. Runs the SSOT [`scripts/check-docs-governance.py`](scripts/check-docs-governance.py) against the caller (`--root`). |
| [`release-assets.yaml`](.github/workflows/release-assets.yaml) | Publishes a tag's built files from a private source repository to its public `<repo>-releases` repository, where installers download from. The target is derived from the caller, never passed; the files go out only when `SHA256SUMS` lists exactly them and every checksum holds; a tag already published is checked, completed if files are missing, and never overwritten. The release-bot token is minted for that one repository, which is why this must be central: a repository asking for `scope: publish` from its own workflow is refused at the mint. |
| [`frontend-core-bump.yaml`](.github/workflows/frontend-core-bump.yaml) | Moves an app's `.frontend-core-ref` to the frontend-core commit it was told about (`frontend-core-updated` from `content-fanout.yaml` or `cascade-reconcile.yaml`), through a pull request the app's CI gates and auto-merge carries to dev, and never backwards: it writes only a commit that carries the current pin, contains it or the merge of the pull request that carried it ([`scripts/frontend_core_pin.py`](scripts/frontend_core_pin.py)), and otherwise writes nothing and says why. Every run also closes the open `chore/bump-frontend-core-*` pull requests that no longer carry main's pin. Each app keeps a thin caller of the same name that listens for the event (`content-fanout` checks the listener exists) and calls this at `@v1`, forwarding its release-bot App secrets. frontend-core is read with that bot narrowed to `contents:read` and `pull_requests:read` on frontend-core alone, because the read scope cannot see the pull requests the guard asks about. |
| [`cascade-reconcile.yaml`](.github/workflows/cascade-reconcile.yaml) | The repair half of the release cascade. `module-release.yaml` bumps a release's consumers once, from the artifact graph; this reads every catalogued repository's `go.mod` and `.frontend-core-ref` on its default branch ([`scripts/cascade_reconcile.py`](scripts/cascade_reconcile.py)), and for every consumer behind the newest release opens ONE [`bump-module-pin`](bump-module-pin/action.yaml) change moving all of its lagging modules (a core and its `-postgres` adapter build only together), gated like a release bump. Each bump job plans its row again just before it writes it, against the newest tags at that moment and the `go.mod` it has just checked out, so a row planned earlier is written at each module's newest release and a module the consumer already has is dropped; `bump-module-pin` itself never writes a version lower than or equal to the one the `go.mod` has, for the primary module and every companion alike (2026-12-25: a batch planned at auth-core v0.36.1 and written after the consumer had merged v0.38.0 downgraded it); a frontend behind `frontend-core` is re-sent `frontend-core-updated`, but only when the tip carries the commit it pins (contains it, or the merge of the pull request that carried it: [`scripts/frontend_core_pin.py`](scripts/frontend_core_pin.py)); an app pinning a commit the tip lacks is listed as held with the reason (2026-12-24: web-app pinned an open frontend-core pull request and every pass opened a revert). It repairs failed or cancelled bump jobs, edges added after the graph was generated (reported as graph drift), and bumps withheld under an older tier rule. It is also the only path for a module NOT listed under `immediate_modules` in [`controls/release-cascade.yaml`](controls/release-cascade.yaml): `module-release.yaml` opens bump PRs itself for immediate modules (`ai-core`) alone, and this opens ONE batch PR per consumer once the oldest release pending for it is `coalesce_window_hours` (4) old, carrying every pin pending in that window; immediate modules get a PR of their own at once, and vulnerability fixes are never held. A consumer whose pending pins are all in a fresh `chore/bump-*` branch is left alone, so an open PR's CI is not restarted; `flush` opens every pending batch now. Scheduled by a thin caller (every six hours today; the 4 h window holds only to within one interval of that cron, so it wants to be hourly) of the same name in `coderaxis/core-docs` (private: this repository is public and the self-hosted pool admits no public repository; dispatch there with `only`, `max_parallel`, `dry_run`); a consumer that cannot be brought up to date turns the run red. Called at `@v1` because the release bot admits it only as `cascade-reconcile.yaml@refs/tags/v1`. With `auto_merge_only` it bumps nothing and instead turns on auto-merge for people's pull requests in the services, apps and libraries [`controls/auto-merge.yaml`](controls/auto-merge.yaml) lists ([`scripts/auto_merge.py`](scripts/auto_merge.py)), so a green CI merges them; a draft, or a PR labelled `needs-manual-review`, `do-not-merge` or `hold`, waits for a person. Never infra. |
| [`keep-prs-fresh.yaml`](.github/workflows/keep-prs-fresh.yaml) | Keeps auto-merge PRs mergeable under a strict ruleset ("require branches to be up to date"). On each push to the default branch it updates every open PR that has auto-merge enabled and is `BEHIND` ([`scripts/keep_prs_fresh.py`](scripts/keep_prs_fresh.py)): a merge of the base into the head, pinned to the head it read. A conflicting (`DIRTY`) PR is named in a notice and left to a person. The update is made with the release bot, minted for the calling repository alone, because a push made with `GITHUB_TOKEN` starts no workflow and would leave the PR's required checks never reported. Called as a job of the repository's `ci.yaml` (WFC-0006 permits no other workflow file), gated on a push to `main` and granting `contents: read` and `id-token: write`. The job is `continue-on-error`, so a PR that could not be updated shows as a failed job but never fails the run a release reads. Called at `@v1` because the release bot admits it only as `keep-prs-fresh.yaml@refs/tags/v1`. |
| [`openapi-bundle-sync.yaml`](.github/workflows/openapi-bundle-sync.yaml) | Keeps coderaxis/platform-contracts' OpenAPI bundle (`openapi/services/**`, a copy of the contract registry, ADR-0047) in step with every registry publication, so its `OpenAPI bundle drift` check is satisfied without anyone running the generator by hand. `mode: open` is a job of the registry's `release.yaml` (and of platform-contracts' scheduled `ci.yaml`, the safety net): it runs platform-contracts' own `tooling/generators/sync_openapi_bundle.py` against the registry's main and commits the result to the one branch `chore/openapi-bundle-sync`, opening or refreshing its PR, or closing it when main already matches ([`scripts/openapi_bundle_sync.py`](scripts/openapi_bundle_sync.py)). `mode: merge` is a job of the sync PR's own `ci.yaml` run that `needs:` its checks, and merges the release bot's PR only at the commit they passed on and only when it changes nothing but existing bundle entries; GitHub's auto-merge is not used because platform-contracts' main requires no check. Both modes write with the release bot, minted for platform-contracts alone, so a push or a merge starts CI; called at `@v1` because the bot admits it only as `openapi-bundle-sync.yaml@refs/tags/v1`. `dry_run: true` reads only. |

Each service repo carries only a thin caller:

```yaml
# .github/workflows/deploy.yaml
on:
 push: { branches: [main] }
 workflow_dispatch: {}
permissions:
 contents: read
 id-token: write
jobs:
 deploy:
 uses: coderaxis/ci-workflows/.github/workflows/deploy-reusable.yaml@v1
 with:
 service_name: auth-service
 secrets: inherit
```

### Images composed from more than one repository

Almost every image is built from its own repo alone, and those repos need nothing beyond the
caller above. A repo whose image also composes **another** repository declares that in
`.platform/build-inputs.json`; the caller stays the same size:

```json
{
  "version": 1,
  "inputs": [
    { "repo": "coderaxis/core-docs", "ref": "main", "path": ".core-docs",
      "reason": "shared canonical docs composed into the site" }
  ]
}
```

The reusable workflow reads that file from the calling repo, checks each input out **inside** the
primary source tree at the declared path, resolves each `ref` to a concrete commit SHA, and reports
the complete resolved set to the canonical build. Two consequences follow, and they are the point
(ADR-0051 §8):

- **The build is hermetic.** Every input is inside the uploaded source revision, so the Dockerfile
  fetches nothing at build time and the artifact is reproducible from what was recorded.
- **The cache key and the provenance cover every input.** A change in *any* declared input produces
  a new key and therefore a new build, and the SLSA `materials` list names every revision that went
  in. With a single input the key is unchanged — `src-<sha[:12]>`, exactly as before.

Declaring inputs needs the App credentials that mint the short-lived cross-org read token:

```yaml
    secrets:
      CROSS_REPO_TOKEN: ${{ secrets.CROSS_REPO_TOKEN }}        # writes the GitOps digest pin
      CODERAXIS_APP_ID: ${{ secrets.CODERAXIS_APP_ID }}        # reads the declared inputs
      CODERAXIS_APP_PRIVATE_KEY: ${{ secrets.CODERAXIS_APP_PRIVATE_KEY }}
```

All declared inputs must currently share one owner, since one installation token is minted per
build. That is a deliberate limit; it fails loudly rather than half-working.

Stateful service repos also carry a thin seed-contract caller:

```yaml
# .github/workflows/seed-contract-check.yaml
on:
 push: { branches: ["**"] }
 pull_request:
 paths: ["Dockerfile", "cmd/seed/**", "internal/**/seed/**", ".github/workflows/seed-contract-check.yaml"]
permissions:
 contents: read
jobs:
 seed-contract:
 uses: coderaxis/ci-workflows/.github/workflows/seed-contract-check.yaml@v1
```

Every `*-core-postgres` repo carries a thin schema-compatibility caller (the only
per-repo input is the outbox table name; omit it for a repo without an outbox):

```yaml
# .github/workflows/schema-compatibility.yaml
on:
 pull_request:
 paths: ["schema/**", "sql/**", "sqlc.yaml", "go.mod", "go.sum", ".github/workflows/schema-compatibility.yaml"]
 push: { branches: ["**"] }
 workflow_dispatch: {}
permissions:
 contents: read
jobs:
 schema-compatibility:
 uses: coderaxis/ci-workflows/.github/workflows/schema-compatibility.yaml@v1
 with:
 table: auth_service_outbox # the repo's outbox table; omit to skip outbox conformance
 secrets: inherit # REQUIRED: inherits the module-read App creds for private go deps
```

Delivery logic changes are made **once** here and rolled out by moving the `@v1` tag —
never by editing ~40 service repos. The outbox **contract version** is likewise pinned
once here (`outbox_verify_version`), so tightening it is a one-line change in this repo,
not a fleet-wide `go.mod` bump.

Every deployable service repo also carries a thin event-handling-compliance caller (the
only per-repo input is its messaging `role`, the `messaging.role` vocabulary of the
`coderaxis/core-docs` catalog schema; `allowed_topics` is required only for `DK`/`Hybrid`):

```yaml
# .github/workflows/event-handling-compliance.yaml
on:
 pull_request:
 paths: ["**/*.go", "go.mod", "go.sum", ".github/workflows/event-handling-compliance.yaml"]
 push: { branches: ["**"] }
 workflow_dispatch: {}
permissions:
 contents: read
jobs:
 event-handling-compliance:
 uses: coderaxis/ci-workflows/.github/workflows/event-handling-compliance.yaml@v1
 with:
 role: P # P | H | DK | Hybrid | E | Bridge
 # allowed_topics: "inboxxhq.chat.messages" # required for DK/Hybrid only
```

For `DK`/`Hybrid` the topic check is lexical: every non-test Go string literal that starts
`inboxxhq.` counts as a topic and must be in `allowed_topics` (`inboxxhq.events` is always
allowed). The one literal set aside is the company's DNS name, `inboxxhq.com`, matched whole;
`inboxxhq.com.events` or `inboxxhq.org.events` are still topics.

Every Go backend deployable repo (`services/**`, `gateways/**`) also carries a thin
dockerfile-standard caller (the only per-repo input is its `capabilities`, from
[`dockerfile-capability-matrix.yaml`](https://github.com/coderaxis/microservices/blob/main/docs/core-docs/standards/infrastructure/dockerfile-capability-matrix.yaml)
in `coderaxis/microservices`):

```yaml
# .github/workflows/dockerfile-standard.yaml
on:
 pull_request:
 paths: ["Dockerfile", ".github/workflows/dockerfile-standard.yaml"]
 push: { branches: ["**"] }
 workflow_dispatch: {}
permissions:
 contents: read
jobs:
 dockerfile-standard:
 uses: coderaxis/ci-workflows/.github/workflows/dockerfile-standard.yaml@v1
 with:
 capabilities: "http-api,db-owner,seed" # from dockerfile-capability-matrix.yaml
 # fail_on: minor # default is major; tighten once a repo's
 # remediation batch is green (see the
 # fleet audit report)
```

The canonical Dockerfile every repo derives from lives at
[`templates/Dockerfile.service`](templates/Dockerfile.service) — copy it in, fill in the
`__PLACEHOLDER__` tokens (service name, repo name, capability list, port), uncomment the
capability blocks this repo declares, and delete the rest. Every version referenced by it
is centrally pinned in
[`dockerfile-version-matrix.yaml`](https://github.com/coderaxis/microservices/blob/main/docs/core-docs/standards/infrastructure/dockerfile-version-matrix.yaml)
(coderaxis/microservices) — a fleet-wide bump is a one-line change there plus a bump of
this repo's `EXPECTED_BUILDER_TAG`/`EXPECTED_RUNTIME_TAG` constants, never ~40 individual
Dockerfile edits.

## Delivery model (enforced, not just documented)

The delivery model is **build once, deploy the digest**. The architectural policy is
owned by the ADR/RFC (single source of truth) — the workflow implements it and a CI
guard **enforces** it:

- Architecture SSOT (in the `core-docs` repo): `ADR-0051` (Artifact Promotion,
 Digest-Pinned Deployment, and Registry Segregation) and `RFC-0020` (Supply-Chain
 Integrity and Artifact Promotion).
- Implementation: [`deploy-reusable.yaml`](.github/workflows/deploy-reusable.yaml).
- Enforcement: [`scripts/check-delivery-model.py`](scripts/check-delivery-model.py) run
 by the `delivery-model` job in this repository's own
 [`ci.yaml`](.github/workflows/ci.yaml) on every change.

This closes the gap where the model existed only as header comments that could drift
from the implementation. The checker is the **executable form of ADR-0051**.

### Control catalog (policy-as-code)

The controls are declared in
[`controls/delivery-model.yaml`](controls/delivery-model.yaml) — the catalog defines
**policy only** (never how detection is implemented). Each control carries a stable id,
`policy`, `rationale`, `remediation`, `severity`, `scope`, `owner`, and lifecycle
`status`; the checker binds each `detector` to an implementation that may evolve
(regex → AST → CodeQL) without touching the catalog. **critical/major** controls fail
CI; **minor** controls are advisory. Tune with `--fail-on {critical,major,minor}`.

Control IDs (`DM-NNNN`) are **stable and permanent** — never rename or recycle; retire a
control via `status: deprecated|superseded`. The table below is **generated** from the
catalog (drift-gated in CI via `--verify-docs`), so docs and policy never diverge:

<!-- BEGIN delivery-controls (generated: scripts/check-delivery-model.py --write-docs) -->

_Generated from `controls/delivery-model.yaml` by `scripts/check-delivery-model.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Scope | Owner | Status |
| ------- | ------ | -------- | ----- | ----- | ------ |
| DM-0001 | CI orchestrates the central canonical build and must never build or publish a container image itself. The central build executor is the sole publish identity. | critical | reusable-workflow | platform-infrastructure | active |
| DM-0002 | A single immutable artifact is built once and promoted unchanged. There must be no second build for another environment or build variant. | critical | reusable-workflow | architecture-review-board | active |
| DM-0003 | Dev is the first consumer. staging / preprod / prod receive the same digest via the Promotion Controller and must never be pinned, built, or written by this workflow. | critical | reusable-workflow | platform-infrastructure | active |
| DM-0004 | AWS auth uses OIDC to assume the ci-build orchestrator role (inputs.ci_build_role_arn). Superseded per-env deploy / terraform-apply role ARNs must never be referenced. | critical | reusable-workflow | security | active |
| DM-0005 | The workflow must not pass swagger/docs build-variant flags (e.g. GO_BUILD_TAGS=swagger, -tags swagger) to the canonical build. The same swagger-less artifact is promoted to every environment. | critical | reusable-workflow | architecture-review-board | active |
| DM-0006 | Workflow and job permissions are a subset of {contents: read, id-token: write}. No write scope beyond id-token (no packages: write, no contents: write). | major | reusable-workflow | security | active |
| DM-0007 | A run step must fail the build when the ref is not main. | major | reusable-workflow | platform-infrastructure | active |
| DM-0008 | An OIDC configure-aws-credentials step must be present and id-token: write must be granted, so credentials are short-lived and keyless. | major | reusable-workflow | security | active |
| DM-0009 | The workflow must pin the built image (by digest/ref) into the GitOps infra repo dev overlay. This asserts the pin behaviour exists; it does not mandate a specific helper-script name. | major | reusable-workflow | platform-infrastructure | active |
| DM-0010 | The reusable workflow exposes a contract_version workflow_call output (versioned public API). | major | reusable-workflow | platform-infrastructure | active |
| DM-0011 | The reusable workflow exposes the promoted image_digest as a workflow_call output. | minor | reusable-workflow | platform-infrastructure | active |
| DM-0012 | The header references ADR-0051 and RFC-0020 so implementation and policy SSOT cannot drift apart. | minor | reusable-workflow | architecture-review-board | active |
| DM-0013 | A repository whose image is composed from more than its own source must be able to declare those inputs in a validated manifest. The workflow must resolve each declared input to an immutable commit SHA, report the complete resolved set to the canonical build, and must NOT compute or pass the image tag itself - the build executor derives the cache key, because only it knows the rest of what that key must cover. | critical | reusable-workflow | platform-infrastructure | active |

<!-- END delivery-controls -->

Controls are stated as **behaviour** ("never publish a container artifact", "pin the
digest into GitOps"), and every run produces **evidence** (with line numbers) plus
actionable **remediation** on failure. The checker emits a machine-readable report for
dashboards / compliance, and regenerates its own docs:

```bash
# evaluate + JSON report (uploaded as a CI artifact by the guard workflow)
python3 scripts/check-delivery-model.py .github/workflows/deploy-reusable.yaml \
 --format json --report delivery-model-report.json

# regenerate the control table in this README from the catalog
python3 scripts/check-delivery-model.py --write-docs README.md
```

Consumers can assert the behavioral contract via the workflow outputs:

```yaml
jobs:
 deploy:
 uses: coderaxis/ci-workflows/.github/workflows/deploy-reusable.yaml@v1
 with: { service_name: auth-service }
 secrets: inherit
 verify:
 needs: deploy
 runs-on: ubuntu-latest
 steps:
 - run: test "${{ needs.deploy.outputs.contract_version }}" = "v1"
```

### API docs (Swagger) and the single artifact

There is **one** canonical image for all environments — there is **no** "with Swagger"
and "without Swagger" build. Swagger is **never compiled into the canonical image**
(`GO_BUILD_TAGS=""`; the `//go:build !swagger` no-op stub is linked), so the *same*
swagger-less digest is promoted to `dev → staging → preprod → prod`. Building a second
docs/no-docs image would break build-once and is rejected by **DM-0002** and **DM-0005**.

Developers still get docs — just not from the deployed service:

- **Locally**: `go run -tags swagger …` links the real docs implementation.
- **Centrally**: `docs/openapi.json` is published to the API contract registry
 (`inboxxhq-api-contracts`) and served from a central OpenAPI/Swagger portal.
- **Defense-in-depth**: even if a swagger-tagged build were ever deployed, the runtime
 `swaggerpolicy.DocsEnabled(environment)` policy (dev/staging on, preprod/prod off)
 gates the endpoints. The compile-time exclusion is the primary control; this is the
 backstop. (See `platform/openapiroutes` and `platform/swaggerpolicy` in
 `platform-shared-go`.)

The delivery-model checker is the twin of
[`scripts/check-seed-contract.py`](scripts/check-seed-contract.py): both encode an
enterprise standard as a language-agnostic, stdlib-light gate rather than prose.

## The required check (`CI passed`)

A repository calling [`service-ci.yaml`](.github/workflows/service-ci.yaml) requires exactly one
check on `main`: **`ci / CI passed`** (`<caller job> / CI passed`). Every other service-ci job is
conditional, and GitHub reports a job skipped by its `if:` - including one skipped because a job it
needs failed - as a pass, so requiring any of them individually lets a red run merge.

`ci-passed` waits on everything `artifact` (the canonical build) waits on, plus `pin-only`, runs
whenever the run was not cancelled, and fails if any of them failed or was cancelled. A merge it
allowed is therefore a merge that builds an image. It matters most for the release cascade: a
[`bump-module-pin`](bump-module-pin/action.yaml) PR auto-merges the moment its required checks are
met, so with none required it merged before its CI started, and a red result left `main` moved and
no image built. [`scripts/test_ci_passed_gate.py`](scripts/test_ci_passed_gate.py) keeps the two
needs lists together and runs the job's verdict script. On a pull request whose verdict passed, it
also writes the `tree-verified` record (see [Fast paths](#fast-paths-docs-only-pin-only-tree-verified));
that step continues on error, so it can never turn the check red.

Renaming the job or the caller's job id changes the context every ruleset requires and makes those
`main` branches unmergeable until the rulesets follow.

A newer push cancels a pull request's or a branch's run, never `main`'s. The run on `main` is the
verdict `module-release.yaml` reads, and a cancelled one left its commit with no verdict and no
release. `main`'s runs queue in commit order instead, so an older image is never pinned after a newer
one. [`scripts/test_concurrency_policy.py`](scripts/test_concurrency_policy.py) holds every workflow
here to that.

## Fast paths (`docs-only`, `pin-only`, `tree-verified`)

`service-ci.yaml` always runs, because a workflow skipped by a path filter reports no status and a
required check then waits forever. Instead three classifier jobs decide, once per run, that some
gates cannot answer differently, and each gate carries an `if:` on the answer. A skipped gate
reports `skipped`, which `ci-passed` and `artifact` accept. Each classifier fails safe: any doubt
answers `false` and the whole pipeline runs.

| Classifier | Answers `true` when | Skips | Self-test |
| --- | --- | --- | --- |
| `docs-only` | the diff is documentation and nothing else | everything that reads source, and `artifact` | [`test_docs_only_diff.py`](scripts/test_docs_only_diff.py) |
| `pin-only` | the diff is `go.mod` `require` lines and `go.sum`, nothing else | the source scanners; build, tests, vulnerability and dependency review still run | [`test_pin_only_diff.py`](scripts/test_pin_only_diff.py) |
| `tree-verified` | a push to the default branch carries exactly the tree a passing `pull_request` run of the same repository already checked out | every gate the other two may skip, except the keep-list below | [`test_tree_verified.py`](scripts/test_tree_verified.py) |

**Why `tree-verified`.** A `pull_request` run checks out the merge ref, which is the tree `main`
holds after the merge whenever `main` has not moved in between, and the push to `main` then ran the
whole pipeline again on the same bytes. Over 24 hours on 2026-11-29/30, 480 of 542 push-to-main runs
had the tree (`git rev-parse HEAD^{tree}`) of a pull_request run that had already passed, and spent
4,371 job-minutes a day re-verifying it (Build and test 1,524, Vulnerabilities 1,100, CodeQL 420,
API contract 184, the rest across the other gates) on a CI host at 100% CPU.

**How a tree counts as verified.** On a pull_request run whose verdict passed, `ci-passed` uploads
`verified-tree-<tree>` (kept 7 days) holding a GitHub Actions OIDC token minted in that job. On a
push to the default branch, `tree-verified` ([`scripts/tree-verified.py`](scripts/tree-verified.py))
finds that record for its own tree and accepts it only if the run that uploaded it was a
same-repository `pull_request` run that completed with `success` (every job, advisory ones too), and
the token verifies against GitHub's published key with `job_workflow_ref` =
`coderaxis/ci-workflows/.github/workflows/service-ci.yaml@refs/tags/v1`, that run's `run_id`, and a
`sha` whose tree is the pushed tree. A PR author controls the repository's `ci.yaml` and can upload an
artifact of any name from a job added there, but such a job carries `ci.yaml`'s `job_workflow_ref`,
so the name alone proves nothing and the token is what binds a record to the passing run's own tree.
The token's audience is the classifier's own, so the stored token is not a credential anywhere.

**The keep-list: what still runs on a verified tree.** CodeQL (code scanning's default-branch
alerts come from `main`'s own analyses), `contract` (on `main` it publishes the spec and hands
`artifact` the version to record), `artifact` (the image and the GitOps pin), and `resolve`, the
three classifiers, `supported-language`, `lanes` and `ci-passed`, which decide rather than verify.
`dependency-review` runs on pull requests only, where `tree-verified` is always `false`.

**What it trades.** Not checking: the skipped gates passed on these exact bytes. What can differ
between the pull request's run and the push is what lives outside the tree: an advisory published
since (the six-hourly vulnerability reconcile still sees it), a catalog change, or a newer `@v1` of
this repository. Those reach `main` with the repository's next unverified run instead of this one.
The hosted lanes' caches (`go-build-cache`, the e2e layer cache) are written only by `main`'s own
runs of those lanes, so they refresh less often.

**No race detector on a pin-only pull request.** Build and test runs with `-race` (`go_race`)
everywhere except a `pull_request` run that `pin-only` marks `true`, a cascade bump: on
2026-11-29/30 Build and test on bump PRs cost 2,093 job-minutes a day, and the race run is 2.1x a
plain one. What is given up is race coverage of the consumer's code against the new library
version; the library's own CI ran under `-race`. A bump verified that way still counts for
`tree-verified`, so when it merges unchanged its tree is not run under `-race` on `main` either.

## UUID version policy (UUIDv7 everywhere, v5 only where it is declared)

Policy SSOT (in `coderaxis/microservices`): `ADR-0071` (outbox `event_id` /
`idempotency_key` split), `ADR-0035` (HTTP `Idempotency-Key` accepts v4/v7/ULID),
`RFC-0032` §4.1, and the
[Outbox DDL Standard](https://github.com/coderaxis/microservices/blob/main/docs/core-docs/standards/infrastructure/outbox-ddl-standard.md)
§2.1. Control catalog: [`controls/uuid-policy.yaml`](controls/uuid-policy.yaml).
Enforcement: [`scripts/check-uuid-version-policy.py`](scripts/check-uuid-version-policy.py)
driving [`tools/uuidscan`](tools/uuidscan), run by the `uuid-policy` job in
[`service-ci.yaml`](.github/workflows/service-ci.yaml) against every Go repository.

The policy is "identifiers the platform mints are UUIDv7, and a deterministic v3/v5
is used only where a documented reason exists". Before this gate nothing verified
it, in either direction. The DDL cannot: `DEFAULT uuidv7()` never fires on
`event_id`, because the shared INSERT names the column. `outboxverify` cannot: it
introspects `pg_catalog` and never reads a value. `outboxwritepath` samples rows
but checks no version. So a caller supplying a v5 `event_id` passed all three, and
one did.

Four design choices are worth knowing before changing it:

- **It parses, it does not grep.** The fixed form of the real regression quotes
  both `uuid.NewSHA1` and `uuid.Must(uuid.NewV7())` in a doc comment explaining
  the bug it removed, so a text scan reports the fix as the defect.
  `go/parser` keeps comments out of the AST. The scan is syntax-only — no type
  checking, no `go mod download`, no private-module credentials — which is what
  makes it cheap enough to run on every repository from here, with no Go module
  bump anywhere in the fleet.
- **The exception is declared at the call site**, as
  `//uuid:v5 reason=<token> adr=ADR-NNNN`, with `<token>` drawn from a closed
  vocabulary in `controls/uuid-policy.yaml`. The claim and the code it justifies
  land in one diff hunk, in front of the reviewer who can judge it; and because
  each marker is paired with the constructor it covers, a marker that outlives its
  code fails CI instead of silently authorising the next one.
- **Only three columns are in scope**, because those are the only three for which
  a document states a version. §2.1 records the other six outbox UUID columns as
  "Unspecified — no doc states a version" and says the standard MUST NOT invent
  one; a gate that flagged them would be inventing policy, and that is the noise
  that gets a gate switched off.
- **A sink is identified by its type's accessor, not only by its field name.** A
  field is the event id when its declaring type has an `EventID()` method that
  returns it, however the field is spelled. Field names alone missed a live defect:
  `identity-core` and `order-core` both spell it `ID`, so a name-only scan emitted
  no sink fact at all for those repositories and reported `OK`. Adding `ID` as a
  sink *name* instead was measured at 613 findings across the fleet — the id of
  every `Product`, `Plan`, `Subscription` and `User`, none of them a violation of
  anything — so the accessor is what separates an event id from entity identity.
  The inference is package-level, because the method, the struct and the composite
  literal are routinely three different files.

[`scripts/uuid-version-probe.sql`](scripts/uuid-version-probe.sql) is the runtime
companion for the half no static pass can decide: a UUID carried in from another
service has no syntactic origin in the repo that writes it. It is deliberately
**not** wired into PR CI — the CI database is migrated from empty and holds no
rows, so it would report a clean bill of health over zero data. It is an
operational check against a populated environment, and the missing detection for
`OINV-OUTBOX-IDEMPOTENCY-KEY-PER-OCCURRENCE`.

## Dockerfile standard (one canonical pattern, capability-declared variation)

Policy SSOT (in `coderaxis/microservices`): `ADR-0073` (Enterprise Dockerfile Standard) and
the [Enterprise Dockerfile Standard](https://github.com/coderaxis/microservices/blob/main/docs/core-docs/standards/infrastructure/dockerfile-standard.md).
Implementation: [`templates/Dockerfile.service`](templates/Dockerfile.service).
Enforcement: [`scripts/check-dockerfile-standard.py`](scripts/check-dockerfile-standard.py)
run by [`dockerfile-standard.yaml`](.github/workflows/dockerfile-standard.yaml) against every
caller, and self-checked by the `dockerfile-standard` job in this repository's own
[`ci.yaml`](.github/workflows/ci.yaml) on every
change to the catalog/checker/template. Static analysis only — never runs `docker build`,
so it cannot conflict with DM-0001 above.

The Go language level images compile at (`GO_LANG_VERSION`) is defined once, in
[`scripts/go-image-language-level`](scripts/go-image-language-level). DS-0019 holds every
Dockerfile to it, and `service-ci.yaml` builds every library at it before the library can
release ([`scripts/check-image-language-level.sh`](scripts/check-image-language-level.sh)),
because a library's own tests compile at its newer go.mod level and cannot see the difference.
To raise the level, change that file and the version matrix together.

### Control catalog (policy-as-code)

The controls are declared in
[`controls/dockerfile-standard.yaml`](controls/dockerfile-standard.yaml) — same
policy-only-catalog / evolvable-detector split as `controls/delivery-model.yaml`. Each
control additionally carries `applies_to_capabilities`: an empty list means it applies to
every caller; a non-empty list means it is only evaluated when the caller's declared
`capabilities` intersects it (e.g. `db-owner`-only controls don't fire for a stateless
gateway). The table below is generated from the catalog (drift-gated via `--verify-docs`):

<!-- BEGIN dockerfile-standard-controls (generated: scripts/check-dockerfile-standard.py --write-docs) -->

_Generated from `controls/dockerfile-standard.yaml` by `scripts/check-dockerfile-standard.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Capability scope | Owner | Status |
| ------- | ------ | -------- | ----------------- | ----- | ------ |
| DS-0001 | Exactly one builder stage named `builder` (golang base) and exactly one unnamed runtime stage (alpine base). No third stage. | critical | all | platform-infrastructure | active |
| DS-0002 | The builder stage's FROM MUST use `--platform=$BUILDPLATFORM`, and the build MUST set `GOARCH=${TARGETARCH}` (or equivalent) so the target architecture is cross-compiled, not emulated. | major | all | platform-infrastructure | active |
| DS-0003 | The builder and runtime image tags MUST resolve to the values pinned in dockerfile-version-matrix.yaml (currently `1.26-alpine3.24` / `3.24`). The tag may be written literally or threaded through the sanctioned BUILDER_IMAGE_TAG / RUNTIME_IMAGE_TAG ARGs, but if an ARG is used it MUST carry a default, because an ARG with no default has no version to check. A Dockerfile MUST NOT pin a different version independently, and MUST NOT use a floating tag that omits the Alpine sub-version (e.g. bare `golang:1.26-alpine`). | major | all | platform-infrastructure | active |
| DS-0004 | No `FROM ...:latest` (implicit or explicit) and no unpinned `FROM` (a bare `image_name` with no tag at all, which Docker resolves to `:latest`). | critical | all | platform-security | active |
| DS-0005 | The runtime stage MUST create its user with an explicit, pinned numeric UID/GID (matching dockerfile-version-matrix.yaml `runtime_user`, currently 10001:10001) and the final `USER` instruction MUST reference that numeric UID:GID, never a bare symbolic username with no numeric pin, and never root (UID 0 / no USER instruction at all). | critical | all | platform-security | active |
| DS-0006 | A HEALTHCHECK instruction MUST be present, and its target port MUST equal the port in EXPOSE. | major | http-api, gateway | platform-infrastructure | active |
| DS-0007 | A `worker`-only caller (no `http-api`) MUST NOT use an HTTP HEALTHCHECK (no HTTP port is bound) but MUST still declare SOME HEALTHCHECK (process/file/socket-based) - omitting HEALTHCHECK entirely is not an acceptable substitute. | minor | worker | platform-infrastructure | active |
| DS-0008 | The runtime stage MUST carry LABEL org.opencontainers.image.title, .source, .vendor, .licenses, .revision, .created, and com.coderaxis.capabilities. | major | all | platform-infrastructure | active |
| DS-0009 | CMD (or ENTRYPOINT) MUST be JSON exec form (`["./binary"]`), never a shell string. No ENTRYPOINT shell-script wrapper (`entrypoint.sh`) is permitted - the compiled binary IS the entrypoint. | critical | all | platform-infrastructure | active |
| DS-0010 | `STOPSIGNAL SIGTERM` MUST be declared explicitly, even though it is Docker's default. | minor | all | platform-infrastructure | active |
| DS-0011 | A caller that declares (or structurally has - see DS-0013) the `db-owner` capability MUST build `./cmd/dbtool` into an image binary, COPY it into the runtime stage, and carry the marker comment `# dbtool binary path: /app/<binary>`. | critical | db-owner | platform-architecture | active |
| DS-0012 | A caller that declares the `seed` capability SHOULD build/ship a seed binary with the standard marker. This is intentionally ADVISORY, not a hard gate: seed-contract- check.yml is the authoritative, hard-enforcing check for the full seeding contract (binary + data tree + placeholder-only qualified envs). This control exists only so the two checks' findings can be compared, never to duplicate seed-contract-check.yaml's enforcement. | minor | seed | platform-infrastructure | active |
| DS-0013 | The `--capabilities` the caller declares MUST match what the repo structurally contains: `db-owner` iff go.mod requires a `*-core-postgres` module; `seed` iff `cmd/seed` exists; `backfill` iff `cmd/backfill` exists; `canary` iff `cmd/canary` exists. | critical | all | platform-architecture | active |
| DS-0014 | No `sqlc generate`, `protoc`/`buf generate`, `swag init`, or `openapi-generator` may run inside the Dockerfile. Generated code is committed; the image only compiles it. | critical | all | platform-architecture | active |
| DS-0015 | Use `COPY`, never `ADD` (ADD's implicit remote-URL-fetch and auto-extract behavior is unpinned, unaudited functionality this standard does not permit). | minor | all | platform-security | active |
| DS-0016 | A Dockerfile MUST NOT declare an ARG outside the set named in dockerfile-version-matrix.yaml `dockerfile_args` for anything that pins a tool/image/language version. | major | all | platform-infrastructure | active |
| DS-0017 | Private Go module credentials MUST be supplied via `--mount=type=secret,id=gh_token` and MUST NOT appear as a plain `ARG`/`ENV` or be baked into any layer. | critical | all | platform-security | active |
| DS-0018 | `apk add` in the builder stage installs only from {ca-certificates, git, tzdata}; in the runtime stage, only from {ca-certificates, tzdata, wget}, plus the packages runtime_package_exceptions lists for the caller's own repository. Any other package requires an ADR amendment (recorded in the version matrix and mirrored in this catalog's runtime_package_exceptions). | minor | all | platform-security | active |
| DS-0019 | Every `-lang=go<X>` compiler flag in the Dockerfile MUST resolve to the level in scripts/go-image-language-level (mirrors `dockerfile_args.GO_LANG_VERSION` in dockerfile-version-matrix.yaml). It may be written literally or through the GO_LANG_VERSION ARG, but an ARG MUST carry a default. A Dockerfile with no `-lang` flag passes. | major | all | platform-infrastructure | active |

<!-- END dockerfile-standard-controls -->

## Documentation governance (one contract for every governed docs repo)

Policy SSOT (in `coderaxis/core-docs`): `ADR-0081` (Centralized, reusable
documentation-governance CI).
Implementation: [`scripts/check-docs-governance.py`](scripts/check-docs-governance.py) run by
[`docs-governance.yaml`](.github/workflows/docs-governance.yaml) against every governed docs repo,
and self-checked by the `docs-governance` job in this repository's own
[`ci.yaml`](.github/workflows/ci.yaml) on
every change to the catalog / checker / fixture. Static analysis only — no repo code is executed.

Every governed documentation repository (the shared-engine `core-docs`, and each client
`*-platform-docs`) carries only a thin caller:

```yaml
# .github/workflows/docs-governance.yaml
on:
 pull_request:
 paths: ["**/*.md", "catalog/**", "generated/**", "governance/**", ".github/workflows/docs-governance.yaml"]
 push: { branches: ["**"] }
 workflow_dispatch: {}
permissions:
 contents: read
jobs:
 docs-governance:
 uses: coderaxis/ci-workflows/.github/workflows/docs-governance.yaml@v1
 with:
 docs_root: . # a docs-in-monorepo repo passes its subdir, e.g. docs/core-docs
 # fail_on: major # default; tighten to `minor` once a repo is clean
```

**Shared logic, per-repo data.** The checker logic is central and identical; a repo owns only its
data: `governance/OWNER_DIRECTORY.md`, an optional `governance/CLIENT_SCOPE.md`, and its
`catalog/` + `catalog/schema/`. The checker **auto-detects** capabilities — no `CLIENT_SCOPE.md`
skips client-scope isolation (so the shared engine, which legitimately names every client, is
never subject to it); no `catalog/` skips catalog governance. A repo may **extend** (never shrink)
the doc-type / doc-root vocabulary via an optional `governance/docs-governance.yaml`.

### Control catalog (policy-as-code)

The controls are declared in [`controls/docs-governance.yaml`](controls/docs-governance.yaml) —
same policy-only-catalog / evolvable-detector split as `controls/delivery-model.yaml`. Each
control carries `applies_when` (`always` | `client-scope` | `catalog`); a control is skipped when
its capability is absent. **critical/major** controls fail CI; **minor** controls are advisory
(`--fail-on`). Catalog schema + generated-artifact drift (**DOC-0010**) is domain-specific and is
**delegated** to the repo's own `scripts/build_catalog.py --check` invoked by the workflow, never
re-implemented centrally. Control IDs (`DOC-NNNN`) are **stable and permanent**. The table below is
**generated** from the catalog (drift-gated via `--verify-docs`):

<!-- BEGIN docs-governance-controls (generated: scripts/check-docs-governance.py --write-docs) -->

_Generated from `controls/docs-governance.yaml` by `scripts/check-docs-governance.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Scope | Applies when | Owner | Status |
| ------- | ------ | -------- | ----- | ------------ | ----- | ------ |
| DOC-0001 | Every Markdown document under a governed doc root that carries YAML frontmatter must open and close its `---` fence, parse as a YAML mapping, contain no tab characters, and declare every required key (owner, status, last_reviewed, review_cycle, related_services, related_rfcs, related_adrs) with the correct type. | critical | document | always | platform-architecture | active |
| DOC-0002 | Each governed document's `owner` must be a slug defined in governance/OWNER_DIRECTORY.md. Template documents (under a templates/ path) are exempt. | critical | document | always | platform-architecture | active |
| DOC-0003 | `status`, `review_cycle`, and (when present) `doc_type`, `tier`, `service_tier`, `criticality` must be drawn from the platform's controlled vocabularies, and `last_reviewed` must be an ISO (YYYY-MM-DD) date. A repo may EXTEND doc_type/doc_roots via its optional docs-governance config, never shrink the shared vocabulary. | major | document | always | platform-architecture | active |
| DOC-0004 | related_services / related_rfcs / related_adrs must each be declared exactly once, in block-list style (`key:` followed by ` - item` lines) or empty `[]`. Legacy singular keys (related_rfc, related_adr) are forbidden. | major | document | always | platform-architecture | active |
| DOC-0005 | When any related_* frontmatter list is non-empty, the document body must contain a "Related Docs" section that links each referenced item. | major | document | always | platform-architecture | active |
| DOC-0006 | A decision record with status `superseded` must declare `superseded_by`; declaring `superseded_by` implies status `superseded`; and `supersedes`/`superseded_by` must be reciprocal and reference decision records that exist. | major | decision-record | always | platform-architecture | active |
| DOC-0007 | A document whose `review_cycle` is quarterly/semiannual/annual must have been reviewed within that window (today <= last_reviewed + cycle window + grace). `event-driven` docs have no calendar SLA and are exempt. | minor | document | always | platform-infrastructure | active |
| DOC-0008 | In a repository that declares client scope (governance/CLIENT_SCOPE.md), no document may contain a forbidden sibling-client term (whole-word, case-insensitive) listed in that policy's `client_scope.forbidden_terms`. | critical | repository | client-scope | platform-security | active |
| DOC-0009 | Every slug registered in governance/OWNER_DIRECTORY.md should own at least one governed document. Advisory: unused slugs are reported, not blocked. | minor | repository | always | platform-architecture | active |
| DOC-0010 | A repository with a catalog/ directory must keep every catalog file valid against its JSON Schema, its cross-references resolvable, and its generated artifacts regenerated from source (no drift). Because the catalog domain model and its renderers are repo-specific, detection is DELEGATED to the repo's own scripts/build_catalog.py --check, invoked by the docs-governance reusable workflow - this checker never re-implements it. | critical | catalog | catalog | platform-infrastructure | active |
| DOC-0011 | Document folders are plural - adrs/, rfcs/, prds/ - never adr/, rfc/, prd/ or product/. A doc root the repository explicitly declares in extra_doc_roots must exist on disk. Default roots may be absent, since no repository carries all of them. | critical | repository | always | platform-architecture | active |
| DOC-0012 | A governed document that cites a source file in backticks must cite a path that exists, and must not append a line number. Repo-local paths are resolved against the docs repository; paths into other repositories are resolved only when the run supplies a checkout via --source-root (or the source_roots config key), and are skipped otherwise so the control never fails on an unavailable tree. | minor | document | always | platform-architecture | active |
| DOC-0013 | A document in adrs/, rfcs/ or prds/ is named PREFIX-NNNN-kebab-case-slug.md, where PREFIX agrees with the folder (ADR/RFC/PRD), NNNN is exactly four zero-padded digits, and the slug is lowercase alphanumerics separated by single hyphens. Folder READMEs, generated indexes such as ADR_INDEX.md, `_`-prefixed partials and templates/ are exempt. Supporting prose in nested subfolders (rfcs/api/, rfcs/data/docker/) is exempt unless it claims a PREFIX, so a malformed ADR-*.md is caught wherever it is filed. | critical | document | always | platform-architecture | active |
| DOC-0014 | No two documents in one documentation namespace may claim the same PREFIX-NNNN id. Uniqueness is scoped to the namespace, never across namespaces: each namespace (core-docs, and each client hub) allocates its own numbers, so core-docs ADR-0001 and a client hub's ADR-0001 are both legitimate documents and are not duplicates. | critical | repository | always | platform-architecture | active |
| DOC-0015 | A bare document citation (ADR-0069) MUST resolve to a document in the citing repository's own namespace, or to an identifier declared in governance/RESERVED_IDS.md. A qualified citation (Core ADR-0069) MUST resolve in the namespace its qualifier names. Frontmatter, fenced code blocks and markdown link targets are not citations. A peer namespace not present in the run is reported as skipped, never as passing. | major | document | always | platform-architecture | active |
| DOC-0016 | A citation that leaves its namespace MUST use that namespace's registered qualifier from controls/doc-namespaces.yaml, spelled exactly (Core, not core or core-docs), and its first mention in each document MUST additionally be a resolvable markdown link. Later mentions in the same document need only the qualifier. | major | document | always | platform-architecture | active |
| DOC-0017 | A document in adrs/, rfcs/ or prds/ MUST declare `id: PREFIX-NNNN` in its frontmatter, and that value MUST equal the identifier in its filename. The filename is authoritative when the two disagree. Documents with no identifier - standards, runbooks, hubs, indexes, templates - MUST NOT declare the key. | critical | document | always | platform-architecture | active |
| DOC-0018 | Every identifier below the highest allocated one in a namespace MUST be either an existing document or an entry in governance/RESERVED_IDS.md (reserved_ids or known_gaps). Identifiers at or above 9000 are a reserved band for transitional documents and are outside the sequence. Allocation is per namespace; namespaces never coordinate numbers. | major | repository | always | platform-architecture | active |
| DOC-0019 | A relative markdown link in a governed document MUST resolve to a file that exists, and if it carries an anchor, that anchor MUST match a heading in the target document. External URLs and template placeholders containing '{{' are out of scope. | minor | document | always | platform-architecture | active |
| DOC-0020 | Every ```mermaid block in a governed document MUST compile with @mermaid-js/mermaid-cli. Executed by the docs-governance reusable workflow, not by the Python checker. | minor | document | always | platform-architecture | active |
| DOC-0021 | Governed documents MUST pass the shared markdownlint ruleset at config/docs/.markdownlint.jsonc. A repository MAY add rules, and SHOULD NOT remove them. Executed by the docs-governance reusable workflow. | minor | document | always | platform-architecture | active |
| DOC-0022 | Governed prose MUST pass cspell using the shared configuration at config/docs/cspell.json and the shared vocabulary at config/docs/dictionaries/platform.txt. Platform-wide terms belong in the shared dictionary; a repository MAY add cspell-words.txt for terms specific to it. Code spans, fenced blocks, link targets, frontmatter and document identifiers are excluded. Executed by the docs-governance reusable workflow. | minor | document | always | platform-architecture | active |
| DOC-0023 | Every ADR MUST declare a `domain` in frontmatter, and any document that declares one MUST draw the value from the vocabulary its namespace publishes as `domain_vocabulary` in docs-governance.yaml. The vocabulary is namespace-scoped by design: the platform namespace groups decisions by architectural concern (api, messaging, security) and a client hub groups them by business domain (conversations, eventing, encryption). A value naming a component or a service rather than a concern MUST NOT be added. RFCs and PRDs are not required to declare a domain - they carry tier/capability instead - but are validated when they do. | major | document | always | platform-architecture | active |
| DOC-0024 | A namespace MAY declare `platform_concern_domains` - a closed subset of its domain vocabulary for decisions that provision or constrain the substrate rather than realizing a business bounded context (cloud account topology, infrastructure repository layout, wire transport). An ADR tagged with one of those values MUST declare `core_authority`: the platform-namespace decision ids that bind it, or an explicit empty list recording that none does. Declared ids MUST resolve in the platform namespace when it is present in the run. The key names the namespace, so ids are written bare and do not collide with the local sequence. | major | document | always | platform-architecture | active |
| DOC-0025 | A Markdown document outside the `normative_homes` list in `controls/log-schema.yaml` MUST NOT state a normative rule about log records. It cites the owning document instead. A statement is normative when it prescribes a field name, a field type, a timestamp format or timezone, a formatter, an output stream, a log level policy, a PII or redaction rule, or a Loki label or structured-metadata assignment - typically detectable by an imperative (`must`, `MUST`, `required`, `never`) within a sentence naming one of those subjects. Per-service `docs/operations/LOGGING_REFERENCE.md` files are in scope and are permitted to record only that service's configured values and its declared deviations. | major | document | always | platform-sre | active |

<!-- END docs-governance-controls -->

## Service API contract (does the service obey the contract decisions, or merely have a spec?)

`openapi-contract.yaml` already proved a service's spec exists, lints, and that the service's own
contract tests pass. Every one of those gates is opt-in via a caller-supplied command, so a service
could satisfy the workflow completely while shipping a Swagger UI, inventing its own response
envelope, hand-rolling a copy of the shared conformance suite, and committing four rival spec
files — and 37 of 38 services did at least one of those.

`scripts/check-api-contract.py` runs as an **unconditional step inside that same workflow**, with no
caller input to disable it and its catalog checked out from this repository, so a service cannot
weaken the policy it is judged by. `check-workflow-centralization.py` separately forbids forking the
workflow, so it cannot escape by keeping its own copy either.

**The ratchet is what makes it enforceable today.** Every control is a count compared against the
repo's committed `.api-contract-baseline.json`. A count that rises fails the build; a count that
holds is tolerated; a count that falls prompts a baseline rewrite. **A repo with no baseline is held
to zero**, so a service created tomorrow cannot introduce any of this, while the services already
carrying debt are frozen rather than broken. Deleting the last baseline in a repo is the moment its
migration is provably finished.

```bash
python3 scripts/check-api-contract.py path/to/service        # check
python3 scripts/check-api-contract.py path/to/service --write-baseline   # freeze / ratchet down
```

### The contract-vintage gap, and the two controls that close it

The chain behind a published spec is `proto -> generated Go -> the service's OpenAPI components`.
Two of those links were already gated and one was not, in a way no per-repo check could have found.

`platform-contracts` CI gates the first link properly: `buf lint`, `buf breaking` against the base
branch, and a codegen-drift job that re-runs the generator and diffs the committed `.pb.go` and
TypeScript output. The third link is gated per repository by the byte-exact `--check` and by API-0004.

The gap was in between. **Every service projects its `common.v1` components from its own
`platform-contracts-go` pin**, so a per-repo drift check can only ever prove internal consistency —
two services on different pins both pass while publishing different envelopes. Measured on
2026-07-29 the fleet held four concurrent pins (v0.1.0 in 13 repos, v0.2.0 in 3, v0.3.0 in 63,
v0.4.0 in 1), and `platform-shared-go`, which *hosts* the projection, was three releases behind at
v0.1.0. Concretely, `common.v1.ErrorCode` had 28 values under the engine's pin and 30 under the
reference service's: the fleet disagreed about which error codes exist, with every gate green.

Two paired controls close it, because either alone is escapable:

- **`controls/module-floors.yaml`**, enforced by `check_module_pins.py`, sets the minimum
  `platform-contracts-go` version. Below the floor is a warning on dev/staging and an error on
  preprod/prod, so a stale contract vintage cannot reach a deployed environment while the fleet is
  still being moved. A floor is a floor and not an exact pin because pinning 86 repos to one version
  would make every module release a fleet-wide breaking change.
- **API-0007** compares the spec's `common.v1.*` components byte-for-byte against
  `controls/common-v1-components.json`. That artifact is generated, never hand-written:

```bash
# from any directory outside a Go module: build the emitter at a platform-shared-go tag
go run github.com/coderaxis/platform-shared-go/platform/openapicontract/commonv1policy/cmd/emit-canonical-components@<tag> \
  > /tmp/common-v1.json
```

Build it at a tag rather than with `go run ./...` inside a checkout. The projection is a pair: the
messages come from `platform-contracts-go`, but the rules that turn them into OpenAPI live in
`platform-shared-go`. `@<tag>` resolves `platform-contracts-go` from that release's own `go.mod`
(so `source.version` is the release a service pinning that tag gets), refuses a `go.mod` carrying
`replace` directives, and stamps `platform-shared-go <tag>` into the binary's build info, from which
an emitter can write `source.projector`. Today's emitter does not write it yet, and the `_comment` it
prints still names `go run ./...`. Both are platform-shared-go changes, and neither needs a change
here. A checkout reports its own version as `(devel)` and silently
applies any `replace`, and the emitter then records the version `go.mod` requires rather than the code
it projected. Copy the output over the artifact only when the components are unchanged (a relabel),
and move the `platform-contracts-go` floor to the new `source.version` in the same change when you
relabel current. A changed projection goes through a window, described next.

The floor makes a service *depend on* a current contract module; API-0007 makes it actually *publish*
current components. API-0007 exits 2 rather than passing if the reference artifact is missing or
malformed, since a version gate that reports success because it could not find its reference is worse
than no gate.

### Moving the reference: expand, then contract

Regenerating the artifact in place is a flag day. Every service that publishes `common.v1` components
goes red the moment the new artifact reaches `@v1`, and leaving the artifact alone turns each of them
red instead as soon as it regenerates its spec at the new pin. Eleven specs publish those components
today (org-bff, platform-bff, realtime-gateway, ai, auth, communication, identity, org-service,
platform-identity, stripe-adapter and subscription), and none carries an API-0007 baseline. So the
artifact can accept **two vintages for the length of a migration**: the top-level
`components`/`source` pair is the **current** set, and at most one more set sits beside it, either
`next` (newer, being rolled out) or `previous` (older, kept briefly after promotion).

```jsonc
{
  "_comment": "...",
  "components": { "common.v1.ErrorCode": { ... }, ... },                                   // current
  "source": { "module": "github.com/coderaxis/platform-contracts-go", "version": "v0.78.0" },
  "next": {
    "components": { "common.v1.ErrorCode": { ... }, ... },
    "source": {
      "module": "github.com/coderaxis/platform-contracts-go", "version": "v0.80.0",
      // optional; written by an emitter that records its own release
      "projector": { "module": "github.com/coderaxis/platform-shared-go", "version": "v1.61.0" }
    }
  }
}
```

A file with no `next` or `previous` is exactly what the emitter prints, and it behaves as it always
did, down to the wording of every message. What an extra set changes:

- **A spec passes by reproducing one accepted set whole.** Each set is judged only on the component
  names it defines, so a service may still publish other `common.v1` messages its DTOs reach. A spec
  whose `PaginationMeta` matches `next` while its `ErrorCode` matches current fails, even though each
  component matches *some* accepted set. A spec is projected from one pin pair, and its components
  reference each other (`ErrorResponse` → `ProblemDetails` → `ErrorCode`), so a mix was produced by
  no release. It describes a wire that no single build emits, and in practice it means the spec was
  only partly regenerated or was edited by hand. The failure lists, for each component, which set it
  matches and which it differs from. The count frozen by the ratchet is the distance to the
  *nearest* set.
- **The artifact is validated before any service is judged.** At most one extra set. Both
  `platform-contracts-go` versions must be stable `vX.Y.Z` tags from the same module, and so must any
  recorded projector version. Sets are ordered on the (contracts, projector) pair: `next` must be
  newer than current and `previous` older. A newer contracts release orders two sets on its own. Two
  sets on the *same* contracts release are ordered only when both record `source.projector`. That is
  the case of a projection change that ships in `platform-shared-go` alone, such as a new `required`
  list on `Meta`. The projector may not move against the contracts release. The extra set must
  project something different from current. A misspelt member name is an error, not an ignored key.
  Any violation exits 2.
- **The floor must name an accepted set that is not `next`.** `ci.yaml` runs
  `check-api-contract.py --verify-floor controls/module-floors.yaml --base-from-event`. The
  `platform-contracts-go` floor must equal the version of current, or of `previous` during the grace
  after a promote. With one set that is the rule this repository always had: floor ==
  `source.version`. It is membership, not "at most current". The floor is the version every
  repository is required to pin, so a repository pinned exactly at it has to project components some
  accepted set reproduces. A floor above current, below the oldest set, or between the two admits a
  pin that produces none of them, and fails. A stale floor fails as it always did. The floor also must
  not name `next`. A floor there fails the pin policy for every repository that has not bumped yet,
  which are the repositories the window exists to let bump one at a time. That failure is strict on
  preprod/prod, and on the consumer bump PRs `bump-module-pin` opens against `main`. Two consequences
  shape the procedure below. A window **closes only with the floor on current**, raised before the
  close or in the same change. And a floor raised onto a promoted set comes back down in the change
  that rolls the promote back. The floor keeps no history of its own and needs no rollback
  declaration: it can only name a set the artifact accepts, and the artifact is held against the last
  release. Versions that cannot be ordered, such as an unrecorded `unknown`, must be equal.
- **Every change is held against the last release.** On its own, a file can look well-formed while
  carrying a hand-added `previous`, with the floor pointed at it, and only history shows it was never
  promoted. So the artifact is compared with the newest release tag (`vX.Y.Z`) the checked-out
  commit contains, which is what `@v1` consumers run. Two places run that comparison. CI runs
  `--verify-floor controls/module-floors.yaml --base-from-event` on every push and pull request.
  `release.yaml` runs `--base <the tag it bumps from>` before it moves `@v1`. A change may make
  **exactly one** of these steps:

  | Step | Last release → head | Produced by |
  | --- | --- | --- |
  | stage | `{current}` → `{current, next}` | `--stage-next` |
  | abandon | `{current, next}` → `{current}` | `--drop-set next` |
  | promote | `{current, next}` → `{next as current, current as previous}` | `--promote-next` |
  | close | `{current, previous}` → `{current}` | `--drop-set previous` |
  | relabel | same sets, byte-identical components, provenance not moving backwards | emitter output copied over a set whose components did not change |
  | demote | `{current, previous}` → `{previous as current, current as next}` | `git revert` of a promote |
  | reopen | `{current}` → `{current, previous}`, where `previous` is the grace set the last release before the close carried beside this current | `git revert` of a close |

  Everything else fails and names what it saw. That covers a `previous` that was neither current in
  the last release nor the set a close dropped, current replaced in place (during a window that would
  also discard `next`), current rolled back without keeping the promoted set, and two steps in one
  change such as stage-then-promote. The two rollbacks need no declaration. A demote accepts exactly
  the sets the release did. A reopen readmits only what a close dropped, as a release carried it,
  and releases, not commits, are what count: commits between two releases never reached the fleet.
  A projection that was replaced in place, as every regeneration was before windows existed, left
  no grace release. It cannot be copied back in from history: release v1.15.3 was on contracts
  v0.4.0, and it stays out. The floor rule above applies to every step's result, so a rollback moves
  the floor to a set it readmits, and that needs no declaration.

  Why the last release and not the commit a change lands on: `api-contract` is not a required check
  on `main` (the ruleset only forbids force pushes and deletion), and `release.yaml` releases a commit
  once CI passes for *that* commit. Held against its before-SHA, a forbidden change that turned CI red
  once would be released inside the next, unrelated commit, which reads as "unchanged". Held against
  the last release, it stays red on every later commit until it is reverted, and `release.yaml`
  refuses to move `@v1` over it either way. The same rule makes each step reach the fleet before the
  next one can be released. A step that has landed but is not released yet counts toward the next
  change, so a promote merged right behind its stage stays red. Wait for the stage's release, then
  re-run CI and Release for the promote commit. A run on `main` is never cancelled by the next
  merge (it queues behind it), so every merged commit gets its own CI verdict and Release. Only a clone
  with no release tag in its history, such as a test fixture, falls back to the event:
  `pull_request.base.sha`, a push's before-SHA, or the merge base with `main`. A base that lacks a
  usable artifact is held against the last commit before it that had one, never treated as new. A
  schedule or dispatch run in such a clone describes no change, so only the floor rule applies there.
- **Output is canonical.** `--stage-next`, `--promote-next` and `--drop-set` each validate their
  result before writing it, byte-identical to the emitter's canonical JSON. Each set keeps the
  emitter's `_comment` for its own vintage, so a window that opens, promotes and closes leaves exactly
  the bytes the emitter prints for the new vintage, even when the comment text changed between the two
  releases. `git revert` of any step restores the bytes before it.
- **A staged set is trusted on review.** The checker verifies a set's shape, its order against current,
  and its history. It does not verify that the components are really what the emitter prints for the
  `source` the set names, and the emitter does not record `source.projector` yet. A hand-edited
  `next` labelled with a newer version would pass here, and then fail every service regenerated from
  the real pin. So a reviewer of a stage commit re-runs step 1's emitter command at the tag the author
  names and compares the staged set with its output. This must print nothing:
  `diff <(jq -S '.next | {components, source}' controls/common-v1-components.json) <(jq -S
  '{components, source}' /tmp/common-v1-next.json)`.

Each step below is one reviewed commit to this repository. `release.yaml` moves `@v1` onto a commit
that lands on main once CI passes for it and the step check above holds against the previous release,
so each step reaches the fleet within minutes. Land the next step only after that release is out:

| Step | Command (in this repository unless noted) | Fleet effect |
| --- | --- | --- |
| 1. Add next | Tag `platform-contracts-go` vM, then tag a `platform-shared-go` vN whose `go.mod` requires vM. Build the emitter at vN from outside any module (`go run github.com/coderaxis/platform-shared-go/platform/openapicontract/commonv1policy/cmd/emit-canonical-components@vN > /tmp/common-v1-next.json`). Then, here: `python3 scripts/check-api-contract.py --stage-next /tmp/common-v1-next.json`. Leave the floor on current: it may never name `next`. | Nothing goes red. Every service keeps passing on current and may now pass on next. |
| 2. Repos bump one by one | In each service, in **one** PR: bump `platform-contracts-go` to vM **and** `platform-shared-go` to vN (the exact pair next was staged from), regenerate `docs/openapi.json`, then push. API-0007 reports `match the next vM proto projection`. A `bump-module-pin` PR that moves only one of the two modules projects a third shape. If the projection change lives in the module it did not move, API-0007 fails that PR, so fold the two bumps together. | A spec on neither set, or on a mix of both, fails and names both sets. Track progress with `python3 scripts/check-api-contract.py <service roots…> --format json` and read each API-0007 `evidence`. |
| 3. Promote next to current | When no service still reports `current`: `python3 scripts/check-api-contract.py --promote-next`. Leave the floor on the old version, which is now `previous`, or raise `min:` for `platform-contracts-go` in `controls/module-floors.yaml` to vM in the same commit or a later one. | Still nothing goes red: the old set stays accepted as `previous`, and a floor that names it is valid. A raise fails the pin policy for every module pinned below vM. |
| 4. Close | `python3 scripts/check-api-contract.py --drop-set previous`, with `min:` for `platform-contracts-go` set to vM in the same commit if step 3 did not raise it. Then `--verify-floor controls/module-floors.yaml --base-from-event`, which holds the working tree against the last release as CI will. | The artifact is byte-identical to the emitter's output for the new vintage. This is the contract step: a service still publishing the old set now fails API-0007, and every module pinned below vM fails the pin policy. A close that leaves the floor on the dropped version fails `--verify-floor` as a stale floor. |

The floor raise is what a close costs the fleet beyond API-0007. Every module pinned below the new
floor fails the pin policy, strictly on preprod/prod and on the consumer bump PRs `bump-module-pin`
opens against `main`, whether or not it publishes a spec. So close a window when the fleet has been
moved (module-floors.yaml, "RAISING A FLOOR"). Until then the window stays in grace, the floor may
stay on `previous`, and a new window cannot open.

To abandon a window before step 3 (for example, the new projection turns out to be wrong), run
`python3 scripts/check-api-contract.py --drop-set next`. That restores the previous bytes exactly;
the floor never left current. To roll back step 3 or step 4 after it was released (a straggler
outside the known publishers went red, say), `git revert` that commit: a reverted promote is a demote
and a reverted close is a reopen, and both pass. Reverting a close that raised the floor also restores
the floor to `previous`. Reverting a promote whose floor raise to vM landed in a later commit needs
that raise reverted in the same change, because vM is `next` again. A second window cannot open
while `next` or `previous` is present, so the fleet never accepts more than two vintages at once.

### Control catalog (policy-as-code)

Generated from `controls/api-contract.yaml`, drift-gated via `--verify-docs`:

<!-- BEGIN api-contract-controls (generated: scripts/check-api-contract.py --write-docs) -->

_Generated from `controls/api-contract.yaml` by `scripts/check-api-contract.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Scope | Applies | Owner | Status |
| --- | --- | --- | --- | --- | --- | --- |
| API-0001 | No runtime Go source may import swaggerpolicy or gin-swagger, call openapiroutes.Register*, carry a `swagger` build tag, or register a /swagger or /api/docs route. The contract reaches consumers through the API Contract Registry and the API Portal's per-environment mirror, never from the service process. | critical | source | always | platform-architecture | active |
| API-0002 | docs/ may contain openapi.json (generated), openapi.base.json (authored metadata only), and the operationId lock and schema. Any other openapi*.json is a rival spec and is prohibited. | major | spec | always | platform-architecture | active |
| API-0003 | A test that validates live traffic against the OpenAPI document must import platform/openapicontract/conformance. Driving kin-openapi directly - constructing a gorillamux router or calling openapi3filter.ValidateResponse - is a hand-rolled copy of the shared suite and is prohibited. | major | source | http-api | platform-architecture | active |
| API-0004 | Every 2xx JSON response must reference common.v1.SuccessResponse and every 4xx/5xx JSON response must reference common.v1.ErrorResponse. The envelope is owned by proto/common/v1 and is not redefinable per service. | critical | spec | http-api | platform-architecture | active |
| API-0005 | Every operation carries a unique operationId, and the service commits docs/openapi.operationids.lock.json recording each id with the version that introduced it, its deprecation state, and its visibility. | major | spec | http-api | platform-architecture | active |
| API-0007 | The common.v1.* components in the service's spec must be byte-identical, as a whole, to one accepted projection in controls/common-v1-components.json: the current set, or the next or previous set the artifact carries while the projection moves between two platform-contracts-go vintages. A spec mixing components from two accepted sets matches neither. Every set is generated from the proto SSOT by commonv1policy and carries the version it was projected from. The platform-contracts-go floor in controls/module-floors.yaml must equal the version of the current set or, during the grace after a promote, the previous set - never next, and never a stale version no accepted set carries - so a service pinned at the floor projects a set this control accepts. A service publishing no common.v1 components is governed by API-0004 instead, not failed twice here. | major | spec | http-api | platform-architecture | active |
| API-0006 | cmd/server/swagger_main.go and any other swaggo annotation source is prohibited. The canonical generator reflects Go types through the shared contract engine. | minor | source | always | platform-architecture | active |
| API-0008 | A GET returning a single mutable resource must declare a strong ETag response header, and a PUT, PATCH or DELETE on such a resource must declare the If-Match request header together with 412 Precondition Failed and 428 Precondition Required responses. | major | spec | http-api | platform-architecture | active |
| API-0009 | Runtime code that sets Cache-Control with a directive permitting storage must set Vary in the same handler, naming every request header the body depends on, including Authorization when the response is authenticated. A no-store response needs no Vary, and neither does a response that is genuinely identical for every caller and marked public. | major | source | always | platform-architecture | active |
| API-0010 | X-RateLimit-* response headers are prohibited. A rate-limited response carries the standard rate-limit fields, and a 429 also carries Retry-After. | major | source | always | platform-architecture | active |
| API-0011 | An operation using the PATCH method must declare application/merge-patch+json or application/json-patch+json as a request media type, and must not declare bare application/json. | major | spec | http-api | platform-architecture | active |
| API-0012 | An operation whose handler honours Idempotency-Key must declare that header as a parameter, and must declare whether it is required. | major | service | http-api | platform-architecture | active |
| API-0013 | docs/openapi.json must declare the OpenAPI version this platform has pinned. The pinned value is 3.0.3 and is owned by RFC-0038 section 1. | critical | spec | http-api | platform-architecture | active |
| API-0014 | Runtime code that makes an outbound HTTP request must use the shared instrumented client or transport. http.DefaultClient, http.Get/Post/Head and a bare &http.Client{} literal are prohibited in runtime code. | major | source | always | platform-architecture | active |
| API-0015 | A repository serving a browser-reachable surface must set Strict-Transport-Security, X-Content-Type-Options, Referrer-Policy and Permissions-Policy, and must set Content-Security-Policy if it serves HTML. | major | source | http-api | platform-architecture | active |

<!-- END api-contract-controls -->

## Workflow centralization (are the central workflows actually being used?)

Every catalog above governs what a central workflow **does** once it is called. None of them asks
whether a repository **calls** it at all — so a repo could keep an entire bespoke implementation of a
workflow published here and violate nothing, because all the controls are scoped to the reusable
workflow rather than to its adoption. Centralization was a convention, and conventions decay
quietly: the local copy keeps passing while the central version gains a check or a fix, so the repo
runs an older policy than the fleet believes it runs, and CI being green is exactly what hides it.

[`controls/workflow-centralization.yaml`](controls/workflow-centralization.yaml) closes that gap for
the part of the boundary that is unambiguous. The central set is **derived**, not listed: any
workflow here that declares `on.workflow_call` is automatically in scope, so publishing or retiring
a reusable workflow needs no edit to the catalog.

```bash
# check one repo, or many
python3 scripts/check-workflow-centralization.py path/to/repo
python3 scripts/check-workflow-centralization.py ../services/*/*  --format json

# regenerate the control table in this README from the catalog
python3 scripts/check-workflow-centralization.py --write-docs README.md
```

What it deliberately does **not** claim: WFC-0001 matches on workflow filename, which is a strong
signal with no false positives across the current fleet but is not proof — a repo that reimplements a
central workflow's logic under an unrelated name is not detected. It also does not assert that every
repo must call every published workflow, since applicability is a property of the repo (a docs repo
has no schema to check) and a required-adoption matrix would duplicate the archetype registry
(ADR-0064). The narrower rule is provable: if you keep your own copy of something published here,
that is drift.

There is still no ADR defining the intended **scope** of fleet-wide CI centralization — which
workflow families belong here and which are legitimately per-repo. ADR-0081 covers documentation
governance only. These controls enforce the boundary that is already clear and stay silent on the
open question.

### Control catalog (policy-as-code)

<!-- BEGIN workflow-centralization-controls (generated: scripts/check-workflow-centralization.py --write-docs) -->

_Generated from `controls/workflow-centralization.yaml` by `scripts/check-workflow-centralization.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Scope | Owner | Status |
| ------- | ------ | -------- | ----- | ----- | ------ |
| WFC-0001 | A consumer repository MUST NOT contain a workflow whose filename matches a workflow that coderaxis/ci-workflows publishes as reusable (`on.workflow_call`) unless that workflow is a caller of it — that is, unless it contains `uses: coderaxis/ci-workflows/.github/workflows/<name>@<ref>`. | major | caller-workflow | platform-infrastructure | active |
| WFC-0002 | A call to a coderaxis/ci-workflows reusable workflow MUST reference a major version tag (`@v1`, `@v2`, ...). It MUST NOT reference a branch (`@main`), an exact patch tag (`@v1.6.0`), or a commit SHA. | major | caller-workflow | platform-infrastructure | active |
| WFC-0004 | A job whose `uses:` targets a reusable workflow MUST grant, at job level, every permission that the called workflow declares at its own workflow level, at or above the declared access (`write` satisfies `read`; `read` does not satisfy `write`). A job that declares no `permissions:` block inherits the calling workflow's, and that inherited set is what is checked. | critical | caller-workflow | platform-infrastructure | active |
| WFC-0005 | A repository MUST NOT contain a workflow that performs a dependency bump, nor one that subscribes to a `repository_dispatch` event of the form `<module>-released`. Version propagation is performed by the central release, which resolves consumers from the platform artifact graph and opens the pull request directly. | major | caller-workflow | platform-infrastructure | active |
| WFC-0006 | A repository's `.github/workflows` directory MUST contain only `ci.yaml`, `release.yaml`, workflows that the repository itself PUBLISHES as reusable (`on.workflow_call`), and thin callers - a file named after a workflow this platform publishes that does nothing but call that same workflow. Any other workflow file is a finding, whether or not its behaviour duplicates something central. Every YAML file on the platform MUST use the `.yaml` extension; `.yml` is a finding on its own, independent of the filename. | major | caller-workflow | platform-infrastructure | active |

<!-- END workflow-centralization-controls -->

## Service ports (`controls/service-ports.yaml`)

RFC-0007 §10 lists four checks CI "MUST verify" and calls a checker for them "a required lane, not
advisory". Measured 2026-08-21, one of the four was built — twice, deliberately — and three were not:

| §10 check | Enforced by | Where |
| --- | --- | --- |
| 3, application code | `ARCH-0010` in `inboxxhq-architecture-check` (Error, baselined) | `service-ci.yaml`, per repo |
| 3, Kubernetes manifests | `scripts/check-service-addressing.py` in `inboxxhq-infra` (ratcheted) | its own `service-addressing.yaml` |
| 1, 2, 4 | [`scripts/check-service-ports.py`](scripts/check-service-ports.py) | [`service-ports.yaml`](.github/workflows/service-ports.yaml) |

The irony is worth naming, because RFC-0007 records it about the scheme this one replaced: §12's
stated evidence for withdrawing the previous per-service port registry is that its collision guard
"does not exist" and "the enforcement the registry depended on was never built". The replacement then
specified four checks of its own and shipped three unbuilt.

**It needs a workspace, not a repository.** Every defect worth catching here is a disagreement
*between* repositories — the manifests are in `inboxxhq-infra`, the Dockerfiles and service contracts
in the service repos, the registry every caller resolves through in `platform-shared-go`, and the
`canonical_port` in core-docs' catalog. A per-repo gate can only confirm a repository agrees with
itself, which is the one thing that was never wrong: all 44 services are internally consistent today,
and 39 of them are consistent about a number the standard withdrew.

```bash
# against an assembled workspace (the layout service-ports.yaml builds)
python3 scripts/check-service-ports.py --workspace /path/to/workspace

# freeze today's findings, or regenerate this README's table
python3 scripts/check-service-ports.py --workspace /path/to/workspace --write-baseline
python3 scripts/check-service-ports.py --write-docs README.md
python3 scripts/test_service_ports.py
```

`--workspace` may also be the microservices hub itself, in its category-first layout, its owner-first
one (`core/` plus one folder per client) or anywhere in between. [`scripts/hub_layout.py`](scripts/hub_layout.py)
finds each tree in either, counts a repository and its compat link once, and keeps every reported path
in the legacy spelling the baseline uses. The record-kind, contract-classification and log-schema
checkers read the hub the same way; `scripts/test_hub_layout.py` holds all of them to it.

Two things it deliberately does **not** do.

**SP-0007 does not enforce the `*_SERVICE_URL` prohibition, it only counts it.** The two existing
halves share one deliberately-wide pattern precisely so they cannot disagree about what is forbidden;
a third independent hard gate would be a third copy of that pattern to keep in step, and drift
between copies of a fact is the failure RFC-0007 §12 records. This is the same relationship DS-0012
has with `seed-contract-check.yaml`.

**SP-0006 does not assert the RFC-0007 §4.1 constants.** Written as §10 originally stated it — "no
service declares a port other than the §4 constants" — that control fails on 39 of 40 services on the
day it lands, and a permanently-red lane is a lane somebody switches off. It carries
`status: deferred`: reported on every run, never enforced, promoted to `active` by the post-procedure
in `docs/core-docs/playbooks/service-port-migration.md`. The controls that *are* enforced assert
**agreement** instead — every place a service's port is written says the same thing, and that thing is
what its Kubernetes Service publishes. During a 39-service migration that is the stronger control:
agreement is exactly the invariant RFC-0007 §11 says a service must not break, and it is what makes
each step verifiable before it ships.

**All four listeners RFC-0007 §4.1 names are asserted, which took three more controls.** The first
revision covered HTTP and gRPC in three places each, metrics in two, and pprof nowhere — pprof is
absent from every Service on purpose (§9 keeps it on 127.0.0.1), and absent from the manifests was
being read as nothing to check. SP-0008 asserts the constant *and* the absence, so a
`containerPort: 6060` that would make a heap-dump surface reachable in-cluster is a finding rather
than a one-line manifest edit that reads like any other port. SP-0010 asserts what makes metrics
continuity free: every `ServiceMonitor` selects by port *name*, which §9 states is a requirement and
not an observation. SP-0009 asserts the thing the whole local/Kubernetes split rests on — that
`localPorts` is a table of its own, complete and collision-free — because until 2026-08-21 both
branches of `Resolve` read one table generated from the manifests, and the first service to publish
8080 in the cluster would have made 8080 its port on every laptop too.

`controls/service-ports-baseline.json` freezes what was open on 2026-08-21 — the 321 manifest
address entries the infra ratchet already owns, and eight `PPROF_PORT` values on two services that
clear when those services migrate. Counts may only fall, and every entry carries a reason and the
migration phase that clears it.

### Control catalog (policy-as-code)

<!-- BEGIN service-ports-controls (generated: scripts/check-service-ports.py --write-docs) -->

_Generated from `controls/service-ports.yaml` by `scripts/check-service-ports.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Owner | Status |
| ------- | ------ | -------- | ----- | ------ |
| SP-0001 | For every service, each overlay's `containerPort` MUST be published by the service's Service, each liveness/readiness probe port MUST be one of that overlay's `containerPort`s, every `spec.ports[].port` MUST equal its `targetPort`, and each `PORT`/`GRPC_PORT`/`METRICS_PORT` environment value MUST equal the port the Service publishes FOR THAT CONCERN — not merely one of the ports it publishes. | critical | platform-infrastructure | active |
| SP-0002 | Every service's published HTTP and gRPC ports MUST equal the entry for it in platform-shared-go/platform/servicediscovery/ports.generated.go. | critical | platform-architecture | active |
| SP-0003 | No service may publish or bind a port reserved to platform infrastructure by RFC-0007 §3 (80, 443, 3000, 9090, 9091, 9093, 3100, 3200, 4317, 4318, 9095, 5432, 6379, 8500). | major | platform-infrastructure | active |
| SP-0004 | Every port named by a Dockerfile's `EXPOSE` or `HEALTHCHECK` MUST be one the service itself publishes. A port belonging to a different service is a violation regardless of whether the two agree on anything else. | major | platform-infrastructure | active |
| SP-0005 | A service's `service.contract.yaml` ports and its core-docs catalog `canonical_port` MUST equal what its Kubernetes Service publishes, and MUST NOT name a port allocated to another service. | major | platform-architecture | active |
| SP-0006 | Every service's Kubernetes `spec.ports[].port`, `targetPort`, `containerPort` and probe ports MUST be 8080 (HTTP), 50051 (gRPC) and 9464 (metrics). | critical | platform-architecture | active |
| SP-0008 | Any `PPROF_PORT` a deployment sets MUST be 6060, and no service may publish pprof from its Kubernetes Service or bind it as a `containerPort`. | major | platform-infrastructure | active |
| SP-0009 | `ports.generated.go` MUST declare a `localPorts` table holding a distinct HTTP and gRPC port for every service in `clusterPorts`. | critical | platform-architecture | active |
| SP-0010 | Every `ServiceMonitor` endpoint MUST select its target by port name (`port: metrics`) and MUST NOT name a port number. | major | platform-infrastructure | active |
| SP-0012 | A Deployment MUST name the HTTP bind port `PORT`. `HTTP_PORT` is a retired spelling (RFC-0007 §3, SYNC-019) and MUST NOT appear. | critical | platform-architecture | active |
| SP-0011 | A service whose code calls `servicediscovery` MUST require platform-shared-go v1.48.0 or later, the first release whose registry answers cluster resolution with the RFC-0007 §4.1 constants rather than a generated per-service port. | critical | platform-architecture | active |
| SP-0007 | A Kubernetes manifest SHOULD NOT define a `*_SERVICE_URL`, `*_GRPC_ENDPOINT` or related address variable. This is intentionally ADVISORY: inboxxhq-infra's scripts/check-service-addressing.py is the authoritative, hard-enforcing ratchet for manifests, and ARCH-0010 in inboxxhq-architecture-check is the authoritative Error- severity gate for application code. This control exists only so the three can be compared, never to duplicate their enforcement. | minor | platform-architecture | active |
| SP-0013 | `localports.yaml` MUST exist and give every service an `http`, `grpc` and `metrics` port; no entry may be a §4.1 cluster constant or a §3 reserved port; no two services may share a non-zero port within a concern; and `ports.generated.go`'s `localPorts` table MUST agree with it. | critical | platform-architecture | active |
| SP-0014 | Where a repository has an `env.example`, its `PORT`, `GRPC_PORT` and `METRICS_PORT` MUST equal that service's entry in `localports.yaml`. | major | platform-architecture | active |
| SP-0015 | `service.contract.yaml` MUST NOT carry a `port` under `dependencies.services[]`, nor an `observability.metrics.port`. A contract's ports belong in its `ports:` block. | major | platform-architecture | active |
| SP-0016 | A gateway's `service-registry.yaml` MUST NOT carry `port`, `grpc_port`, `metrics_port` or `http_port` on any entry. | critical | platform-architecture | active |
| SP-0017 | In `config/environments/`, a Kubernetes environment's `server.port` MUST be 8080 and MUST NOT be a §3 reserved port; `local.yaml` MUST be that gateway's §4.2 local port. | critical | platform-infrastructure | active |
| SP-0018 | No two directories under `services/*/*` or `gateways/*` may resolve to the same service name, unless one is a linked git worktree of the other. Every claimant directory is read by the controls here, worktrees included. | major | platform-infrastructure | active |
| SP-0019 | No service repository may carry its own `k8s/`, `kubernetes/` or `deploy/k8s/` manifests. The deployed set is `inboxxhq-infra services/<service>/`. | major | platform-infrastructure | active |

<!-- END service-ports-controls -->

## CI identity (`controls/ci-identity.yaml`)

Guards the GitHub-OIDC `sub` patterns in the Terraform trust policies that let CI assume AWS roles.

GitHub's immutable `sub` claim embeds numeric owner and repository ids —
`repo:OWNER@OWNER-ID/REPO@REPO-ID:ref:...` — and a repository adopts that format when it is created,
renamed or transferred. A policy matching only the older name-based spelling therefore stops admitting
a repository at the moment somebody renames it, with no change to the policy and no signal until a
deploy fails somewhere else. That has cost four separate outages here, each found by the outage rather
than by a check, and the first fix was applied to one role while three others with identical exposure
sat in the same directory.

Two things these controls deliberately do not claim. They read Terraform **source**, so a green result
says the configuration is right, not that the account is — and those have differed here, since one
earlier fix was applied with `aws iam update-assume-role-policy` before its Terraform landed.
Detecting that needs AWS read access and is a separate control. They also parse text rather than
evaluating HCL, so a construct the checker cannot decompose is reported rather than skipped: a
credential boundary it cannot read is not evidence that the boundary is sound.

```bash
./scripts/check-ci-identity.py path/to/inboxxhq-infra
./scripts/check-ci-identity.py path/to/repo --format json
```

### Control catalog (policy-as-code)

<!-- BEGIN ci-identity-controls (generated: scripts/check-ci-identity.py --write-docs) -->

_Generated from `controls/ci-identity.yaml` by `scripts/check-ci-identity.py --write-docs` — do not edit by hand._

| Control | Policy | Severity | Scope | Owner | Status |
| ------- | ------ | -------- | ----- | ----- | ------ |
| CID-0001 | Every `token.actions.githubusercontent.com:sub` condition MUST offer at least one pattern in the immutable-identifier spelling — an owner segment carrying `@<owner-id>`. The classic name-only spelling MAY remain alongside it, and generally should, because repositories created before 2026-07-15 keep emitting it until they are renamed, transferred or opted in. | major | terraform | platform-infrastructure | active |
| CID-0002 | Within one `sub` condition, the set of subject suffixes (everything after the repository segment — `ref:refs/heads/main`, `pull_request`, `environment:production`) reachable under the classic spelling MUST equal the set reachable under the immutable spelling. | major | terraform | platform-infrastructure | active |
| CID-0003 | In an immutable-spelling pattern the owner id MUST be a pinned value — literal digits, or an interpolation of a variable holding them. `@*` in the owner segment is a finding. | critical | terraform | platform-infrastructure | active |
| CID-0004 | The repository segment of an immutable-spelling pattern MUST be either `*` (the role trusts the owner's repositories collectively) or `*@<pinned-repo-id>` (the role trusts exactly one repository). A literal repository name in that segment is a finding, whether the id beside it is pinned, wildcarded or absent. | critical | terraform | platform-infrastructure | active |

<!-- END ci-identity-controls -->

## Run triage (`controls/run-triage.yaml`)

Tells a job GitHub **refused to start** apart from a gate that ran and failed.

On 2026-08-11 the organisation's Actions budget was reached with `prevent_further_usage: true`, and
between 07:33:15Z and 08:01:11Z GitHub declined to dispatch 121 jobs across 24 repositories. Eight
port-drift pull requests opened inside that window each reported the same failing step — `Resolve
service identity` — and each went green on rerun. Eight identical failures is a strong argument for a
defect in the resolver, and it was read as one for most of a day.

It was not. `resolve` is the root of `service-ci.yaml`'s job graph, so on a freshly triggered run it is
the only job that even attempts to start; everything else is then marked `skipped` for a "failed"
dependency. The refused job is whichever job tried to start inside the window, and nothing about it is
specific to identity resolution — in the same incident, `inboxxhq-voice-ai-agent-service` run
`31469306219` resolved identity successfully and then had `Build and test (go)` and `Integration
tests` refused eleven seconds later.

A refusal is distinguishable from a verdict, but only in one field. It has `conclusion: failure` like
any other failure, no log blob at all (`/logs` returns 404 `BlobNotFound`), an annotation attached to
`.github` rather than to a source file — and an **empty `steps` array**, which is written by the runner
and therefore cannot be non-empty unless the runner ran. That is the discriminator, and it is the one
signal a misleading annotation cannot forge.

```bash
# From a live run — the attempt matters, because a rerun replaces the job list on the run itself.
./scripts/classify-run-failure.py --repo OWNER/REPO --run 31471327806 --attempt 1
./scripts/classify-run-failure.py --bundle captured.json --format json
```

Exit codes are the interface: `0` means believe the red X, `75` means the attempt carries no verdict
about the commit. One genuine failure outranks any number of refusals, because a rerun will not clear
it.

**There is deliberately no retry here, and none is possible.** A refusal happens before a runner claims
the job, so `continue-on-error`, step-level retries and in-workflow loops are all unreachable — there is
no step in which to run. `Notify on failure` is refused by the same budget, so the Slack alert does not
fire either. Nothing that can be added to `service-ci.yaml` prevents this class of failure; only the
budget does. These controls make it legible, and they never excuse a job that actually ran.

## Versioning

- Consumers pin the **major** tag `@v1`, which is a moving tag updated to the latest `v1.x.y`.
- Breaking changes bump to `@v2`.
