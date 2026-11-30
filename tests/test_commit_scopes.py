"""The commit-scope gate: scripts/ci/commit_scopes.py.

Fixtures are real git repositories with a local bare origin, the outgoing-range comparison runs
against a filesystem remote, never the network, and never against this
repository or any of its worktrees.
"""
import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / 'scripts/ci/commit_scopes.py'
    spec = importlib.util.spec_from_file_location('commit_scopes', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root, *arguments):
    done = subprocess.run(
        ['git', '-C', str(root), *arguments], check=True,
        capture_output=True, text=True)
    return done.stdout


def _config(repo):
    _git(repo, 'config', 'user.name', 'fixture')
    _git(repo, 'config', 'user.email', 'fixture@example.com')
    _git(repo, 'config', 'commit.gpgsign', 'false')


def _commit(repo, subject, files):
    for relative, text in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8', newline='\n')
    _git(repo, 'add', '--', *files)
    _git(repo, 'commit', '-m', subject)


def _fixture(tmp, *, head_subject, base_files=None, object_format='sha1'):
    """origin (bare) + repo; the head commit's subject is the one under test."""
    repo = Path(tmp) / 'repo'
    _git(tmp, 'init', '-b', 'main', f'--object-format={object_format}', str(repo))
    _config(repo)
    files = {
        '.github/workflows/actionlint.yml':
            'name: actionlint\non: push\njobs:\n  actionlint:\n'
            '    steps:\n      - run: cat README.md\n',
        'README.md': '# fixture\n',
    }
    if base_files:
        files.update(base_files)
    _commit(repo, 'base: seed the fixture', files)
    origin = Path(tmp) / 'origin.git'
    _git(tmp, 'clone', '--bare', str(repo), str(origin))
    _git(repo, 'remote', 'add', 'origin', str(origin))
    _git(repo, 'push', '-u', 'origin', 'main')
    _commit(repo, head_subject, {'README.md': '# changed\n'})
    return repo, origin


def _plumbed_commit(repo, subject, workflows):
    """Commit workflows at byte paths no filesystem need hold, through git's object store alone."""
    def run(*arguments, data=b''):
        return subprocess.run(['git', '-C', str(repo), *arguments], input=data,
                              check=True, capture_output=True).stdout.rstrip(b'\n')
    tree = run('mktree', '-z', data=run('ls-tree', '-z', 'HEAD:.github/workflows') + b''.join(
        b'100644 blob %s\t%s.yml\0' % (run('hash-object', '-w', '--stdin', data=t.encode()), path)
        for path, t in workflows.items()))
    for child in (b'workflows', b'.github'):  # the head tree holds only .github/workflows
        tree = run('mktree', '-z', data=b'040000 tree %s\t%s\0' % (tree, child))
    run('update-ref', 'HEAD', run('commit-tree', tree, '-p', 'HEAD', '-m', subject))


def _run_gate(tmp, repo, *extra, env=None):
    del tmp
    return subprocess.run(
        [sys.executable, str(ROOT / 'scripts/ci/commit_scopes.py'),
         '--root', str(repo), *extra],
        check=False, capture_output=True, text=True, env={**os.environ, **(env or {})})


def test_names_derived_from_this_repository(tmp):
    del tmp
    assert _load().workflow_name_set(ROOT) == {
        'actionlint', 'types', 'tests', 'codeql', 'pr gate',
        'claim', 'scorecard', 'secrets', 'audit', 'lint',
        'test-ratchet comment', 'ratchet push', 'comment share', 'size baseline',
        'release dispatch', 'pin test screen'}


def test_every_workflow_path_contributes_its_name(tmp):
    repo, _ = _fixture(tmp, head_subject='ci: clean')
    names = {b'\xc3\xbcber': 'uber', b'a\rb': 'cr', b'a\nb': 'lf', b'a\r\nb': 'crlf', b'\xff': 'ff'}
    _plumbed_commit(repo, 'fix(cr): x', {p: f'name: {n}\non: push\n' for p, n in names.items()})
    assert _load().workflow_name_set(repo) == {'actionlint', *names.values()}
    stems = {'actionlint', 'über', 'a\rb', 'a\nb', 'a\r\nb', '\udcff'}
    assert _load().workflow_name_set(repo, stems=True) == {*names.values(), *stems}
    done = _run_gate(tmp, repo)
    assert done.returncode == 1 and 'scope `cr` is the name' in done.stdout, done.stderr


