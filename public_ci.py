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
    stage_names = r'(?:reading|writing|speech|assembly|publishing|render-[0-9]+|colab-[0-9]+)'
    stages = re.compile(rf'Started stage {stage_names}(?: on Colab slot [0-9]+)?')
    exhausted = re.compile(rf'Stage {stage_names} exhausted its eligible keys; keeping its work for the next run\.')
    messages = {'Private queue checkpoint verified.', 'Private queue restored and verified without writes.',
                'Retrieving the verified Drive export.',
                'Uploading privately to the verified channel.', 'Private YouTube upload confirmed.',
                'Saved ready work for one automatic follow-up.',
                'Session ended: no ready work in this session',
                'Session ended: production time limit'}
    with subprocess.Popen([sys.executable,'-u',script,*sys.argv[2:]], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace') as child:
        for raw in child.stdout:
            line = raw.strip()
            if line in messages or stages.fullmatch(line) or exhausted.fullmatch(line):
                print(line, flush=True)
        result = child.wait()
    status = 'Production command completed.' if result == 0 else 'Production command needs attention.'
    print(status, flush=True)
    if summary:
        Path(summary).write_text(f'## Manga Studio\n\n{status} See the private dashboard for project details.\n',
                                 encoding='utf-8')
    return result


if __name__ == '__main__':
    raise SystemExit(main())
