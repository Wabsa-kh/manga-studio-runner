"""Run production without sending private project diagnostics to Actions logs."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def main():
    script = sys.argv[1]
    env = dict(os.environ)
    event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    inputs = event.get('inputs') or {}
    bindings = {
        'hosted_job.py': {'queue_command':'STUDIO_QUEUE_COMMAND'},
        'cloud_publish.py': {'export_id':'STUDIO_EXPORT_ID', 'video_title':'STUDIO_VIDEO_TITLE'},
    }
    if script not in bindings:
        raise ValueError('Unknown production entry point.')
    for field, variable in bindings[script].items():
        if field in inputs:
            env[variable] = str(inputs[field])
    summary = env.pop('GITHUB_STEP_SUMMARY', None)
    stage_names = r'(?:reading(?:-[0-9]+)?|writing(?:-[0-9]+)?|presentation|speech(?:-[0-9]+)?|assembly|publishing|render-[0-9]+|colab-[0-9]+)'
    stages = re.compile(rf'Started stage {stage_names}(?: on Colab slot [0-9]+)?')
    exhausted = re.compile(rf'Stage {stage_names} exhausted its eligible keys; keeping its work for the next run\.')
    key_hold = re.compile(rf'Session ended: remaining work blocked after key sweep: {stage_names}(?:, {stage_names})*')
    recovered = re.compile(r'Recovered [0-9]+ production tasks from known failures\.')
    assembly_progress = re.compile(r'Assembly (?:downloaded [0-9]+ clips|joined [0-9]+ clips in [0-9.]+s|verified in [0-9.]+s|uploading [0-9.]+ GiB to Drive [0-9]+)\.')
    compilation = re.compile(r'(?:Preparing Part [0-9]+ of [0-9]+\.|Compilation failed during (?:part preparation|final join) \((?:runner disk full|invalid video timestamps|runner memory exhausted|invalid video data|encoder error)\)\.)')
    cleanup = re.compile(r'(?:Released [0-9]+ rendered clips after verifying the finished parts\.|'
                         r'Full release needs another production attempt \([A-Za-z]+\)\.|'
                         r'Removed [0-9]+ obsolete legacy (?:manifests|objects) \([0-9]+\.[0-9]+ GiB\)\.|'
                         r'Removed [0-9]+ unreferenced workspace files from Drive [0-9]+\.|'
                         r'Removed [0-9]+ working and cache files from verified finished parts\.)')
    messages = {'Private queue checkpoint verified.', 'Private queue restored and verified without writes.',
                'Queue Drive request limit reached. Retrying.',
                'Queue Drive transfer timed out. Retrying.',
                'No production queue exists. Nothing was written to Drive.',
                'The idle Studio workspaces and queue checkpoint were removed.',
                'Idle workspace cleanup will retry from its saved checkpoint.',
                'Retrieving the verified Drive export.',
                'Uploading privately to the verified channel.', 'Private YouTube upload confirmed.',
                'Saved ready work for an automatic follow-up.',
                'Ready work saved for the next scheduled or manual run.',
                'Finalizing a verified full video.',
                'Full release verified. Working files are kept for scheduled cleanup.',
                'Full release deferred. Verified parts and progress were kept.',
                'Drive video copies removed after the full private YouTube upload was verified.',
                'Full private YouTube video verified.',
                'Archived compilation queued.',
                'Finalizing an archived collection.',
                'Archived compilation deferred. Drive video copies were retained.',
                'Project working-file cleanup deferred. Verified finished parts were kept.',
                'Release checkpoint pending. Retrying Drive verification.',
                'Session ended: release and storage maintenance only',
                'Session ended: no ready work in this session',
                'Session ended: production time limit'}
    with subprocess.Popen([sys.executable,'-u',script,*sys.argv[2:]], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace') as child:
        for raw in child.stdout:
            line = raw.strip()
            if line in messages or any(pattern.fullmatch(line) for pattern in (stages, exhausted, key_hold, recovered, cleanup, compilation, assembly_progress)):
                print(line, flush=True)
            elif line == 'CheckpointUnavailable: Hosted queue Drive request limit persisted after retries.':
                print('Hosted queue Drive request limit persisted after retries.', flush=True)
        result = child.wait()
    status = 'Production command completed.' if result == 0 else 'Production command needs attention.'
    print(status, flush=True)
    if summary:
        Path(summary).write_text(f'## Manga Studio\n\n{status} See the private dashboard for project details.\n',
                                 encoding='utf-8')
    return result


if __name__ == '__main__':
    raise SystemExit(main())