def test_violation_red_for_workflow_scope_with_non_ci_type(tmp):
    repo, _ = _fixture(tmp, head_subject='fix(actionlint): rewritten flag')
    done = _run_gate(tmp, repo)
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert 'a workflow-name scope with a type other than `ci`' in done.stdout
    assert 'fix(actionlint)' in done.stdout
    assert ('scope `actionlint` is the name of a workflow under '
            '.github/workflows/') in done.stdout


def test_ci_type_on_workflow_scope_passes(tmp):
    repo, _ = _fixture(tmp, head_subject='ci(actionlint): the workflow moves')
    done = _run_gate(tmp, repo)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert 'No commit pairs a workflow-name scope' in done.stdout


def test_spaced_workflow_scope_is_judged(tmp):
    base = {'.github/workflows/pr-gate.yml':
            'name: pr gate\non: push\njobs:\n  gate:\n'
            '    steps:\n      - run: cat README.md\n'}
    for index, (subject, code, printed) in enumerate((
            ('fix(pr gate): x', 1, 'scope `pr gate` is the name of a workflow'),
            ('ci(pr gate): x', 0, 'Examined 1 commit subject in'),
            ('fix(pr gate ): x', 0, '; 1 not examined.'))):
        root = Path(tmp) / str(index)
        root.mkdir()
        repo, _ = _fixture(root, head_subject=subject, base_files=base)
        done = _run_gate(root, repo)
        assert done.returncode == code, (subject, done.stdout, done.stderr)
        assert printed in done.stdout, (subject, done.stdout)


def test_switch_inputs_through_the_cli(tmp):
    stems, fold = 'COMMIT_SCOPES_WORKFLOW_STEMS', 'COMMIT_SCOPES_CASE_INSENSITIVE'
    base = {'.github/workflows/pr-gate.yml': 'name: Pr Gate\non: push\n',
            '.github/workflows/s.yml': 'name: Straße\non: push\n'}
    for index, (subject, env, code, printed) in enumerate((
            ('fix(pr-gate): x', {}, 0, 'Examined 1 commit subject in'),
            ('fix(pr-gate): x', {stems: 'true'}, 1, 'scope `pr-gate` is the name'),
            ('fix(pr gate): x', {stems: 'false', fold: 'false'}, 0, 'Examined 1 commit subject'),
            ('Fix(pr gate): x', {}, 0, '; 1 not examined.'),
            ('Fix(PR GATE): x', {fold: 'true'}, 1, 'scope `PR GATE` is the name'),
            ('CI(pr gate): x', {fold: 'true'}, 0, 'Examined 1 commit subject in'),
            ('fix(STRASSE): x', {fold: 'true', 'PYTHONUTF8': '1'}, 1, 'scope `STRASSE`'),
            ('fix(PR-GATE): x', {fold: 'true', stems: 'true'}, 1, 'scope `PR-GATE`'),
            ('ci: clean', {stems: 'yes'}, 1, f"{stems} is 'yes'"),
            ('ci: clean', {fold: 'True'}, 1, f"{fold} is 'True'"))):
        root = Path(tmp) / str(index)
        root.mkdir()
        repo, _ = _fixture(root, head_subject=subject, base_files=base)
        done = _run_gate(root, repo, env=env)
        assert done.returncode == code, (subject, env, done.stdout, done.stderr)
        assert printed in done.stdout + done.stderr, (subject, env, done.stdout, done.stderr)


