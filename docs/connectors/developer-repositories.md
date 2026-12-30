# Developer Bot repositories

Developer Bot can inspect every repository selected in the GitHub reader
connection. Editing a different project requires a local checkout: choose it
under **Bots → Developer Bot → Repository**. Repository controls stay in Bot
Settings and do not appear in the chat transcript or composer. Kyrex authenticates the clone with
that owner's reader connection and stores each Bot/repository checkout separately.
It preserves the previous Rift, dirty files, index and branches. Choose **Original
workspace** to return to the original project. Re-selecting a repository resumes
its existing work; it does not reset or silently pull over local changes.

Managed checkouts now fetch their actual default branch with the owner's reader
connection before each task. A clean branch advances only by fast-forward;
tracked edits, divergent commits, and untracked or ignored file collisions are
preserved. The engine receives freshness metadata instead of Git credentials
and does not perform a second anonymous fetch. Original workspaces retain their
existing local workflow; select the connected repository to use this managed path.

For a new implementation request such as **Fix the parser**, Developer Bot
checks the fetched revision, permitted tools, command readiness and a temporary
file write/read before starting. A dirty or stale checkout can be exchanged
atomically with an independent checkout of the fetched base on Linux.
The previous directory (including its Git index and ignored files) remains under
the reported `.kyrex-preserved-…/checkout` beside the active workspace.
Backups use disk space until an administrator reviews and removes them.
The active path stays the same for review. An unavailable remote, missing
tools or unsupported exchange stops the task. Explicit questions about
local edits still use the existing checkout.

For source questions such as “How does routing work?” and “Inspect the
current code”, Developer Bot opens a temporary read-only copy of the fetched
base commit. This also works when a feature branch has diverged or a local
file would block a fast-forward. The copy contains only the fetched revision,
has no remote, and is removed after the turn. Progress identifies the branch
and short commit ID. The persistent checkout keeps its own freshness status.
The copy has shallow history, so use the workspace for branch comparisons.

Ask explicitly about “my staged changes”, “the working tree”, or “this branch”
to inspect local work. Requests to edit code and explicit branch switches
continue to use the persistent checkout. If an original GitHub workspace
cannot fetch, current-source questions get an empty view and instructions to
read the named branch through the owner's GitHub connection. That reader
still requires the selected repository and current read grant. Managed
repository access failures still stop the task.

While the Bot is paused and idle, **Refresh checkout** performs the same check.
The panel shows local commits ahead or behind the last fetched base. A stale or
unverified checkout is read-only. From a clean checkout, tell Developer Bot
**Start from latest main**, using the repository's actual default branch name.
This creates a fresh branch and keeps the previous one. Save or review any
uncommitted files before switching.

For a dirty checkout, explicitly say **Stash changes and start from latest main**.
This moves staged, unstaged and untracked files into a local Git stash.
Ignored files stay in place. Keep the returned stash ID. To recover on the
original branch with a clean working tree, use `git stash apply --index <id>`.
If switching fails, check `git status` and `git stash list` before retrying.
You can append **, then fix the parser** to work on the new branch immediately.

You can also say **Start from latest main, then fix the parser**. The host
performs the same freshness and dirty-file checks, creates the fresh branch
while retaining the old one, and passes the remaining request to Developer
Bot. This does not select a different repository or grant publication. A
question about starting from main is not a branch-switch instruction.

Before the Chat engine starts, it receives the current selected local
repository, checkout write permission and command-runtime readiness. Remote
GitHub source access, local editing, shell execution and reviewed PR publishing
are separate capabilities. A GitHub reader being read-only does not prevent
edits in a writable checkout. When a read-only checkout has no functioning
Bubblewrap sandbox, the host removes `run_command` from that turn's tool
allowlist instead of inviting repeated failures. File readers and permitted
GitHub source reads remain available. Command prerequisites are not evidence
that a test, build, publication or deployment succeeded.

The sandbox probe mounts a read-only filesystem before executing its fixed
shell no-op; an empty Bubblewrap root cannot find the shell. Hosts that deny
the required namespaces remain blocked for read-only commands. This update
does not enable namespaces, bypass sandbox enforcement, migrate existing dirty
work, or certify the deployed host's runtime. Writable execution retains its
existing credential-scrubbed fallback when sandboxing is unavailable.

When a change calls for removing tracked files, Developer Bot can show an
approval for the exact paths in Chat. It checks the files again after approval
and leaves the deletion in the local diff for review. Files with local edits,
untracked files, symlinks and directories are excluded from this action.

The Repository control follows the owner's Bot's effective `fs:read`,
`repo:read`, `fs:write`, and `repo:pr` grants, including older coding policies
with wildcard rules or extra rules. It does not depend on the Bot's display
name or its legacy role label. Missing or denied grants keep the control and
repository API unavailable; no Bot policy is changed automatically.

Finish or stop the current task, open **Bots → Developer Bot → Repository**, click **Pause Bot**, choose
the project and click **Use repository**, then **Start Bot** in the same panel.
Queued/running tasks also prevent switching on the server. Request edits and run tests in that project. The
runtime identifies the selected repository in the engine context. It checks live
reader access before execution and rejects a durable task whose Rift changed
since submission. `repo:` uses the older publishing workflow and is refused for
these managed checkouts; use a normal Developer Bot request.

