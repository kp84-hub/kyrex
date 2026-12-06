import asyncio
from pathlib import Path

import pytest

import bots
import chat_service
import developer_repositories
from developer_repositories import RepositoryWorkspaces, git
from github_connection import GitHubError
from job_contracts import JobContractError, validate_request_route
import rift_sandbox
import serve
import task_store


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    data = tmp_path / 'data'
    root = tmp_path / 'rift'
    root.mkdir()
    git(root, 'init', '-q')
    (root / '.gitignore').write_text('.env\n')
    (root / 'before.txt').write_text('base\n')
    git(root, 'add', '.')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD').decode().strip()
    bot = {'id': 'dev', 'owner': 'alice', 'rift': str(root), 'status': 'running',
           'policy': serve.developer_preset_policy()}
    monkeypatch.setenv('KYREX_DATA_DIR', str(data))
    monkeypatch.setenv('KYREX_RIFT_SANDBOX_OWNER', 'alice')
    monkeypatch.setenv('KYREX_RIFT_SANDBOX_ENVIRONMENT_ID', 'pilot-environment')
    monkeypatch.setenv('KYREX_RIFT_SANDBOX_TOKEN', 'test-project-token')
    monkeypatch.setenv('RAILWAY_ENVIRONMENT_ID', 'production-environment')
    monkeypatch.setattr(task_store, 'DATA_DIR', data)
    monkeypatch.setattr(bots, 'load_bots', lambda: {'dev': bot.copy()})
    workspaces = RepositoryWorkspaces(data, auth=lambda owner, repo: ('reader-credential', repo))
    with workspaces.db() as db:
        db.execute('INSERT INTO workspaces VALUES (?,?,?,?,?,?)',
                   ('alice', 'dev', rift_sandbox.REPOSITORY, str(root), 'main', base))
    monkeypatch.setattr(rift_sandbox, 'RepositoryWorkspaces', lambda: workspaces)
    monkeypatch.setattr(rift_sandbox, '_fetch_public_head', lambda _root: {})
    return data, root, base, bot, workspaces


def test_request_is_explicit():
    assert rift_sandbox.requested('Run these tests in a Railway Sandbox.')
    assert rift_sandbox.requested('Can you run the tests in a Railway Sandbox?')
    assert rift_sandbox.requested('/sandbox test')
    assert not rift_sandbox.requested('Run the tests')
    assert not rift_sandbox.requested('What would happen if I run these tests in a Railway Sandbox?')
    assert not rift_sandbox.requested('Run tests in a Railway Sandbox and publish the PR')
    assert rift_sandbox.docker_requested(' /sandbox DOCKER smoke ')
    assert not rift_sandbox.docker_requested('What does /sandbox docker smoke do?')
    assert rift_sandbox.docker_delegation_requested('Have dev bot test this /sandbox docker smoke')
    assert rift_sandbox.docker_delegation_requested('Ask Developer Bot to run `/sandbox docker smoke`.')
    assert not rift_sandbox.docker_delegation_requested('Explain /sandbox docker smoke.')
    assert not rift_sandbox.docker_delegation_requested('Run /sandbox docker smoke and push the changes.')
    with pytest.raises(JobContractError, match='sandbox command'):
        validate_request_route('Have dev bot test this /sandbox docker smoke', 'repo', 'run tests')


def test_docker_sandbox_requires_the_configured_owner_and_credentials(monkeypatch):
    monkeypatch.setenv('KYREX_RIFT_SANDBOX_OWNER', 'alice')
    monkeypatch.setenv('KYREX_DOCKER_ID', 'fixture-owner')
    monkeypatch.delenv('KYREX_DOCKER_PAT', raising=False)
    with pytest.raises(rift_sandbox.SandboxError, match='not configured'):
        rift_sandbox._docker_config('alice')
    monkeypatch.setenv('KYREX_DOCKER_PAT', 'fixture-token')
    with pytest.raises(rift_sandbox.SandboxError, match='not configured'):
        rift_sandbox._docker_config('bob')


