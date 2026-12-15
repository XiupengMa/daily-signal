"""Choose a single safe recovery after an independent delivery check."""
import datetime as dt
import json
import os
import subprocess
import sys

from .core import dates, scheduled_due
from .publish import Publisher


def github_run(run_id):
    if not run_id.isascii() or not run_id.isdecimal():
        raise RuntimeError('Job owner is not a GitHub run')
    path = 'repos/' + os.environ['GITHUB_REPOSITORY'] + '/actions/runs/' + run_id
    return json.loads(subprocess.check_output(['gh','api',path],timeout=45))


def recovery_owner(site, job, date, now):
    """Check server-side ownership and GitHub termination before spending again."""
    if job.get('date') != date:
        raise RuntimeError('Job date mismatch')
    if job['state'] == 'not_started':
        return ''
    run_id = str(job['runId'])
    cost = job['apiUsd'] + job.get('pendingUsd', 0)
    print(f"Owner {run_id}, {job['state']}, stage {job.get('stage','unknown')}, "
          f"approved {job.get('approved',0)}, available USD {5-cost:.4f}",flush=True)
    if not job.get('durable') or job.get('automaticAttempts',0) >= 1 or not 0 <= cost < 5:
        raise RuntimeError('Recovery requires a durable ledger, available budget and an unused recovery')
    if job['state'] == 'failed':
        if not job.get('retryable'):
            raise RuntimeError('The recorded failure requires review')
    elif job['state'] in ('generating','rendering'):
        heartbeat = dt.datetime.fromisoformat(job.get('updatedAt') or job['startedAt'])
        if now-heartbeat < dt.timedelta(minutes=10):
            raise RuntimeError('Recent worker heartbeat, refusing takeover')
    else:
        raise RuntimeError('Unexpected job state for a missing edition')
    owner = github_run(run_id)
    if (owner['status'] != 'completed' or owner['head_branch'] != 'main'
            or owner['path'] != '.github/workflows/daily.yml'
            or owner['conclusion'] not in ('failure','timed_out','cancelled','startup_failure')):
        raise RuntimeError('Prior workflow has not terminated with a recoverable failure')
    if job['state'] != 'failed':
        site.stage = 'interrupted'
        site.approved = job.get('approved',0)
        site.status(date,run_id,'failed',cost,'Terminal worker, outstanding spend retained',retryable=True)
    return run_id


def plan():
    date, _ = dates()
    requested = os.environ.get('RESUME_RUN_ID','')
    delivery = os.environ.get('DELIVERY_CHECK') == 'true'
    scheduled = os.environ.get('GITHUB_EVENT_NAME') == 'schedule'
    if requested and (delivery or scheduled or not requested.isascii() or not requested.isdecimal()):
        raise RuntimeError('Invalid manual recovery request')
    if os.environ.get('CHECKPOINT_ONLY') == 'true' and not requested:
        raise RuntimeError('Checkpoint-only rendering requires a named recovery')
    if scheduled and not scheduled_due():
        print('Outside the Pacific delivery window. No edition checked or generated.')
        return 'skip', ''
    if not delivery and not scheduled:
        return 'generate', requested
    result = subprocess.run([sys.executable,'scripts/verify_delivery.py','--date',date],check=False)
    if result.returncode not in (0,2):
        raise RuntimeError('Unable to confirm public delivery. Paid recovery blocked.')
    site = Publisher()
    job = site.get('/api/jobs?date='+date).raise_for_status().json()
    if result.returncode == 0:
        if job.get('state') in ('generating','rendering','failed') and job.get('runId'):
            site.stage = 'verified'
            site.approved = job.get('approved',0)
            site.status(date,job['runId'],'published',job['apiUsd']+job.get('pendingUsd',0),
                        'Reconciled after anonymous playback verification')
        return 'verified', ''
    if not scheduled_due():
        raise RuntimeError('Automatic generation is limited to the Pacific morning')
    resume = recovery_owner(site,job,date,dt.datetime.now(dt.timezone.utc))
    return 'generate', resume


if __name__ == '__main__':
    action, resume_id = plan()
    with open(os.environ['GITHUB_OUTPUT'],'a') as output:
        print('action='+action,file=output)
        print('resume='+resume_id,file=output)
    print('Delivery decision:',action,'recovery owner:',resume_id or 'none')
