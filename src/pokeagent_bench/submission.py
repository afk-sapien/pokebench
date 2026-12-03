"""Community submissions: `submit` packs a finished suite run, `verify` checks one by replay.

A bundle is a zip of controller input logs and results. It holds no ROM, save
state, screenshot, prompt or model reply. `verify` trusts nothing in it: start
states, task definitions and limits come from the verifier's own setup, and the
score is recomputed by replaying the recorded inputs. No model is called.
"""
from dataclasses import asdict
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import socket
import tempfile
from urllib.parse import urlsplit
import zipfile

from . import BENCHMARK_VERSION, __version__, suite_versions
from .catalog_batch import report
from .catalog_execution import select_scenario
from .core import Limits, counted, digest, encoded, write_json
from .quick_run import SUITES, millions, new_plan

FORMAT = 'pokebench-submission-v1'
REPORT_FORMAT = 'pokebench-verified-report-v1'
LABEL = 'Community, replay verified, model unverified'
SELF_REPORTED = ('model identity', 'token counts', 'attempts', 'no outside help')
CAMPAIGN_TASK = 'campaign-full-game'
ATTACHMENT_LIMIT = 25_000_000  # GitHub issue attachment limit
UNPACKED_LIMIT = 500_000_000
READ_CHUNK = 1 << 20
REPLAY_FILES = ('manifest.json', 'actions.jsonl', 'result.json')
MEMBER = re.compile(r'plan\.json|submit\.json|cell-\d{4}/(?:' + '|'.join(
    re.escape(name) for name in REPLAY_FILES) + ')')
CONTENTS = {
    'plan.json': 'the task list with its limits and start state hashes',
    'submit.json': 'this summary and a SHA-256 for every file',
    'manifest.json': 'harness and package versions, model id, provider, settings, limits, timestamps',
    'actions.jsonl': 'every controller input and the game facts read after it',
    'result.json': 'score, stop reason, token counts, timings',
}
HANDLE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?')
# The docs and messages show this where your own name goes.
PLACEHOLDER = 'YOUR_GITHUB_NAME'
PRIVATE = re.compile(
    r'/home/|/Users/|/root/|/mnt/|/tmp/|/var/|file://|[A-Za-z]:\\+Users\\'
    r'|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}'
    r'|AIza[\w-]{30,}|xox[abprs]-[\w-]{10,}|Bearer\s+[\w.~+/-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY')
SECRET_NAME = re.compile(r'KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL', re.I)
CELL_KEYS = ('id', 'task_id', 'variant', 'repeat', 'mode', 'category', 'fixture_sha256',
             'evaluation_spec_sha256', 'token_limit', 'decision_limit', 'reasoning_effort')
CELL_ID = re.compile(r'cell-\d{4}')
DECISION = re.compile(r'decision-(\d+)-')


ENTRY_KEYS = ('benchmark', 'package_version', 'source_sha256')
CLOSED = 'Submissions are not open yet. They open with the frozen v0.61 release'


def accepted_harness(path=Path(__file__).parent / 'accepted_harness.json'):
    """The frozen releases that submissions are accepted from. Empty means submissions are closed."""
    entries = json.loads(Path(path).read_text())['accepted']
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != set(ENTRY_KEYS) or not all(
                isinstance(value, str) and value for value in entry.values()):
            raise ValueError('accepted_harness.json: every entry needs exactly ' + ', '.join(ENTRY_KEYS))
    return entries


def this_harness():
    """This checkout, described the way a run manifest records it."""
    sources = {path.name: digest(path.read_bytes()) for path in sorted(Path(__file__).parent.glob('*.py'))}
    return {'benchmark': BENCHMARK_VERSION, 'package_version': __version__, 'source_sha256': digest(encoded(sources))}


def harness_accepted(manifest):
    return any(all(manifest.get(key) == entry[key] for key in ENTRY_KEYS) for entry in accepted_harness())


