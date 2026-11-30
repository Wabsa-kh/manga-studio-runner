"""Continue ready cloud stages using the current repository's short-lived token."""
import os
import subprocess

from cloud_production import reconcile
from cloud_runner import CloudCapacityHold, cloud


def run():
    reconcile(cloud)
    work = cloud("/worker/ready", {})["kinds"]
    ready = {row["kind"] for row in work}
    profiles = {row["profile"] for row in work if row["kind"].startswith("colab_") and row["profile"] in (2, 3, 4)}
    profile_set = "all-configured"
    if len(profiles) == 1:
        profile_set = "alternate-" + str(next(iter(profiles)))
    elif profiles == {2, 3}:
        profile_set = "alternates-2-and-3"
    repository = os.environ["GITHUB_REPOSITORY"]
    current = os.environ["GITHUB_RUN_ID"]
    for workflow, kinds, args in (
        ("cloud-colab.yml", {"colab_discover", "colab_download", "colab_upscale"} if profiles else set(),
         ["-f", "profiles=" + profile_set]),
        ("cloud-media.yml", {"assemble_written", "render_written", "assemble_legacy", "render_legacy"}, []),
        ("cloud-workers.yml", {"write_unit", "read_page", "tts", "transcribe"}, ["-f", "reader_slots=4"]),
    ):
        if not ready & kinds:
            continue
        running = subprocess.check_output(
            ["gh", "run", "list", "-R", repository, "--workflow", workflow, "--limit", "15",
             "--json", "databaseId,status", "--jq",
             '.[]|select(.status=="queued" or .status=="in_progress" or .status=="pending")|.databaseId'],
            text=True,
        ).split()
        if any(value != current for value in running):
            continue
        subprocess.run(["gh", "workflow", "run", workflow, "-R", repository, *args], check=True)


if __name__ == "__main__":
    try:
        run()
    except CloudCapacityHold as hold:
        print(hold, flush=True)