def test_snapshot_rebuilds_exact_tree_without_editing_local_index(pilot, tmp_path):
    _, root, base, bot, workspaces = pilot
    replica = tmp_path / 'fresh'
    git(None, 'clone', '-q', '--no-local', str(root), str(replica))
    (root / 'added.bin').write_bytes(b'\x00\xff\x00')
    (root / 'before.txt').unlink()
    (root / '.env').write_text('LOCAL_FIXTURE=1')
    index = git(root, 'write-tree')
    snapshot_base, tree, patch = rift_sandbox._snapshot(workspaces, workspaces.current('alice', bot))
    assert snapshot_base == base
    git(replica, 'apply', '--index', '--binary', '-', data=patch)
    assert git(replica, 'write-tree').decode().strip() == tree
    assert not (replica / '.env').exists()
    assert git(root, 'write-tree') == index

    (root / 'notes.txt').write_text('test-project-token\n')
    with pytest.raises(rift_sandbox.SandboxError, match='sensitive change'):
        rift_sandbox._snapshot(workspaces, workspaces.current('alice', bot))


def test_large_rift_patch_can_run_without_raising_pr_review_limit(pilot, tmp_path, monkeypatch):
    _, root, base, bot, workspaces = pilot
    replica = tmp_path / 'fresh'
    git(None, 'clone', '-q', '--no-local', str(root), str(replica))
    (root / 'fixture.txt').write_bytes(b'Ordinary snapshot fixture data.\n' * 125_000)
    current = workspaces.current('alice', bot)

    snapshot_base, tree, patch = rift_sandbox._snapshot(workspaces, current)
    assert snapshot_base == base
    assert len(patch) > 3_962_465
    git(replica, 'apply', '--index', '--binary', '-', data=patch)
    assert git(replica, 'write-tree').decode().strip() == tree

    for for_publish in (True, False):
        with pytest.raises(GitHubError, match='limit 1000000 bytes'):
            workspaces.snapshot(current, for_publish=for_publish)
    monkeypatch.setattr(developer_repositories, 'SANDBOX_MAX_BYTES', len(patch) - 1)
    with pytest.raises(GitHubError, match='too large for Railway Sandbox testing'):
        rift_sandbox._snapshot(workspaces, current)


def test_rift_patch_with_more_than_400_changed_files(pilot, tmp_path):
    _, root, base, bot, workspaces = pilot
    replica = tmp_path / 'fresh'
    git(None, 'clone', '-q', '--no-local', str(root), str(replica))
    changed = root / 'changed'
    changed.mkdir()
    for i in range(425):
        (changed / f'file-{i}.txt').write_text('ordinary test fixture\n')
    current = workspaces.current('alice', bot)

    snapshot_base, tree, patch = rift_sandbox._snapshot(workspaces, current)
    assert snapshot_base == base
    git(replica, 'apply', '--index', '--binary', '-', data=patch)
    assert git(replica, 'write-tree').decode().strip() == tree
    assert len(list((replica / 'changed').iterdir())) == 425
    with pytest.raises(GitHubError, match='Publish at most 100 changed files'):
        workspaces.snapshot(current)


def test_workflow_snapshot_runs_with_public_fixture_and_secret_reference(pilot, tmp_path):
    _, root, _, bot, workspaces = pilot
    path = '.github/workflows/smoke.yml'
    workflow = root / path
    workflow.parent.mkdir(parents=True)
    workflow.write_text('name: Smoke\nenv:\n  WEB_SESSION_SECRET: example-ci-fixture\n')
    git(root, 'add', '--', path)
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.test', 'commit', '-qm', 'public workflow')
    base = git(root, 'rev-parse', 'HEAD').decode().strip()
    current = {**workspaces.current('alice', bot), 'base_sha': base}
    replica = tmp_path / 'fresh'
    git(None, 'clone', '-q', '--no-local', str(root), str(replica))

    workflow.write_text(workflow.read_text().replace('name: Smoke', 'name: Updated smoke')
                        + "  GITHUB_CLIENT_SECRET: '${{ secrets.BUILD_CLIENT_SECRET }}'\n")
    snapshot_base, tree, patch = rift_sandbox._snapshot(workspaces, current)
    assert snapshot_base == base
    git(replica, 'apply', '--index', '--binary', '-', data=patch)
    assert git(replica, 'write-tree').decode().strip() == tree
    assert (replica / path).read_bytes() == workflow.read_bytes()
    with pytest.raises(GitHubError, match='separate manual GitHub grant'):
        workspaces.snapshot(current)

    workflow.write_text(workflow.read_text().replace('example-ci-fixture', 'test-project-token'))
    with pytest.raises(rift_sandbox.SandboxError, match='sensitive change'):
        rift_sandbox._snapshot(workspaces, current)


