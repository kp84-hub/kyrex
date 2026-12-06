import { pathToFileURL } from 'node:url';
import { pat, Sandboxes } from '@docker/sandboxes';

const workspace = '/tmp/kyrex-smoke';
const checkout = `
  set -eu
  git init -q --template= "$2"
  git -C "$2" -c http.followRedirects=false fetch -q --no-tags --no-recurse-submodules --depth=1 \
    https://github.com/kp84-hub/kyrex.git "$1"
  git -C "$2" -c core.hooksPath=/dev/null checkout -q --detach FETCH_HEAD
  test "$(git -C "$2" rev-parse HEAD)" = "$1"
`;

export async function verifyDocker({ client, base, taskId, signal, progress }) {
  if (!/^[a-f0-9]{40}$/.test(base) || !/^rift-sandbox-[a-f0-9]{32}$/.test(taskId)) {
    throw new Error('Invalid Docker sandbox task');
  }

  let sandbox;
  let stage = 'starting';
  let result = { outcome: 'unavailable', stage };
  try {
    signal.throwIfAborted();
    sandbox = await client.kits.launch('shell', {
      displayName: `kyrex-smoke-${taskId.slice(-12)}`,
      resources: 'micro',
      lifecycle: { timeoutMs: 360_000, onTimeout: 'delete' },
    }, { timeoutMs: 25_000, idempotencyKey: taskId });
    const running = await sandbox.waitUntilRunning({ timeoutMs: 55_000, signal });
    signal.throwIfAborted();
    if (running.status !== 'running') throw new Error('Docker sandbox did not start');

    stage = 'copying';
    progress(stage);
    const source = await running.processes.run({
      args: ['sh', '-c', checkout, 'checkout', base, workspace],
    }, { timeoutMs: 40_000, signal });
    if (source.exitCode === 0) {
      stage = 'testing';
      progress(stage);
      const check = await running.processes.run({
        workingDir: workspace,
        args: ['node', '--test', 'kyrex-chat/tests/sanitize.test.mjs',
          'kyrex-chat/tests/smoothStreaming.test.mjs'],
      }, { timeoutMs: 30_000, signal });
      const code = check.exitCode;
      result = Number.isInteger(code) && code >= 0 && code <= 255
        ? { outcome: code === 0 ? 'success' : 'failure', exitCode: code }
        : { outcome: 'unavailable', stage };
    } else {
      result = { outcome: 'unavailable', stage };
    }
  } catch {
    result = { outcome: signal.aborted ? 'cancelled' : 'unavailable', stage };
  } finally {
    if (sandbox) {
      progress('cleaning');
      try {
        const latest = await sandbox.refresh({ timeoutMs: 5_000 });
        const deleting = await latest.delete({ force: true }, { timeoutMs: 5_000 });
        if (deleting) {
          if (deleting.status !== 'deleting') throw new Error('Docker sandbox is still active');
          await deleting.waitUntilDeleted({ timeoutMs: 10_000 });
        }
      } catch {
        result = { outcome: 'unavailable', stage: 'cleaning' };
      }
    }
  }
  return result;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [base, taskId] = process.argv.slice(2);
  const controller = new AbortController();
  process.once('SIGTERM', () => controller.abort());
  const emit = value => process.stdout.write(JSON.stringify(value) + '\n');
  let client;
  try {
    client = new Sandboxes({ auth: pat({
      username: process.env.KYREX_DOCKER_ID,
      personalAccessToken: process.env.KYREX_DOCKER_PAT,
    }) });
    emit({ result: await verifyDocker({
      client, base, taskId, signal: controller.signal, progress: stage => emit({ stage }),
    }) });
  } catch {
    emit({ result: { outcome: 'unavailable', stage: 'starting' } });
  } finally {
    await client?.close();
  }
}
