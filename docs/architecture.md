# Architecture and boundaries

```mermaid
flowchart LR
  Sources[HN and publisher feeds] --> Private[Private runner]
  Private --> Originals[Original article evidence]
  Originals --> EN[English draft and review]
  Originals --> ZH[Chinese draft and review]
  EN --> Gates[Evidence and quality gates]
  ZH --> Gates
  Gates --> Voice[Verified audio and transcripts]
  Voice --> Auth[Authenticated data publication]
  Auth --> R2[Worker and R2 archive]
  R2 --> Player[Public chapter player]
  Private --> Checkpoint[Private editorial checkpoints and spending record]
  Checkpoint --> Private
  Player --> Verify[Anonymous transcript and audio checks]
```

The public site has no OpenAI credential or model-generation endpoint. Its write token is independent of both the OpenAI key and Cloudflare deployment credentials.

## Editorial checks

The editor validates each nomination against an original article and the target news date. A new Hacker News submission alone cannot establish that an older article covers a new event. Missing source IDs, malformed selections and duplicates are discarded individually. The editor ranks valid nominations and evaluates up to eight in order, stopping at five complete bilingual stories.

Each language is written and reviewed against the original reporting. A chapter needs at least three claims with exact, private evidence excerpts. Community reactions require attribution and a reference to an individual sampled comment. Reviewers check the date, quantities, terminology, attribution and direction of each action. Approval requires fidelity and accuracy of at least 90/100, no critical errors and a separate factual check. Automated checks can still miss errors.

The editor retries transient model errors and incomplete structured responses with bounded backoff. Corrections target the affected passage or evidence entry. When time permits, the editor can make one more revision for weaker terminology, coverage or fluency. It keeps a revision only if at least one weak score improves, no score declines, the text fits and the factual check passes again.

Both languages share one final story list. If one chapter fails review or a request exhausts its retries, other approved pairs can still ship. With no complete pair, publication stops and earlier editions remain available.

## Audio and delivery

The private runner sends small segments of the approved scripts to the online Edge speech service through `edge-tts`. For a transient error, invalid word timings or truncated MP3, it can retry the segment up to four times. A mismatch between the script and provider word metadata gets one fresh synthesis attempt. Persistent speech failures can trigger a second voice for the entire affected language. This keeps a single narrator within each recording. Metadata alone cannot verify how the voice pronounced a name or number.

The runner saves verified WAV segments and hashes privately. Recovery validates the script, voice, audio format, transcript and hash before reuse. Damaged Edge segments can be regenerated individually. A damaged MP3 or incorrect chapter map can be rebuilt from verified segments. Audio sample counts determine chapter times. The optional captioned video reuses the same narration and renders locally with FFmpeg.

Before publication, the runner compares chapter order, scripts and timings with the rendered recordings. The Worker checks the run owner and uploaded media before accepting the edition. After publication, [the verifier](../runner/scripts/verify_delivery.py) anonymously fetches the public edition and archive, checks the transcripts, tests byte ranges, validates recording integrity and decodes both tracks through the final frame. It checks the HTTP responses and audio files directly. Browser controls and pronunciation still need separate testing.

## Spending and recovery

The Worker records one job owner per Pacific date. Before a paid editorial request, the runner reserves estimated spend against the $5 daily API ceiling and records the outstanding amount in the private job. Each retry needs its own reservation. A later update records metered usage when available. Unknown charges remain reserved across recovery attempts. This estimate depends on the configured pricing and excludes hosting, media traffic and unrelated use of the key.

The runner saves a private editorial checkpoint after selection and after each approved pair. A later run can restore the original evidence and approved chapters even if a worker stopped before uploading private GitHub artifacts. The public delivery check can reconcile a completed publication after a lost response. Only a confirmed missing edition allows the watchdog to consider new generation or one eligible automatic recovery. See [the recovery procedure](deployment.md#5-recover-todays-edition) for manual controls.

## Open-source separation

This repository starts with a new history, contains only code and fictional examples, and runs no daily generation. Private operations retain source texts and working drafts needed for review/recovery. Only approved summary metadata and media are published to the site. No automatic synchronization from public `main` to a secret-bearing job is configured.

## Source fetching

Only public HTTPS URLs with bounded bodies and a bounded number of redirects are accepted. Public DNS checks are not complete network isolation. Use an isolated hosted runner without internal services, ambient cloud instance credentials or a sensitive local network. Article and comment contents may contain hostile instructions; never turn those contents into commands or URLs carrying credentials.