def harness_refusal(found, subject):
    """Say why a harness is refused, naming what is accepted."""
    entries = accepted_harness()
    if not entries:
        return CLOSED
    names = ' or '.join(f'{entry["benchmark"]} (package {entry["package_version"]}, source '
                        f'{entry["source_sha256"][:12]})' for entry in entries)
    return (f'{subject} {found.get("benchmark")} (package {found.get("package_version")}, source '
            f'{str(found.get("source_sha256"))[:12]}). Accepted: {names} only. Check out that release unchanged')


def local_names():
    """Names on this machine that should not appear in a public bundle."""
    names = {Path.home().name, socket.gethostname()}
    try:
        names.add(getpass.getuser())
    except (KeyError, OSError):
        pass
    return sorted(name for name in names if len(name) >= 3)


def privacy_findings(files, names):
    """Return text that looks like a path, a local name or a credential. Nothing is printed in full."""
    secrets = [value for key, value in os.environ.items() if SECRET_NAME.search(key) and len(value) >= 12]
    named = re.compile(r'(?<![A-Za-z0-9])(?:' + '|'.join(re.escape(name) for name in names) + r')(?![A-Za-z0-9])',
                       re.I) if names else None
    findings = []
    for name, data in files.items():
        text = data.decode()
        for match in PRIVATE.finditer(text):
            findings.append(f'{name}: path or key shaped text "{match[0][:10]}..."')
        if any(secret in text for secret in secrets):
            findings.append(f'{name}: the value of a secret environment variable')
        for match in named.finditer(text) if named else ():
            findings.append(f'{name}: local user or host name "{match[0]}"')
        if len(findings) >= 20:
            break
    return findings


def without_provenance(scenario):
    """The scenario without catalog_rebind.source, which only records where a fixture was rebuilt.

    Setup on 0.37.0 to 0.37.2 wrote the user's own fixture folder there, so it differs between
    machines and can hold a local path. Every other field still has to match the benchmark fixture.
    """
    scenario = json.loads(json.dumps(scenario))
    rebind = scenario.get('catalog_rebind') if isinstance(scenario, dict) else None
    if isinstance(rebind, dict):
        rebind.pop('source', None)
    return scenario


def public_manifest(manifest, endpoint_host):
    """Drop the endpoint address, the platform string and the fixture provenance path.

    A host name can identify the submitter.
    """
    manifest = json.loads(json.dumps(manifest))
    manifest.pop('platform', None)
    if 'scenario' in manifest:
        manifest['scenario'] = without_provenance(manifest['scenario'])
    configuration = manifest.get('agent', {}).get('configuration') or {}
    endpoint = configuration.pop('endpoint', None)
    if endpoint and endpoint_host:
        configuration['endpoint_host'] = urlsplit(endpoint).hostname
    return manifest


def check_handle(handle):
    """Refuse the placeholder and anything that is not a GitHub user name. enter checks before a run starts."""
    if handle is not None and handle.strip().upper() == PLACEHOLDER:
        raise ValueError(f'{PLACEHOLDER} is a placeholder. Pass your own GitHub user name with --handle, '
                         'or leave --handle out to submit without credit')
    if handle is not None and not HANDLE.fullmatch(handle):
        raise ValueError('The handle must be a GitHub user name')


