# Deploy your own instance

This guide uses **Cloudflare Workers + R2** for the web archive and **GitHub-hosted Actions in a private repository** for the scheduled Python process. You supply your own Cloudflare account, bucket, domain, OpenAI project and billing. Nothing in this repository targets the maintainer's production site.

## 1. Preview and test

Use Node 24 and Python 3.12. Run the [README checks](../README.md#check-the-code). `npm run dev` uses local Worker/R2 emulation. With `DEMO_MODE=true`, the empty archive serves a fictional fixture without audio.

## 2. Deploy the web archive

In `web/wrangler.jsonc`, choose a unique Worker name and R2 bucket name. Set `DEMO_MODE` to `false` before production. Keep Cloudflare account IDs, domain routes and credentials in your private deployment copy.

Authenticate Wrangler interactively and create the bucket in **your** account. Keep the entire R2 bucket private. The Worker serves public media and editions through its routes. The same bucket holds job records and source material under `jobs/` and `private-checkpoints/`, so enabling direct public access to the bucket would expose private data.

```sh
cd web
npm ci --ignore-scripts
npx wrangler login
npx wrangler r2 bucket create YOUR_BUCKET_NAME
npm run build
npm run deploy
```

The deploy script uses the Cloudflare configuration generated at `dist/server/wrangler.json`. Configure your domain in your Cloudflare account if desired, or use the Worker HTTPS hostname. Apply traffic controls to the public routes and monitor R2 and Workers usage.

Generate a random publisher token (at least 32 random bytes) using a password manager or a local secure tool. Save it as `BRIEFING_PUBLISH_TOKEN` in the **private** generation repository's encrypted Actions Secrets. Compute its SHA-256 hex digest locally and install **only the digest** as the Worker secret `RUNNER_TOKEN_SHA256`.

```sh
npx wrangler secret put RUNNER_TOKEN_SHA256
```

Paste the digest at the private prompt. Do not put either token or digest in Git. Do not reuse a deployment API token as the publisher token. The Worker does not need an OpenAI key.

## 3. Create a separate private generation repository

Copy a reviewed commit of this monorepo into a new **private** repository you control. Record that source commit in its private deployment notes. Remove the public CI workflow if it is not needed there. Do not subscribe the private job to public branch updates.

Configure the private repository with these settings.

| Setting | Storage | Value |
| --- | --- | --- |
| `OPENAI_API_KEY` | Actions Secret | Dedicated OpenAI project key |
| `BRIEFING_PUBLISH_TOKEN` | Actions Secret | Random token matching the Worker's stored hash |
| `BRIEFING_SITE_URL` | Actions Variable | Your HTTPS origin, with no path, query or credentials |

Copy [the inactive template](../examples/private-runner.yml.example) to `.github/workflows/daily.yml` on the private repository's `main` branch. Keep the `runner/` directory at the repository root. Recovery checks the branch and workflow path before taking over a failed job. The template checks repository privacy and runs only on a schedule or manual dispatch.

UTC cron `7,37 15-19 * * *` covers both Pacific daylight and standard time. Python accepts scheduled checks from 08:00 through 11:59 in `America/Los_Angeles`. The first eligible slot is 08:07, with half-hour checks through 11:37. GitHub may delay or skip scheduled events. Each check verifies the public edition before deciding whether to start or resume work.

Install FFmpeg and FFprobe on any alternative runner. Install a CJK font when using the optional `--include-video` mode. For local manual execution, inject the three settings into the process environment and run `python -m daily_signal` from `runner/`. The application reads environment variables directly. [The example file](../runner/.env.example) documents the settings. `--collect-only` fetches source material without model calls, but its output must remain private.

Before enabling the first paid run, confirm model availability and price tables in `editor.py` and `media.py` against your OpenAI account, configure provider alerts, and check hosting quotas. Do not remove the daily cap to force a failing edition through. The first run may fail safely if the account cannot use the configured models or quality gates cannot be met.

## 4. Verify playback without credentials

Run this from the repository root with Python 3.12 and FFmpeg. Replace the sample origin with your HTTPS site. Add `--date YYYY-MM-DD` for an earlier edition. The default date is today in Pacific time.

```sh
python3 runner/scripts/verify_delivery.py --site https://news.example.com
```

The script downloads both MP3s, checks the public archive, dates, transcripts, chapter order, timing and byte-range playback, then decodes both tracks to the end. It also checks published sizes and SHA-256 hashes for new editions. It writes a JSON report to standard output and makes no publication or model requests.

| Exit code | Meaning | Operator action |
| --- | --- | --- |
| 0 | Verified | No recovery needed. |
| 2 | Missing | The application explicitly reported a missing edition. Check the private job before starting work. |
| 3 | Unhealthy | Inspect metadata, archive and playback errors. Automatic regeneration is blocked. |
| 4 | Unavailable | Check the site address, connectivity, configuration and FFmpeg availability. Retry verification first. |

## 5. Recover today's edition

Use **Run workflow** on `main` in the private repository. The standalone verifier above is read-only. Workflow dispatch can start paid work.

| Inputs | Behavior |
| --- | --- |
| All defaults | Attempt today's edition if it has no owner or published result. |
| `delivery_check=true` | Verify public delivery. During the Pacific morning window, start a missing job or attempt one eligible automatic recovery. |
| `resume_run_id` | Resume the named failed run for today using its numeric Actions run ID. Leave `delivery_check` off. |
| `resume_run_id` and `checkpoint_only=true` | Assemble only chapters with existing bilingual approvals and fact checks. The runner can still generate missing speech. |

The template retries a recorded transient failure once inside the current run. For recovery in a later run, the watchdog requires an unused automatic attempt, available budget, a durable spending record, and confirmation that the original workflow terminated unsuccessfully. It checks for a retryable failure or an interrupted worker whose last update was at least ten minutes ago. Review other failures manually. Prior spend and unresolved reservations count toward the $5 daily API ceiling.

The template retains private JSON audit data for seven days and failed-run media for two days. These artifacts can contain source excerpts, comments and drafts. Keep them out of public CI and releases. The Worker also saves editorial checkpoints in private R2 storage. It checks for checkpoints older than seven days on later writes. Configure a bucket lifecycle rule for `private-checkpoints/` if you need expiration even while the runner is offline.

Recovery validates the restored chapters and audio before reuse. A lost worker may never upload media artifacts. When an editorial checkpoint survives, the runner can still rebuild the missing speech. Keep the website and runner on compatible versions so both support job reservations, checkpoints and audio checksums.

Review a fixed new upstream revision, test it without credentials, and import only approved changes into the private copy. Production keys remain in the private repository throughout. Rotate secrets promptly if exposure is suspected; a clean Git history alone does not revoke a leaked key.
