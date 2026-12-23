#!/usr/bin/env python3
"""Hold back review issues for notebooks that have not passed CI on main.

Used by detect-new-notebooks.yml, which verifies or files review issues before
opening an nd_review_id auto-inject PR. This script decides which reconciled
candidates may go ahead. A `create_new` notebook goes ahead only if the newest
"Run Notebook (<path>)" job for it, in a completed main-push run of
run_and_publish_notebooks.yml, succeeded on a non-null git blob matching the
content checked out now. On main that job also succeeds when it promotes a
cached copy instead of executing, but the cache only holds notebooks that
passed on a review branch with identical source, so that still counts as a pass.

Anything else for `create_new` is held back: no issue, no nd_review_id, just a
warning, a line in the step summary and an entry in the workflow's rolling
"review-held" notice issue. A held notebook still lacks an nd_review_id, so a
later run picks it up again once CI passes on main: after its failed job is
re-run, or after a push that changes it. Dispatched CI runs do not count. Only
a failed or timed-out job marks a hold for notification; a notebook still
waiting for CI (running, cancelled, changed since, or no result yet) is held
quietly.

Explicit dispositions from reconcile:
  - `reuse`: eligible existing review issue already exists -> bypasses CI gate.
  - `create_new` (or omitted on dry runs): requires passing CI or skip-list.
  - `defer_pending_metadata`: open issue waiting on on-issue-opened.yml ->
    excluded from both gated and held so it neither files nor pages anyone.
  - `quarantine`: conflict/collision requiring editor action -> excluded from
    both gated and held; surfaced in reconcile summary and fails the run.

Env:
  CANDIDATES_FILE  path to JSON list of reconciled/scanned candidates (preferred)
  CANDIDATES_JSON  inline JSON fallback when CANDIDATES_FILE is unset
  GATED_OUT        optional path to write gated JSON list
  HELD_OUT         optional path to write held JSON list
  GH_TOKEN         token with actions: read
  TRIGGER_RUN_ID   the CI run that triggered this workflow (optional)
  GITHUB_REPOSITORY, GITHUB_API_URL, GITHUB_OUTPUT, GITHUB_STEP_SUMMARY (set by Actions)

Writes to GITHUB_OUTPUT: gated_file (when GATED_OUT is set), held_file (when
HELD_OUT is set), count=<n>, and held=<JSON list of {source_path, reason, url,
notify}> (url may be null).
"""

import json
import os
from pathlib import Path
import re
import subprocess
import urllib.request

CI_WORKFLOW = 'run_and_publish_notebooks.yml'
LOOKBACK_RUNS = 300  # newest completed main-push CI runs searched, fetched a page at a time
JOB_NAME = re.compile(r'^Run Notebook \((.+)\)$')
SKIP_LIST = '.github/skip-notebooks.txt'
VALID_DISPOSITIONS = frozenset({'reuse', 'create_new', 'defer_pending_metadata', 'quarantine'})


def get_json(path):
    api = os.environ.get('GITHUB_API_URL', 'https://api.github.com')
    req = urllib.request.Request(f'{api}/{path}', headers={
        'Authorization': f'Bearer {os.environ["GH_TOKEN"]}',
        'Accept': 'application/vnd.github+json',
    })
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def _run_sort_key(run):
    """Higher tuple means newer workflow run."""
    run_number = run.get('run_number')
    created_at = run.get('created_at') or ''
    raw_id = run.get('id')
    try:
        run_id = int(raw_id) if raw_id is not None else -1
    except (TypeError, ValueError):
        run_id = -1
    return (
        run_number if isinstance(run_number, int) and not isinstance(run_number, bool) else -1,
        created_at if isinstance(created_at, str) else '',
        run_id,
    )


def _qualifies_as_main_push_run(run):
    if not isinstance(run, dict) or run.get('id') is None:
        return False
    if run.get('status') not in (None, 'completed'):
        return False
    if run.get('event') not in (None, 'push'):
        return False
    if run.get('head_branch') not in (None, 'main'):
        return False
    return True


def merge_trigger_run(trigger_run, paged_runs, *, truncated=False):
    """Lazily merge an optional trigger run into newest-first paged runs in chronological order.

    If `truncated` evaluates truthy (the lookback window hit its page cap before
    exhausting history) and `trigger_run` is strictly older than every fetched run,
    it is NOT appended so an old trigger cannot bypass uninspected intermediate failures.
    """
    pending = trigger_run if _qualifies_as_main_push_run(trigger_run) else None
    pending_id = str(pending['id']) if pending is not None else None
    is_truncated = truncated if callable(truncated) else (lambda: bool(truncated))
    seen = set()

    for page_runs in paged_runs:
        for run in page_runs:
            run_id = str(run['id'])
            if run_id in seen:
                continue
            if pending is not None and run_id == pending_id:
                pending = None
                seen.add(run_id)
                yield run
                continue
            if pending is not None and _run_sort_key(pending) >= _run_sort_key(run):
                seen.add(pending_id)
                yield pending
                pending = None
            seen.add(run_id)
            yield run

    if pending is not None and pending_id not in seen and not is_truncated():
        seen.add(pending_id)
        yield pending


