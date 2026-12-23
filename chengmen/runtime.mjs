import { readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';

// Both Node hosts run a long-lived Python worker. Track every bundled section,
// including edits that restore an older timestamp during rollback.
export function runtimeFiles(root) {
  const pkg = join(root, 'chengmen');
  const ui = join(pkg, 'ui');
  const paths = [join(pkg, 'frontend.py'), join(pkg, 'tools.py')];
  try {
    for (const name of readdirSync(ui).sort()) {
      if (/\.(html|css|js|json)$/.test(name)) paths.push(join(ui, name));
    }
  } catch {
    // A legacy bundle or an update in progress may lack the UI directory.
  }
  return paths;
}

export function fingerprint(paths) {
  return paths.map(path => {
    try {
      const { mtimeMs, size } = statSync(path);
      return path + ':' + mtimeMs + ':' + size;
    } catch {
      return path + ':missing';
    }
  }).join('|');
}