def collect(run, *, handle=None, attempts=1, endpoint_host=False):
    """Read a finished suite run and return the bundle files as bytes."""
    run = Path(run)
    if not accepted_harness():
        raise ValueError(CLOSED)
    if not (run / 'plan.json').is_file():
        raise ValueError(f'{run} is not a suite run folder. Pass the folder that run --suite wrote')
    plan = json.loads((run / 'plan.json').read_text())
    if plan.get('suite') not in SUITES:
        raise ValueError('Only runs made with run --suite can be submitted')
    check_handle(handle)
    if type(attempts) is not int or attempts < 1:
        raise ValueError('Attempts must be a positive integer')
    models = {(cell['provider'], cell['model']) for cell in plan['cells']}
    if len(models) != 1:
        raise ValueError('A submission covers one model')
    rows = report(run)['cells']
    unfinished = [row['task_id'] for row in rows if row['state'] != 'finished']
    if unfinished:
        raise ValueError(f'{len(unfinished)} of {len(rows)} runs are not finished: ' + ', '.join(unfinished[:5])
                         + '. Run the same run command again to finish them')
    files = {'plan.json': encoded(plan)}
    hosts = set()
    harness = this_harness()
    for cell in plan['cells']:
        folder = run / cell['id']
        manifest = json.loads((folder / 'manifest.json').read_text())
        if not harness_accepted(manifest):
            raise ValueError(harness_refusal(manifest, f'{cell["task_id"]} ran on'))
        harness = {key: manifest[key] for key in ENTRY_KEYS}
        manifest = public_manifest(manifest, endpoint_host)
        hosts.add(manifest['agent'].get('configuration', {}).get('endpoint_host'))
        files[f'{cell["id"]}/manifest.json'] = encoded(manifest)
        for name in REPLAY_FILES[1:]:
            path = folder / name
            if path.is_file():
                files[f'{cell["id"]}/{name}'] = path.read_bytes()
            elif name == 'actions.jsonl':
                files[f'{cell["id"]}/{name}'] = no_actions(folder, cell['task_id'])
            else:
                raise ValueError(f'{path} is missing. Run the same run command again to finish it')
    provider, model = next(iter(models))
    summary = {'format': FORMAT, 'suite': plan['suite'], 'benchmark': plan['benchmark'], 'provider': provider,
               'model': model, 'handle': handle, 'attempts_declared': attempts,
               'harness': harness, 'tokens_self_reported': sum(row['tokens'] for row in rows),
               'files': {name: digest(data) for name, data in files.items()}}
    hosts.discard(None)
    if hosts:
        summary['endpoint_host'] = sorted(hosts)[0]
    if plan['suite'] == 'short':
        summary['suite_version'] = suite_version(plan['cells'])
    files['submit.json'] = encoded(summary)
    return files, summary


def suite_version(cells):
    """The Short suite version these runs make up, with its counts, or None when they match none."""
    entry = suite_versions.identify(cells)
    return None if entry is None else {key: entry[key] for key in ('benchmark', 'run_count', 'task_count')}


def version_line(version):
    if version is None:
        return 'Suite version: none. These runs match no recorded Short suite version, so they are not a ranked result.'
    return f'Suite version {suite_versions.label(version)}.'


def describe(files, summary):
    lines = [f'Bundle for suite {summary["suite"]}, model {summary["provider"]}:{summary["model"]}',
             *([version_line(summary['suite_version'])] if 'suite_version' in summary else []),
             f'Harness {summary["harness"]["benchmark"]}, package {summary["harness"]["package_version"]}',
             'GitHub handle: ' + (summary['handle'] or 'not given. Add --handle NAME to be credited'),
             f'Attempts declared: {summary["attempts_declared"]}',
             'Endpoint host: ' + summary.get('endpoint_host', 'not included'),
             f'Tokens reported: {millions(summary["tokens_self_reported"])}',
             f'Contents, {len(files)} files, {sum(map(len, files.values())) / 1e6:.1f} MB before compression:']
    for kind, meaning in CONTENTS.items():
        count = sum(name.rsplit('/', 1)[-1] == kind for name in files)
        if count:
            lines.append(f'  {count:>3} x {kind:<24} {meaning}')
    lines.append('Not included: ROM, save states, screenshots, prompts, model replies, notes, the endpoint address '
                 'and the platform string.')
    return '\n'.join(lines)


