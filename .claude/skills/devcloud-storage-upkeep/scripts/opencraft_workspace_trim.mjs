// Trim declared artifacts and verifiably generated paths in an agent workbench.
import { lstat, readFile, readdir, realpath, rm } from 'node:fs/promises';
import { basename, dirname, join, resolve } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { performance } from 'node:perf_hooks';
import { pathToFileURL } from 'node:url';

const ROOT = '/data/code/opencraft-workspace/.local';
const OWNER = '/data/code/opencraft/scripts/maintenance';
const MARKER = '.opencraft-disposable.json';
const DAY_MS = 86400_000;
const GENERATED_IDLE_DAYS = 3;
const DECLARED_IDLE_DAYS = 7;
const SCAN_BUDGET_MS = 150_000;

class ScanBudget extends Error {
  constructor(step, path) { super('workspace scan budget reached'); this.step = step; this.path = path; }
}
const under = (path, root) => path === root || path.startsWith(root + '/');

async function directories(root) {
  return (await readdir(root, { withFileTypes: true }))
    .filter(entry => entry.isDirectory()).map(entry => join(root, entry.name));
}

async function declarations(stage) {
  if (await realpath(stage) !== stage) throw new Error('nonphysical stage');
  const marker = join(stage, MARKER);
  const stat = await lstat(marker).catch(error => {
    if (error.code !== 'ENOENT') throw error;
  });
  if (!stat) return [];
  if (!stat.isFile()) throw new Error('nonregular declaration');
  const { version, paths } = JSON.parse(await readFile(marker, 'utf8'));
  if (version !== 1 || !Array.isArray(paths) || !paths.every(name =>
    typeof name === 'string' && name.split('/').every(part =>
      part && !['.', '..', '.git', MARKER].includes(part)))) {
    throw new Error('invalid disposable declaration');
  }
  return [...new Set(paths.map(name => join(stage, name)))];
}

const execute = promisify(execFile);
const outputs = new Set(['node_modules', '.pnpm', 'dist', 'build', '.next', 'target', '.turbo', '__pycache__']);
const retained = /^(?:\.git|\.runtime|maintenance|private|team-credentials|credentials)$|^(?:releases?|backups?|receipts?|recovery)(?:$|[-_])/i;
const packageLocks = ['pnpm-lock.yaml', 'package-lock.json', 'yarn.lock', 'npm-shrinkwrap.json', 'bun.lock'];
async function regular(path) {
  try { return (await lstat(path)).isFile(); }
  catch (error) { if (error.code === 'ENOENT') return false; throw error; }
}

export async function generated(path, stage) {
  const name = basename(path), parent = dirname(path);
  if (!outputs.has(name)) return false;
  if (name === '__pycache__') {
    const entries = await readdir(path, { withFileTypes: true });
    if (!entries.length) return false;
    for (const entry of entries) {
      const match = /^(.*)\.(?:cpython|pypy)-[0-9]+(?:\.opt-[0-9]+)?\.pyc$/.exec(entry.name);
      if (!entry.isFile() || !match || !await regular(join(parent, match[1] + '.py'))) return false;
    }
    return true;
  }
  if (name === 'target') return await regular(join(parent, 'Cargo.toml')) && await regular(join(path, '.rustc_info.json'));
  let packageRoot = parent;
  while (under(packageRoot, stage) && !await regular(join(packageRoot, 'package.json'))) packageRoot = dirname(packageRoot);
  if (!under(packageRoot, stage)) return false;
  if (name === 'node_modules' || name === '.pnpm') {
    for (let directory = packageRoot; under(directory, stage); directory = dirname(directory)) {
      if ((await Promise.all(packageLocks.map(lock => regular(join(directory, lock))))).some(Boolean)) return true;
    }
    return name === 'node_modules' && await regular(join(path, '.modules.yaml'));
  }
  if (name === '.next') return await regular(join(path, 'BUILD_ID'));
  if (name === '.turbo') return await regular(join(packageRoot, 'turbo.json'));
  // A package build plus Git's ignore rule distinguish generated output from
  // source directories coincidentally called build or dist.
  if (!await regular(join(parent, 'package.json'))) return false;
  const pkg = JSON.parse(await readFile(join(parent, 'package.json'), 'utf8'));
  if (typeof pkg.scripts?.build !== 'string') return false;
  try {
    const { stdout } = await execute('git', ['-C', parent, 'check-ignore', '-v', '--', name], { timeout: 5000 });
    const pattern = stdout.split('\t', 1)[0].split(':').at(-1);
    return [name, '/' + name, '**/' + name, name + '/', '/' + name + '/', '**/' + name + '/'].includes(pattern);
  } catch (error) {
    if (error.code === 1) return false;
    throw error;
  }
}