def test_source_references_pass_but_blocked_changes_identify_only_the_safe_path(pilot, monkeypatch):
    _, root, _, bot, workspaces = pilot
    current = workspaces.current('alice', bot)
    (root / 'runtime.mjs').write_text("export const token = process.env['PROJECT_TOKEN'];\n")
    (root / 'start.sh').write_text('export TOKEN="${PROJECT_TOKEN}"\n')
    (root / 'types.ts').write_text('interface Config {\n  token: string;\n}\n')
    (root / '.env.example').write_text('PROJECT_TOKEN=change-me\n')
    workflow = root / '.github' / 'workflows' / 'smoke.yml'
    workflow.parent.mkdir(parents=True)
    workflow.write_text('env:\n  token: ${{ github.token }}\n')
    _, _, patch = rift_sandbox._snapshot(workspaces, current)
    assert b'process.env' in patch and b'github.token' in patch

    (root / 'runtime.mjs').write_text("const token = process.env.PROJECT_TOKEN ?? 'inert-fallback-value';\n")
    with pytest.raises(rift_sandbox.SandboxError) as error:
        rift_sandbox._snapshot(workspaces, current)
    assert "'runtime.mjs'" in str(error.value)
    assert 'inert-fallback-value' not in str(error.value)

    (root / 'runtime.mjs').unlink()
    (root / 'test-project-token.txt').write_text('test-project-token\n')
    with pytest.raises(rift_sandbox.SandboxError) as error:
        rift_sandbox._snapshot(workspaces, current)
    assert 'redacted name' in str(error.value)
    assert 'test-project-token' not in str(error.value)

    (root / 'test-project-token.txt').unlink()
    (root / 'credentials.json').write_text('{}')
    with pytest.raises(rift_sandbox.SandboxError, match=r"'credentials.json' \(protected file path\)"):
        rift_sandbox._snapshot(workspaces, current)

    (root / 'credentials.json').unlink()
    monkeypatch.setenv('TEST_EXACT_TOKEN', 'change-me')
    with pytest.raises(rift_sandbox.SandboxError, match=r"'\.env\.example'"):
        rift_sandbox._snapshot(workspaces, current)


