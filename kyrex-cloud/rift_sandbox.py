"""Opt-in sandbox verification for the Developer Bot's public Kyrex repository."""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time

import bots
from developer_repositories import RepositoryWorkspaces, SANDBOX_MAX_BYTES, git
from github_connection import GitHubError
from task_store import CloudTaskStore, DuplicateTaskId, STATUS_RUNNING


EXECUTOR = 'rift_sandbox'
TASK_TEXT = 'Run the tests in a Railway Sandbox'
DOCKER_TASK_TEXT = '/sandbox docker smoke'
REPOSITORY = 'kp84-hub/kyrex'
TOKEN_ENV = 'KYREX_RIFT_SANDBOX_TOKEN'
DOCKER_ID_ENV = 'KYREX_DOCKER_ID'
DOCKER_PAT_ENV = 'KYREX_DOCKER_PAT'
_REQUEST = re.compile(
    r'/sandbox test|(?:(?:can|could|would) you )?(?:please )?run '
    r'(?:(?:the|these|kyrex) )?tests? (?:in|on) (?:a |the )?railway sandbox[.!?]?',
    re.I,
)
_DOCKER_DELEGATION = re.compile(
    r'(?:(?:can|could|would) you )?(?:please )?(?:have|ask|get|tell) (?:the )?'
    r'dev(?:eloper)? bot (?:to )?(?:run|test|execute) (?:this[,:]? )?'
    r'`?' + re.escape(DOCKER_TASK_TEXT) + r'`?[.!?]?',
    re.I,
)
_WORKFLOW_SECRET_REFERENCE = re.compile(
    r'^([ \t]*[A-Za-z_][A-Za-z0-9_-]*):(?=[ \t]+([\'\"]?)\$\{\{[ \t]*'
    r'(?:secrets\.[A-Za-z_][A-Za-z0-9_]*|github\.token)[ \t]*\}\}\2[ \t]*\r?$)',
    re.MULTILINE,
)
_JS_ENV_REFERENCE = re.compile(
    r'^([ \t]*(?:(?:export|const|let|var)[ \t]+)*[A-Za-z_][A-Za-z0-9_]*[ \t]*)='
    r'(?=[ \t]*process\.env(?:\.[A-Za-z_][A-Za-z0-9_]*|'
    r'\[([\'\"])[A-Za-z_][A-Za-z0-9_]*\2\])'
    r'[ \t]*;?[ \t]*\r?$)', re.MULTILINE,
)
_SHELL_ENV_REFERENCE = re.compile(
    r'^([ \t]*(?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*[ \t]*)='
    r'(?=[ \t]*("?)\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})\2'
    r'[ \t]*;?[ \t]*\r?$)', re.MULTILINE,
)
_TYPESCRIPT_FIELD = re.compile(
    r'^([ \t]*[A-Za-z_][A-Za-z0-9_]*):'
    r'(?=[ \t]*(?:string|number|boolean|unknown|never|any)[ \t]*;[ \t]*\r?$)',
    re.MULTILINE,
)
_DOTENV_PLACEHOLDER = re.compile(
    r'^([ \t]*[A-Za-z_][A-Za-z0-9_]*[ \t]*)='
    r'(?=[ \t]*([\'\"]?)(?:change-me|replace-me)\2[ \t]*\r?$)',
    re.IGNORECASE | re.MULTILINE,
)
_DISPLAY_PATH = re.compile(r'[A-Za-z0-9._/-]{1,160}')
_ROOT = Path(__file__).resolve().parent
_STAGES = {
    'copying': 'Copying and verifying the Rift snapshot…',
    'testing': 'Running Kyrex Chat smoke tests in Railway…',
    'cleaning': 'Destroying the Railway Sandbox…',
}
_ERRORS = {
    'starting': 'Could not start the Railway Sandbox. Check the pilot environment and project token.',
    'copying': 'Could not reconstruct the Rift snapshot in Railway. The tests did not run.',
    'testing': 'Railway did not confirm a test result.',
    'cleaning': 'Railway did not confirm VM destruction. The VM has a two-minute idle timeout.',
}
_DOCKER_STAGES = {
    'copying': 'Checking out the public Kyrex commit in Docker…',
    'testing': 'Running Kyrex Chat smoke tests in Docker…',
    'cleaning': 'Deleting the Docker sandbox…',
}
_DOCKER_ERRORS = {
    'starting': 'Could not start Docker Sandbox. Check the Docker ID and Cloud Sandboxes token.',
    'copying': 'Docker could not check out the selected commit from the public Kyrex repository.',
    'testing': 'Docker did not confirm a test result.',
    'cleaning': 'Docker did not confirm sandbox deletion. The sandbox has an automatic deletion timer.',
}