async function generatedPaths(stage, mounted, observe) {
  const pending = [stage], paths = [];
  while (pending.length) {
    const parent = pending.pop();
    for (const path of await directories(parent)) {
      const name = basename(path);
      if (retained.test(name)) continue;
      if (outputs.has(name)) {
        if (await observe('ecosystem', path, () => generated(path, stage))) paths.push(path);
      } else if (!await mounted(path)) pending.push(path);
    }
  }
  return paths;
}

async function releaseEvidence(root) {
  const pending = [root];
  while (pending.length) {
    const directory = pending.pop();
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      if (/(?:^|[-_.])(?:receipt|recovery|backup)(?:[-_.]|$)/i.test(entry.name) ||
          /(?:release|bundle).*(?:\.tar(?:\.(?:gz|zst|xz))?|\.tgz|\.zip)$/i.test(entry.name)) return true;
      if (entry.isDirectory()) pending.push(join(directory, entry.name));
    }
  }
  return false;
}

async function tracked(path) {
  const parent = dirname(path);
  try {
    const { stdout } = await execute('git', ['-C', parent, 'ls-files', '-z', '--', basename(path)], { timeout: 5000 });
    return Boolean(stdout);
  } catch (error) {
    // No enclosing checkout cannot have tracked files. Nested Git markers
    // are checked by the owner inspector before any removal.
    if (error.code === 128 && error.stderr.includes('not a git repository')) return false;
    throw error;
  }
}

async function mountInventory() {
  const mounts = await readFile('/proc/self/mountinfo', 'utf8');
  return mounts.trimEnd().split('\n').map(line =>
    line.split(' ')[4].replace(/\\([0-7]{3})/g, (_, digits) =>
      String.fromCharCode(parseInt(digits, 8))));
}

async function mountedBelow(path, root = ROOT) {
  return (await mountInventory()).some(target => under(target, path) ||
    (under(target, root) && under(path, target)));
}

