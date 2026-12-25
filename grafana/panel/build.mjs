// Writes dist/, which is checked in so that using the panel needs no Node.
// With --check it only says whether dist/ is up to date.
import { build } from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';

const here = import.meta.dirname;
// Grafana has these, and hands them over through its AMD loader.
const shared = ['react', '@grafana/data', '@grafana/runtime', '@grafana/ui'];
const names = shared.map((_, i) => `shared${i}`);

const { outputFiles } = await build({
  absWorkingDir: here,
  entryPoints: ['src/module.ts'],
  bundle: true,
  write: false,
  format: 'cjs',
  target: 'es2022',
  charset: 'utf8',
  external: shared,
  banner: {
    js: `define(${JSON.stringify(shared)}, function (${names.join(', ')}) {
var given = { ${shared.map((id, i) => `${JSON.stringify(id)}: ${names[i]}`).join(', ')} };
var require = function (id) { return given[id]; };
var module = { exports: {} }, exports = module.exports;`,
  },
  footer: { js: 'return module.exports;\n});' },
});

const files = {
  'module.js': outputFiles[0].text,
  'plugin.json': fs.readFileSync(path.join(here, 'src/plugin.json'), 'utf8'),
  'img/logo.svg': fs.readFileSync(path.join(here, 'src/img/logo.svg'), 'utf8'),
};
const read = (file) => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : null);
for (const [name, text] of Object.entries(files)) {
  const file = path.join(here, 'dist', name);
  if (!process.argv.includes('--check')) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
  } else if (read(file) !== text) {
    console.error(`dist/${name} is out of date: run npm run build`);
    process.exitCode = 1;
  }
}