class SandboxError(Exception):
    pass


def requested(text):
    return bool(_REQUEST.fullmatch(' '.join(str(text or '').split())))


def docker_requested(text):
    return ' '.join(str(text or '').split()).casefold() == DOCKER_TASK_TEXT


def docker_delegation_requested(text):
    text = ' '.join(str(text or '').split())
    return docker_requested(text) or bool(_DOCKER_DELEGATION.fullmatch(text))


def delegated_docker_task_id(delegation_id):
    return 'rift-sandbox-' + hashlib.sha256(delegation_id.encode()).hexdigest()[:32]


def _docker_config(owner):
    configured_owner = os.environ.get('KYREX_RIFT_SANDBOX_OWNER', '').strip()
    username = os.environ.get(DOCKER_ID_ENV, '').strip()
    token = os.environ.get(DOCKER_PAT_ENV, '').strip()
    if not configured_owner or owner != configured_owner or not username or not token:
        raise SandboxError('Docker Sandbox testing is not configured for this account.')
    return username, token


def _config(owner):
    configured_owner = os.environ.get('KYREX_RIFT_SANDBOX_OWNER', '').strip()
    environment = os.environ.get('KYREX_RIFT_SANDBOX_ENVIRONMENT_ID', '').strip()
    token = os.environ.get(TOKEN_ENV, '').strip()
    if not configured_owner or owner != configured_owner or not token or not environment:
        raise SandboxError('Railway Sandbox testing is not configured for this account.')
    if environment == os.environ.get('RAILWAY_ENVIRONMENT_ID'):
        raise SandboxError('Configure a separate Railway environment for sandbox testing.')
    return environment, token


def _workspace(workspaces, owner, bot, *, provider='Railway'):
    from serve import developer_repository_granted

    if bot.get('owner') != owner or not developer_repository_granted(bot.get('policy')):
        raise SandboxError(f'{provider} Sandbox testing requires your own Developer Bot.')
    current = workspaces.current(owner, bot)
    if not current or current['repository'].casefold() != REPOSITORY:
        raise SandboxError('Select the public kp84-hub/kyrex repository in Developer Bot settings first.')
    return current


def check_docker_target(owner, bot):
    _docker_config(owner)
    if not bots.is_running(bot):
        raise SandboxError('Start Developer Bot before requesting a Docker Sandbox test.')
    _workspace(RepositoryWorkspaces(), owner, bot, provider='Docker')


def submit(owner, bot, conversation, task_id, store, *, docker=False):
    task_text = DOCKER_TASK_TEXT if docker else TASK_TEXT
    existing = store.get(task_id)
    if not existing:
        if docker:
            check_docker_target(owner, bot)
        else:
            _config(owner)
            if not bots.is_running(bot):
                raise SandboxError('Start Developer Bot before requesting a Railway Sandbox test.')
            _workspace(RepositoryWorkspaces(), owner, bot)
        try:
            return store.submit(session_key=bot['id'], bot_id=bot['id'], rift=bot['rift'],
                                chat_id=owner, conversation_id=conversation, task_id=task_id,
                                executor_prefix=EXECUTOR, task_text=task_text)
        except DuplicateTaskId:
            existing = store.get(task_id) or {}
    if (existing.get('chat_id'), existing.get('bot_id'), existing.get('conversation_id'),
            existing.get('executor_prefix'), existing.get('task_text')) != (
            owner, bot['id'], conversation, EXECUTOR, task_text):
        raise SandboxError('This request ID already belongs to a different task.')
    return task_id


def _source_findings(privacy, path, data):
    source = data.decode('utf-8', errors='replace')
    # Remove only the delimiter of a whole, recognized reference. The
    # scanner still sees every value and catches configured credentials.
    suffix = Path(path).suffix
    if suffix in {'.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.cts', '.mts'}:
        source = _JS_ENV_REFERENCE.sub(r'\1 ', source)
    if suffix in {'.sh', '.bash', '.zsh'}:
        source = _SHELL_ENV_REFERENCE.sub(r'\1 ', source)
    if path.startswith('.github/workflows/'):
        source = _WORKFLOW_SECRET_REFERENCE.sub(r'\1 ', source)
    if suffix in {'.ts', '.tsx', '.cts', '.mts'}:
        source = _TYPESCRIPT_FIELD.sub(r'\1 ', source)
    if path.rsplit('/', 1)[-1] in {'.env.example', '.env.sample', '.env.template'}:
        source = _DOTENV_PLACEHOLDER.sub(r'\1 ', source)
    filtered = privacy.text(source)
    if source == filtered:
        return Counter()
    original_lines, filtered_lines = source.split('\n'), filtered.split('\n')
    if '\ufffd' in source or len(original_lines) != len(filtered_lines):
        return None
    return Counter((line, masked) for line, masked in zip(original_lines, filtered_lines)
                   if line != masked)


