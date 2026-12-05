// Уборка за portable-exe в %TEMP% (этап 6).
//
// Распаковщик electron-builder (шаблон portable.nsi) при каждом запуске кладёт
// в %TEMP%:
//   ns*.tmp\app-64.7z и ns*.tmp\7z-out\ — архив приложения и его распаковку;
//   <имя сборки>\                      — копию, из которой приложение и работает.
// ns*.tmp живёт до выхода, а при аварийном завершении (сняли задачу, выключили
// компьютер) остаётся навсегда (29.09 так набралось 4,3 ГБ). Копия прошлой
// версии exe тоже остаётся, если версия сменилась.
//
// Поэтому при запуске main убирает:
//   - app-64.7z и 7z-out из ВСЕХ ns*.tmp с нашим приложением, в том числе у
//     текущего распаковщика: они уже скопированы, до выхода не нужны (~0,75 ГБ);
//   - папки упавших распаковщиков и копии других сборок целиком (что занято
//     работающей программой, Windows удалить не даст — это пропускаем).
// Своё узнаём по содержимому (AgentRAG.exe + resources/app.asar +
// resources/runtime.stamp) или по своей метке в ns*.tmp — чужие не трогаем.
//
// original-fs, а не fs: fs в Electron считает файлы .asar папками, и app.asar
// не удалялся (замер 29.09).

import fs from "original-fs";
import os from "node:os";
import path from "node:path";

import { log } from "./log";

const MARKER = "agentrag-cleaned";

function isOurApp(dir: string): boolean {
  return ["AgentRAG.exe", path.join("resources", "app.asar"), path.join("resources", "runtime.stamp")].every((f) =>
    fs.existsSync(path.join(dir, f)),
  );
}

async function sizeOf(target: string): Promise<number> {
  const st = await fs.promises.lstat(target).catch(() => undefined);
  if (!st) return 0;
  if (!st.isDirectory()) return st.size;
  let total = 0;
  for (const entry of await fs.promises.readdir(target).catch(() => [] as string[])) {
    total += await sizeOf(path.join(target, entry));
  }
  return total;
}

/** Удалить; занято — не беда (работающая программа). Вернуть освобождённые байты. */
async function remove(target: string): Promise<number> {
  const size = await sizeOf(target);
  await fs.promises.rm(target, { recursive: true, force: true, maxRetries: 2 }).catch(() => undefined);
  return size - (await sizeOf(target));
}

/**
 * Папка распаковщика: сначала метка (чтобы узнать её и после уборки), потом всё,
 * кроме метки; папка целиком — только когда внутри ничего не осталось (DLL
 * работающего распаковщика заняты — тогда папку уберёт следующий запуск).
 */
async function cleanLauncherDir(dir: string): Promise<number> {
  await fs.promises.writeFile(path.join(dir, MARKER), "");
  let freed = 0;
  for (const name of await fs.promises.readdir(dir)) {
    if (name !== MARKER) freed += await remove(path.join(dir, name));
  }
  const left = (await fs.promises.readdir(dir)).filter((name) => name !== MARKER);
  if (left.length === 0) await fs.promises.rm(dir, { recursive: true, force: true }).catch(() => undefined);
  return freed;
}

export async function cleanPortableLeftovers(ownDir: string): Promise<void> {
  const tmp = os.tmpdir();
  let freed = 0;
  let entries: fs.Dirent[];
  try {
    entries = await fs.promises.readdir(tmp, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    if (!entry.isDirectory()) continue;
    const dir = path.join(tmp, entry.name);
    try {
      if (/^ns[a-z0-9]{1,8}\.tmp$/i.test(entry.name)) {
        if (isOurApp(path.join(dir, "7z-out")) || fs.existsSync(path.join(dir, MARKER))) freed += await cleanLauncherDir(dir);
      } else if (path.resolve(dir) !== path.resolve(ownDir) && isOurApp(dir)) {
        freed += await remove(dir); // копия другой сборки
      }
    } catch (err) {
      log("WARN", "tempclean", `${dir}: ${String(err)}`);
    }
  }
  if (freed > 0) log("INFO", "tempclean", `освобождено в %TEMP%: ${(freed / 1024 / 1024).toFixed(0)} МБ`);
}