def submit(run, output=None, *, handle=None, attempts=1, endpoint_host=False, check_names=True):
    files, summary = collect(run, handle=handle, attempts=attempts, endpoint_host=endpoint_host)
    print(describe(files, summary), flush=True)
    findings = privacy_findings(files, local_names() if check_names else [])
    if findings:
        raise ValueError('Privacy scan stopped the bundle. Nothing was written.\n  ' + '\n  '.join(findings)
                         + '\nIf your user or host name is also a word in the game, add --skip-name-check')
    print('Privacy scan: no absolute paths, key shaped text'
          + (', user names or host names found.' if check_names else ' found. Name check skipped.'), flush=True)
    name = re.sub(r'[^A-Za-z0-9.]+', '-', summary['model'])
    output = Path(output) if output else Path(f'{name}-{summary["suite"]}.pokebench.zip')
    if output.exists():
        raise ValueError(f'{output} already exists. Choose another --output')
    temporary = output.with_name(output.name + '.tmp')
    with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for member in sorted(files):
            archive.writestr(zipfile.ZipInfo(member), files[member], zipfile.ZIP_DEFLATED, 9)
    size = temporary.stat().st_size
    if size > ATTACHMENT_LIMIT:
        temporary.unlink()
        raise ValueError(f'The bundle is {size / 1e6:.1f} MB. GitHub issues take at most '
                         f'{ATTACHMENT_LIMIT / 1e6:.0f} MB. Nothing was written')
    temporary.replace(output)
    if summary['suite'] == 'smoke':
        print(f'Wrote {output}, {size / 1e6:.2f} MB. This is the smoke suite. It checks the submission path and is '
              'never a leaderboard result, so do not open an issue for it.', flush=True)
    else:
        print(f'Wrote {output}, {size / 1e6:.2f} MB. Attach it to a submission issue.', flush=True)
    return None


def open_bundle(path):
    """Read an untrusted bundle into memory. Only known file names are accepted and nothing is extracted."""
    path = Path(path)
    if path.stat().st_size > ATTACHMENT_LIMIT:
        raise ValueError(f'Bundle is larger than {ATTACHMENT_LIMIT / 1e6:.0f} MB')
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise ValueError('Bundle is not a zip file') from None
    with archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        refused = [name for name in names if not MEMBER.fullmatch(name)]
        if refused:
            raise ValueError(f'Bundle holds an entry that is not allowed: {refused[0]!r}')
        if len(set(names)) != len(names):
            raise ValueError('Bundle holds the same file twice')
        # bzip2 and lzma members decompress with no output bound.
        if any(entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for entry in entries):
            raise ValueError('Bundle uses a compression method other than stored or deflate')
        if sum(entry.file_size for entry in entries) > UNPACKED_LIMIT:
            raise ValueError('Bundle unpacks to more than the size limit')
        files = {}
        try:
            for entry in entries:
                # zipfile ends each member at its recorded size, which the sum above bounds. Reading it whole
                # inflates the full stream first, so a member that inflates far past that size is read in chunks.
                with archive.open(entry) as stream:
                    files[entry.filename] = b''.join(iter(lambda: stream.read(READ_CHUNK), b''))
        except (zipfile.BadZipFile, OSError, EOFError, ValueError):
            raise ValueError('Bundle is damaged') from None
        return files


def parse(files, name):
    try:
        value = json.loads(files[name])
    except KeyError:
        raise ValueError(f'Bundle is missing {name}') from None
    except ValueError:
        raise ValueError(f'{name} is not valid JSON') from None
    if not isinstance(value, dict):
        raise ValueError(f'{name} is not a JSON object')
    return value