def _fetch_public_head(root):
    """Fetch the public default branch without workspace config or credentials."""
    try:
        git(root, 'init', '--bare', '--quiet', '--template=')
        git(root, '-c', 'protocol.ext.allow=never', '-c', 'protocol.file.allow=never',
            'fetch', '--quiet', '--no-tags', '--no-recurse-submodules', '--depth=1', '--',
            f'https://github.com/{REPOSITORY}.git', 'refs/heads/main', timeout=30)
        head = git(root, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}').decode().strip()
    except GitHubError:
        return {}
    return {'path': root, 'base_sha': head}


def _in_public_reference(reference, path, privacy, data, findings):
    blob = reference['base_sha'] + ':' + path
    try:
        root = reference['path']
        if int(git(root, '--no-replace-objects', 'cat-file', '-s', blob)) > SANDBOX_MAX_BYTES:
            return False
        original = git(root, '--no-replace-objects', 'cat-file', 'blob', blob)
    except GitHubError:
        return False
    if original == data:
        return True
    if findings is None:
        return False
    baseline = _source_findings(privacy, path, original)
    return baseline is not None and findings <= baseline


def _blocked_file(privacy, path, reason):
    location = (repr(path) if _DISPLAY_PATH.fullmatch(path) and privacy.text(path) == path
                else 'a file with a redacted name')
    return f'{location} ({reason})'


def _snapshot(workspaces, current):
    from kyrex.providers.privacy import SecretFilter

    tree, patch, entries = workspaces.sandbox_snapshot(current)
    sensitive_reason = runpy.run_path(str(_ROOT.parent / 'scripts/check_sensitive_paths.py'))['sensitive_reason']
    privacy = SecretFilter()
    blocked = []
    public_head = None
    with tempfile.TemporaryDirectory(prefix='kyrex-public-reference-') as reference_dir:
        for entry in entries:
            if 'data' not in entry:
                continue
            path, data = entry['path'], entry['data']
            if sensitive_reason(path):
                reason = 'protected file path'
            elif privacy.contains_configured_secret(data):
                reason = 'configured credential'
            else:
                findings = _source_findings(privacy, path, data)
                # The runner verifies the pinned public base before uploading.
                if (findings is not None and not findings) or _in_public_reference(
                        current, path, privacy, data, findings):
                    continue
                if public_head is None:
                    public_head = _fetch_public_head(reference_dir)
                if public_head and _in_public_reference(public_head, path, privacy, data, findings):
                    continue
                reason = 'possible credential or private identifier'
            blocked.append(_blocked_file(privacy, path, reason))
            if len(blocked) == 5:
                break
    if blocked:
        raise SandboxError('The Rift snapshot includes a sensitive change in ' + ', '.join(blocked)
                           + '. No files were sent to Railway.')
    return current['base_sha'], tree, patch


def _remote_check(config, base, tree, patch, cancelled, progress):
    environment, token = config
    with tempfile.TemporaryDirectory(prefix='kyrex-rift-check-') as temp:
        path = Path(temp)
        (path / 'snapshot.patch').write_bytes(patch)
        command = ['node', str(_ROOT / 'railway-sandbox/run.mjs'), environment,
                   base, tree, str(path / 'snapshot.patch')]
        return _run_process(path, command, {TOKEN_ENV: token}, 'Railway', _STAGES, cancelled, progress)


def _remote_docker_check(config, base, task_id, cancelled, progress):
    username, token = config
    with tempfile.TemporaryDirectory(prefix='kyrex-docker-check-') as temp:
        command = ['node', str(_ROOT / 'docker-sandbox/run.mjs'), base, task_id]
        return _run_process(Path(temp), command, {DOCKER_ID_ENV: username, DOCKER_PAT_ENV: token},
                            'Docker', _DOCKER_STAGES, cancelled, progress)


def _run_process(path, command, launch_env, provider, stages, cancelled, progress):
    env = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(path), **launch_env}
    with (path / 'progress.jsonl').open('w+') as events:
        try:
            process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                       stdout=events, stderr=subprocess.DEVNULL)
        except OSError:
            raise SandboxError(f'The {provider} Sandbox runner is unavailable on this host.') from None
        # A quiet runner cannot block cancellation. Use separate file offsets
        # for the child writer and the polling reader.
        deadline = time.monotonic() + 180
        try:
            with (path / 'progress.jsonl').open() as reader:
                while not cancelled() and time.monotonic() < deadline:
                    exited = process.poll() is not None
                    while line := reader.readline():
                        frame = json.loads(line)
                        if frame.get('stage') in stages:
                            progress(stages[frame['stage']])
                        elif 'result' in frame:
                            return frame['result']
                    if exited:
                        return {'outcome': 'unavailable', 'stage': 'starting'}
                    time.sleep(0.2)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    return {'outcome': 'cancelled' if cancelled() else 'timeout'}


