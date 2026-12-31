"""The commit-scope gate, scripts/ci/commit_scopes.py, against fixture repositories with a local
bare origin."""
import base64
import contextlib
import functools
import http.server
import importlib.util
import io
import itertools
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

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
        capture_output=True, encoding='utf-8')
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


# Starts the script under cp1252, a Windows runner's locale codec before Python 3.15.
CP1252 = ('-X', 'utf8=0', '-c', "import locale, runpy, sys; locale.getencoding = lambda: 'cp1252'; "
          "del sys.argv[0]; runpy.run_path(sys.argv[0], run_name='__main__')")


def _run_gate(tmp, repo, *extra, env=None, launch=()):
    del tmp
    return subprocess.run(
        [sys.executable, *launch, str(ROOT / 'scripts/ci/commit_scopes.py'),
         '--root', str(repo), *extra],
        check=False, capture_output=True, text=True, env={**os.environ, **(env or {})})


def test_names_derived_from_this_repository(tmp):
    del tmp
    assert _load().workflow_name_set(ROOT) == {
        'actionlint', 'types', 'tests', 'codeql', 'pr gate',
        'claim', 'scorecard', 'secrets', 'audit', 'lint',
        'test-ratchet comment', 'comment share', 'size baseline',
        'release dispatch', 'pin test screen', 'readme-pin'}


def test_every_workflow_path_contributes_its_name(tmp):
    repo, _ = _fixture(tmp, head_subject='ci: clean')
    names = {b'\xc3\xbcber': 'uber', b'a\rb': 'cr', b'a\nb': 'lf', b'a\r\nb': 'crlf', b'\xff': 'ff'}
    _plumbed_commit(repo, 'fix(cr): x', {p: f'name: {n}\non: push\n' for p, n in names.items()})
    assert _load().workflow_name_set(repo) == {'actionlint', *names.values()}
    stems = {'actionlint', 'über', 'a\rb', 'a\nb', 'a\r\nb', '\udcff'}
    assert _load().workflow_name_set(repo, stems=True) == {*names.values(), *stems}
    done = _run_gate(tmp, repo)
    assert done.returncode == 1 and 'scope `cr` is the name' in done.stdout, done.stderr


