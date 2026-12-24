// Keep the bundled Python usable on Macs older than the build runner.
//
// pip picks the newest wheel the BUILD machine can load, so a macos-15 runner
// takes a macosx_15_0 wheel even when the same release also ships one for
// macOS 11. That .dmg builds and signs cleanly, then dies on macOS 14 with a
// dlopen error. This finds those wheels and swaps in the older build of the
// same version. No older build for that version is a hard failure, not a skip.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

export const MAX_MACOS_MAJOR = 14;

/** Installed packages whose every macOS wheel tag is newer than `max`. */
export function tooNew(sitePackages, max = MAX_MACOS_MAJOR) {
  const found = [];
  for (const dir of fs.readdirSync(sitePackages).filter((d) => d.endsWith('.dist-info'))) {
    const wheel = path.join(sitePackages, dir, 'WHEEL');
    if (!fs.existsSync(wheel)) continue;
    const majors = [...fs.readFileSync(wheel, 'utf8').matchAll(/^Tag: .*macosx_(\d+)_/gm)].map(
      (m) => Number(m[1]),
    );
    if (!majors.length || Math.min(...majors) <= max) continue;
    const metadata = fs.readFileSync(path.join(sitePackages, dir, 'METADATA'), 'utf8');
    const field = (name) => metadata.match(new RegExp(`^${name}: (.+)$`, 'm'))[1].trim();
    found.push(`${field('Name')}==${field('Version')}`);
  }
  return found;
}

export function useOlderWheels(python, sitePackages, max = MAX_MACOS_MAJOR) {
  const packages = tooNew(sitePackages, max);
  if (!packages.length) return packages;
  execFileSync(
    python,
    ['-m', 'pip', 'install', '--no-cache-dir', '--upgrade', '--no-deps', '--only-binary=:all:',
      '--platform', `macosx_${max}_0_arm64`, '--target', sitePackages, ...packages],
    { stdio: 'inherit' },
  );
  const left = tooNew(sitePackages, max);
  if (left.length) throw new Error(`Still built for macOS newer than ${max}: ${left.join(', ')}`);
  return packages;
}
