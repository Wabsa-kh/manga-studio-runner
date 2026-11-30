# Manga Studio VNext

Run **Open Manga Studio VNext.cmd** on Windows or run `python app.py` with Python 3.12+. The local dashboard opens at http://127.0.0.1:8765/. Keep the console open while using the app.

## Register resources

- **Drive** uses an already authorized rclone config and a remote name such as `gdrive:`. Add multiple remotes with different display names. The check measures reported capacity without writing to Drive.
- **Colab** uses a separate Google authorized-user ADC JSON file for each explicitly authorized environment. The check verifies OAuth refresh. A GPU allocation test is a separate future task.
- **API** uses an existing private text file containing one key. Enter the provider and the underlying quota group. A metadata/authentication check consumes no generation requests. A valid key doesn't establish usable generation quota.

The database stays in `state/`. It records references to credential files, task attempts, worker leases, safe results and events. The dashboard and its responses omit secret paths and values. Keep the dashboard bound to localhost. The existing production checkout and artifacts are separate.

## Milestone status

This is the first runnable control plane. The two local workers currently run Drive, Colab and provider checks. Claiming is transactional and expired leases are recoverable. The queue supports dependencies and prioritization. The production stage adapters, remote registration and quota reservations come next. Use `python import_checkpoint.py <folder>` to index a verified legacy manifest and library without copying media or creating production tasks. The dashboard labels those counts with the imported checkpoint time.

See [architecture](ARCHITECTURE.md) for the migration and next canary. Run `python -m unittest discover` for regression tests.

## Parallel V11 rendering

Open the Windows launcher for two CPU render slots, or run `python app.py --port 8766 --render-workers 2`. The launcher points to the existing renderer environment when available. On other machines, set `MANGA_STUDIO_LEGACY_REPO` and `MANGA_STUDIO_RENDER_PYTHON` to the V11 checkout and its installed Python environment. FFmpeg and ffprobe must be on PATH.

Queue a prepared part through the dashboard or `python render_tasks.py path/to/part.json`. Use a manifest with an ordered `units` array. Each entry has `plan` (a V11 camera-plan JSON file) and `audio` (aligned narration WAV). Paths resolve relative to the manifest. Source paths inside camera plans resolve relative to the plan. The scheduler verifies the plan's source hashes, hashes the plan and audio, and turns each unit into an independent recovery boundary. Each attempt writes its own files. The dashboard reports the renderer's frame progress and task events.

The assembly job waits for every unit, checks their hashes and matching stream formats, then joins the encoded streams in manifest order. A selected Drive destination gets a separate archive task. The upload preserves the local video, checks available storage with a 1 GiB reserve, writes to a VNext-only path, and verifies the Drive checksum.

### Connect more accounts

Double-click **Connect VNext Account.cmd** to authorize another Drive or Colab profile. The helper saves a separate private credential file and displays its path. Back in **Add resource**, choose the matching type and enter that path. For Drive, enter the remote name the helper prints. Keep each profile's authorization separate. Existing authorized rclone config and Colab ADC files work through the same form.

### Measured canary

A Windows local test rendered two four-second units at 1920×1080, 30 FPS and verified their 8.02-second assembled file. The same inputs took 19.48 seconds with one slot and 10.83 seconds with two slots. This is a short local render-and-assembly test, so long-video throughput and cloud transfer time remain to be measured.

The two existing Colab and Drive registrations are control-plane profiles. Colab OAuth can be checked. Multiple profile registrations do not launch GPU jobs. The next integration is a remote worker protocol with lease heartbeats, disjoint chapter ownership, isolated task directories, and artifact receipts. The old Colab bridge still replaces a shared checkpoint, which makes simultaneous writes unsafe.