export async function trim({ root = ROOT, apply = false, now = Date.now(), inspect, dockerReferences,
  mounted, stageReferences, report = console.log, budgetMs = SCAN_BUDGET_MS }) {
  const started = performance.now();
  const deadline = started + budgetMs;
  const timings = {};
  const liveMount = mounted || (path => mountedBelow(path, root));
  const rows = [];
  let partial, stages = [], stageIndex = 0, pendingCandidates = 0;
  async function observe(step, path, operation, bounded = true) {
    const left = deadline - performance.now();
    if (left <= 0) throw new ScanBudget(step, path);
    const start = performance.now();
    let timer;
    try {
      if (!bounded) return await operation();
      return await Promise.race([operation(), new Promise((_, reject) => {
        timer = setTimeout(() => reject(new ScanBudget(step, path)), left);
      })]);
    } finally {
      clearTimeout(timer);
      const row = timings[step] ??= { calls: 0, elapsed_ms: 0, max_ms: 0 };
      const elapsed = Math.round(performance.now() - start);
      row.calls++;
      row.elapsed_ms += elapsed;
      if (elapsed >= row.max_ms) Object.assign(row, { max_ms: elapsed, slowest_path: path });
    }
  }
  try {
    const targets = mounted ? null : await observe('mount_snapshot', root, mountInventory);
    const mountedCached = mounted || (async path => targets.some(target => under(target, path)));
    if (await observe('enumeration', root, () => realpath(root)) !== root) throw new Error('nonphysical workbench root');
    const steward = join(root, 'steward');
    const owners = await observe('enumeration', root, () => directories(root));
    stages = owners.filter(path => path !== steward && path !== join(root, 'maintenance'));
    if (owners.includes(steward)) stages.push(...await observe('enumeration', steward, () => directories(steward)));
    for (; stageIndex < stages.length; stageIndex++) {
      const stage = stages[stageIndex];
      pendingCandidates = 0;
      try {
        const declared = await observe('enumeration', stage, () => declarations(stage));
        const stageStat = await observe('enumeration', stage, () => lstat(stage));
        let stageMtime = stageStat.mtimeMs;
        const automatic = stageStat.mtimeMs <= now - GENERATED_IDLE_DAYS * DAY_MS && !await observe('enumeration', stage, () => mountedCached(stage))
          ? await observe('discovery_including_ecosystem', stage, () => generatedPaths(stage, mountedCached, observe)) : [];
        const paths = [...new Set([...declared, ...automatic])];
        const candidates = paths.filter(path => !paths.some(parent => parent !== path && under(path, parent)));
        pendingCandidates = candidates.length;
        for (const path of candidates) {
          let status = 'kept';
          let reason;
          try {
            const initial = await observe('identity', path, () => lstat(path));
            if (!initial.isDirectory() || await observe('identity', path, () => realpath(path)) !== path ||
                path.split('/').some(part => /^(private|credentials|team-credentials)$/.test(part))) {
              reason = 'protected or nonphysical directory';
            } else if (await observe('identity', path, () => mountedCached(path))) {
              reason = 'host mount';
            } else {
              const state = await observe('owner_tree_and_proc', path, () => inspect(path, now));
              const explicit = declared.includes(path);
              const idleDays = explicit ? DECLARED_IDLE_DAYS : GENERATED_IDLE_DAYS;
              if (state.unknown) reason = 'reference check unknown';
              else if (state.refs.length) reason = 'live reference';
              else if (state.sensitive || state.credential || state.protectedDescendant || state.gitDescendant) reason = 'protected contents';
              else if (!(state.ageDays >= idleDays)) reason = `idle less than ${idleDays} days`;
              else if (await observe('release_evidence', path, () => releaseEvidence(path))) reason = 'release or recovery evidence';
              else if (await observe('ecosystem', path, async () =>
                explicit ? !(await declarations(stage)).includes(path) :
                  await tracked(path) || !await generated(path, stage) ||
                  (await lstat(stage)).mtimeMs !== stageMtime)) reason = 'disposable evidence changed';
              else {
                const refs = !explicit && stageReferences
                  ? await observe('stage_proc', stage, () => stageReferences(stage)) : { refs: [], unknown: false };
                const docker = refs.unknown || refs.refs.length ? null
                  : await observe('docker', path, dockerReferences);
                if (refs.unknown || docker?.unknown) reason = 'reference check unknown';
                else if (refs.refs.length || docker.roots.some(p => under(path, p) || under(p, path))) reason = 'live reference';
                else if (await observe('mount_recheck', path, () => liveMount(path)) ||
                         await observe('identity', path, () => realpath(path)) !== path) reason = 'candidate changed';
                else {
                  const fresh = await observe('identity', path, () => lstat(path));
                  if (initial.dev !== fresh.dev || initial.ino !== fresh.ino ||
                      initial.mtimeMs !== fresh.mtimeMs || initial.ctimeMs !== fresh.ctimeMs) reason = 'candidate changed';
                  else if (apply) {
                    // SAFE: physical artifact with owner or ecosystem evidence with fresh identity and usage checks.
                    await observe('remove', path, () => rm(path, { recursive: true }), false);
                    if (dirname(path) === stage) stageMtime = (await lstat(stage)).mtimeMs;
                    status = 'removed';
                  } else status = 'would-remove';
                }
              }
            }
          } catch (error) {
            if (error instanceof ScanBudget) throw error;
            reason = error.code === 'ENOENT' ? 'vanished' : error.message;
          }
          pendingCandidates--;
          rows.push({ path, status, source: declared.includes(path) ? 'declared' : 'generated', ...(reason ? { reason } : {}) });
        }
      } catch (error) {
        if (error instanceof ScanBudget) throw error;
        rows.push({ path: stage, status: 'kept', reason: error.message });
      }
    }
  } catch (error) {
    if (!(error instanceof ScanBudget)) throw error;
    partial = { reason: error.message, step: error.step, path: error.path,
      stages_not_started: Math.max(0, stages.length - stageIndex - 1),
      known_candidates_remaining: pendingCandidates };
  }
  report(JSON.stringify({ workspace_trim: apply ? 'apply' : 'dry-run', complete: !partial,
    elapsed_ms: Math.round(performance.now() - started), timings, ...(partial ? { partial } : {}),
    declared_candidates: rows.filter(row => row.source === 'declared').length,
    generated_candidates: rows.filter(row => row.source === 'generated').length, rows }));

  return rows;
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  if (process.argv.includes('--help')) console.log('opencraft_workspace_trim.mjs [--apply]');
  else {
    const { inspect, processReferences } = await import(OWNER + '/prune-local-runtime.mjs');
    const { dockerReferences } = await import(OWNER + '/artifact-retention.mjs');
    await trim({ inspect, stageReferences: processReferences, dockerReferences, apply: process.argv.includes('--apply'),
      report: line => {
        // On a partial scan, an owner read may still be pending. Flush the
        // report and exit without giving that read a path to a removal.
        if (JSON.parse(line).complete) console.log(line);
        else process.stdout.write(line + '\n', () => process.exit(0));
      } });
  }
}