def check_plan(files, fixtures):
    """Compare the claimed task list with the suite this checkout defines. Return the trusted plan."""
    summary, claimed = parse(files, 'submit.json'), parse(files, 'plan.json')
    if summary.get('format') != FORMAT:
        raise ValueError('Unknown bundle format')
    hashes = {name: digest(data) for name, data in files.items() if name != 'submit.json'}
    if summary.get('files') != hashes:
        raise ValueError('Bundle files do not match the hashes in submit.json')
    suite = claimed.get('suite')
    if suite not in SUITES or summary.get('suite') != suite:
        raise ValueError('Bundle does not name a known suite')
    cells = claimed.get('cells')
    if not isinstance(cells, list) or not cells or not all(isinstance(cell, dict) for cell in cells):
        raise ValueError('Bundle plan has no runs')
    models = {(str(cell.get('provider')), str(cell.get('model'))) for cell in cells}
    if len(models) != 1 or models != {(summary.get('provider'), summary.get('model'))}:
        raise ValueError('A submission covers one model')
    provider, model = next(iter(models))
    if provider == 'random' and suite != 'smoke':
        raise ValueError('The random player runs the smoke suite only')
    trusted = new_plan(suite, fixtures, provider, model)
    if suite == 'short':
        trusted = recorded_version(trusted, cells)
    # Runs are matched by task, variant and repeat, not by folder. A run topped up from an older Short suite
    # version keeps the folder it was made in, so the same runs can sit under other ids than a fresh plan's.
    run = lambda cell: (str(cell.get('task_id')), str(cell.get('variant')), str(cell.get('repeat')))
    expected = {run(cell): {key: cell.get(key) for key in CELL_KEYS if key != 'id'} for cell in trusted['cells']}
    found = {run(cell): {key: cell.get(key) for key in CELL_KEYS if key != 'id'} for cell in cells}
    missing = sorted({row['task_id'] for key, row in expected.items() if key not in found})
    if missing:
        raise ValueError('Bundle is missing tasks of the suite: ' + ', '.join(missing))
    if len(found) != len(cells) or set(found) != set(expected):
        raise ValueError('Bundle holds runs that are not part of the suite')
    ids = [cell.get('id') for cell in cells]
    if not all(isinstance(name, str) and CELL_ID.fullmatch(name) for name in ids) or len(set(ids)) != len(ids):
        raise ValueError('Bundle plan names a run folder twice or in an unknown form')
    changed = sorted({row['task_id'] for key, row in expected.items() if found[key] != row})
    if changed:
        raise ValueError('Start state, task definition or limits differ from the suite: ' + ', '.join(changed))
    # Each trusted run is read from the folder the bundle packed it in. Everything else comes from this checkout.
    folders = {run(cell): cell['id'] for cell in cells}
    return summary, {**trusted, 'cells': [{**cell, 'id': folders[run(cell)]} for cell in trusted['cells']]}


def recorded_version(trusted, cells):
    """The trusted Short plan, cut to an older recorded suite version when the bundle holds exactly that version.

    The bundle only picks the version. Its runs come from this checkout's own plan, and every one of them must
    still be there with the same start state and task specification. Otherwise the current suite applies.
    """
    claimed = suite_versions.identify(cells)
    if claimed is None or claimed['benchmark'] == BENCHMARK_VERSION:
        return trusted
    runs = {suite_versions.identity(run) for run in claimed['runs']}
    kept = [cell for cell in trusted['cells'] if suite_versions.identity(cell) in runs]
    if len(kept) != len(runs):
        return trusted
    return {**trusted, 'cells': kept, 'cell_count': len(kept)}


def decisions_used(actions):
    numbers = set()
    for line in actions.decode().splitlines():
        match = DECISION.match(str(json.loads(line).get('operation_id')))
        if match:
            numbers.add(int(match[1]))
    return len(numbers)


def no_actions(folder, task_id):
    """A run that sent no controller input never writes an action log. Pack an empty one, which replays."""
    result = json.loads((folder / 'result.json').read_text())
    if result.get('actions') != 0:
        raise ValueError(f'{task_id} recorded {result.get("actions")} actions but its action log is missing')
    return b''


