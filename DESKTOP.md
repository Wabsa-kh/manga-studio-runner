# Manga Studio Desktop

Double-click **Manga Studio** on the Windows desktop, or run **Manga Studio.exe** from the project folder. It starts the local dashboard in your usual browser. A second click reuses the open controller. Use **Open Manga Studio Desktop.cmd** if the executable is unavailable. The private login file is `.private/desktop/operator.txt`.

- **Overview** shows each concurrent worker, recent GitHub runs, and verified videos with their chapter lists.
- **Library** opens a workspace for each manga. Pick Downloads, Page reading, Upscaling, Script, Narration, Renders, or Videos to see the matching work. Open **Chapter breakdown** for per-chapter progress. The video card separates finished coverage from rendered footage waiting for a part.
- **Activity** shows recent tasks and events, and provides queue and stage controls.
- **Usage** shows monthly model totals, key cooldowns, and Drive and Colab resources.

When GitHub owns production, the dashboard can be closed at any time. **Run now** starts a hosted session. Other controls apply once the current run releases the queue. The dashboard shows when the latest Drive checkpoint was fetched. GitHub run status updates separately.

## Add a hosted account

Open **Connect Production Account.cmd** in the Manga Studio folder. Select Drive or Colab, enter a unique name, and choose whether to sign in on this or another device. The setup adds the account to the next free GitHub slot from 2 to 8. The **Usage → Production accounts** panel shows the registered slots. A registered Colab account still needs an available runtime.

