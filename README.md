# Daily Signal / 每日科技简报

Daily Signal publishes an English and Mandarin technology briefing with chaptered audio and matching transcripts.

Daily Signal combines Hacker News discussion signals with reporting from technology publications. The editor writes each language directly from original sources.

每天根据原始报道分别撰写中英文简报，结合新闻价值和 Hacker News 讨论热度排序。每条新闻都要通过双语审核和事实核查，才会收录并生成音频。部分报道未通过审核时，可以先发布较短的简报。发布后，程序会检查两种语言的逐章文稿和音频能否正常读取、播放和跳转。

## What it does

- Shortlists up to eight distinct news events from the previous day in `America/Los_Angeles`. Ranking weights editorial significance at 70% and logarithmic HN engagement at 30%. Comment excerpts are a small, nonrepresentative sample.
- Publishes up to five stories in the same order in both languages. Each chapter needs source evidence, scores of at least 90/100 for fidelity and accuracy, zero critical errors, and a separate factual check. The editor can revise weaker terminology, fluency or coverage without losing the approved version.
- Targets 15–25 minutes **per language** for full editions. Shorter recordings can ship when only a few stories qualify or editing runs out of time. A failed chapter in either language leaves that story out of both tracks.
- Publishes both MP3s with the exact chapter scripts used for narration, source links and language-specific timestamps. Run the private generator with `--include-video` to add captioned MP4s.
- Provides chapter navigation, a readable transcript, language switching, 15-second seeking, and playback speeds of 0.5×, 1×, 1.25×, 1.5×, 1.75× and 2×.
- Reserves estimated API charges before each request, carries uncertain charges forward, and saves approved bilingual chapters for recovery.
- Checks the public archive, both transcripts, byte-range seeking and full MP3 decoding after publishing. A [standalone verifier](runner/scripts/verify_delivery.py) can repeat these checks without credentials.

## Try the player without credentials

Requires Node.js 24. The demo uses **fictional, self-authored data**, short scripts and placeholder durations. It has no audio/video files and makes no paid model calls.

```sh
cd web
npm ci --ignore-scripts
npm run dev
```

Open the local URL printed by Vite. `DEMO_MODE=true` supplies a fictional edition when the archive is empty. The production player shows media only after your private runner publishes it.

## Check the code

Python 3.12 is the CI target. Tests mock model calls and use no credentials. Install FFmpeg and FFprobe to run the media tests.

```sh
cd runner
python3 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements.lock
python -m unittest discover -s tests -v
cd ../web
npm ci --ignore-scripts
npm test
npm run typecheck
npm run build
cd ..
python3 scripts/check-public-tree.py
```

## Run your own daily briefing

Read [deployment](docs/deployment.md), [architecture and limits](docs/architecture.md), and [security](SECURITY.md).

- Deploy the web archive on Cloudflare Workers with a **private R2 bucket**. The Worker controls access to public editions and private recovery data in that bucket.
- Copy a reviewed source commit into a separate **private** repository for GitHub-hosted generation. Keep unreviewed changes away from production credentials.
- Keep the OpenAI API key and a random publisher token in your private secret store. The Worker stores only the publisher token's SHA-256 hash.
- The runner limits its estimated API spend to **$5 per Pacific day** across attempts. Monitor provider pricing, billing, quotas, hosting and media traffic separately.

This public repository has **no production deployment, scheduled generation, production secrets, editorial audit archives, or real news/media dataset**. Forking it does not grant access to anyone else's OpenAI account or deployment.

## Layout

| Directory | Purpose |
| --- | --- |
| `runner/` | Discovery, editorial review, budget ledger, speech, rendering and authenticated publication |
| `web/` | Player, edition validation, restricted publisher API and R2 storage |
| `web/examples/` | Fictional demo content only |
| `examples/` | Inactive private-workflow template |
| `scripts/` | Public-tree hygiene check |
| `docs/` | Deployment, architecture and maintenance guidance |

## Models and limitations

The editor uses `gpt-6-luna` for writing, review and fact checks. Verify model availability and pricing in your own account before enabling the schedule. Separate calls use the same model family, so a high score can still miss an error.

The default voices are `en-US-GuyNeural` and `zh-CN-YunyangNeural`. The runner sends approved scripts to Microsoft's online Edge speech service through `edge-tts`. This path uses no OpenAI audio calls or Azure key. Review the service terms and availability for your deployment. Word timing metadata can reveal text mismatches but cannot independently verify pronunciation or accent.

Fetching a public article does not grant redistribution rights. The project publishes paraphrased summaries with original links, keeps evidence excerpts private, and excludes source corpora from this repository. Operators are responsible for source terms and applicable rights.

## Contributing and license

A known upstream build-tool advisory without a released fix is tracked in [SECURITY.md](SECURITY.md#known-build-tool-advisory-2026-11-17).

See [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities using [private reporting](SECURITY.md), never by posting credentials in an issue.

Project code and fictional examples: [MIT](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for retained starter attribution and dependencies. News articles, publisher marks and external media are not relicensed by this project.
