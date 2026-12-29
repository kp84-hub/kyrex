"""Persistent Developer Bot repositories must not silently run on stale main."""
import argparse
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import git_workflow


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class RiftFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.src = root / "source"
        self.rift = root / "rift"
        self.src.mkdir()
        subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q",
                        str(self.src)], check=True)
        for repo in (self.src,):
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@example.invalid")
        self.commit(self.src, "seed", "first")
        self.args = argparse.Namespace(
            local_repo=None, rift=str(self.rift), repo_url=str(self.src),
            token=None, base="main", workdir_root=str(root), keep_workdir=True)
        git_workflow.prepare_workspace(self.args, "kyrex/first")
        git(self.rift, "config", "user.name", "Test")
        git(self.rift, "config", "user.email", "test@example.invalid")

    def commit(self, repo, name, message):
        (repo / name).write_text(message, encoding="utf-8")
        git(repo, "add", name)
        git(repo, "commit", "-m", message)

    def test_clean_rift_fast_forwards_to_new_remote_main(self):
        self.commit(self.src, "new", "second")
        git_workflow.prepare_workspace(self.args, "kyrex/second")
        self.assertEqual(git(self.rift, "rev-parse", "HEAD"),
                         git(self.src, "rev-parse", "HEAD"))
        self.assertEqual(git(self.rift, "rev-parse", "origin/main"),
                         git(self.src, "rev-parse", "HEAD"))

    def test_failed_fetch_does_not_use_cached_base(self):
        git(self.rift, "remote", "set-url", "origin", str(self.rift / "missing"))
        with self.assertRaisesRegex(RuntimeError, "Could not refresh"):
            git_workflow.prepare_workspace(self.args, "kyrex/second")

    def test_dirty_rift_behind_main_preserves_work(self):
        (self.rift / "notes").write_text("keep me", encoding="utf-8")
        original_head = git(self.rift, "rev-parse", "HEAD")
        self.commit(self.src, "new", "second")
        with self.assertRaisesRegex(RuntimeError, "uncommitted work"):
            git_workflow.prepare_workspace(self.args, "kyrex/second")
        self.assertEqual(git(self.rift, "rev-parse", "HEAD"), original_head)
        self.assertEqual((self.rift / "notes").read_text(), "keep me")

    def test_diverged_branch_requires_review(self):
        self.commit(self.rift, "local", "local")
        self.commit(self.src, "remote", "remote")
        with self.assertRaisesRegex(RuntimeError, "diverged"):
            git_workflow.prepare_workspace(self.args, "kyrex/second")
        self.assertTrue((self.rift / "local").exists())

    def test_agent_refresh_keeps_untracked_notes_and_branch(self):
        (self.rift / "DEV_BOT_SMOKE_TEST.md").write_text("keep both lines\n")
        branch = git(self.rift, "branch", "--show-current")
        self.commit(self.src, "install-button", "new app feature")
        state = git_workflow.refresh_workspace_agent(self.rift, "main", None)
        self.assertEqual(state["status"], "updated")
        self.assertEqual(git(self.rift, "rev-parse", "HEAD"), state["remote_head"])
        self.assertEqual(git(self.rift, "branch", "--show-current"), branch)
        self.assertEqual((self.rift / "DEV_BOT_SMOKE_TEST.md").read_text(), "keep both lines\n")
        self.assertTrue((self.rift / "install-button").exists())

    def test_agent_refresh_preserves_tracked_changes_and_index(self):
        (self.rift / "seed").write_text("staged work")
        git(self.rift, "add", "seed")
        (self.rift / "seed").write_text("unstaged work")
        before = git_workflow.workspace_fingerprint(self.rift)
        self.commit(self.src, "new", "remote addition")
        state = git_workflow.refresh_workspace_agent(self.rift, "main", None)
        self.assertEqual(state["status"], "behind")
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)
        self.assertEqual(git(self.rift, "rev-parse", "origin/main"), git(self.src, "rev-parse", "HEAD"))

    def inspect(self, task, verify):
        args = self.args
        args.read_only = False
        args.task = task
        args.python = 'python3'
        args.startup_timeout = args.idle_timeout = args.overall_timeout = 1
        views = []

        class Agent:
            chat_done_seen = terminal = True
            outcome = 'answered'
            execution_error = False
            approvals = []; tool_calls = []; errors = []
            final_response = 'Checked the repository.'

            def __init__(agent, bridge, root, **kwargs):
                views.append(root)
                self.assertTrue(kwargs['read_only'])
                self.assertIsNone(kwargs['host_delete'])
                self.assertEqual(os.environ['KYREX_FS_ROOT'], str(root))
                verify(root)

            def start(agent, text):
                return True

            def run(agent):
                pass

        with patch.dict(os.environ, {'KYREX_FS_ROOT': str(self.rift)}), \
             patch.object(git_workflow, 'HeadlessAgent', Agent):
            result = git_workflow.run_workspace_agent(args, None, lambda _: None)
            self.assertEqual(os.environ['KYREX_FS_ROOT'], str(self.rift))
        self.assertEqual(result['status'], 'no_changes', result['errors'])
        self.assertFalse(result['has_changes'])
        self.assertEqual(len(views), 1)
        if views[0] != self.rift:
            self.assertFalse(views[0].exists())
        return result

    def test_inspection_reads_fetched_base_without_local_edits(self):
        (self.rift / 'seed').write_text('staged')
        git(self.rift, 'add', 'seed')
        (self.rift / 'seed').write_text('unstaged')
        (self.rift / 'notes').write_text('private')
        before = git_workflow.workspace_fingerprint(self.rift)
        branch = git(self.rift, 'branch', '--show-current')
        self.commit(self.src, 'seed', 'new remote version')
        revision = git(self.src, 'rev-parse', 'HEAD')

        def verify(root):
            self.assertNotEqual(root, self.rift)
            self.assertEqual(git(root, 'rev-parse', 'HEAD'), revision)
            self.assertEqual((root / 'seed').read_text(), 'new remote version')
            self.assertFalse((root / 'notes').exists())
            self.assertEqual(git(root, 'remote'), '')
            self.assertIn(revision[:12], os.environ['KYREX_CHAT_SYSTEM_PROMPT'])

        result = self.inspect('How many models does the chat router use?', verify)
        self.assertEqual(result['inspection_revision'], revision)
        self.assertEqual(git(self.rift, 'branch', '--show-current'), branch)
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)
        self.inspect('Review my staged changes', lambda root: self.assertEqual(root, self.rift))

    def test_managed_inspection_uses_exact_fetched_commit_after_divergence(self):
        import json
        self.commit(self.rift, 'feature', 'local only')
        self.commit(self.src, 'remote', 'upstream')
        state = git_workflow.refresh_workspace_agent(self.rift, 'main', None)
        self.assertEqual(state['status'], 'diverged')
        state['base'] = 'develop'

        def verify(root):
            self.assertTrue((root / 'remote').exists())
            self.assertFalse((root / 'feature').exists())
            self.assertIn('Inspecting develop at', os.environ['KYREX_CHAT_SYSTEM_PROMPT'])

        with patch.dict(os.environ, {'KYREX_CONNECTED_REPOSITORY': 'example/project',
                                    'KYREX_WORKSPACE_FRESHNESS': json.dumps(state)}), \
             patch.object(git_workflow, 'refresh_workspace_agent', side_effect=AssertionError('refetch')):
            self.inspect('Inspect the routing code. Do not edit files.', verify)
        self.assertTrue((self.rift / 'feature').exists())

    def test_failed_original_refresh_hides_stale_checkout_for_github_inspection(self):
        git(self.rift, 'remote', 'set-url', 'origin', 'https://github.com/example/project.git')
        def verify(root):
            self.assertEqual(list(root.iterdir()), [])
            self.assertIn('github_read contents for example/project at ref main',
                          os.environ['KYREX_CHAT_SYSTEM_PROMPT'])
        state = dict(status='unverified', base='main', head=git(self.rift, 'rev-parse', 'HEAD'))
        with patch.object(git_workflow, 'refresh_workspace_agent', return_value=state):
            result = self.inspect('Explain how routing works', verify)
        self.assertNotIn('inspection_revision', result)

    def test_mutations_and_local_questions_keep_workspace(self):
        for task in ['Review my changes', 'Inspect the working tree', 'Check and fix the tests',
                     'Why does this branch fail?', 'Review PR #33', 'Implement the change and verify it']:
            self.assertFalse(git_workflow.base_inspection(task), task)

    def test_agent_refresh_preserves_divergence(self):
        self.commit(self.rift, "local", "local commit")
        self.commit(self.src, "remote", "remote commit")
        before = git_workflow.workspace_fingerprint(self.rift)
        state = git_workflow.refresh_workspace_agent(self.rift, "main", None)
        self.assertEqual(state["status"], "diverged")
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)
        self.assertTrue((self.rift / "local").exists())

    def test_owner_can_start_from_latest_without_losing_the_old_branch(self):
        self.commit(self.rift, "local", "old calendar change")
        old_branch = git(self.rift, "branch", "--show-current")
        old_head = git(self.rift, "rev-parse", "HEAD")
        self.commit(self.src, "remote", "current base")
        self.args.read_only = False
        self.args.task = 'Start from latest main'
        (self.rift / 'notes').write_text('keep')
        refused = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertIn('uncommitted files', refused['errors'][0])
        self.assertEqual(git(self.rift, 'rev-parse', 'HEAD'), old_head)
        (self.rift / 'notes').unlink()

        result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'no_changes')
        self.assertIn('The previous branch is still available', result['final_response'])
        self.assertEqual(git(self.rift, 'rev-parse', old_branch), old_head)
        self.assertEqual(git(self.rift, 'rev-parse', 'HEAD'), git(self.src, 'rev-parse', 'HEAD'))
        self.assertTrue((self.rift / 'remote').exists())
        self.assertFalse((self.rift / 'local').exists())

    def test_agent_refresh_preserves_untracked_collision(self):
        (self.rift / "new").write_text("local notes")
        before = git_workflow.workspace_fingerprint(self.rift)
        self.commit(self.src, "new", "remote file")
        state = git_workflow.refresh_workspace_agent(self.rift, "main", None)
        self.assertEqual(state["status"], "behind")
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)

    def test_agent_refresh_failure_is_explicit_and_nonblocking(self):
        git(self.rift, "remote", "set-url", "origin", str(self.rift / "missing"))
        before = git_workflow.workspace_fingerprint(self.rift)
        state = git_workflow.refresh_workspace_agent(self.rift, "main", None)
        self.assertEqual(state["status"], "unverified")
        self.assertNotIn("remote_head", state)
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)

    def test_explicit_start_then_work_runs_on_new_base_and_preserves_old_branch(self):
        self.check_fresh_edit('Start from latest main, then fix the parser')

    def test_stash_then_edit_starts_writable_without_previous_files(self):
        (self.rift / 'notes').write_text('private notes')
        self.check_fresh_edit('Stash changes and start from latest main, then fix the parser')
        self.assertFalse((self.rift / 'notes').exists())
        self.assertEqual(git(self.rift, 'show', 'refs/stash^3:notes'), 'private notes')

    def check_fresh_edit(self, request):
        self.commit(self.rift, 'local', 'earlier local feature')
        old_branch = git(self.rift, 'branch', '--show-current')
        old_head = git(self.rift, 'rev-parse', 'HEAD')
        self.commit(self.src, 'remote', 'latest remote feature')
        args = self.args
        args.read_only = False
        args.task = request
        args.python = 'python3'
        args.startup_timeout = args.idle_timeout = args.overall_timeout = 1
        seen = []

        class Agent:
            chat_done_seen = terminal = True
            outcome = 'complete'
            execution_error = False
            approvals = []; tool_calls = []; errors = []
            final_response = 'Prepared the parser fix for review.'
            def __init__(agent, bridge, root, **kwargs):
                self.assertFalse(kwargs['read_only'])
                self.assertEqual(git(root, 'rev-parse', 'HEAD'), git(self.src, 'rev-parse', 'HEAD'))
            def start(agent, task):
                seen.append(task)
                return True
            def run(agent):
                (self.rift / 'parser.py').write_text('prepared fix')

        with patch.object(git_workflow, 'HeadlessAgent', Agent), \
             patch.object(git_workflow, 'commit_and_push', side_effect=AssertionError('no publication')), \
             patch.object(git_workflow, 'open_pull_request', side_effect=AssertionError('no publication')):
            result = git_workflow.run_workspace_agent(args, None, lambda _: None)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(seen, ['fix the parser'])
        self.assertTrue(result['has_changes'])
        self.assertEqual(git(self.rift, 'rev-parse', old_branch), old_head)
        self.assertNotEqual(git(self.rift, 'branch', '--show-current'), old_branch)
        self.assertEqual((self.rift / 'parser.py').read_text(), 'prepared fix')

    def test_start_then_work_cannot_switch_past_dirty_work(self):
        self.commit(self.rift, 'local', 'earlier feature')
        self.commit(self.src, 'remote', 'remote feature')
        (self.rift / 'notes').write_text('keep these notes')
        self.args.read_only = False
        self.args.task = 'Start from latest main and implement the new feature'
        before = git_workflow.workspace_fingerprint(self.rift)
        with patch.object(git_workflow, 'HeadlessAgent', side_effect=AssertionError('must not start')):
            result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'error')
        self.assertIn('uncommitted files', result['errors'][0])
        self.assertEqual(git_workflow.workspace_fingerprint(self.rift), before)

    def test_explicit_stash_restores_index_worktree_and_untracked_files(self):
        old = git(self.rift, 'branch', '--show-current')
        self.commit(self.src, 'remote', 'new base')
        (self.rift / 'seed').write_text('staged')
        git(self.rift, 'add', 'seed')
        (self.rift / 'seed').write_text('unstaged')
        (self.rift / 'notes').write_text('keep')
        self.args.read_only = False
        self.args.task = 'Stash changes and start from latest main'
        result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'no_changes', result)
        ref = git(self.rift, 'rev-parse', 'refs/stash')
        self.assertIn(ref, result['final_response'])
        self.assertEqual(git(self.rift, 'status', '--porcelain'), '')
        self.assertEqual(git(self.rift, 'rev-parse', 'HEAD'), git(self.src, 'rev-parse', 'HEAD'))
        git(self.rift, 'switch', old)
        git(self.rift, 'stash', 'apply', '--index', ref)
        self.assertEqual(git(self.rift, 'show', ':seed'), 'staged')
        self.assertEqual((self.rift / 'seed').read_text(), 'unstaged')
        self.assertEqual((self.rift / 'notes').read_text(), 'keep')

    def test_access_report_checks_real_lag_and_dirty_state_without_model(self):
        self.commit(self.src, 'remote', 'one')
        self.commit(self.src, 'remote', 'two')
        (self.rift / 'seed').write_text('pending')
        self.args.read_only = False
        self.args.task = 'Is your checkout writable?'
        with patch.object(git_workflow, 'HeadlessAgent', side_effect=AssertionError('no model')):
            result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'no_changes', result)
        for fact in ('read-only', '2 commits behind main', 'uncommitted changes', 'edit tools: none'):
            self.assertIn(fact, result['final_response'])
        self.assertEqual((self.rift / 'seed').read_text(), 'pending')

    def test_current_checkout_does_not_imply_edit_or_command_access(self):
        self.args.read_only = False
        self.args.task = 'Can you edit?'
        with patch.dict(os.environ, {'KYREX_ALLOWED_TOOLS': 'github_read,read_local_file,list_local_files'}):
            result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'no_changes', result)
        for fact in ('write access unverified', 'edit tools: none', 'Commands: excluded'):
            self.assertIn(fact, result['final_response'])

    def test_automatic_isolation_preserves_510_commit_gap_and_index(self):
        old = git(self.rift, 'rev-parse', 'HEAD')
        branch = git(self.rift, 'branch', '--show-current')
        (self.rift / 'seed').write_text('staged')
        git(self.rift, 'add', 'seed')
        (self.rift / 'seed').write_text('unstaged')
        (self.rift / 'notes').write_text('private')
        history = ''.join(f'commit refs/heads/main\ncommitter Test <a@b.invalid> {1700000000+i} +0000\ndata 4\nstep\n'
                          + (f'from {old}\n' if not i else '') + '\n' for i in range(510))
        subprocess.run(['git', '-C', str(self.src), 'fast-import', '--quiet'], input=history,
                       check=True, text=True)
        revision = git(self.src, 'rev-parse', 'HEAD')
        self.assertEqual(git(self.src, 'rev-list', '--count', old + '..HEAD'), '510')
        self.args.read_only = False
        self.args.task = 'Fix the parser'
        self.args.python = 'python3'
        self.args.startup_timeout = self.args.idle_timeout = self.args.overall_timeout = 1
        class Agent:
            chat_done_seen = terminal = True
            outcome = 'answered'
            execution_error = False
            approvals = []; tool_calls = []; errors = []
            final_response = 'Fixed.'
            def __init__(agent, bridge, root, **kwargs):
                self.assertFalse(kwargs['read_only'])
                self.assertEqual(root, self.rift)
                self.assertEqual(git(root, 'rev-parse', 'HEAD'), revision)
                self.assertEqual(git(root, 'status', '--porcelain'), '')
            def start(agent, task): return True
            def run(agent): (self.rift / 'fix.py').write_text('review me')
        with patch.object(git_workflow, 'HeadlessAgent', Agent):
            result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertEqual(result['status'], 'completed', result)
        self.assertTrue(result['workspace_preflight']['file_probe'])
        self.assertEqual((self.rift / 'fix.py').read_text(), 'review me')
        backup, = self.rift.parent.glob('.kyrex-preserved-*/checkout')
        self.assertEqual(git(backup, 'rev-parse', 'HEAD'), old)
        self.assertEqual(git(backup, 'branch', '--show-current'), branch)
        self.assertEqual(git(backup, 'show', ':seed'), 'staged')
        self.assertEqual((backup / 'seed').read_text(), 'unstaged')
        self.assertEqual((backup / 'notes').read_text(), 'private')
        self.assertEqual(git(self.rift, 'remote', 'get-url', 'origin'), str(self.src))

    def test_no_rotation_on_failed_fetch_or_missing_tools(self):
        (self.rift / 'seed').write_text('pending')
        self.commit(self.src, 'remote', 'change')
        self.args.read_only = False
        self.args.task = 'Implement a parser'
        with patch.dict(os.environ, {'KYREX_ALLOWED_TOOLS': 'read_local_file'}):
            result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertIn('No edit tools', result['errors'][0])
        git(self.rift, 'remote', 'remove', 'origin')
        result = git_workflow.run_workspace_agent(self.args, None, lambda _: None)
        self.assertIn('Unable to verify main', result['errors'][0])
        self.assertEqual((self.rift / 'seed').read_text(), 'pending')
        self.assertFalse(list(self.rift.parent.glob('.kyrex-preserved-*')))

    def test_unverified_base_blocks_stash(self):
        (self.rift / 'notes').write_text('keep')
        with self.assertRaisesRegex(RuntimeError, 'verify'):
            git_workflow.start_from_base(self.rift, {'base': 'main', 'status': 'unverified'}, stash=True)
        self.assertEqual((self.rift / 'notes').read_text(), 'keep')
        self.assertEqual(git(self.rift, 'stash', 'list'), '')

    def test_start_parser_requires_explicit_base_specific_instruction(self):
        for task, expected in [
            ('Start from latest main', ''),
            ('Please work from the latest main.', ''),
            ('Start from latest main and fix it', 'fix it'),
            ('Start from latest main, then fix it', 'fix it'),
            ('Start from latest main; and then test it', 'test it'),
            ('Start from latest main then inspect it', 'inspect it'),
            ('Should I start from latest main?', None),
            ('Do not start from latest main', None),
            ('Review the phrase "Start from latest main"', None),
            ('Start from latest mainline and fix it', None),
            ('Start from latest develop and fix it', None),
        ]:
            with self.subTest(task=task):
                self.assertEqual(git_workflow.workspace_start_request(task, 'main'), expected)


if __name__ == "__main__":
    unittest.main()