def test_push_before_judges_its_own_range(tmp):
    repo, _ = _fixture(tmp, head_subject='fix(actionlint): rewritten flag')
    _git(repo, 'push', 'origin', 'main')  # origin/main..HEAD is now empty
    base, head = (_git(repo, 'rev-parse', ref).strip() for ref in ('HEAD~1', 'HEAD'))
    orphan = _git(repo, 'commit-tree', 'HEAD^{tree}', '-m', 'unrelated').strip()
    for before, code, printed in (
            ('', 0, 'Examined 0 commit subjects in origin/main..HEAD'),
            (base, 1, f'1 commit in {base}..HEAD pairs'),
            (head, 0, f'Examined 0 commit subjects in {head}..HEAD'),
            ('0' * 40, 1, 'all zeros'),
            (base[:39], 1, 'not a 40- or 64-hex'),
            (base + 'a', 1, 'not a 40- or 64-hex'),
            ('f' * 40, 1, 'cannot establish whether'),
            (orphan, 1, 'is not an ancestor of HEAD')):
        done = _run_gate(tmp, repo, env={'COMMIT_SCOPES_PUSH_BEFORE': before})
        assert done.returncode == code, (before, done.stdout, done.stderr)
        assert printed in done.stdout + done.stderr, (before, done.stdout, done.stderr)
    # A push checkout is one commit deep, so `before` exists only once the gate unshallows.
    shallow = Path(tmp) / 'shallow'
    _git(tmp, 'clone', '--depth', '1', (Path(tmp) / 'origin.git').as_uri(), str(shallow))
    done = _run_gate(tmp, shallow, env={'COMMIT_SCOPES_PUSH_BEFORE': base})
    assert done.returncode == 1 and f'1 commit in {base}..HEAD' in done.stdout, done.stderr
    (Path(tmp) / 'sha256').mkdir()
    repo, _ = _fixture(Path(tmp) / 'sha256', head_subject='fix(actionlint): rewritten flag',
                       object_format='sha256')
    base = _git(repo, 'rev-parse', 'HEAD~1').strip()
    done = _run_gate(tmp, repo, env={'COMMIT_SCOPES_PUSH_BEFORE': base})
    assert len(base) == 64 and done.returncode == 1, (done.stdout, done.stderr)
    assert f'1 commit in {base}..HEAD pairs' in done.stdout


def test_scope_read_by_the_gates_own_rule(tmp):
    del tmp
    module = _load()
    for subject, scope in (
            ('ci(pr gate): x', 'pr gate'),
            ('fix(pin test screen)!: x', 'pin test screen'),
            ('ci(pr\tgate): x', 'pr\tgate'),
            ('ci(a): x', 'a'),
            ('fix( pr gate): x', None),
            ('fix(pr gate ): x', None),
            ('fix(): x', None)):
        match = module.SUBJECT.match(subject)
        assert (match and match['scope']) == scope, subject


def test_subjects_that_do_not_parse_are_listed_not_failed(tmp):
    repo, _ = _fixture(tmp, head_subject='Fix round 1: honest comments')
    done = _run_gate(tmp, repo)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert 'not examined' in done.stdout
    sha = _git(repo, 'rev-parse', '--short=7', 'HEAD')
    assert sha.strip() in done.stdout


def test_only_outgoing_range_is_judged(tmp):
    repo, _ = _fixture(tmp, head_subject='fix(actionlint): rewritten flag')
    # Push the violation, then put a clean commit on top: only the outgoing
    # range is ever judged, so the merged violation is never re-tried over
    # commits nobody can amend.
    _git(repo, 'push', 'origin', 'main')
    _commit(repo, 'fix(readme): a clean head commit', {'README.md': '# again\n'})
    done = _run_gate(tmp, repo)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert 'No commit pairs a workflow-name scope' in done.stdout
    assert 'Examined 1 commit subject in origin/main..HEAD' in done.stdout


def test_job_level_name_is_not_collected(tmp):
    del tmp
    module = _load()
    text = ('name: pr gate\n'
            'on: push\n'
            'jobs:\n'
            '  suites:\n'
            '    name: scorecard\n'
            '    steps:\n'
            '      - run: python run_tests.py\n')
    assert module.workflow_name('w.yml', text) == 'pr gate'


def test_no_exemption_for_any_scope(tmp):
    # commit-scopes has no script sharing a workflow's name, so claim's exemption
    # clause does not port: the rule reaches every workflow-name scope.
    module = _load()
    text = ('name: claim\n'
            'on: push\n'
            'jobs:\n'
            '  claim:\n'
            '    steps:\n'
            '      - run: cat README.md\n')
    assert module.workflow_name('w.yml', text) == 'claim'
    repo, _ = _fixture(
        tmp,
        head_subject='fix(claim): not the workflow, so the rule fires',
        base_files={
            '.github/workflows/claim.yml':
                'name: claim\non: push\njobs:\n  claim:\n'
                '    steps:\n      - run: cat README.md\n'})
    done = _run_gate(tmp, repo)
    assert done.returncode == 1, (done.stdout, done.stderr)
    assert 'fix(claim)' in done.stdout


def test_conventional_subjects_parse_including_breaking_markers(tmp):
    del tmp
    module = _load()
    for subject, expected_type in (
            ('ci(tests)!: a breaking scope marker', 'ci'),
            ('ci!(tests): a breaking type marker', 'ci'),
            ('ci(tests): plain', 'ci'),
            ('fix(ci): not a workflow name', 'fix')):
        match = module.SUBJECT.match(subject)
        assert match is not None, subject
        assert match['type'] == expected_type, subject