- **Colab on another device** uses the short-lived Google sign-in URL printed by the setup. Open that URL on the other device and return the authorization code to the same setup window on this PC. [Google Cloud CLI authentication](https://docs.cloud.google.com/sdk/gcloud/reference/auth/application-default/login)
- **Drive on another device** uses rclone remote authorization. Name the new remote exactly as requested, choose Google Drive, and answer **No** when rclone asks to open a browser. Run the printed `rclone authorize` command on a trusted computer with a browser and paste its output into the original setup window. [rclone remote setup](https://rclone.org/remote_setup/)

For accounts already authorized on another computer, use **Usage → Production accounts** for links to GitHub’s encrypted secrets. A Colab slot uses `COLAB_ADC_JSON_N`. A Drive uses both `MANGA_RCLONE_CONFIG_N` and the matching Actions variable `MANGA_DRIVE_REMOTE_N` with the remote name including its trailing colon. [GitHub Actions secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)

### Automatic placement

**Add manga** asks for its WeebCentral link and the minimum and maximum video lengths. The runner selects the reachable Drive with the most free space and splits chapter downloads across registered Colab slots. If a download account fails to start, the chapter can try another assigned account. Its Drive stays fixed so the saved pages and receipts retain their addresses. Each project can use verified upscales or render from its original pages. The planner fits measured render durations into the selected range and can save a shorter final part. Scheduled runs accept new work for up to three hours. Colab can render clips while the GitHub runner assembles or uploads completed parts.

## Storage cleanup

Review current capacity and cleanup eligibility under **Usage → Storage cleanup**. The scheduled GitHub run checks every registered Drive after production. For Drive 1, it considers only the unread archive IDs in `STUDIO_LEGACY_RETENTION_UNREAD` and the verified 7th Time Loop Part 1 upscales. It verifies the final video and archive records first, protects shared files and active work, and saves its recovery journal before changing archive pointers. An interrupted cleanup resumes on a later scheduled run after checking the selection again. Manual runs can enable **Refresh Drive capacity and cleanup eligibility** for a dry run. Files in Drive Trash count against storage until Drive permanently removes them.

For a manual selection, `drive_retention.py` creates a dry run by default. Use an exact legacy archive ID with `--unread` or select verified 7th Time Loop Part 1 upscales with `--part-one-upscales`. The optional `--trash` action restores the latest production checkpoint first and uses Drive Trash. The manual recovery journal is in `.private/desktop`. Run manual cleanup outside the scheduled cleanup window.

If Drive 1 is too full to save compacted archive records, `drive_rebalance.py` can make room by moving old unreferenced manifests to Drive 3 or Drive 2. The command verifies the backup by downloading it again and comparing checksums before removing each source copy. `--apply` performs the move. The private recovery journal records the bundle checksum to use with `--restore`.

For a dropped VNext title, pause it and choose **Archive project**. **Preview media cleanup** lists eligible files by count and size. **Move media to Drive Trash** requires the exact saved preview. Shared assets and finished videos are retained. Legacy archives use the separate manifest-aware cleanup above.

Completed titles can be retired with their final MP4s and a `compilation.json` index in the `finished` folder on their registered Drives. The index retains the existing video URLs, group narration and exact frame ranges for edits that were recorded. `python compile_parts.py /path/to/compilation.json /path/to/output.mp4` joins the archived parts in order and uses only their story ranges when present. Older exports without markers use the full file. The command verifies each input checksum and creates a separate 1080p file with matching audio format across parts. On a computer with two drives, set `--scratch` to a folder on the other drive to split the space needed for temporary clips and the final export.

The writer and renderer follow one story sequence across part boundaries. In the dashboard, the intro, recap, outro, credits and call to action apply to individual releases. Assembly records their frame ranges so the automatic compilation can join the story footage directly. After the final part is ready, a scheduled run compiles the full 1080p video, saves it to a registered Drive and uploads it privately to the configured YouTube channel. An interrupted upload resumes from its saved checkpoint. Once YouTube confirms processing and the final file and links are verified, the run permanently deletes exclusive working files for new productions and removes the title's dashboard records. The final archive keeps the full video, finished parts and release index. Titles with missing edit markers need verified story ranges before automatic finalization can proceed.

Choose **Individual parts and full manga** or **Full manga only** in the intake form or in **Project settings**. Full-only releases assemble internal chunks for the worker and upload one long video. Cleanup removes the internal chunks. You can edit part lengths and messages for upcoming parts. A part upload already in the queue locks the release format. Turn off automatic cleanup to review the full upload first, then use **Clean up now**. **Finalize or retry** resumes finalization before the next scheduled run.

Use **Enable 4× upscale** or **Turn off 4× upscale** on a project's page. The setting applies to unfinished work. Finished renders and the inputs for already queued parts are preserved.

Preview Studio Trash on registered secondary Drives with `python drive_trash.py 2 3 4`. To permanently clear one reviewed plan, run `python drive_trash.py SLOT --apply PLAN` with the plan code from that Drive's preview. This only targets already-trashed, content-addressed files in the Studio's working folders and rechecks file ownership and location before deletion.

The executable uses the project’s existing Python and Node.js setup. To rebuild it from source on Windows, run the Framework compiler with `/target:winexe "/out:Manga Studio.exe" /win32icon:MangaStudio.ico /reference:System.Windows.Forms.dll MangaStudioLauncher.cs`. Keep the executable in the project folder.

## Local production mode

The desktop owns a single SQLite task database. Original pages and verified outputs use the existing Drive remotes. Worker leases, resource assignments, usage receipts, drafts, and completion records survive a restart. The controller updates a SQLite backup at `.private/desktop/backup.sqlite` every 15 minutes. Keep the computer and controller running for production to continue.

- Add a manga using its WeebCentral series link. Choose the download account, storage and any optional upscale accounts.
- Open **Manga projects** for per-stage counts and individual task lists. Pause a project, hold a queued task or pause an entire stage. Active requests can finish saving. Archiving a paused project is reversible.
- Use **Check configured resources** to refresh account status. **Connect Desktop Account.cmd** can authorize and attach a profile to a free Drive or Colab slot. Existing credential paths and slot assignments are in the private desktop connections file.
- Completed exports appear together in **Completed videos**. A private YouTube upload can be explicitly queued for a verified export. Keep the app running during upload. Resumable upload state stays in the private Drive archive.
- The stage workers run independently. Reading, writing, speech, Colab and rendering can each continue where dependencies and provider capacity allow. The operator can inspect held work or retry failed media operations in the dashboard.

The initial desktop import used the Cloudflare D1 SQL export. Cloud production workflows were disabled at cutover to avoid duplicate claims. Retain the original export and Drive archive if recovery is needed. Node 24 and the existing Python production environment supply the runtime. Use `desktop_migrate.py` to import a snapshot into a new database. It refuses to overwrite one.

The 7th Time Loop continuation is the active title. Sono remains paused until review of the completed 7th Time Loop.

## Unattended and remote access

Windows checks the controller every five minutes after sign-in. While signed in, the queue works with the desktop locked and browser closed. The controller prevents automatic system sleep while production is pending, the queue is open, and the PC is plugged in. The display can sleep. Only the desktop holds the active queue.

While a desktop project exists, the Drive backup job can save one encrypted, verified checkpoint per UTC day. Seven weekday slots rotate on Drive 2. Keep `.private/desktop/recovery.key` somewhere private and separate for recovery. Use `desktop_backup.py --restore ENCRYPTED_FILE RECOVERY_KEY NEW_DATABASE` to test a restore without overwriting the live database.

### How hosted production cleans up

Each GitHub or Colab production task records its intended Drive file paths before uploading. The inventory lives under `asset-intents` on the destination Drive, so it survives a disconnected Colab runtime or a failed worker. It covers uploaded pages, upscales, speech, alignment caches, videos, and upload receipts. The production queue and its backups are managed as workspace files.

After YouTube confirms the full private video and automatic cleanup is enabled, the finalization job checks the inventory on every configured output Drive. It permanently removes the project's files, verifies the selected paths are gone, then removes the inventory records and project history. Files referenced by another project stay available. After the last project retires, the job removes the remaining Studio workspace folders and verifies that they are gone. Counts and cleanup retry messages appear in the production run log.

### What new YouTube uploads include

Studio sets the category to Entertainment and adds a description, relevant hashtags, and separate search tags. The description uses the verified source chapter range when available. Full compilations with at least three verified sections include timestamps where each former part begins. The uploader sends these details when starting a new private upload. Resuming an existing upload uses its original session and metadata.

For private access from another device, sign in to Tailscale on this PC and that device with your own account. Run **Enable Private Panel.cmd** and use the HTTPS address it prints. Sign in with the same Tailscale identity on both devices and keep the existing Studio operator login. The shortcut configures Tailscale Serve on port 8443 and checks that public Funnel is disabled for that port. The control server continues listening only on localhost.

## Hosted production

The scheduled GitHub workflow takes ownership after the desktop queue is drained and the initial encrypted snapshot is saved. The desktop is paused and its local queue stays available for recovery. The hosted run restores SQLite locally on a single runner, starts independent stages, and commits to private Drive periodically and at the end. A later run reads the verified snapshot. A hard runner loss can replay work since the last committed snapshot. Publishing requires a separate reviewed action.

See **Manga Studio daily production** under GitHub Actions and open the latest run summary for stage counts, holds and finished video links. In hosted mode the launcher opens the Drive mirror and submits operator controls through GitHub. The **PRODUCTION-GUIDE.md** walkthrough explains both views. The normal session has a 40-minute production window and a 52-minute total job limit. A productive run that reaches its window with ready work can queue one follow-up after saving its checkpoint. GitHub schedules the daily starting run for 06:17 Pakistan time. The PC, desktop dashboard and Cloudflare database can all be off. The run uses the private repository's included minutes and the existing model and Drive quotas.