For a UI change, attach a screenshot directly in Developer Bot chat and describe
what you want changed. Kyrex uses the owner's configured Vision Bot to describe
the visible layout, then sends the description and the original request to the
Developer Bot in the same repository task. The screenshot stays in Chat's
private attachment store. Local browser checks can exercise the changed screen
in different viewport sizes before review.

Ask Developer Bot to check a full GitHub commit SHA after publishing. New GitHub
reader installations request read access to Checks and Commit statuses. Existing
installations retain source access. To enable checks on an older installation,
add those read permissions to the reader GitHub App or recreate the reader with
the updated setup. Legacy tokens need the equivalent GitHub permissions where
supported. Kyrex reports unavailable read scopes separately from an empty list
of checks.

## Publishing

The reader stays read-only. **Enable PR publishing** opens a separate GitHub App
consent flow asking for Contents write, Pull requests write and Metadata read.
Select only repositories in which you want Kyrex to create review branches and
PRs. Reader and publisher installations, encrypted credentials, callback states
and repository selections remain separate. **Manage publishing repositories**
changes that selection; **Disconnect publisher** revokes Kyrex's local publisher
connection without removing reader access. GitHub's installation settings can
also remove access.

After Developer Bot finishes edits/tests:

1. Pause the Bot and wait for its tasks to finish.
2. Open **Repository → Review changes** and inspect the diff.
3. Enter a PR title and a description including actual test results.
4. Click **Create pull request** and open the returned GitHub link.

The host rebuilds the file snapshot and checks it against the reviewed tree
before publishing. It checks the current owner's publisher installation and
repository selection again. It writes blobs, a commit and a new `kyrex/review-*`
branch through GitHub's Git database API, then opens a PR against the checkout's
original default branch. It does not push to the default branch or merge.
Changing files after review requires a new review. The real index, local commits
and dirty files are untouched.

Review and publication also fetch and verify the latest base. A stale or
divergent checkout cannot publish, and a changed base invalidates an earlier
review even when its file tree is identical. Review identifiers bind the owner,
Bot, repository, workspace, base commit and reviewed files. Reviews made before
this update need to be opened again.

A repeated publish of the same confirmed snapshot returns its existing PR link.
A failed or interrupted publish is unconfirmed and is not retried automatically;
check GitHub for a branch/PR first. Source stays in the checkout for manual recovery.
Publishing limits: 100 changed files, 5 MB of changed file content, and
1,000,000 bytes of diff. Review returns the full diff within that bound; it
never truncates the reviewed snapshot to fit. Larger diffs report the actual
byte count and limit and require a manual Git workflow.
Binary blobs and ordinary executable files are supported. Workflow changes,
symlink changes and submodule changes require a manual Git workflow.

## Host boundaries and deployment

GitHub credentials stay in the Cloud host. Clone credentials are temporary Git
process environment headers, absent from command arguments, remotes, engine
payloads and logs. Publishing credentials never enter an engine process. GitHub
OAuth state is owner/origin/step-bound; tokens remain encrypted. API routes accept
repository names and reviewed tree identifiers, never caller paths or tokens.

Workspaces and SQLite metadata live under the existing persistent
`KYREX_DATA_DIR`; the Cloud web and worker processes share it. Deploy the Cloud
web/worker and Chat frontend together. No Browser Host or Android update is
needed. Existing installations do not acquire write permissions automatically:
the owner must complete the separate publisher consent after deployment.

The deployed developer runtime includes Node 22 with npm, Go 1.26, a C/C++
compiler, pytest, pytest-asyncio, pytest-mock and pre-commit. Project-specific
dependencies still need their normal installation in the selected checkout.
The runtime workflow builds both Cloud Dockerfile targets and executes small
Python, npm and Go suites in the resulting containers with networking disabled.
This does not claim that every project, native desktop target or external
integration can build on this Linux host.

## On-demand Railway Sandbox pilot

Set `KYREX_RIFT_SANDBOX_OWNER` to the pilot account, `KYREX_RIFT_SANDBOX_ENVIRONMENT_ID`
to a dedicated Railway sandbox environment, and `KYREX_RIFT_SANDBOX_TOKEN` to a
project token for that environment. Set them on the trusted Cloud service. Use
a project token scoped to the pilot environment. Keep the token in deployment
secrets. These variables are optional for the rest of Kyrex.

Select the public `kp84-hub/kyrex` repo in Developer Bot settings and send
**Run the tests in a Railway Sandbox** or `/sandbox test` in its chat. The pilot
runs the Chat sanitizer and streaming smoke tests. It snapshots the Rift when
the worker claims the task, verifies the exact Git tree in the VM, and returns
the result and tree identity in the same conversation. Live progress contains
stage summaries. Use **Stop** to cancel; closing Chat leaves the task running.

Each request creates one VM with outbound internet, blocked access to Railway's
private network, a two-minute idle timeout, and explicit teardown. It transfers
the eligible Git patch and fetches the pinned base from the public repo. The
patch and the total changed file content each have a 16 MiB limit.
The snapshot can include GitHub Actions files. The runner uses them as source
files while running the fixed Chat smoke tests. Workflow changes still require a
manual grant for GitHub publication.
The scan compares flagged content with the pinned public base and a fresh
public checkout when needed. Protected paths and configured credentials still
block the transfer.
If files block the credential scan, the task reports up to five affected
repository paths when their names can be displayed safely. The task omits file contents.
[Railway Sandbox docs](https://docs.railway.com/sandboxes)
