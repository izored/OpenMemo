import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { tooNew } from './older-mac-wheels.mjs';

function site(packages) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'openmemo-wheels-'));
  for (const [name, version, ...tags] of packages) {
    const dir = path.join(root, `${name}-${version}.dist-info`);
    fs.mkdirSync(dir);
    fs.writeFileSync(path.join(dir, 'METADATA'), `Metadata-Version: 2.1\nName: ${name}\nVersion: ${version}\n`);
    fs.writeFileSync(path.join(dir, 'WHEEL'), tags.map((t) => `Tag: ${t}\n`).join(''));
  }
  return root;
}

test('only a wheel no macOS 14 machine can load is reported', () => {
  const root = site([
    ['orjson', '3.13.0', 'cp312-cp312-macosx_15_0_arm64'],
    ['pillow', '13.0.0', 'cp312-cp312-macosx_11_0_arm64'],
    ['av', '19.1.0', 'cp312-abi3-macosx_14_0_arm64'],
    ['fastapi', '0.168.1', 'py3-none-any'],
    ['multi', '1.0', 'cp312-cp312-macosx_11_0_arm64', 'cp312-cp312-macosx_15_0_arm64'],
  ]);
  assert.deepEqual(tooNew(root), ['orjson==3.13.0']);
  assert.deepEqual(tooNew(root, 15), []);
});
