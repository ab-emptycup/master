import { build, context } from 'esbuild';
import { cpSync, mkdirSync } from 'fs';
import { dirname } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = dirname(__dirname);
const watch = process.argv.includes('--watch');

const common = {
  bundle: true,
  format: 'esm',
  target: 'chrome116',
  sourcemap: true,
};

const entries = [
  {
    ...common,
    entryPoints: [`${root}/src/background/service-worker.ts`],
    outdir: `${root}/dist/background`,
    // Service worker needs iife to avoid top-level await issues
    format: 'iife',
  },
  {
    ...common,
    entryPoints: [`${root}/src/content/inspector.ts`],
    outdir: `${root}/dist/content`,
    // Content scripts need iife
    format: 'iife',
  },
  {
    ...common,
    entryPoints: [`${root}/src/sidepanel/main.ts`],
    outdir: `${root}/dist/sidepanel`,
  },
];

// Copy static files
function copyStatic() {
  mkdirSync(`${root}/dist/sidepanel`, { recursive: true });
  mkdirSync(`${root}/dist/assets`, { recursive: true });

  cpSync(`${root}/src/manifest.json`, `${root}/dist/manifest.json`);
  cpSync(`${root}/src/sidepanel/index.html`, `${root}/dist/sidepanel/index.html`);
  cpSync(`${root}/src/sidepanel/index.css`, `${root}/dist/sidepanel/index.css`);
  cpSync(`${root}/src/assets`, `${root}/dist/assets`, { recursive: true });
}

async function run() {
  if (watch) {
    const contexts = await Promise.all(entries.map((e) => context(e)));
    copyStatic();
    await Promise.all(contexts.map((c) => c.watch()));
    console.log('Watching for changes...');
  } else {
    await Promise.all(entries.map((e) => build(e)));
    copyStatic();
    console.log('Build complete → dist/');
  }
}

run().catch((e) => {
  console.error(e);
  process.exit(1);
});
