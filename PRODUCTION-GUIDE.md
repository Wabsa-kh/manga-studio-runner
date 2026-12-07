# Manga Studio production guide

GitHub Actions owns production. The local dashboard shows the last verified Drive checkpoint and submits controls through the local GitHub CLI sign-in. You can close the dashboard or turn off your PC while GitHub is running.

## Open the dashboard

1. Double-click **Open Manga Studio Desktop.cmd**. Open **http://127.0.0.1:8767/** if the browser does not open.
2. Sign in as **operator**, using **.private/desktop/operator.txt** for the password.
3. Under **Manga projects**, open **7th Time Loop → View tasks**. The **Running**, **Queued**, and **Needs review** filters explain where work is waiting. Use **Previous** and **Next** to browse the task list. Reading records include chapter and page numbers.
4. Use **Completed videos → Open video in Drive** for assembled parts. **Task status** also links to verified intermediate media when those records are present.
5. Check the timestamp under **Registered resources**. The local viewer fetches the hosted checkpoint about every four minutes. If a fetch fails, the last verified copy stays visible.
6. Use **Run production now** to start a session. **Open GitHub runs** shows live job logs. Project, stage and task controls are applied by a short GitHub run once the current run releases ownership. **Monthly API usage** shows calendar-month totals from recorded provider receipts.

## How a chapter becomes video

| Stage | Input | What is saved |
|---|---|---|
| Chapter intake | The source link or the saved chapter archive | Original pages, chapter and page order, and checksums. Existing pages are reused. |
| Page reading | Verified original pages | Gemini saves panel evidence, dialogue, visual observations, and marked gaps. OpenRouter is eligible only for a page whose Gemini extraction failed validation. |
| Writing | Verified page evidence, original pages for the primary route, and earlier accepted handoffs | Source-linked narration, panel references, coverage and continuity. A smaller Gemini Flash evidence-only request is available when the primary route is temporarily unavailable. Both routes must pass the same validation. |
| Voice | Accepted narration | Verified speech chunks from the configured consistent narrator, then word timings used to match the picture to the speech. |
| Upscale | Verified source pages and optional assigned Colab GPU workers | Verified 4× pages when selected. The current 7th Time Loop continuation uses verified originals for rendering at 1080p. |
| Unit render | Narration, word timings, panel references and verified art | Independently resumable 1080p unit videos. Screentone filtering happens before camera movement. The camera uses panel framing, short transfers and restrained movement on long holds. |
| Part assembly | Ordered, verified unit videos | A frozen part scope and a verified MP4 on Drive. Compatible streams join without re-encoding. A full decode is required before delivery. |

The usual part target is 45–60 minutes, using the measured lengths and a suitable story boundary. A shorter ending is retained when needed. Part 1 already covers Chapters 1–9. Continuation starts at Chapter 10 and carries the accepted ending forward. Sono is paused.

## Parallel rendering and recovery

Two independent render workers can encode different ready units on the Linux run. Where available, each worker gets a separate subset of CPU cores. The queue assigns each unit to only one lease at a time. Once a part is ready to join, currently encoding units finish, then the assembler runs on its own. Reading, writing, speech and assigned Colab work have their own workers and can progress whenever their dependencies are ready.

GitHub schedules production daily at **1:17 p.m. Pakistan time**, after Gemini's midnight Pacific quota reset. GitHub may deliver the scheduled run later. Scheduled runs accept new work for up to 40 minutes, and manual runs let you choose the window. Active video work can get up to 30 extra minutes. A productive run that reaches its time limit can schedule up to two sequential follow-ups if ready work remains. Everything resumes from the verified private Drive checkpoint, and finished videos are verified by checksum. The full compilation can finish on a normal manual or scheduled run after all parts are verified. Automatic cleanup runs on the schedule.

Use **Finalize only** with **Storage audit** to finish and reclaim space without starting queued manga. The retirement journal records which verified parts, private uploads, and cleanup steps have been saved. Verified completed parts can release their exclusive render cache to make space for the full compilation. With automatic cleanup enabled, the worker verifies that the full video has processed privately on the configured YouTube channel, then permanently removes the project’s Drive working media, part exports, and full export. YouTube copies remain available through the channel. The idle cleanup collects older unreferenced files in known Studio paths. The small encrypted queue checkpoint is required for scheduled production.

