import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { verifyDocker } from './run.mjs';

const base = 'a'.repeat(40);
const taskId = 'rift-sandbox-' + 'b'.repeat(32);

for (const [description, checkout, tests, deletion, expected, steps] of [
  ['pass', 0, 0, true, { outcome: 'success', exitCode: 0 }, ['copying', 'testing', 'cleaning']],
  ['test failure', 0, 1, true, { outcome: 'failure', exitCode: 1 }, ['copying', 'testing', 'cleaning']],
  ['checkout failure', 1, 0, true, { outcome: 'unavailable', stage: 'copying' }, ['copying', 'cleaning']],
  ['unconfirmed deletion', 0, 0, false, { outcome: 'unavailable', stage: 'cleaning' },
    ['copying', 'testing', 'cleaning']],
]) {
  test(`Docker smoke: ${description}`, async () => {
    const progress = [];
    const commands = [];
    let deleted = 0;
    const sandbox = {
      status: 'running',
      async waitUntilRunning() { return this; },
      async refresh() { return this; },
      async delete({ force }) {
        assert.equal(force, true);
        return { status: 'deleting', async waitUntilDeleted() {
          deleted++;
          if (!deletion) throw new Error('fixture cleanup wait exceeded');
        } };
      },
      processes: { async run(input) {
        commands.push(input);
        return { exitCode: commands.length === 1 ? checkout : tests };
      } },
    };
    const client = { kits: { async launch(kit, options, request) {
      assert.equal(kit, 'shell');
      assert.equal(options.resources, 'micro');
      assert.deepEqual(options.lifecycle, { timeoutMs: 360_000, onTimeout: 'delete' });
      assert.equal(request.idempotencyKey, taskId);
      return sandbox;
    } } };

    const result = await verifyDocker({ client, base, taskId, signal: new AbortController().signal,
      progress: stage => progress.push(stage) });
    assert.deepEqual(result, expected);
    assert.deepEqual(progress, steps);
    assert.equal(commands[0].args.at(-2), base);
    assert.equal(commands[0].env, undefined);
    if (checkout === 0) {
      assert.equal(commands[1].workingDir, commands[0].args.at(-1));
      assert.deepEqual(commands[1].args.slice(0, 2), ['node', '--test']);
    }
    assert.equal(deleted, 1);
  });
}