def ci_runs(repo, trigger_run_id=None):
    """Completed main-push runs of the CI workflow, newest first, fetched lazily."""
    trigger_run = get_json(f'repos/{repo}/actions/runs/{trigger_run_id}') if trigger_run_id else None
    max_pages = LOOKBACK_RUNS // 100
    state = {'truncated': False}

    def pages():
        for page in range(1, max_pages + 1):
            runs = get_json(
                f'repos/{repo}/actions/workflows/{CI_WORKFLOW}/runs'
                f'?branch=main&event=push&status=completed&per_page=100&page={page}'
            )['workflow_runs']
            if page == max_pages and len(runs) == 100:
                state['truncated'] = True
            yield runs
            if len(runs) < 100:
                return

    yield from merge_trigger_run(trigger_run, pages(), truncated=lambda: state['truncated'])


def notebook_jobs(repo, run_id):
    """{notebook path: job} for the Run Notebook jobs of a run's latest attempt."""
    jobs, page = {}, 1
    while True:
        data = get_json(
            f'repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100&page={page}'
        )
        for job in data['jobs']:
            m = JOB_NAME.match(job['name'])
            if m:
                jobs[m.group(1)] = job
        if not data['jobs'] or page * 100 >= data['total_count']:
            return jobs
        page += 1


def blob(rev, path):
    """Git blob id of books/<path> at <rev>, or None if it is not there."""
    out = subprocess.run(
        ['git', 'rev-parse', '--verify', '--quiet', f'{rev}:books/{path}'],
        capture_output=True, text=True,
    )
    return out.stdout.strip() or None


def skip_listed(skip_file=SKIP_LIST):
    try:
        with open(skip_file, encoding='utf-8') as f:
            skipped = set()
            for line in f:
                entry = line.strip()
                if entry and not entry.startswith('#'):
                    skipped.add(entry.removeprefix('books/'))
            return skipped
    except FileNotFoundError:
        return set()


# Only these ping anyone. Anything else (still running, stale, not run) is CI pending. A
# cancelled job is not the author's failure (a newer run or a person stopped it), so it waits.
CONCLUSIONS = {'failure': 'CI failed', 'timed_out': 'CI timed out'}
BAD_PATH = re.compile(r'[\s\x00-\x1f\x7f]')  # CI splits its notebook list on whitespace


def disposition_of(candidate):
    """Return validated explicit disposition (defaults to create_new for dry runs)."""
    if 'disposition' not in candidate:
        return 'create_new'
    disp = candidate['disposition']
    if disp not in VALID_DISPOSITIONS:
        raise ValueError(f"Unknown candidate disposition: {disp!r}")
    return disp


def needs_ci(candidate, skipped):
    path = candidate['source_path']
    return disposition_of(candidate) == 'create_new' and path not in skipped and not BAD_PATH.search(path)


