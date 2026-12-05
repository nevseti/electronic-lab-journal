// npm run dev: собрать main/preload, поднять dev-сервер Vite для окна и
// запустить Electron, который грузит окно с него (горячая перезагрузка окна).
// После правки main/preload — перезапустить команду.

import { spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

import electronPath from "electron";
import { createServer } from "vite";

const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
process.chdir(appDir);

const tsc = spawnSync(process.execPath, ["node_modules/typescript/bin/tsc", "-p", "tsconfig.main.json"], {
  stdio: "inherit",
});
if (tsc.status !== 0) process.exit(tsc.status ?? 1);

const server = await createServer({ configFile: path.join(appDir, "vite.config.mts") });
await server.listen();
const url = server.resolvedUrls.local[0];
console.log(`окно: ${url}`);

const electron = spawn(electronPath, ["."], {
  stdio: "inherit",
  env: { ...process.env, VITE_DEV_SERVER_URL: url },
});
electron.on("exit", async (code) => {
  await server.close();
  process.exit(code ?? 0);
});