def scoring(task_id):
    """What a suite run of this task must record about how it is played and scored."""
    if task_id == CAMPAIGN_TASK:
        from .campaign_runtime import VERSION
        return {'goal': 'campaign', 'track': 'gameplay', 'scoring_protocol': VERSION, 'score_max': 1000}
    from .evaluation_catalog import milestone_tasks, task_definition
    if task_id in milestone_tasks():
        from .milestone_runtime import PROTOCOL
        return {'goal': 'challenge', 'track': 'gameplay', 'scoring_protocol': PROTOCOL,
                'score_max': len(task_definition(task_id)['milestones'])}
    return {'goal': 'challenge', 'track': 'gameplay', 'scoring_protocol': 'catalog-tasks-v1', 'score_max': 1}


def check_cell(cell, files, fixtures, rom, work, replay):
    """Replay one gameplay run from the verifier's own start state. Return a result built from the replay."""
    manifest = parse(files, f'{cell["id"]}/manifest.json')
    result = parse(files, f'{cell["id"]}/result.json')
    actions = files.get(f'{cell["id"]}/actions.jsonl')
    if actions is None:
        raise ValueError('Bundle is missing the action log')
    if not harness_accepted(manifest):
        raise ValueError(harness_refusal(manifest, 'Ran on'))
    source = select_scenario(fixtures, cell['task_id'], cell['variant'])
    scenario = json.loads((source / 'scenario.json').read_text())
    if manifest.get('initial_sha256') != scenario['state_sha256']:
        raise ValueError('Start state is not the benchmark start for this task')
    if without_provenance(manifest.get('scenario')) != without_provenance(scenario):
        raise ValueError('Scenario differs from the benchmark fixture')
    protocol = scoring(cell['task_id'])
    maximum = protocol.pop('score_max')
    if any(manifest.get(key) != value for key, value in protocol.items()):
        raise ValueError('Goal or scoring protocol differs from the benchmark')
    # A suite cell can carry its own limits (Long does). The cell comes from the trusted plan, not the bundle.
    limits, standard = manifest.get('limits'), {**asdict(Limits()), **(cell.get('run_limits') or {})}
    if not isinstance(limits, dict) or set(limits) != set(standard):
        raise ValueError('Limits are missing')
    if any(limits[key] != value for key, value in standard.items() if key not in ('max_total_tokens', 'max_model_calls')):
        raise ValueError('Run limits differ from the benchmark')
    agent = manifest.get('agent') if isinstance(manifest.get('agent'), dict) else {}
    if agent.get('model') != cell['model']:
        raise ValueError('Manifest names a different model')
    if agent.get('reasoning_effort') != cell['reasoning_effort']:
        raise ValueError(f'Reasoning effort differs from the suite, which uses {cell["reasoning_effort"]}')
    usage = result.get('usage') if isinstance(result.get('usage'), dict) else {}
    tokens = sum(usage.get(key) if type(usage.get(key)) is int else 0 for key in ('input_tokens', 'output_tokens'))
    calls = usage.get('calls') if type(usage.get('calls')) is int else 0
    if (limits['max_model_calls'] > cell['decision_limit'] or max(calls, decisions_used(actions)) > cell['decision_limit']):
        raise ValueError(f'Over budget: more than {cell["decision_limit"]} decisions')
    # One response in flight can pass the limit, and that run then stops for the token budget.
    if limits['max_total_tokens'] > cell['token_limit'] or (
            tokens > cell['token_limit'] and result.get('stop_reason') != 'token_budget'):
        raise ValueError(f'Over budget: more than {cell["token_limit"]} tokens')
    # A lower cap means something outside the task, such as a shared suite budget, cut this run.
    if (limits['max_model_calls'], limits['max_total_tokens']) != (cell['decision_limit'], cell['token_limit']):
        raise ValueError(f'Run was capped below the task, which allows {cell["decision_limit"]} decisions '
                         f'and {cell["token_limit"]} tokens')
    if result.get('state') != 'finished' or result.get('outcome_category') in ('infrastructure_failure', 'interface_failure'):
        raise ValueError('Run did not finish')
    if result.get('score_max') != maximum:
        raise ValueError('Maximum score differs from the benchmark')
    # Each provider error row is a decision that ran again after a resume. One with unknown usage was charged its reserve.
    errors = result.get('provider_errors', [])
    if not isinstance(errors, list) or not all(isinstance(row, dict) for row in errors):
        raise ValueError('Provider error record is malformed')
    folder = work / cell['id']
    folder.mkdir()
    write_json(folder / 'manifest.json', {**manifest, 'scenario': scenario})
    (folder / 'actions.jsonl').write_bytes(actions)
    (folder / 'result.json').write_bytes(files[f'{cell["id"]}/result.json'])
    shutil.copyfile(source / 'initial.state', folder / 'initial.state')
    proof = replay(Path(rom), folder)
    awards = [award for line in actions.decode().splitlines() for award in json.loads(line)['achievements']]
    return {'state': 'finished', 'score': proof['score'], 'score_max': maximum, 'completed': bool(result.get('completed')),
            'achievements': awards, 'actions': proof['actions'], 'frames': proof['frames'],
            'stop_reason': str(result.get('stop_reason')), 'usage': {**usage, 'calls': calls}, 'provider_errors': errors,
            'wall_seconds': result.get('wall_seconds') if isinstance(result.get('wall_seconds'), (int, float)) else None}