def test_exit_codes_and_argv(tmp):
    repo, _ = _fixture(tmp, head_subject='ci: clean')
    done = _run_gate(tmp, repo, '--nonsense')
    assert done.returncode == 2
    assert 'usage' in done.stderr


def test_the_green_line_states_its_reach(tmp):
    repo, _ = _fixture(tmp, head_subject='ci: clean')
    module = _load()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.check(repo)
    assert code == 0
    out = buffer.getvalue()
    assert 'Only the OUTGOING range is examined' in out
    assert 'never a failure' in out
    assert 'listed below' in out
    assert 'No commit pairs a workflow-name scope' in out


# --- in-process coverage of the refusal and comparison helpers --------------


def test_git_refusal_names_what_was_attempted(tmp):
    del tmp
    module = _load()
    try:
        module.git(ROOT, 'rev-parse', '--verify', 'definitely-not-a-ref^{commit}',
                   what='resolve the impossible')
    except module.GateError as refusal:
        assert 'cannot resolve the impossible' in str(refusal)
    else:
        raise AssertionError('a failing git call must refuse')


def test_name_value_refusals(tmp):
    del tmp
    module = _load()
    for text, fragment in (
            ('name: \njobs:\n  suites:\n    steps: []\n', 'carries no value'),
            ('name: >\n  folded\njobs:\n  suites:\n    steps: []\n',
             'not a plain scalar'),
            ('name: "tests"\njobs:\n  suites:\n    steps: []\n', 'not a plain scalar'),
            ('on: push\njobs:\n  suites:\n    steps: []\n', 'no top-level `name:`'),
            ('name: # todo\njobs:\n  suites:\n    steps: []\n', 'carries only a comment'),
            ('name: tests # prose\njobs:\n  suites:\n    steps: []\n', 'trailing comment'),
            ('name: tests\n  continued: yes\njobs:\n  suites:\n    steps: []\n',
             'continues onto an indented line'),
            ('name: a\nname: b\njobs:\n  suites:\n    steps: []\n', 'cannot be established')):
        try:
            module.workflow_name('w.yml', text)
        except module.GateError as refusal:
            assert fragment in str(refusal), (fragment, str(refusal))
        else:
            raise AssertionError(f'{fragment!r} must refuse')


def test_fetch_base_brings_main_in(tmp):
    repo, _ = _fixture(tmp, head_subject='ci: clean')
    _git(repo, 'push', 'origin', 'main')
    module = _load()
    module.fetch_base(repo)
    base = _git(repo, 'rev-parse', '--verify', 'refs/remotes/origin/main').strip()
    head = _git(repo, 'rev-parse', 'HEAD').strip()
    assert base == head


def test_check_reports_violations_in_process(tmp):
    repo, _ = _fixture(tmp, head_subject='fix(actionlint): rewritten flag')
    module = _load()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.check(repo)
    assert code == 1
    out = buffer.getvalue()
    assert '1 commit in origin/main..HEAD pairs a workflow-name scope' in out
    assert 'type `fix` is not `ci`.' in out
    assert 'or take a scope that names what' in out


def test_check_lists_unexamined_subjects_in_process(tmp):
    repo, _ = _fixture(tmp, head_subject='Fix round 1: honest comments')
    module = _load()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.check(repo)
    assert code == 0
    out = buffer.getvalue()
    assert 'Examined 0 commit subjects in origin/main..HEAD; 1 not examined.' in out
    assert 'Fix round 1: honest comments' in out


def test_main_handlers_and_fetch_arms(tmp):
    repo = Path(tmp) / 'repo'
    _git(tmp, 'init', '-b', 'main', str(repo))
    _config(repo)
    module = _load()
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = module.main(['commit_scopes.py', '--root', str(repo)])
    assert code == 1
    saved_path = os.environ['PATH']
    try:
        os.environ['PATH'] = ''
        with contextlib.redirect_stderr(io.StringIO()):
            code = module.main(['commit_scopes.py', '--root', str(ROOT)])
        assert code == 1
    finally:
        os.environ['PATH'] = saved_path