def evaluate(candidates, runs, jobs_of, blob_at, head='HEAD', skipped=frozenset()):
    """Split candidates into (gated, held).

    held items are {source_path, reason, url, notify}. notify is True only when CI
    failed or timed out; a notebook merely waiting for CI pings nobody.
    Skip-listed create_new notebooks pass as before (CI never runs them), flagged ci_skipped.
    reuse candidates bypass CI. defer_pending_metadata and quarantine candidates are kept
    out of both gated and held.
    """
    # Validate all dispositions up front so bad contracts fail closed even when runs are empty.
    for candidate in candidates:
        disposition_of(candidate)

    need = {c['source_path'] for c in candidates if needs_ci(c, skipped)}
    newest = {}  # path -> (run, job) of the newest CI job for that notebook
    for run in runs if need else ():
        if need <= newest.keys():
            break
        for path, job in jobs_of(run).items():
            if path in need and path not in newest:
                newest[path] = (run, job)

    gated, held = [], []
    hold = lambda path, reason, url=None, notify=False: held.append(
        {'source_path': path, 'reason': reason, 'url': url, 'notify': notify})
    for c in candidates:
        path = c['source_path']
        disp = disposition_of(c)
        if disp == 'reuse':
            gated.append(c)  # verified existing review issue: only ID injection / repair is left
        elif disp in {'defer_pending_metadata', 'quarantine'}:
            continue
        elif path in skipped:
            gated.append({**c, 'ci_skipped': True})
        elif BAD_PATH.search(path):
            hold(path, 'path contains whitespace or control characters, which CI cannot run')
        elif path not in newest:
            hold(path, f'waiting for CI: no finished result in the last {LOOKBACK_RUNS} main runs')
        else:
            run, job = newest[path]
            head_blob = blob_at(head, path)
            run_blob = blob_at(run['head_sha'], path)
            if head_blob is None or run_blob is None:
                hold(path, 'waiting for CI: could not verify notebook revision in git', run['html_url'])
            elif run_blob != head_blob:
                hold(path, 'waiting for CI: changed since CI last ran it', run['html_url'])
            elif job['conclusion'] == 'cancelled':
                hold(path, 'waiting for CI: its job was cancelled; re-run it', job['html_url'])
            elif job['conclusion'] in CONCLUSIONS:
                hold(path, CONCLUSIONS[job['conclusion']], job['html_url'], notify=True)
            elif job['conclusion'] != 'success':
                hold(path, f'CI {job["conclusion"]}' if job['conclusion']
                     else 'waiting for CI: still running', job['html_url'])
            else:
                gated.append(c)
    return gated, held


def write_summary(lines):
    with open(os.environ.get('GITHUB_STEP_SUMMARY', os.devnull), 'a', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def _load_candidates():
    candidates_file = os.environ.get('CANDIDATES_FILE')
    if candidates_file:
        return json.loads(Path(candidates_file).read_text(encoding='utf-8'))
    return json.loads(os.environ['CANDIDATES_JSON'])


def _write_json_file(path_str, data):
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def main():
    repo = os.environ['GITHUB_REPOSITORY']
    candidates = _load_candidates()
    trigger = os.environ.get('TRIGGER_RUN_ID') or None
    if trigger:
        print(f'Triggered by CI run {trigger}')

    skipped = skip_listed()
    runs = ci_runs(repo, trigger)
    gated, held = evaluate(
        candidates, runs, lambda run: notebook_jobs(repo, run['id']), blob, skipped=skipped,
    )

    for c in gated:
        why = ('eligible review issue already exists' if disposition_of(c) == 'reuse' else
               'skip-listed, filed without CI' if c.get('ci_skipped') else 'passed CI')
        print(f"Go ahead: {c['source_path']} ({why})")
    for h in held:
        warning = (f"Review issue held back for {h['source_path']}: {h['reason']}"
                   + (f" ({h['url']})" if h['url'] else '') + '. See the run summary to unblock it.')
        escaped = warning.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print(f"::warning::{escaped}")

    if held:
        lines = [
            '### Review issues held back until CI passes',
            '',
            'No review issue or `nd_review_id` was created for these notebooks. They stay '
            'pending until their current version passes CI on main. To unblock one, re-run '
            'its failed or cancelled job on that main run (possible for 30 days) or push a '
            'fix to the notebook. This workflow runs again when that CI run finishes. A '
            'manually dispatched CI run does not count.',
            '',
            '| Notebook | Reason | CI |',
            '|---|---|---|',
        ]
        cell = lambda s: s.replace('`', '').replace('|', '\\|')
        lines += [f"| `{cell(h['source_path'])}` | {h['reason']} | "
                  + (f"[link]({h['url']})" if h['url'] else '') + ' |' for h in held]
        write_summary(lines)
    skip_filed = [c['source_path'] for c in gated if c.get('ci_skipped')]
    if skip_filed:
        write_summary(['', '### Filed without CI', '',
                       'These are in `.github/skip-notebooks.txt`, so CI does not execute them. '
                       'Their review issue is filed as before, with a note saying so.', '']
                      + [f'- `{p}`' for p in skip_filed])

    gated_out = os.environ.get('GATED_OUT')
    held_out = os.environ.get('HELD_OUT')
    if gated_out:
        _write_json_file(gated_out, gated)
    if held_out:
        _write_json_file(held_out, held)

    with open(os.environ.get('GITHUB_OUTPUT', os.devnull), 'a', encoding='utf-8') as f:
        if gated_out:
            f.write(f'gated_file={gated_out}\n')
        else:
            f.write(f'gated={json.dumps(gated)}\n')
        if held_out:
            f.write(f'held_file={held_out}\n')
        f.write(f'count={len(gated)}\n')
        f.write(f'held={json.dumps(held)}\n')


if __name__ == '__main__':
    main()
