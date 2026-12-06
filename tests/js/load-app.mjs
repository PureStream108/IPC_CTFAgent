import fs from 'node:fs';
import path from 'node:path';

// Evaluate the page's own classic scripts in document order, without initializing Alpine.
export function loadApp(root) {
  const dir = path.join(root, 'frontend');
  const page = fs.readFileSync(path.join(dir, 'index.html'), 'utf8');
  const sources = [...page.matchAll(/<script src="\/static\/([^"<>]+)"/g)]
    .map(match => match[1])
    .filter(name => !name.startsWith('vendor/') && name !== 'js/theme.js')
    .map(name => fs.readFileSync(path.join(dir, name), 'utf8'));
  return new Function(sources.join('\n') + '\nreturn ipcApp();')();
}