def test_fetch_base_deepens_a_shallow_clone(tmp):
    _, origin = _fixture(tmp, head_subject='ci: clean')
    shallow = Path(tmp) / 'shallow'
    # file:// keeps --depth from being ignored; the fixture is a separate
    # repository from this one and its worktrees throughout.
    _git(tmp, 'clone', '--depth', '1', origin.as_uri(), str(shallow))
    _config(shallow)
    module = _load()
    module.fetch_base(shallow)
    assert _git(shallow, 'rev-parse', '--is-shallow-repository').strip() == 'false'


def test_the_calling_step_names_the_default_branch(monkeypatch):
    monkeypatch.setenv('COMMIT_SCOPES_DEFAULT_BRANCH', 'master')
    assert _load().BASE_BRANCH == 'master'


def _action_bash(*, windows=None, environment=None):
    environment = os.environ if environment is None else environment
    windows = os.name == 'nt' if windows is None else windows
    path = environment.get('PATH', '')
    if not windows:
        bash = shutil.which('bash', path=path)
        if bash is None:
            raise RuntimeError('Bash was not found on PATH for action tests')
        return bash

    # Actions uses Git for Windows for `shell: bash`. A plain Windows PATH
    # lookup can instead select System32's WSL shim, which is a different shell.
    roots = []
    git = shutil.which('git.exe', path=path)
    if git is not None:
        directory = Path(git).resolve().parent
        if directory.name.casefold() in ('cmd', 'bin'):
            root = directory.parent
            if root.name.casefold() in ('mingw32', 'mingw64'):
                root = root.parent
            roots.append(root)
    for key in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)'):
        if environment.get(key):
            roots.append(Path(environment[key]) / 'Git')
    if environment.get('LOCALAPPDATA'):
        roots.append(Path(environment['LOCALAPPDATA']) / 'Programs' / 'Git')
    for root in roots:
        for relative in ('bin/bash.exe', 'usr/bin/bash.exe'):
            bash = root / relative
            if bash.is_file():
                return str(bash)
    raise RuntimeError('Git for Windows Bash was not found; '
                       'install Git for Windows for action tests')


def test_composite_step_judges_the_workspace_it_runs_in(tmp):
    metadata = yaml.safe_load((ROOT / 'action.yml').read_text(encoding='utf-8'))
    assert metadata['runs']['using'] == 'composite'
    [step] = metadata['runs']['steps']
    assert step['shell'] == 'bash'
    base = {'.github/workflows/pr-gate.yml': 'name: pr gate\non: push\n'}
    for index, (subject, inputs, code) in enumerate((
            ('fix(actionlint): rewritten flag', {}, 1),
            ('ci(actionlint): the workflow moves', {}, 0),
            ('fix(actionlint): rewritten flag', {'root': 'the fixture'}, 1),
            ('fix(pr-gate): x', {}, 0),
            ('fix(pr-gate): x', {'workflow-stems': 'true'}, 1),
            ('Fix(actionlint): x', {'case-insensitive': 'true'}, 1),
            ('fix(actionlint): rewritten flag', {'push-before': 'its head'}, 0))):
        root = Path(tmp) / str(index)
        root.mkdir()
        repo, _ = _fixture(root, head_subject=subject, base_files=base)
        workspace = repo
        if 'root' in inputs:  # a clean workspace, so only the root input can make this red
            (root / 'ws').mkdir()
            workspace, _ = _fixture(root / 'ws', head_subject='ci: clean')
            inputs = {'root': str(repo)}
        if 'push-before' in inputs:
            inputs = {'push-before': _git(repo, 'rev-parse', 'HEAD').strip()}
        values = {'${{ github.action_path }}': str(ROOT),
                  '${{ github.workspace }}': str(root / 'host'),  # a container job's host path
                  '${{ github.event.repository.default_branch }}': 'main'}
        for name, spec in metadata['inputs'].items():  # an input not given takes its default
            values[f'${{{{ inputs.{name} }}}}'] = inputs.get(name) or values.get(
                spec['default'], str(spec['default']))
        environment = {**os.environ, 'GITHUB_WORKSPACE': str(workspace)}
        environment.update({key: values[value] for key, value in step['env'].items()})
        # The interpreter's name varies by OS; the step's paths and arguments are under test.
        run = step['run'].replace('python3', f'"{Path(sys.executable).as_posix()}"', 1)
        done = subprocess.run([_action_bash(), '-c', run], cwd=root, env=environment,
                              capture_output=True, text=True, timeout=60, check=False)
        assert (done.returncode, done.stderr) == (code, ''), (subject, inputs, done.stdout)