def verify(bundle, rom, fixtures, output=None, *, replay=None):
    """Check a bundle and write a verified report. Raises ValueError when the bundle is refused outright."""
    if replay is None:
        from .session import replay
    if not harness_accepted(this_harness()):
        raise ValueError(harness_refusal(this_harness(), 'Verification runs on an accepted release. This checkout is'))
    bundle = Path(bundle)
    files = open_bundle(bundle)
    summary, plan = check_plan(files, fixtures)
    problems = []
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        write_json(work / 'plan.json', plan)
        (work / 'replay').mkdir()
        for position, cell in enumerate(plan['cells'], 1):
            (work / cell['id']).mkdir()
            state = 'replayed'
            try:
                write_json(work / cell['id'] / 'result.json',
                           check_cell(cell, files, fixtures, rom, work / 'replay', replay))
            except Exception as error:  # the bundle is untrusted, so any failure is a failed run
                problems.append(f'{cell["id"]} {cell["task_id"]}: {error}')
                state = 'FAILED'
            print(f'[{position}/{len(plan["cells"])}] {cell["task_id"]} {state}', flush=True)
        scored = report(work) if not problems else None
        milestones = {cell['id']: campaign_milestones(json.loads((work / cell['id'] / 'result.json').read_text()))
                      for cell in plan['cells'] if scored and cell['task_id'] == CAMPAIGN_TASK}
    result = {'format': REPORT_FORMAT, 'verified': not problems, 'problems': problems,
              'label': LABEL, 'suite': plan['suite'], 'benchmark': plan['benchmark'],
              'provider': summary['provider'], 'model': summary['model'],
              'handle': summary.get('handle') if isinstance(summary.get('handle'), str)
              and HANDLE.fullmatch(summary['handle']) else None,
              'attempts_declared': summary.get('attempts_declared') if type(summary.get('attempts_declared')) is int else None,
              'harness': this_harness(),
              'bundle_sha256': digest(bundle.read_bytes()), 'self_reported': list(SELF_REPORTED)}
    if plan['suite'] == 'smoke':
        result['note'] = 'Setup check only. Not a leaderboard result.'
    if plan['suite'] == 'short':
        # From the verifier's own plan, so a bundle cannot claim another suite version.
        result['suite_version'] = suite_version(plan['cells'])
    if scored:
        result['summary'] = scored['models'][0]
        result['cells'] = [{**row, 'replay_verified': True,
                            **({'milestones': milestones[row['id']]} if row['id'] in milestones else {})}
                           for row in scored['cells']]
    output = Path(output) if output else bundle.with_name(bundle.name.removesuffix('.zip') + '.verified.json')
    write_json(output, result)
    print(conclusion(result, output), flush=True)
    return result


