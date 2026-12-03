// Trim only owner-declared artifacts in the OpenCraft agent workbench.
import { lstat, readFile, readdir, realpath, rm } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const ROOT = '/data/code/opencraft-workspace/.local';
const OWNER = '/data/code/opencraft/scripts/maintenance';
const MARKER = '.opencraft-disposable.json';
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

async function mountedBelow(path) {
  const mounts = await readFile('/proc/self/mountinfo', 'utf8');
  return mounts.trimEnd().split('\n').some(line => {
    const target = line.split(' ')[4].replace(/\\([0-7]{3})/g, (_, digits) =>
      String.fromCharCode(parseInt(digits, 8)));
    return under(target, path);
  });
}

export async function trim({ root = ROOT, apply = false, now = Date.now(), inspect, dockerReferences,
  mounted = mountedBelow, report = console.log }) {
  if (await realpath(root) !== root) throw new Error('nonphysical workbench root');
  const steward = join(root, 'steward');
  const owners = await directories(root);
  const stages = owners.filter(path => path !== steward && path !== join(root, 'maintenance'));
  if (owners.includes(steward)) stages.push(...await directories(steward));
  const rows = [];
  for (const stage of stages) {
    try {
      const paths = await declarations(stage);
      for (const path of paths.filter(path => !paths.some(parent => parent !== path && under(path, parent)))) {
        let status = 'kept';
        let reason;
        try {
          const initial = await lstat(path);
          if (!initial.isDirectory() || await realpath(path) !== path ||
              path.split('/').some(part => /^(private|credentials|team-credentials)$/.test(part))) {
            reason = 'protected or nonphysical directory';
          } else if (await mounted(path)) {
            reason = 'host mount';
          } else {
            const docker = await dockerReferences();
            const state = await inspect(path, now);
            if (state.unknown || docker.unknown) reason = 'reference check unknown';
            else if (state.refs.length || docker.roots.some(p => under(path, p) || under(p, path))) reason = 'live reference';
            else if (state.sensitive || state.credential || state.protectedDescendant || state.gitDescendant) reason = 'protected contents';
            else if (!(state.ageDays >= 7)) reason = 'idle less than 7 days';
            else if (!(await declarations(stage)).includes(path) || await realpath(path) !== path ||
                     await mounted(path)) reason = 'candidate changed';
            else {
              const fresh = await lstat(path);
              if (initial.dev !== fresh.dev || initial.ino !== fresh.ino ||
                  initial.mtimeMs !== fresh.mtimeMs || initial.ctimeMs !== fresh.ctimeMs) reason = 'candidate changed';
              else if (apply) {
                // SAFE: owner-declared physical artifact with fresh identity and usage checks.
                await rm(path, { recursive: true });
                status = 'removed';
              } else status = 'would-remove';
            }
          }
        } catch (error) {
          reason = error.code === 'ENOENT' ? 'vanished' : error.message;
        }
        rows.push({ path, status, ...(reason ? { reason } : {}) });
      }
    } catch (error) {
      rows.push({ path: stage, status: 'kept', reason: error.message });
    }
  }
  report(JSON.stringify({ workspace_trim: apply ? 'apply' : 'dry-run', declared_candidates: rows.length, rows }));
  return rows;
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  if (process.argv.includes('--help')) console.log('opencraft_workspace_trim.mjs [--apply]');
  else {
    const { inspect } = await import(OWNER + '/prune-local-runtime.mjs');
    const { dockerReferences } = await import(OWNER + '/artifact-retention.mjs');
    await trim({ inspect, dockerReferences, apply: process.argv.includes('--apply') });
  }
}
