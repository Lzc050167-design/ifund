// Vite's optional Windows network-drive probe requires pipe creation, which is
// unavailable in some managed desktops. This local-drive app uses fs.realpath.
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';

if (process.platform === 'win32') {
  const originalExec = childProcess.exec;
  childProcess.exec = function (command, ...args) {
    if (command === 'net use') {
      const callback = args.at(-1);
      queueMicrotask(() => callback(new Error('Network drive discovery disabled for local build'), '', ''));
      return undefined;
    }
    return originalExec.call(this, command, ...args);
  };
  syncBuiltinESMExports();
}
await import('vite/dist/node/cli.js').catch(async (error) => {
  if (error.code !== 'ERR_PACKAGE_PATH_NOT_EXPORTED') throw error;
  const { fileURLToPath } = await import('node:url');
  const { dirname, resolve } = await import('node:path');
  const { pathToFileURL } = await import('node:url');
  await import(pathToFileURL(resolve(dirname(fileURLToPath(import.meta.resolve('vite'))), 'cli.js')).href);
});