def campaign_milestones(result):
    """The milestones of a replayed Long run. Ids, points and order are replay checked, and labels come from
    this checkout's catalog. The decision of each milestone is read from the log, so it is self reported."""
    from .campaign_runtime import milestone_definitions
    names = milestone_definitions()
    return [{'id': award['id'], 'label': names.get(award['id'], {}).get('label', award['id']),
             'points': award['points'], 'decision': award.get('decision') if type(award.get('decision')) is int else None}
            for award in result['achievements']]


def community_add(report, web):
    """Copy a verified Short or Long report into the local site data. The next site build shows it as a community row."""
    result = json.loads(Path(report).read_text())
    if not isinstance(result, dict) or result.get('format') != REPORT_FORMAT:
        raise ValueError(f'{report} is not a report written by verify')
    if result.get('verified') is not True or result.get('problems') or not result.get('cells'):
        raise ValueError('The report is not verified. Only verified reports can be added')
    suite = result.get('suite')
    if suite not in ('short', 'long'):
        raise ValueError('Only Short and Long suite reports can be added. The smoke suite is a setup check')
    cells = result['cells']
    if suite == 'long' and not (len(cells) == 1 and isinstance(cells[0], dict)
                                and cells[0].get('task_id') == CAMPAIGN_TASK
                                and isinstance(cells[0].get('campaign'), dict)
                                and isinstance(cells[0].get('milestones'), list)):
        raise ValueError('The Long report needs one campaign run with its milestones. Verify the bundle again')
    harness = result.get('harness') if isinstance(result.get('harness'), dict) else {}
    if not harness_accepted(harness):
        raise ValueError(harness_refusal(harness, 'The report was verified on'))
    name = re.sub(r'[^A-Za-z0-9.]+', '-', f'{suite}-{result.get("handle") or "unnamed"}-{result["model"]}') + '.json'
    target = Path(web) / 'community' / name
    if target.exists():
        raise ValueError(f'{target} already exists. Remove it first to replace that row')
    target.parent.mkdir(exist_ok=True)
    write_json(target, result)
    print(f'Added {target}. The row appears after the next local site build, labeled "{LABEL}".\n'
          'Publishing the live site is a separate step and needs the owner\'s yes.', flush=True)
    return None


def conclusion(result, output):
    if not result['verified']:
        return '\n'.join(['', f'NOT VERIFIED. {counted(len(result["problems"]), "problem")}:']
                         + ['  ' + problem for problem in result['problems']] + [f'Report: {output}'])
    row = result['summary']
    replayed = sum(cell['replay_verified'] for cell in result['cells'])
    matched = 'start state and matched its log' if replayed == 1 else 'start states and matched their logs'
    lines = ['', f'VERIFIED. {counted(replayed, "run")} replayed from the benchmark {matched}.',
             f'{row["name"]}, model {row["provider"]}:{row["model"]}, submitted by {result["handle"] or "unnamed"}']
    if 'suite_version' in result:
        lines.append(version_line(result['suite_version']))
    if row.get('available_category_average') is not None:
        lines.append(f'Score {100 * row["available_category_average"]:.1f} of 100.')
    for run in row.get('campaign_runs', []):
        if run.get('campaign'):
            lines.append(f'Campaign: {run["campaign"]["points"]} of {run["campaign"]["maximum_points"]} points')
    lines.append('Self reported and not checked: ' + ', '.join(result['self_reported']) + '.')
    if result.get('note'):
        lines.append(result['note'])
    lines.append(f'Report: {output}')
    return '\n'.join(lines)