Legacy storage maintenance keeps the two current archive pointers, newer archive snapshots, and snapshots pinned by the production checkpoint. When no legacy worker is using the archive, it also collects old legacy objects that none of those snapshots or the production queue references. Cleanup works from exact file lists and stops if a legacy archive pointer changes mid-run.

Use **Cleanup only** to remove unreferenced Studio files immediately without starting a new manga or a compilation. The runner keeps files belonging to queued projects that already have downloads. A verified release deletes its known Colab receipts, alignment files, and project logs. Any remaining unreferenced alignment caches are collected once all releases and production have settled.

In **Project settings → Messages for individual parts**, enter exact words or short writing directions for the intro, outro, and call to action. Exact wording takes priority. The optional presentation writer drafts one reusable set per project settings, while each recap comes from the preceding story. The intro, recap, outro, credits, and call to action are separate video segments with recorded frame ranges. The full compilation joins the story ranges. Settings apply to parts that have not been frozen for assembly.

A **queued** provider hold leaves the task and its work in place for retry. **Needs review** means a task reached a validation, authorization, or other condition that needs inspection. One completed part is a deliverable. It does not by itself mark the manga finished. Private YouTube publication is a separate review step.

Gemini rotates eligible keys one at a time by least recent use for each model. Each key has its own local minute and daily budgets and its own cooldown for provider errors, including HTTP 429. The provider may enforce additional limits. A stage that exhausts its eligible keys saves its queue state and stops for the session. The runner finishes independent work and then saves the checkpoint. An unconfirmed reading, writing, or speech request can get one retry after ten minutes. Completed page evidence is reused.

## Links

- [Production workflow](https://github.com/Wabsa-kh/manga-studio-runner/actions/workflows/daily-production.yml)
- Open **Completed videos** in the authenticated dashboard for project Drive and YouTube links.

## Supabase trial

The trial copies tasks, dependencies, labels, controls, and usage receipts from a saved SQLite snapshot into the private `studio_trial` schema. The import is transactional and refuses to replace an existing trial snapshot. Media stays in Drive. The trial does not start model requests or rendering.

Install `psycopg[binary]` in the Python environment used for the trial. In the Supabase project’s **Connect** panel, copy the PostgreSQL connection string and set it privately as `STUDIO_TRIAL_DATABASE_URL`. Use the session pooler if the machine needs IPv4. The import account needs permission to create the trial schema. Keep the connection string outside Git.

- Import a saved queue with `python postgres_trial.py --import-snapshot .private/desktop/reporting/viewer.sqlite`.
- View a project with `python postgres_trial.py --progress PROJECT_ID`. Add `--watch` for updates every 15 seconds during active work and every minute otherwise. Close the view to stop polling.
- To try the hosted connection, add `STUDIO_TRIAL_DATABASE_URL` as a GitHub Actions repository secret and run **Manga Studio daily production** with **supabase_trial** enabled. That run reads the saved checkpoint, imports it into a fresh trial schema, and reports database size. On subsequent trial runs it reports the existing copy. The Supabase organization’s usage page shows actual monthly egress.

The local PostgreSQL trial used about 9.8 MB for the imported tables and their indexes. The serialized stage counts for the 7th Time Loop continuation were 544 bytes before transport overhead and active-task details. These measurements describe the local copy. Hosted traffic will also include claims, heartbeats, usage reservations, and input metadata.

Production must have a single owner at cutover. Before starting hosted workers against Supabase, refresh the source snapshot, check task and artifact totals, prove competing claims on separate connections, and port model-usage reservations and recovery rules. Keep database permissions separate for the dashboard and workers. The existing scheduled runner still uses the Drive checkpoint.

## Production bottlenecks

| Observed behavior | Improvement |
|---|---|
| A periodic Drive timeout ended a run even though the final checkpoint succeeded. | The runner now retries periodic and final saves. Verification still determines whether a save succeeded. |
| Gemini temporary errors delayed writing. | Measure accepted output per model and quota group. Keep Gemini on normal reading and writing, and reserve OpenRouter for extracts that fail validation. Add render capacity when there are ready clips. |
| Rendering currently downloads inputs and aligns the audio as part of each attempt. | Save alignment and the camera plan as their own artifacts keyed by input hashes. A renderer can then retry with the same timing and reuse unchanged preparation. |
| Some secondary shot cues depend on matching exact source phrases, which paraphrases can miss. | Carry source-linked beats and optional character bounds through the camera plan. Measure panel coverage, framing, and alignment before assembly. Review the screentone filter on representative moving shots. |
