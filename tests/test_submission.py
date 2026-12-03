import json
import shutil
import tracemalloc
import zipfile

import pytest

from conftest import FakeEngine
from pokeagent_bench import submission, suite_versions
from pokeagent_bench.cli import main
from pokeagent_bench.core import Limits, digest, encoded, write_json
from pokeagent_bench.quick_run import LONG_LIMITS
from pokeagent_bench.session import Session

# No ROM and no model. Runs are recorded and replayed with the fake engine, through the real replay code.
TASKS = ('battle-one', 'battle-two')


def plan(provider='openai-compatible', model='local-model'):
    cells = [{'id': f'cell-{index:04d}', 'task_id': task, 'category': 'battle', 'mode': 'gameplay',
              'benchmark': 'pokebench', 'score_group': task, 'provider': provider, 'model': model,
              'variant': 'default', 'repeat': 1, 'token_limit': 1000, 'decision_limit': 5, 'reasoning_effort': 'low',
              'fixture_sha256': digest(b'fake-state-0'), 'evaluation_spec_sha256': 'spec-' + task}
             for index, task in enumerate(TASKS, 1)]
    return {'protocol': 'catalog-batch-v3-decisions', 'benchmark': 'pokebench', 'suite': 'short',
            'cells': cells, 'cell_count': len(cells), 'held_tasks': []}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A setup folder, a finished two task suite run and a fake emulator for replay."""
    rom = tmp_path / 'red.gb'
    rom.write_bytes(b'rom')
    fixtures = tmp_path / 'data' / 'fixtures'
    run = tmp_path / 'run'
    run.mkdir()
    write_json(run / 'plan.json', plan())
    for cell in plan()['cells']:
        scenario = {'rom_sha256': digest(b'rom'), 'state_sha256': digest(b'fake-state-0'), 'task_id': cell['task_id']}
        (fixtures / cell['task_id']).mkdir(parents=True)
        write_json(fixtures / cell['task_id'] / 'scenario.json', scenario)
        (fixtures / cell['task_id'] / 'initial.state').write_bytes(b'fake-state-0')
        session = Session(FakeEngine(), run / cell['id'], scenario, limits=Limits(max_total_tokens=1000, max_model_calls=5),
                          agent={'provider': 'openai-compatible', 'model': 'local-model', 'reasoning_effort': 'low',
                                 'configuration': {'endpoint': 'http://gpu-box.corp.example:8000/v1'}})
        session.act('decision-1-1.1', 'a', 3, 2)
        session.act('decision-2-1.1', 'b', 3, 2)
        session.usage.update(calls=2, input_tokens=400, output_tokens=50)
        session.finish('action_budget')
        session.close()
        result = json.loads((run / cell['id'] / 'result.json').read_text())
        write_json(run / cell['id'] / 'result.json', {**result, 'state': 'finished'})
    monkeypatch.setattr('pokeagent_bench.session.RedEngine', lambda *_: FakeEngine())
    monkeypatch.setattr(submission, 'new_plan', lambda suite, fixtures, provider, model: plan(provider, model))
    monkeypatch.setattr(submission, 'select_scenario', lambda fixtures, task, variant: fixtures / task)
    monkeypatch.setattr(submission, 'scoring', lambda task: {'goal': 'first-gym', 'track': 'structured', 'score_max': 75})
    monkeypatch.setattr(submission, 'local_names', lambda: [])
    monkeypatch.setattr(submission, 'accepted_harness', lambda: [submission.this_harness()])
    monkeypatch.chdir(tmp_path)
    return {'rom': rom, 'fixtures': fixtures, 'run': run, 'bundle': tmp_path / 'bundle.zip'}


@pytest.fixture
def bundle(world):
    submission.submit(world['run'], world['bundle'], handle='octocat')
    return world['bundle']


def check(world, path=None):
    return submission.verify(path or world['bundle'], world['rom'], world['fixtures'])


def repack(path, change, *, rehash=True):
    """Rewrite a bundle the way a dishonest submitter could, keeping submit.json consistent."""
    with zipfile.ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    change(files)
    if rehash:
        summary = json.loads(files['submit.json'])
        summary['files'] = {name: digest(data) for name, data in files.items() if name != 'submit.json'}
        files['submit.json'] = encoded(summary)
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)


def edit(name, change):
    def apply(files):
        value = json.loads(files[name])
        change(value)
        files[name] = encoded(value)
    return apply


def test_bundle_holds_only_logs_and_results_and_verifies(world, capsys):
    submission.submit(world['run'], world['bundle'], handle='octocat')
    with zipfile.ZipFile(world['bundle']) as archive:
        names = set(archive.namelist())
        text = b''.join(archive.read(name) for name in names).decode()
    assert names == {'plan.json', 'submit.json'} | {
        f'cell-000{n}/{name}' for n in (1, 2) for name in ('manifest.json', 'actions.jsonl', 'result.json')}
    assert 'corp.example' not in text and 'platform' not in text
    printed = capsys.readouterr().out
    assert '2 x actions.jsonl' in printed and 'Endpoint host: not included' in printed
    assert 'Attach it to a submission issue' in printed
    result = check(world)
    assert result['verified'] and result['problems'] == []
    assert result['label'] == 'Community, replay verified, model unverified'
    assert result['handle'] == 'octocat' and result['summary']['completed'] == 2
    assert all(cell['replay_verified'] for cell in result['cells'])
    assert 'token counts' in result['self_reported']
    assert json.loads((world['bundle'].with_name('bundle.verified.json')).read_text())['verified']


def test_a_cell_resumed_after_a_provider_error_verifies(world, monkeypatch):
    """Rebuild cell 1 through the runner: a provider outage pauses it, a resume finishes it, and verify accepts it."""
    from pokeagent_bench import runner
    from pokeagent_bench.providers import ProviderError
    from pokeagent_bench.recovery import resume

    class Provider:
        provider, model, reasoning_effort, prompt = 'openai-compatible', 'local-model', 'low', 'test'
        config_identity = {}

        def __init__(self, outage):
            self.outage, self.packet_baseline = outage, None

        def decide(self, observation, *args):
            if self.outage and observation['frame'] == 10:
                raise ProviderError('No reply', details={'kind': 'provider_error', 'status': 503, 'no_reply': True})
            return {'actions': [{'button': 'a', 'hold_frames': 3, 'release_frames': 2}], 'notes': None}, {
                'input_tokens': 10, 'output_tokens': 5}, {}

        def close(self):
            pass

    monkeypatch.setattr(runner, 'RETRY_DELAYS', (0, 0, 0))
    folder = world['run'] / 'cell-0001'
    for path in folder.iterdir():
        path.unlink()
    folder.rmdir()
    scenario = json.loads((world['fixtures'] / 'battle-one' / 'scenario.json').read_text())
    session = Session(FakeEngine(), folder, scenario, limits=Limits(max_total_tokens=1000, max_model_calls=5),
                      agent={'provider': 'openai-compatible', 'model': 'local-model', 'reasoning_effort': 'low'})
    assert runner.run(session, Provider(outage=True))['state'] == 'paused'
    restored = resume(world['rom'], folder, engine_factory=lambda rom, state: FakeEngine())
    restored.engine.frame = 10
    assert runner.run(restored, Provider(outage=False))['stop_reason'] == 'model_call_budget'
    result = json.loads((folder / 'result.json').read_text())
    assert result['state'] == 'finished' and len(result['provider_errors']) == 4
    submission.submit(world['run'], world['bundle'], handle='octocat')
    verified = check(world)
    assert verified['verified'] and verified['problems'] == []
    assert [cell['provider_errors'] for cell in verified['cells']] == [4, 0]


def test_endpoint_host_needs_the_flag(world):
    submission.submit(world['run'], world['bundle'], endpoint_host=True)
    with zipfile.ZipFile(world['bundle']) as archive:
        assert json.loads(archive.read('submit.json'))['endpoint_host'] == 'gpu-box.corp.example'
        assert b':8000' not in archive.read('cell-0001/manifest.json')


def test_edited_score_fails(world, bundle):
    repack(bundle, edit('cell-0001/result.json', lambda result: result.update(score=75, completed=True)))
    result = check(world)
    assert not result['verified'] and 'differs from replay' in result['problems'][0]
    assert 'summary' not in result


def test_broken_hash_chain_fails(world, bundle):
    def change(files):
        rows = files['cell-0002/actions.jsonl'].decode().splitlines()
        row = json.loads(rows[0])
        row['action']['button'] = 'start'
        files['cell-0002/actions.jsonl'] = ('\n'.join([json.dumps(row)] + rows[1:]) + '\n').encode()
    repack(bundle, change)
    result = check(world)
    assert not result['verified'] and 'cell-0002' in result['problems'][0] and 'Broken action log' in result['problems'][0]


def test_swapped_start_state_fails(world, bundle):
    other = digest(b'easier-state')
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: (
        manifest.update(initial_sha256=other), manifest['scenario'].update(state_sha256=other))))
    assert 'Start state is not the benchmark start' in check(world)['problems'][0]
    repack(bundle, edit('plan.json', lambda plan: plan['cells'][0].update(fixture_sha256=other)))
    with pytest.raises(ValueError, match='differ from the suite: battle-one'):
        check(world)


def test_a_run_at_another_effort_fails(world, bundle):
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: manifest['agent'].update(reasoning_effort='high')))
    assert 'Reasoning effort differs from the suite, which uses low' in check(world)['problems'][0]
    repack(bundle, edit('plan.json', lambda plan: plan['cells'][0].update(reasoning_effort='high')))
    with pytest.raises(ValueError, match='differ from the suite: battle-one'):
        check(world)


def test_changed_scenario_fails(world, bundle):
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: manifest['scenario'].update(objective={'kind': 'easy'})))
    assert 'Scenario differs' in check(world)['problems'][0]


REBIND = {'previous_catalog_sha256': 'b' * 64, 'state_unchanged': True}


def rebound(world):
    """A rebound fixture as setup on 0.37.0 to 0.37.2 wrote it: its source names a folder on each machine."""
    fixture = world['fixtures'] / 'battle-one' / 'scenario.json'
    scenario = {**json.loads(fixture.read_text()), 'catalog_sha256': 'c' * 64, 'objective': {'kind': 'win'}}
    write_json(fixture, {**scenario, 'catalog_rebind': {
        **REBIND, 'source': '/home/verifier/data/fixtures-source/battle-one/scenario.json'}})
    path = world['run'] / 'cell-0001' / 'manifest.json'
    write_json(path, {**json.loads(path.read_text()), 'scenario': {**scenario, 'catalog_rebind': {
        **REBIND, 'source': '/home/someone/data/fixtures-source/battle-one/scenario.json'}}})


def test_a_rebound_fixture_path_is_left_out_of_the_bundle_and_verifies(world):
    rebound(world)
    submission.submit(world['run'], world['bundle'])
    with zipfile.ZipFile(world['bundle']) as archive:
        packed = json.loads(archive.read('cell-0001/manifest.json'))
    assert packed['scenario']['catalog_rebind'] == REBIND
    result = check(world)
    assert result['verified'] and result['problems'] == []


@pytest.mark.parametrize('change', [
    lambda scenario: scenario.update(objective={'kind': 'lose'}),
    lambda scenario: scenario.update(catalog_sha256='d' * 64),
    lambda scenario: scenario['catalog_rebind'].update(previous_catalog_sha256='e' * 64),
    lambda scenario: scenario['catalog_rebind'].update(state_unchanged=False),
    lambda scenario: scenario.pop('catalog_rebind'),
], ids=['objective', 'catalog', 'previous-catalog', 'state-unchanged', 'no-rebind'])
def test_ignoring_the_rebind_source_lets_no_other_scenario_change_through(world, change):
    rebound(world)
    submission.submit(world['run'], world['bundle'])
    repack(world['bundle'], edit('cell-0001/manifest.json', lambda manifest: change(manifest['scenario'])))
    result = check(world)
    assert not result['verified'] and 'Scenario differs' in result['problems'][0]


@pytest.mark.parametrize('place', [
    lambda manifest: manifest.update(run_folder='/home/someone/runs/short'),
    lambda manifest: manifest['scenario'].update(provenance={'origin': '/home/someone/catalog/battle-one'}),
    lambda manifest: manifest['scenario'].update(catalog_rebind={'origin': '/home/someone/catalog/battle-one'}),
], ids=['top-level', 'scenario', 'rebind'])
def test_a_home_path_anywhere_else_in_a_manifest_still_stops_the_pack(world, place):
    path = world['run'] / 'cell-0001' / 'manifest.json'
    manifest = json.loads(path.read_text())
    place(manifest)
    write_json(path, manifest)
    with pytest.raises(ValueError, match='Privacy scan stopped the bundle') as error:
        submission.submit(world['run'], world['bundle'])
    assert 'cell-0001/manifest.json: path or key shaped' in str(error.value)
    assert not world['bundle'].exists()


def test_missing_task_is_refused(world, bundle):
    def change(files):
        value = json.loads(files['plan.json'])
        value['cells'] = value['cells'][:1]
        files['plan.json'] = encoded(value)
        for name in [name for name in files if name.startswith('cell-0002/')]:
            del files[name]
    repack(bundle, change)
    with pytest.raises(ValueError, match='missing tasks of the suite: battle-two'):
        check(world)


def topped_up(world):
    """The same two runs laid out as a top-up leaves them: the run a fresh plan puts first is in the later folder."""
    run = world['run'].with_name('topped')
    shutil.copytree(world['run'], run)
    (run / 'cell-0001').rename(run / 'moved')
    (run / 'cell-0002').rename(run / 'cell-0001')
    (run / 'moved').rename(run / 'cell-0002')
    value = json.loads((run / 'plan.json').read_text())
    first, second = value['cells']
    write_json(run / 'plan.json', {**value, 'cells': [{**second, 'id': 'cell-0001'}, {**first, 'id': 'cell-0002'}]})
    return run


def test_a_topped_up_run_and_a_fresh_run_of_the_same_runs_get_the_same_score(world, bundle):
    fresh = check(world)
    path = world['bundle'].with_name('topped.zip')
    submission.submit(topped_up(world), path, handle='octocat')
    result = check(world, path)
    assert fresh['verified'] and result['verified']
    assert result['summary'] == fresh['summary'] and result['suite_version'] == fresh['suite_version']
    # Same runs in the same order. Only the folder each one was read from differs.
    without = lambda report: [{key: value for key, value in cell.items() if key != 'id'} for cell in report['cells']]
    assert without(result) == without(fresh)
    assert [(cell['task_id'], cell['id']) for cell in result['cells']] == [('battle-one', 'cell-0002'), ('battle-two', 'cell-0001')]


def test_a_plan_that_points_runs_at_each_others_folders_fails(world, bundle):
    def change(files):
        value = json.loads(files['plan.json'])
        first, second = value['cells']
        value['cells'] = [{**first, 'id': second['id']}, {**second, 'id': first['id']}]
        files['plan.json'] = encoded(value)
    repack(bundle, change)
    result = check(world)
    assert not result['verified'] and 'summary' not in result
    assert result['problems'] == ['cell-0002 battle-one: Scenario differs from the benchmark fixture',
                                  'cell-0001 battle-two: Scenario differs from the benchmark fixture']


@pytest.mark.parametrize('name', ['cell-0001', '../cell-0002', 2])
def test_a_plan_that_names_a_folder_twice_or_oddly_is_refused(world, bundle, name):
    repack(bundle, edit('plan.json', lambda value: value['cells'][1].update(id=name)))
    with pytest.raises(ValueError, match='names a run folder twice or in an unknown form'):
        check(world)


def versions(monkeypatch, *entries):
    monkeypatch.setattr(suite_versions, 'versions', lambda: entries)


def recorded(name, cells):
    return {'benchmark': name, 'run_count': len(cells), 'task_count': len({cell['task_id'] for cell in cells}),
            'runs': [{key: cell[key] for key in suite_versions.KEYS} for cell in cells]}


def first_run_only(files):
    value = json.loads(files['plan.json'])
    value['cells'] = value['cells'][:1]
    files['plan.json'] = encoded(value)
    for name in [name for name in files if name.startswith('cell-0002/')]:
        del files[name]


def test_a_bundle_of_an_older_suite_version_verifies_as_that_version(world, bundle, monkeypatch):
    cells = plan()['cells']
    versions(monkeypatch, recorded('red-v0.1-old', cells[:1]), recorded(submission.BENCHMARK_VERSION, cells))
    assert check(world)['suite_version'] == {'benchmark': submission.BENCHMARK_VERSION, 'run_count': 2, 'task_count': 2}
    repack(bundle, first_run_only)
    result = check(world)
    assert result['verified'] and [cell['task_id'] for cell in result['cells']] == ['battle-one']
    assert result['suite_version'] == {'benchmark': 'red-v0.1-old', 'run_count': 1, 'task_count': 1}


def test_an_older_suite_version_counts_only_while_this_checkout_still_holds_its_runs(world, bundle, monkeypatch):
    cells = plan()['cells']
    before = [{**cells[0], 'evaluation_spec_sha256': 'spec-before'}]
    versions(monkeypatch, recorded('red-v0.1-old', before), recorded(submission.BENCHMARK_VERSION, cells))

    def change(files):
        first_run_only(files)
        edit('plan.json', lambda value: value['cells'][0].update(evaluation_spec_sha256='spec-before'))(files)
    repack(bundle, change)
    with pytest.raises(ValueError, match='missing tasks of the suite: battle-two'):
        check(world)


def test_over_budget_run_fails(world, bundle):
    repack(bundle, edit('cell-0001/result.json', lambda result: result['usage'].update(calls=6)))
    assert 'more than 5 decisions' in check(world)['problems'][0]
    repack(bundle, edit('cell-0001/result.json', lambda result: result['usage'].update(calls=2, input_tokens=5000)))
    assert 'more than 1000 tokens' in check(world)['problems'][0]
    repack(bundle, edit('cell-0001/result.json', lambda result: result['usage'].update(input_tokens=400)))
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: manifest['limits'].update(max_model_calls=500)))
    assert 'more than 5 decisions' in check(world)['problems'][0]


def test_run_capped_below_the_task_fails(world, bundle):
    # A shared suite budget once shrank later tasks. Such a run is not comparable with the others.
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: manifest['limits'].update(max_total_tokens=500)))
    assert 'capped below the task, which allows 5 decisions and 1000 tokens' in check(world)['problems'][0]


@pytest.mark.parametrize('name', ['../evil.json', '/etc/passwd', 'cell-0001/../../x', 'cell-0001/initial.state', 'notes.txt'])
def test_archive_entries_outside_the_known_names_are_refused(world, bundle, name, tmp_path):
    repack(bundle, lambda files: files.update({name: b'{}'}))
    with pytest.raises(ValueError, match='not allowed'):
        check(world)
    assert not (tmp_path.parent / 'evil.json').exists()


def test_files_must_match_their_recorded_hashes(world, bundle):
    repack(bundle, edit('cell-0001/result.json', lambda result: result.update(score=1)), rehash=False)
    with pytest.raises(ValueError, match='do not match the hashes'):
        check(world)


def test_large_or_broken_archives_are_refused(world, bundle, monkeypatch):
    world['bundle'].with_name('junk.zip').write_bytes(b'not a zip')
    with pytest.raises(ValueError, match='not a zip'):
        check(world, world['bundle'].with_name('junk.zip'))
    monkeypatch.setattr(submission, 'UNPACKED_LIMIT', 100)
    with pytest.raises(ValueError, match='size limit'):
        check(world)
    monkeypatch.setattr(submission, 'ATTACHMENT_LIMIT', 100)
    with pytest.raises(ValueError, match='larger than'):
        check(world)


@pytest.mark.parametrize('method', [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_bundles_use_only_stored_or_deflate_members(tmp_path, method):
    # bzip2 and lzma members decompress with no output bound, so a small member could fill memory.
    path = tmp_path / 'bundle.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('plan.json', b'{}', compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr('submit.json', b'{}', compress_type=method)
    with pytest.raises(ValueError, match='compression method other than stored or deflate'):
        submission.open_bundle(path)


def test_a_member_that_inflates_past_its_recorded_size_is_read_in_bounded_chunks(tmp_path):
    # The zip header says 100 bytes, but the deflate stream holds 40 MB of zeros. Reading the member whole
    # inflated all of it before zipfile cut it to 100 bytes.
    path = tmp_path / 'bundle.zip'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('cell-0001/actions.jsonl', bytes(40_000_000))
    data = bytearray(path.read_bytes())
    assert len(data) < 100_000
    central = data.index(b'PK\x01\x02')
    data[22:26] = data[central + 24:central + 28] = (100).to_bytes(4, 'little')
    path.write_bytes(data)
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match='damaged'):
            submission.open_bundle(path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8_000_000


def test_only_the_accepted_harness_version_passes(world, bundle, monkeypatch):
    other = {'benchmark': 'red-v9', 'package_version': '9.0.0', 'source_sha256': 'f' * 64}
    monkeypatch.setattr(submission, 'accepted_harness', lambda: [other])
    with pytest.raises(ValueError, match=r'battle-one ran on .* Accepted: red-v9 \(package 9.0.0, source ffffffffffff\) only'):
        submission.submit(world['run'], world['bundle'].with_name('other.zip'))
    with pytest.raises(ValueError, match='This checkout is .* Accepted: red-v9'):
        check(world)
    assert not world['bundle'].with_name('other.zip').exists()


def test_a_dev_build_with_the_same_version_name_is_refused(world, bundle, monkeypatch):
    released = {**submission.this_harness(), 'source_sha256': 'e' * 64}
    monkeypatch.setattr(submission, 'accepted_harness', lambda: [released])
    with pytest.raises(ValueError, match='source eeeeeeeeeeee'):
        submission.submit(world['run'], world['bundle'].with_name('other.zip'))
    with pytest.raises(ValueError, match='Check out that release unchanged'):
        check(world)
    repack(bundle, edit('cell-0001/manifest.json', lambda manifest: manifest.update(source_sha256='e' * 64)))
    monkeypatch.setattr(submission, 'accepted_harness', lambda: [submission.this_harness()])
    result = check(world)
    assert not result['verified'] and 'cell-0001' in result['problems'][0] and 'Ran on' in result['problems'][0]


def test_an_empty_accepted_list_closes_submissions(world, bundle, monkeypatch, capsys):
    monkeypatch.setattr(submission, 'accepted_harness', lambda: [])
    message = 'They open with the frozen v0.61 release'
    with pytest.raises(ValueError, match=message):
        submission.submit(world['run'], world['bundle'].with_name('other.zip'))
    with pytest.raises(ValueError, match=message):
        check(world)
    monkeypatch.setattr('pokeagent_bench.quick_run.locate', lambda data, rom: (world['fixtures'], None, world['rom']))
    for command in (['submit', 'run'], ['verify', 'bundle.zip']):
        monkeypatch.setattr('sys.argv', ['pokebench', *command])
        assert main() == 2
        assert message in capsys.readouterr().err
    assert not world['bundle'].with_name('other.zip').exists()


def test_every_accepted_entry_needs_its_source_hash(tmp_path):
    assert all(set(entry) == set(submission.ENTRY_KEYS) for entry in submission.accepted_harness())
    path = tmp_path / 'accepted.json'
    entry = submission.this_harness()
    write_json(path, {'accepted': [entry]})
    assert submission.accepted_harness(path) == [entry]
    for bad in ({key: entry[key] for key in ('benchmark', 'package_version')}, {**entry, 'source_sha256': ''},
                {**entry, 'extra': 'x'}):
        write_json(path, {'accepted': [bad]})
        with pytest.raises(ValueError, match='source_sha256'):
            submission.accepted_harness(path)


@pytest.mark.parametrize('leak, finding', [
    ('/home/someone/runs', 'path or key shaped'), ('sk-abcdefghijklmnop1234', 'path or key shaped'),
    ('value-of-my-secret-variable', 'secret environment variable'), ('seen on Workstation7 today', 'local user or host name')])
def test_privacy_scan_stops_the_bundle(world, monkeypatch, leak, finding):
    monkeypatch.setenv('MY_PROVIDER_API_KEY', 'value-of-my-secret-variable')
    monkeypatch.setattr(submission, 'local_names', lambda: ['workstation7'])
    path = world['run'] / 'cell-0001' / 'result.json'
    write_json(path, {**json.loads(path.read_text()), 'note': leak})
    with pytest.raises(ValueError, match='Privacy scan stopped the bundle') as error:
        submission.submit(world['run'], world['bundle'])
    assert finding in str(error.value) and 'my-secret' not in str(error.value)
    assert not world['bundle'].exists()


def test_unfinished_or_foreign_folders_are_not_packed(world, tmp_path):
    path = world['run'] / 'cell-0002' / 'result.json'
    write_json(path, {**json.loads(path.read_text()), 'state': 'paused'})
    with pytest.raises(ValueError, match='1 of 2 runs are not finished: battle-two'):
        submission.submit(world['run'], world['bundle'])
    with pytest.raises(ValueError, match='not a suite run folder'):
        submission.submit(tmp_path, world['bundle'])
    with pytest.raises(ValueError, match='GitHub user name'):
        submission.collect(world['run'], handle='../x')
    # The placeholder from the docs is a valid GitHub name, so it is refused by name.
    for handle in ('YOUR_GITHUB_NAME', ' your_github_name '):
        with pytest.raises(ValueError, match='YOUR_GITHUB_NAME is a placeholder'):
            submission.collect(world['run'], handle=handle)


def test_one_verified_run_reads_as_one_run():
    result = {'verified': True, 'cells': [{'replay_verified': True}], 'handle': None, 'self_reported': ['model'],
              'summary': {'name': 'PokeBench', 'provider': 'openai-compatible', 'model': 'm'}}
    text = submission.conclusion(result, 'report.json')
    assert 'VERIFIED. 1 run replayed from the benchmark start state and matched its log.' in text
    text = submission.conclusion({'verified': False, 'problems': ['one']}, 'report.json')
    assert 'NOT VERIFIED. 1 problem:' in text


def test_commands_exit_nonzero_on_a_failed_bundle(world, monkeypatch, capsys):
    monkeypatch.setattr('pokeagent_bench.quick_run.locate', lambda data, rom: (world['fixtures'], None, world['rom']))
    monkeypatch.setattr('sys.argv', ['pokebench', 'submit', 'run', '--output', 'bundle.zip', '--handle', 'octocat'])
    assert main() == 0
    monkeypatch.setattr('sys.argv', ['pokebench', 'verify', 'bundle.zip'])
    assert main() == 0
    assert 'VERIFIED. 2 runs replayed' in capsys.readouterr().out
    repack(world['bundle'], edit('cell-0001/result.json', lambda result: result.update(score=75)))
    with pytest.raises(SystemExit) as stop:
        main()
    assert stop.value.code == 1 and 'NOT VERIFIED' in capsys.readouterr().out


def test_a_run_that_sent_no_input_packs_an_empty_log_and_verifies(world):
    """A random or confused player can finish a task without one controller input. Its run still submits."""
    folder = world['run'] / 'cell-0002'
    for path in folder.iterdir():
        path.unlink()
    folder.rmdir()
    scenario = json.loads((world['fixtures'] / 'battle-two' / 'scenario.json').read_text())
    session = Session(FakeEngine(), folder, scenario, limits=Limits(max_total_tokens=1000, max_model_calls=5),
                      agent={'provider': 'openai-compatible', 'model': 'local-model', 'reasoning_effort': 'low'})
    session.finish('action_budget')
    session.close()
    result = json.loads((folder / 'result.json').read_text())
    write_json(folder / 'result.json', {**result, 'state': 'finished'})
    assert result['actions'] == 0 and not (folder / 'actions.jsonl').exists()
    submission.submit(world['run'], world['bundle'], handle='octocat')
    with zipfile.ZipFile(world['bundle']) as archive:
        assert archive.read('cell-0002/actions.jsonl') == b''
    assert check(world)['verified']


def test_a_lost_action_log_is_refused(world):
    (world['run'] / 'cell-0002' / 'actions.jsonl').unlink()
    with pytest.raises(ValueError, match='battle-two recorded 2 actions but its action log is missing'):
        submission.submit(world['run'], world['bundle'], handle='octocat')


def test_a_smoke_bundle_is_not_offered_for_an_issue(world, monkeypatch, capsys):
    smoke = {**plan(), 'suite': 'smoke'}
    write_json(world['run'] / 'plan.json', smoke)
    monkeypatch.setattr(submission, 'new_plan', lambda suite, fixtures, provider, model: smoke)
    submission.submit(world['run'], world['bundle'])
    printed = capsys.readouterr().out
    assert 'never a leaderboard result, so do not open an issue' in printed
    assert 'Attach it' not in printed


def test_a_random_player_bundle_outside_smoke_is_refused(world, bundle):
    def random_player(files):
        for name in ('plan.json', 'submit.json'):
            value = json.loads(files[name])
            for cell in value.get('cells', [value]):
                cell['provider'] = 'random'
            files[name] = encoded(value)
    repack(bundle, random_player)
    with pytest.raises(ValueError, match='The random player runs the smoke suite only'):
        check(world)


CAMPAIGN = {'task_id': 'campaign-full-game', 'state': 'finished', 'decision_limit': 2000, 'token_limit': 30_000_000,
            'tokens': 900, 'decisions': 2000, 'stop_reason': 'model_call_budget',
            'campaign': {'points': 48, 'maximum_points': 1000},
            'milestones': [{'id': 'badge:boulder', 'label': 'Earn the Boulder Badge from Brock', 'points': 40,
                            'decision': 40}]}


def test_only_verified_short_and_long_reports_join_the_site_data(world, bundle, tmp_path, capsys):
    from pokeagent_bench.showcase import community_reports
    web = tmp_path / 'web'
    web.mkdir()
    report = world['bundle'].with_name('bundle.verified.json')
    result = check(world)
    submission.community_add(report, web)
    assert community_reports(web) == [result]
    assert "needs the owner's yes" in capsys.readouterr().out
    with pytest.raises(ValueError, match='already exists'):
        submission.community_add(report, web)
    for change, message in (({'suite': 'smoke'}, 'Only Short and Long'), ({'suite': 'nightly'}, 'Only Short and Long'),
                            ({'suite': 'long'}, 'one campaign run with its milestones'),
                            ({'suite': 'long', 'cells': [{k: v for k, v in CAMPAIGN.items() if k != 'milestones'}]},
                             'one campaign run with its milestones'),
                            ({'suite': 'long', 'cells': [CAMPAIGN, CAMPAIGN]}, 'one campaign run'),
                            ({'verified': False}, 'not verified'), ({'problems': ['x']}, 'not verified'),
                            ({'format': 'other'}, 'not a report'), ({'harness': {'benchmark': 'red-v9'}}, 'verified on red-v9'),
                            ({'handle': 'someone-else'}, None), ({'suite': 'long', 'cells': [CAMPAIGN]}, None)):
        write_json(report, {**result, **change})
        if message is None:
            submission.community_add(report, web)
            continue
        with pytest.raises(ValueError, match=message):
            submission.community_add(report, web)
    # One handle can send Short and Long for the same model. Each lands in its own file and panel.
    assert sorted(path.name for path in (web / 'community').iterdir()) == [
        'long-octocat-local-model.json', 'short-octocat-local-model.json', 'short-someone-else-local-model.json']
    assert [r['suite'] for r in community_reports(web, 'long')] == ['long']
    assert {r['suite'] for r in community_reports(web)} == {'short'}


def test_long_milestones_take_their_labels_from_the_catalog_not_the_bundle():
    from pokeagent_bench.campaign_runtime import milestone_definitions
    awards = [{'id': 'badge:boulder', 'label': '<img src=x onerror=alert(1)>', 'points': 40, 'frame': 9, 'decision': 40},
              {'id': 'starter', 'points': 5, 'frame': 3, 'decision': '7'}]
    assert submission.campaign_milestones({'achievements': awards}) == [
        {'id': 'badge:boulder', 'label': 'Earn the Boulder Badge from Brock', 'points': 40, 'decision': 40},
        {'id': 'starter', 'label': milestone_definitions()['starter']['label'], 'points': 5, 'decision': None}]


def test_a_run_at_the_limits_its_suite_records_verifies(world, bundle, monkeypatch):
    """Long cells carry their own limits. Verify takes them from its own plan, never from the bundle."""
    def long_plan(suite, fixtures, provider, model):
        value = plan(provider, model)
        for cell in value['cells']:
            cell['run_limits'] = dict(LONG_LIMITS)
        return value

    monkeypatch.setattr(submission, 'new_plan', long_plan)
    assert all('Run limits differ from the benchmark' in problem for problem in check(world)['problems'])
    for cell in ('cell-0001', 'cell-0002'):
        repack(bundle, edit(f'{cell}/manifest.json', lambda manifest: manifest['limits'].update(LONG_LIMITS)))
    result = check(world)
    assert result['verified'] and result['problems'] == []
    # A Short bundle cannot claim the Long limits for itself.
    monkeypatch.setattr(submission, 'new_plan', lambda suite, fixtures, provider, model: plan(provider, model))
    assert all('Run limits differ from the benchmark' in problem for problem in check(world)['problems'])


def test_verify_attaches_the_replayed_milestones_to_a_long_run(world, bundle, monkeypatch):
    """The fake engine cannot play the real campaign, so its second task stands in for it."""
    seen = []
    monkeypatch.setattr(submission, 'CAMPAIGN_TASK', 'battle-two')
    monkeypatch.setattr(submission, 'campaign_milestones',
                        lambda result: seen.append(result['actions']) or [{'id': 'badge:boulder', 'decision': 2}])
    result = check(world)
    assert result['verified'] and seen == [2]
    assert [cell.get('milestones') for cell in result['cells']] == [None, [{'id': 'badge:boulder', 'decision': 2}]]