def _valid_docker_delegation(store, task, owner, conversation):
    from serve import coordinator_granted

    did = task['parent_delegation_id']
    rec = store.get_delegation(did) or {}
    chief = bots.load_bots().get(rec.get('coordinator_bot_id')) or {}
    # A worker can claim the task before submission links it back to the delegation.
    # The derived task ID still binds that claim to this record.
    return (
        task['task_id'] == delegated_docker_task_id(did)
        and rec.get('task_id') in (None, task['task_id'])
        and (rec.get('owner'), rec.get('target_bot_id'), rec.get('executor_prefix'), rec.get('task_text'))
            == (owner, task.get('bot_id'), EXECUTOR, DOCKER_TASK_TEXT)
        and rec.get('parent_task_id') and rec.get('parent_conversation_id')
        and rec['parent_conversation_id'] != conversation and rec.get('depth') == 1
        and not rec.get('parent_delegation_id') and chief.get('owner') == owner
        and chief.get('id') != task.get('bot_id') and coordinator_granted(chief)
    )


def run_task(ctx, owner, task_text, task_id, conversation, on_progress, on_result):
    result = {'mode': 'developer', 'status': 'error'}
    store = CloudTaskStore()

    def progress(stage):
        if on_progress:
            on_progress({'stage': stage, 'category': 'developer'})

    def cancelled():
        return store.is_cancel_requested(task_id)

    try:
        task = store.get(task_id) or {}
        bot = bots.get_bot(ctx.bot_id) or {}
        docker = task_text == DOCKER_TASK_TEXT
        provider = 'Docker' if docker else 'Railway'
        if (not conversation or task.get('status') != STATUS_RUNNING
                or task.get('executor_prefix') != EXECUTOR or task_text not in (TASK_TEXT, DOCKER_TASK_TEXT)
                or task.get('task_text') != task_text
                or (task.get('chat_id'), task.get('bot_id'), task.get('conversation_id'), task.get('rift'))
                != (owner, ctx.bot_id, conversation, bot.get('rift')) or owner != ctx.bot_owner):
            raise SandboxError('The Developer Bot or its Rift changed after this test was queued.')
        if task.get('parent_delegation_id') and (
                not docker or not _valid_docker_delegation(store, task, owner, conversation)):
            raise SandboxError('This sandbox test is no longer bound to its original delegation.')
        if cancelled():
            return
        config = (_docker_config if docker else _config)(owner)
        workspaces = RepositoryWorkspaces()
        with workspaces.locked(owner, ctx.bot_id):
            current = _workspace(workspaces, owner, bot, provider=provider)
            workspaces.auth(owner, current['repository'])
            if docker:
                base = current['base_sha']
            else:
                base, tree, patch = _snapshot(workspaces, current)
        if cancelled():
            return

        if docker:
            progress('Starting a Docker sandbox for the public Kyrex commit…')
            observed = _remote_docker_check(config, base, task_id, cancelled, progress)
            result['sandbox_snapshot'] = {'base': base}
            evidence = f'Public Kyrex commit `{base[:12]}`. Docker confirmed sandbox deletion.'
        else:
            progress('Starting a Railway Sandbox for this Rift snapshot…')
            observed = _remote_check(config, base, tree, patch, cancelled, progress)
            result['sandbox_snapshot'] = {'base': base, 'tree': tree}
            evidence = (f'Rift tree `{tree}` (base `{base[:12]}`).\n\n'
                        'Railway accepted the request to destroy the sandbox.')
        if cancelled() or observed.get('outcome') == 'cancelled':
            return
        outcome = observed.get('outcome')
        code = observed.get('exitCode')
        if outcome in ('success', 'failure') and type(code) is int and 0 <= code <= 255:
            status = 'passed' if code == 0 else f'failed (exit code {code})'
            result.update(status='completed', final_response=(
                f'Kyrex Chat smoke tests {status} in {provider} Sandbox.\n\n'
                f'{evidence}'), verification=[{
                    'kind': 'tests', 'runner': 'node --test', 'outcome': outcome, 'exit_code': code}])
        elif outcome == 'timeout':
            raise SandboxError(f'The {provider} Sandbox test reached its time limit.')
        else:
            errors = _DOCKER_ERRORS if docker else _ERRORS
            raise SandboxError(errors.get(observed.get('stage'), errors['testing']))
    except (GitHubError, SandboxError) as exc:
        result['errors'] = [str(exc)]
    finally:
        store.close()
    if on_result:
        on_result(result)
