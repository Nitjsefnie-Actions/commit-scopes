"""CI audits the action itself and runs the commit-scope check on this repository's own commits."""
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _workflow(name):
    path = ROOT / '.github/workflows' / name
    assert path.is_file(), f'missing workflow: {name}'
    return yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def _named_run(steps, name):
    runs = [step['run'] for step in steps if step.get('name') == name]
    assert len(runs) == 1, f'expected exactly one step named {name!r}'
    return runs[0]


def test_workflow_audit_includes_composite_metadata(tmp):
    del tmp
    workflow = _workflow('actionlint.yml')
    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['on']['push'] == {'branches': ['main']}
    steps = workflow['jobs']['actionlint']['steps']
    # The ported checks run right after setup-python so a bad head fails before the installs.
    setup = next(index for index, step in enumerate(steps)
                 if step.get('uses', '').startswith('actions/setup-python@'))
    checks = ['Check no tracked file carries a merge-conflict marker',
              'Refuse a commit whose scope names a workflow outside the ci type']
    ported = steps[setup + 1:setup + 3]
    assert [step.get('name') for step in ported] == checks, 'must follow setup-python directly'
    assert [set(s) for s in ported] == [{'name', 'run'}, {'name', 'run'}]
    marker = ported[0]['run']
    assert "git grep -nI -E '^(<{7}( |$)|>{7}( |$)|={7}$)' -- ." in marker
    assert '${{' not in marker
    assert ported[1]['run'] == 'python3 scripts/ci/commit_scopes.py'

    def _run_of(name):
        return next(step['run'] for step in steps if step.get('name') == name)

    actionlint_run = _run_of('actionlint')
    assert ('./actionlint -color .github/workflows/*.yml '
            'commit-scopes-action-workflow.yml\n') in actionlint_run, (
        'the audit must read the generated wrapper, not only the workflows')
    control = actionlint_run.split('control=$(./actionlint commit-scopes-action-control.yml', 1)[1]
    assert '\'input "undeclared" is not defined in action\'' in control and 'exit 1' in control
    assert "python - <<'PYTHON'" in actionlint_run, (
        'the wrapper is generated in the step, never a committed copy')
    assert 'zizmor --no-progress action.yml .github/workflows/' in _run_of('zizmor')


# Runs the step's own generator against the real action.yml and pins the wrapper it writes.
def test_the_generated_wrapper_mirrors_the_composite_action(tmp):
    step = _named_run(_workflow('actionlint.yml')['jobs']['actionlint']['steps'],
                      'actionlint')
    heredoc = step.split("python - <<'PYTHON'\n", 1)[1].split('\nPYTHON\n', 1)[0]
    staging = Path(tmp) / 'stage'
    staging.mkdir()
    (staging / 'action.yml').write_text(
        (ROOT / 'action.yml').read_text(encoding='utf-8'), encoding='utf-8')
    subprocess.run([sys.executable, '-c', heredoc], cwd=staging,
                   check=True, capture_output=True, text=True)
    loader = yaml.BaseLoader
    action = yaml.load((staging / 'action.yml').read_text(encoding='utf-8'),
                       Loader=loader)
    wrapper, control = (
        yaml.load((staging / f'commit-scopes-action-{kind}.yml').read_text(encoding='utf-8'),
                  Loader=loader) for kind in ('workflow', 'control'))
    inputs = {name: {'description': spec['description'], 'type': 'string'}
              for name, spec in action.get('inputs', {}).items()}
    assert wrapper['on'] == {'workflow_dispatch': {'inputs': inputs}}
    assert wrapper['permissions'] == {}
    assert wrapper['jobs']['action']['runs-on'] == 'ubuntu-latest'
    steps = wrapper['jobs']['action']['steps']
    assert steps[0] == {'uses': './'}
    assert steps[1:] == action['runs']['steps'], (
        'the wrapper carries the composite steps verbatim so actionlint '
        'reads the action, not a retyped copy')
    assert 'undeclared' not in inputs
    steps[0]['with'] = {'undeclared': 'x'}
    assert control == wrapper, 'the control differs only by the undeclared input'


def test_the_action_and_its_script_are_shipped(tmp):
    del tmp
    ignore = (ROOT / '.gitignore').read_text(encoding='utf-8').splitlines()
    assert ignore[0] == '*'
    for name in ('action.yml', 'scripts/ci/commit_scopes.py', 'tests/test_commit_scopes.py'):
        assert (ROOT / name).is_file(), f'missing: {name}'
        assert f'!{name}' in ignore, f'{name} must be shipped'