def test_spaced_workflow_scope_is_judged(tmp):
    base = {'.github/workflows/pr-gate.yml':
            'name: pr gate\non: push\njobs:\n  gate:\n'
            '    steps:\n      - run: cat README.md\n',
            '.github/workflows/claim.yml': 'name: claim\non: push\n'}
    for index, (subject, code, printed) in enumerate((
            ('fix(claim): x', 1, 'scope `claim` is the name'),  # exempt in claim's own check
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
            '.github/workflows/i.yml': 'name: Ísland\non: push\n',
            '.github/workflows/s.yml': 'name: Straße\non: push\n'}
    for index, (subject, env, code, printed) in enumerate((
            ('fix(pr-gate): x', {}, 0, 'Examined 1 commit subject in'),
            ('fix(pr-gate): x', {stems: 'true'}, 1, 'scope `pr-gate` is the name'),
            ('fix(pr gate): x', {stems: 'false', fold: 'false'}, 0, 'Examined 1 commit subject'),
            ('Fix(pr gate): x', {}, 0, '; 1 not examined.'),
            ('Fix(PR GATE): x', {fold: 'true'}, 1, 'scope `PR GATE` is the name'),
            ('CI(pr gate): x', {fold: 'true'}, 0, 'Examined 1 commit subject in'),
            ('fix(STRASSE): x', {fold: 'true'}, 1, 'scope `STRASSE`'),
            ('fix(Ísland): x', {}, 1, r'scope `\xcdsland`'),
            ('docs: credit Ágúst', {}, 0, r'docs: credit \xc1g\xfast'),
            ('fix(PR-GATE): x', {fold: 'true', stems: 'true'}, 1, 'scope `PR-GATE`'),
            ('ci: clean', {stems: 'yes'}, 1, f"{stems} is 'yes'"),
            ('ci: clean', {fold: 'True'}, 1, f"{fold} is 'True'"))):
        root = Path(tmp) / str(index)
        root.mkdir()
        repo, _ = _fixture(root, head_subject=subject, base_files=base)
        # An ASCII stdout encodes none of the non-ASCII subjects.
        done = _run_gate(root, repo, env={'PYTHONIOENCODING': 'ascii', **env}, launch=CP1252)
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


def test_only_outgoing_range_is_judged(tmp):
    repo, _ = _fixture(tmp, head_subject='fix(actionlint): rewritten flag')
    # A pushed violation is not re-judged once a clean commit sits on top.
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


def test_check_states_its_verdict_in_process(tmp):
    for index, (subject, code, printed) in enumerate((
            ('ci: clean', 0, (
                'Only the OUTGOING range is examined', 'never a failure', 'listed below',
                'No commit pairs a workflow-name scope')),
            ('fix(actionlint): rewritten flag', 1, (
                '1 commit in origin/main..HEAD pairs a workflow-name scope',
                'scope `actionlint` is the name of a workflow under .github/workflows/',
                'type `fix` is not `ci`.', 'or take a scope that names what')),
            ('Fix round 1: honest comments', 0, (
                'Examined 0 commit subjects in origin/main..HEAD; 1 not examined.',
                'Fix round 1: honest comments')))):
        root = Path(tmp) / str(index)
        root.mkdir()
        repo, _ = _fixture(root, head_subject=subject)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            assert _load().check(repo) == code, subject
        for line in printed:
            assert line in buffer.getvalue(), subject
        listed = f"{_git(repo, 'rev-parse', 'HEAD').strip()} {subject}"
        assert listed in buffer.getvalue(), subject


def test_git_refusal_names_what_was_attempted(tmp):
    del tmp
    module = _load()
    for arguments, reason in (
            (('rev-parse', '--verify', 'definitely-not-a-ref^{commit}'), '`git -C '),
            (('log', '-1', '--format=%xff'), 'it is not UTF-8')):
        try:
            module.git(ROOT, *arguments, what='resolve the impossible')
        except module.GateError as refusal:
            assert f'cannot resolve the impossible: {reason}' in str(refusal)
        else:
            raise AssertionError(f'{arguments} must refuse')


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


def test_a_transient_fetch_fault_is_retried_on_a_shallow_clone(tmp, monkeypatch):
    _, origin = _fixture(tmp, head_subject='ci: clean')
    refused, pauses = 'http://127.0.0.1:1/o.git', []  # nothing listens there
    for index, (url, cure, seconds, paused) in enumerate((
            (refused, 4, 0, [2, 4]), (refused, 0, 0, [2, 4, 8]), (refused, 0, 59, [2]),
            (str(tmp / 'gone.git'), 0, 0, []))):
        repo, module = tmp / str(index), _load()
        # file:// keeps --depth from being ignored.
        _git(tmp, 'clone', '--depth', '1', origin.as_uri(), str(repo))
        _git(repo, 'remote', 'set-url', 'origin', url)

        def sleep(pause, repo=repo, cure=cure):
            pauses.append(pause)
            if pause == cure:
                _git(repo, 'remote', 'set-url', 'origin', origin.as_uri())
        clock = itertools.count(0, seconds)
        monkeypatch.setattr(module, 'time', SimpleNamespace(
            sleep=sleep, monotonic=clock.__next__))
        assert module.main(['commit_scopes.py', '--root', str(repo)]) == (0 if cure else 1)
        assert pauses == paused
        assert (_git(repo, 'rev-parse', '--is-shallow-repository') == 'false\n') is bool(cure)
        pauses.clear()


def test_only_a_429_5xx_or_network_fault_is_transient():
    for detail, expected in (
            ('returned error: 502', True), ('returned error: 429', True),
            ('returned error: 403\nfatal: the remote end hung up unexpectedly', False),
            ('fatal: early EOF', True), ("couldn't find remote ref main", False)):
        assert _load().transient(detail) is expected, detail


def test_the_calling_step_names_the_default_branch(monkeypatch):
    monkeypatch.setenv('COMMIT_SCOPES_DEFAULT_BRANCH', 'master')
    assert _load().BASE_BRANCH == 'master'


def _action_bash():
    if os.name != 'nt':
        bash = shutil.which('bash')
        if bash is None:
            raise RuntimeError('Bash was not found on PATH for action tests')
        return bash

    # Actions uses Git for Windows for `shell: bash`. A plain Windows PATH
    # lookup can instead select System32's WSL shim, which is a different shell.
    roots = []
    git = shutil.which('git.exe')
    if git is not None:
        directory = Path(git).resolve().parent
        if directory.name.casefold() in ('cmd', 'bin'):
            root = directory.parent
            if root.name.casefold() in ('mingw32', 'mingw64'):
                root = root.parent
            roots.append(root)
    for key in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)'):
        if os.environ.get(key):
            roots.append(Path(os.environ[key]) / 'Git')
    if os.environ.get('LOCALAPPDATA'):
        roots.append(Path(os.environ['LOCALAPPDATA']) / 'Programs' / 'Git')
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
                  '${{ github.token }}': 'job-token',
                  '${{ github.event.repository.default_branch }}': 'main'}
        for name, spec in metadata['inputs'].items():
            values[f'${{{{ inputs.{name} }}}}'] = inputs.get(name) or values.get(
                spec['default'], str(spec['default']))
        environment = {**os.environ, 'GITHUB_WORKSPACE': str(workspace)}
        environment.update({key: values[value] for key, value in step['env'].items()})
        # The interpreter's name varies by OS; the step's paths and arguments are under test.
        run = step['run'].replace('python3', f'"{Path(sys.executable).as_posix()}"', 1)
        done = subprocess.run([_action_bash(), '-c', run], cwd=root, env=environment,
                              capture_output=True, text=True, timeout=60, check=False)
        assert (done.returncode, done.stderr) == (code, ''), (subject, inputs, done.stdout)


