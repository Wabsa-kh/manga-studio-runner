# Cloud production operator guide

Open the authenticated cloud dashboard to add a manga, check account health, see quota holds, or open a completed Drive file. The project repository is private. Google Drive holds media and Cloudflare D1 holds task state, evidence, and request receipts. GitHub Actions supplies workers.

## Add an account

Run **Connect VNext Account.cmd**, choose Drive or Colab, sign in, and choose a free production slot. The setup command saves the authorization as a GitHub secret. Use a separate authorization for each account you own. Slots 2 through 4 are available in this deployment. Slot 1 holds the original archive.

Check the dashboard after registration. A Drive capacity check alone establishes read access and free space. A verified upload establishes that the worker can write. A Colab OAuth check establishes authorization. A completed GPU job with a verified output establishes that the runtime and storage both work.

For a model credential update, add the credentials to a private copy of the pool and run `python register_cloud_profile.py pool PATH_TO_JSON --replace`. Keep existing credential IDs stable. One provider project can own multiple keys, so the worker holds a rate-limited project as a group and continues through available eligible groups. An unmapped group has a conservative shared allowance. HTTP connectivity checks do not establish daily capacity.

## Production stages

| Stage | Entry point | Output or current limit |
|---|---|---|
| Discover and download | **Add manga** on the cloud dashboard | The assigned Colab worker inventories chapters and commits a receipt for each verified chapter. Chapter completion queues original page reading automatically. |
| Read pages | Chapter receipts, the dashboard page form, or `queue_checkpoint.py` for a restored legacy checkpoint | Gemini Flash-Lite variants return ordered reading evidence. Each page is independently resumable. Use **VNext cloud workers** with four reader slots for a larger batch. |
| Write | Production reconciliation starts ordered writer units from verified readings. | Gemini 4 Hydrogen or its 3.8 Flash fallback sees hash-verified originals and evidence. The existing production validator checks focus, evidence citations, scene order, and source commentary. |
| Plan parts | `python part_planner.py ORDERED_ACCEPTED_UNITS.json --complete` | 45–60 minute target, story-boundary scoring, immutable unit list, and a retained shorter final part. Automatic production uses verified finished-unit lengths. Give it measured narration durations where available. Use `--frozen EXISTING_PLAN.json` for an extension. |
| Speech | Authenticated `POST /api/queue` with `kind: "tts"` and a `payload` containing `text` and `drive_slot` | Gemini 3.8 Flash TTS, fixed Charon style, up to 1,100 script words per request. The receipt points to the verified source WAV. Rendering removes the spoken lead-in after timestamp verification, normalizes the clips, and aligns the camera to the finished narration. |
| Upscale | Colab tasks explicitly assigned to one authorized profile | Existing source blobs can be upscaled by pinned ESRGAN in isolated runtimes. A Drive receipt is required to finish. |
| Render and assemble | `queue_part.py` for a frozen legacy part | Two scheduled CPU workers render in parallel. The **burst** input starts two additional workers. Assembly checks input order, hashes, video format, and full decode before it commits the final Drive file. |
| Release | Open completed parts together from the dashboard. | The private YouTube workflow uploads an explicitly selected verified export, checks the channel, and persists a resumable upload receipt. |

The dashboard can start production from a series URL. An existing archive can resume with `queue_saved_series.py`, including `--after-chapter`, `--after-unit` and `--first-part` after a verified published part. Use `--colab` with no values to render from the verified originals. The automation schedules writing, speech and assigned upscale work separately, renders new units at 1080p, and freezes completed parts in order. A worker refresh dispatches another run only for ready work. Scheduled runs handle later cooldowns.

New titles use Real-ESRGAN AnimeVideo v3 at 4× with verified weights. The renderer builds an area-downsampled page for the camera, uses bicubic sampling with motion blur off, and neutralizes the tint on pages classified as grayscale from the source. Upscale and render receipts are tied to the selected model. Unstarted queued titles adopt the preset without resuming paused projects. Titles with existing render tasks or accepted upscales keep their saved settings.

Upscaled pages, speech, clips and finished parts can save to another connected Drive when their original Drive lacks room. Each receipt records where its file lives, so later stages can reuse it. Finished parts from active projects are queued for private YouTube upload when the channel credentials are set. The upload resumes from its saved session, and the GitHub run summary links to verified Drive exports and completed private uploads.

New or unrendered projects can set **Video messages** in the desktop dashboard. The studio gives the first image a brief hold, recaps up to two lines from the previous part's accepted narration, and adds a short ending. Custom intro, outro and supporter-credit fields are read verbatim. The recap and subscribe call can be turned off. Settings are saved for parts before their assembly is queued. The writer gives the opening and pivotal dialogue more room while preserving story order.

Daily production requests Colab T4s for camera projection and encoding. The GPU can pan, zoom, and tilt the page when sampled frames draw faster and stay within the CPU reference's rounding tolerance. At most 0.1% of color values in each sampled frame can differ by one level, with no larger differences. Transition blending stays on CPU. NVENC has its own test comparing luma and combined SSIM with libx264. Each step falls back to CPU when it fails its check. Up to two clips can run at once on separate configured accounts. The queue records the camera backend and encoder that produced each new clip. GitHub still maintains the queue and assembles verified clips. Choose `github` under **Where to render the video clips** to run on the GitHub CPU worker instead.

7th Time Loop keeps its verified 720p Part 1. Its continuation starts at Chapter 10 with the accepted ending from Part 1. Continue reviewing new outputs before release. Complete multi-part production is still being verified on the active title.

## Independence and recovery

Each worker takes a time-limited claim. A stale claim cannot complete a newer attempt. Successful archived media is reused by hash. A job awaiting quota or a Colab runtime does not prevent other workflows from claiming ready tasks. Colab work remains with its assigned profile. Uncertain provider acceptance stays in review. A content refusal is tracked as an evidence gap. The same refused input stays with the original refusal receipt.

The dashboard shows operational task counts, current progress, cooldowns, API usage by credential and model, and Drive links. Provider-reported tokens exclude unreported values. Keep old and new generation runs separate when you need one accurate quota ledger. Compare queue wait, model latency, encoding, and transfers before estimating daily output. Private GitHub Actions usage depends on the account plan and workload.

## Existing account checks

The November 26 import accepted 23 unique model credentials. Connectivity returned HTTP 200 on 14 Gemini, seven OpenRouter, one NVIDIA NIM, and one Groq credential. Minimal generation completed for 13 Gemini credentials. The last timed out. These results measure connectivity and a small request. Gemini handles normal reads and writing. The free OpenRouter vision route is reserved for Gemini page extractions that fail evidence validation.

Storage was registered for three additional Google accounts. Use the dashboard and a completed file receipt to confirm write access before assigning a large queue. The shared rclone OAuth client returned write limits on two slots during initial checks. Drive 2 has completed verified speech and render writes.