def test_published_source_in_older_rift_keeps_credential_checks(pilot, tmp_path, monkeypatch):
    _, root, base, bot, workspaces = pilot
    monkeypatch.delenv('WEB_SESSION_SECRET', raising=False)
    monkeypatch.delenv('GITHUB_CLIENT_SECRET', raising=False)
    current = workspaces.current('alice', bot)
    replica = tmp_path / 'fresh'
    git(None, 'clone', '-q', '--no-local', str(root), str(replica))
    destination = root / '.github' / 'workflows'
    destination.mkdir(parents=True)
    published = Path(rift_sandbox.__file__).resolve().parents[1]
    paths = [path.relative_to(published) for path in (published / '.github' / 'workflows').glob('*.yml')]
    paths.extend(Path('browser-host') / name for name in (
        'test_browser_diagnostic_driver.py', 'test_browser_reconnect.py',
        'test_member_bookings_driver.py', 'test_profile_identity.py', 'test_workout_booking_driver.py',
    ))
    reference = tmp_path / 'published'
    reference.mkdir()
    git(reference, 'init', '-q')
    for path in paths:
        for checkout in (root, reference):
            file = checkout / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes((published / path).read_bytes())
    git(reference, 'add', '.')
    git(reference, '-c', 'user.name=Test', '-c', 'user.email=test@example.test',
        'commit', '-qm', 'published fixtures')
    public_sha = git(reference, 'rev-parse', 'HEAD').decode().strip()
    fetches = []

    def fetch_public(_root):
        fetches.append(True)
        return {'path': reference, 'base_sha': public_sha}

    monkeypatch.setattr(rift_sandbox, '_fetch_public_head', fetch_public)

    snapshot_base, tree, patch = rift_sandbox._snapshot(workspaces, current)
    assert snapshot_base == base
    assert len(fetches) == 1
    git(replica, 'apply', '--index', '--binary', '-', data=patch)
    assert git(replica, 'write-tree').decode().strip() == tree

    desktop = destination / 'build-chat-desktop.yml'
    original = desktop.read_text()
    desktop.write_text(original.replace('test-secret', 'unexpected-literal-value'))
    other = destination / 'other.yml'
    other.write_text('env:\n  GITHUB_CLIENT_SECRET: test-secret\n')
    with pytest.raises(rift_sandbox.SandboxError) as error:
        rift_sandbox._snapshot(workspaces, current)
    message = str(error.value)
    assert "'.github/workflows/build-chat-desktop.yml'" in message
    assert "'.github/workflows/other.yml'" in message
    assert 'unexpected-literal-value' not in message and 'test-secret' not in message

    desktop.write_text(original)
    other.unlink()
    monkeypatch.setenv('GITHUB_CLIENT_SECRET', 'test-secret')
    with pytest.raises(rift_sandbox.SandboxError, match=r'build-chat-desktop.yml.*configured credential'):
        rift_sandbox._snapshot(workspaces, current)


@pytest.mark.parametrize('docker', [False, True], ids=['railway', 'docker'])
def test_chat_retry_runs_once_and_reports_result_in_same_thread(pilot, monkeypatch, docker):
    _, root, base, bot, _ = pilot
    store = task_store.CloudTaskStore()
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    monkeypatch.setattr(chat_service.account_store, 'isolated', lambda _: False)
    conv = chat_service.create_conversation('alice', bot_id=bot['id'])
    conversation = conv['conversation_id']
    tree = git(root, 'write-tree').decode().strip()
    calls = []
    command = '/sandbox docker smoke' if docker else '/sandbox test'
    if docker:
        monkeypatch.setenv('KYREX_DOCKER_ID', 'fixture-owner')
        monkeypatch.setenv('KYREX_DOCKER_PAT', 'fixture-token')
        (root / 'unpublished.txt').write_text('This stays in the local Rift.')

        def snapshot_must_not_run(*args):
            pytest.fail('Docker smoke runs only the selected commit')

        monkeypatch.setattr(rift_sandbox, '_snapshot', snapshot_must_not_run)

    def remote(config, observed_base, observed_tree, patch, cancelled, progress):
        assert config[0] == 'pilot-environment'
        assert (observed_base, observed_tree, patch) == (base, tree, b'')
        assert not cancelled()
        progress('Running Kyrex Chat smoke tests in Railway…')
        calls.append('run')
        return {'outcome': 'success', 'exitCode': 0}

    def remote_docker(config, observed_base, task_id, cancelled, progress):
        assert config == ('fixture-owner', 'fixture-token')
        assert observed_base == base
        assert task_id.startswith('rift-sandbox-')
        assert not cancelled()
        progress('Running Kyrex Chat smoke tests in Docker…')
        calls.append('run')
        return {'outcome': 'success', 'exitCode': 0}

    stream_result = chat_service._stream_existing_bot_task

    async def view(user, conv, store, task_id, *args, **kwargs):
        assert user == 'alice' and conv['conversation_id'] == conversation
        task = store.claim_next('test-worker')
        if task:
            task_store.TaskWorker(store=store).execute_task(task)
        async for frame in stream_result(user, conv, store, task_id, *args, **kwargs):
            yield frame

    monkeypatch.setattr(rift_sandbox, '_remote_check', remote)
    monkeypatch.setattr(rift_sandbox, '_remote_docker_check', remote_docker)
    monkeypatch.setattr(chat_service, '_stream_existing_bot_task', view)

    async def request():
        return [frame async for frame in chat_service.stream_chat(
            'alice', conversation, command, request_id='same-request')]

    first, second = asyncio.run(request()), asyncio.run(request())
    assert first[-1]['content'] == second[-1]['content']
    assert first[-1]['status'] == 'complete'
    assert 'smoke tests passed' in first[-1]['content']
    (task,) = store.tasks_for_conversation(conversation, 'alice')
    if docker:
        assert 'Docker confirmed sandbox deletion.' in first[-1]['content']
        assert task['result']['sandbox_snapshot'] == {'base': base}
    else:
        assert task['result']['sandbox_snapshot'] == {'base': base, 'tree': tree}
    messages = chat_service.get_conversation('alice', conversation)['messages']
    assert [message['role'] for message in messages] == ['user', 'assistant']
    assert calls == ['run']
    store.close()


