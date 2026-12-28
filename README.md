# F1 Stats packaging

Public container packaging and releases for [viniciusmelchior/f1_2022](https://github.com/viniciusmelchior/f1_2022). The application stays upstream; this repository owns the Docker image and release workflow.

The image runs PHP-FPM and nginx as an unprivileged user on port 8080. Builds target native `linux/arm64`, pin base-image digests and verify both the upstream commit and packaging revision. Release control jobs use free GitHub-hosted `ubuntu-24.04-arm` runners. Terraform-managed `CI_RUNNER` routes PR checks to Blacksmith, and `CI_LARGE_RUNNER` routes the credential-free build to its 4-vCPU ARM pool; both variables fall back to `ubuntu-24.04-arm`. Checkouts use the Blacksmith cached mirror on Blacksmith and standard checkout on hosted runners; the image archive crosses jobs through a digest-verified GitHub artifact.

The build uses a pinned Blacksmith builder with the `f1-stats-runtime-arm64`
layer cache. A successful job commits its cache for later builds, allowing
unchanged runtime package installs to skip network downloads; the first build
is cold, and seven days without a build evicts the cache. Build logs show the
selected builder and its cache usage.

The PHP image currently omits OpenTelemetry instrumentation while authenticated
page performance is qualified; GitOps `OTEL_*` settings have no effect in this image.

## Release flow

[The release workflow](.github/workflows/f1-stats-image.yml) compares upstream `main` and the latest commit under `images/f1-stats/` with the deployed revisions. Automatic polls run only when `F1_STATS_AUTO_DEPLOY` is `true`; manual dispatch from `main` can build without publication or request publication and deployment.

1. Build and smoke-test upstream code without release secrets, then rehearse migrations against a throwaway MySQL database.
2. Pass the image archive through a GitHub artifact retained for one day to a separate publishing job, checking its SHA-256, image ID, architecture and source revision before registry login.
3. Publish an unused `<upstream sha7>-<packaging sha7>` tag and verify its image-index digest. Existing tags are never overwritten; a manual rebuild can supply a suffix.
4. Promote the digest through a reviewed GitOps change, wait for public health checks, and post `daybreaker/f1-stats-release` on the upstream commit.

Pull requests that touch `images/f1-stats/` run [the image check](.github/workflows/image-check.yml): the same build, smoke test and migration rehearsal as a release, without credentials and with its own layer cache. Merging such a change to `main` starts a production release.

The upstream commit status links to this public repository's run. A failed release opens a failure issue; a new commit or explicit manual retry starts another attempt. Promotion updates GitOps before live verification, so a verification failure can leave the new digest deployed. There is no automatic rollback, and database migrations can prevent restoring an older application image.

## Repair agent

After a failed release, the `report` job sends the run ID, run attempt and both commit SHAs to a T3 Code webhook. A T3 scheduled task then starts an agent that repairs the release ([FOUND-463](https://linear.app/daybreaker-labs/issue/FOUND-463)). Its limits are instructions in that task; GitHub does not enforce them:

- It merges its own pull request only when every check is green and the diff touches only `images/f1-stats/**` or `renovate.json`.
- It may dispatch the release again with a `tag_suffix` after a temporary publish or promote failure.
- It may open a pull request on the upstream application, and never merges there.
- It does not roll back a release that is live but unhealthy.
- It stops after two fix attempts for one upstream commit and labels the Linear issue `Needs owner action`.

The webhook URL is a credential: anyone holding it can start the agent. Keep it only in the `T3_HEAL_WEBHOOK_URL` secret of the `release` environment. Delete that secret to turn the agent off; releases and Linear issues keep working without it. A failure in the `resolve` job starts no agent, because the next poll retries it.

The request is also signed ([FOUND-473](https://linear.app/daybreaker-labs/issue/FOUND-473)). The step signs the exact body it sends with HMAC-SHA256, using the `T3_HEAL_WEBHOOK_SECRET` secret of the `release` environment, and puts it in the `X-Hub-Signature-256` header as `sha256=` followed by the hex digest. The T3 task requires that header, with the same secret, hex encoding and `sha256=` prefix. Without the secret the step sends an unsigned request, which the task rejects once it requires a signature. To roll back, turn off **Require signature** on the T3 task first, then revert the change here; the URL alone keeps protecting the task.

## Configuration

All secrets belong in the `release` environment, restricted to `main`. Only the resolve, publish, promote and report jobs reference it. The build job runs upstream code without these secrets; PR checks run tests and linters only.

| Kind | Names |
| --- | --- |
| Environment secrets | `OCIR_AUTH_TOKEN`, `F1_DEPLOY_APP_ID`, `F1_DEPLOY_APP_PRIVATE_KEY`, `F1_STATUS_APP_ID`, `F1_STATUS_APP_PRIVATE_KEY`, `LINEAR_API_KEY`, `T3_HEAL_WEBHOOK_URL` and `T3_HEAL_WEBHOOK_SECRET` (optional) |
| Repository variables | `OCIR_USERNAME`, `F1_STATS_AUTO_DEPLOY`, `CI_RUNNER`, `CI_LARGE_RUNNER` |
| Optional upstream overrides | `F1_STATS_UPSTREAM_OWNER`, `F1_STATS_UPSTREAM_NAME` |

The registry credential is dedicated to the F1 Stats image. The dedicated
`daybreaker-f1-stats-deploy` App (ID `5611521`) uses the unchanged `F1_DEPLOY_APP_*`
secret names. GitOps restricts its branch writes to `f1-stats-promotion/**` and
requires promotions to stay under `components/f1-stats/`. The public release
opens the PR and waits up to 15 minutes for the private GitOps merger; it cannot
write `main` or merge the PR itself. That merger uses the shared deploy App from
a main-only GitOps environment, rechecks the exact head, paths and CI, and
merges. GitOps removes merged branches automatically; the release verifies public health.

The status App has access to the upstream repository. The dispatch App needs
Actions access to this repository. Infrastructure owners manage repository
settings, environment policy, App installations and credential custody separately.

## Database access

[Acesso ao banco de dados](docs/acesso-ao-banco.md) is the onboarding guide, in
Portuguese, for people allowed to reach the production database. Keep addresses,
usernames and passwords out of it: this repository is public. Access policy and
database users belong to daybreaker-stack.

## Checks

The report receiver tests require PHP CLI (8.4 or newer) in addition to Python.

```sh
python3 -m unittest discover -s scripts/tests
actionlint
GH_TOKEN=<read-only-token> zizmor --persona=regular .
```

CI installs checksum-verified actionlint 1.7.12 and zizmor 1.30.1 and reports the required `check` job for pull requests and `main`. These tests exercise release decisions, immutable publication, promotion guards and commit status links without cloud credentials. The real build, registry publication and live deployment run through the release workflow.

## Browser security headers

nginx sends `Strict-Transport-Security: max-age=300` on application responses.
The initial five-minute policy excludes subdomains and preload. After three days
of HTTPS and certificate checks, review a change to `86400`; after a further week,
review `2592000`. Each increase needs an explicit decision and a separate change.
Rollback uses `max-age=0` over HTTPS; browsers retain an existing policy until
they receive that response or its previous lifetime expires.

The CSP remains report-only. It allows the observed CDN hosts, reports inline
scripts, and keeps inline styles working. Enforcement requires a separate decision
after reviewing real traffic and checking authenticated pages. `/healthz` keeps
its separate revision headers and does not carry the browser policies.

Browsers POST legacy `application/csp-report` JSON to `/_csp/report`. The image's
small PHP receiver bypasses Laravel and MySQL, returning 204 after writing one
`csp_violation` JSON event to stderr. The existing Kubernetes log collector sends
those events to Datadog and Bronto; search F1 Stats container logs for
`csp_violation`, then group by `directive` and `blocked_origin`. Retained fields
are origins, directive, and line/column numbers. URL paths and queries, referrers,
script samples, cookies, and unknown fields are discarded.

Treat reports as untrusted observations, since anyone can submit one. nginx caps
requests at 16 KiB and one per second per pod, allowing a burst of 20. Excess
reports return 429, so counts are a sample during bursts. Use `report-uri` for
browser compatibility; adopting Reporting API batches is a future change.
Verify live headers and a synthetic report after release, then review violations
from three days of real traffic before closing the rollout.

Use a [Linear work item](https://linear.app/daybreaker-labs) in pull requests. Keep private operations and credentials in their owning systems; review workflow output before making it public.