def test_a_private_repository_is_fetched_with_the_jobs_token(tmp):
    step = yaml.safe_load((ROOT / 'action.yml').read_text(encoding='utf-8'))['runs']['steps'][0]
    assert step['env']['COMMIT_SCOPES_TOKEN'] == '${{ github.token }}'
    repo, origin = _fixture(tmp, head_subject='ci: clean')
    _git(origin, 'update-server-info')
    sent, wanted = [], 'Basic ' + base64.b64encode(b'x-access-token:job-token').decode()

    class Handler(http.server.SimpleHTTPRequestHandler):
        """Asks for credentials, as GitHub does for a private repository."""
        def do_GET(self):
            sent.append(self.headers['Authorization'])
            if sent[-1] == wanted:
                super().do_GET()
                return
            self.send_response(401)
            self.send_header('WWW-Authenticate', 'Basic realm="GitHub"')
            self.end_headers()

    with http.server.ThreadingHTTPServer(
            ('127.0.0.1', 0), functools.partial(Handler, directory=origin)) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        _git(repo, 'remote', 'set-url', 'origin', url)
        for host, token, code in ((url, 'job-token', 0), (url, 'expired', 1), (url, '', 1),
                                  ('https://github.com', 'job-token', 1)):
            sent.clear()
            done = _run_gate(tmp, repo, env={
                'GITHUB_SERVER_URL': host, 'COMMIT_SCOPES_TOKEN': token,
                'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'never'})
            assert done.returncode == code, (host, token, done.stderr)
            # No server but the job's own is sent the token.
            assert any(sent) is (host == url and token != ''), (host, token, sent)
            assert not token or token not in done.stdout + done.stderr
        server.shutdown()