@pytest.mark.parametrize('command', ['/sandbox docker smoke', 'Have dev bot test this /sandbox docker smoke'])
def test_overwatcher_docker_smoke_uses_the_existing_developer_chat(pilot, monkeypatch, command):
    _, root, base, dev, _ = pilot
    dev['name'] = 'Developer Bot'
    chief_rift = root.with_name('chief-rift')
    chief_rift.mkdir()
    chief = {'id': 'chief', 'owner': 'alice', 'status': 'running',
             'policy': {'bot:delegate': 0}, 'rift': str(chief_rift)}
    monkeypatch.setattr(bots, 'load_bots', lambda: {dev['id']: dev, chief['id']: chief})
    monkeypatch.setattr(chat_service.account_store, 'isolated', lambda _: False)
    monkeypatch.setenv('KYREX_DOCKER_ID', 'fixture-owner')
    monkeypatch.setenv('KYREX_DOCKER_PAT', 'fixture-token')
    store = task_store.CloudTaskStore()
    monkeypatch.setattr(chat_service, '_task_store', lambda: store)
    parent = chat_service.open_bot_conversation('alice', chief['id'])['conversation_id']
    developer_chat = chat_service.open_bot_conversation('alice', dev['id'])['conversation_id']
    unpublished = root / 'unpublished.txt'
    unpublished.write_text('Keep my current work.')
    calls = []

    def remote(config, commit, task_id, cancelled, progress):
        assert commit == base
        assert task_id.startswith('rift-sandbox-')
        assert not cancelled()
        calls.append(commit)
        progress('Running Kyrex Chat smoke tests in Docker…')
        return {'outcome': 'success', 'exitCode': 0}

    monkeypatch.setattr(rift_sandbox, '_remote_docker_check', remote)

    async def request():
        return [frame async for frame in chat_service.stream_chat(
            'alice', parent, command, request_id='overwatcher-docker')]

    first = asyncio.run(request())
    assert first[-1]['content'] == 'Developer Bot is queued for the Docker smoke test.'
    assert not calls  # The coordinator is free while its delegated work is queued.
    (task,) = store.tasks_for_conversation(developer_chat, 'alice')
    assert task['executor_prefix'] == 'rift_sandbox'
    assert task['task_text'] == '/sandbox docker smoke'
    assert task['parent_delegation_id']
    view = next(frame['delegation'] for frame in first if frame['type'] == 'delegation')
    assert view['target_conversation_id'] == developer_chat

    asyncio.run(request())
    assert len(store.tasks_for_conversation(developer_chat, 'alice')) == 1
    task_store.TaskWorker(store=store).execute_task(store.claim_next('test-worker'))
    assert calls == [base]
    assert unpublished.read_text() == 'Keep my current work.'
    assert store.get(task['task_id'])['result']['sandbox_snapshot'] == {'base': base}
    assert chat_service.sync_delegated_work('alice', parent)['relayed']
    assert not chat_service.sync_delegated_work('alice', parent)['relayed']
    for conversation in (parent, developer_chat):
        messages = chat_service.get_conversation('alice', conversation)['messages']
        result = messages[-1]
        assert 'smoke tests passed' in result['content']
        assert 'Docker confirmed sandbox deletion.' in result['content']
    notice = chat_service.get_conversation('alice', parent)['messages'][-1]
    assert notice['delegation_result']['conversation_id'] == developer_chat
    store.close()
