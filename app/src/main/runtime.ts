// Встроенная среда (Python + пакеты, git, модели docling) — один архив
// runtime.7z в хвосте exe. При первом запуске (или после обновления exe) main
// разворачивает его в AgentRAG-data/runtime рядом с exe; дальше — берёт готовое.
//
// Почему так: portable-exe распаковывает себя во временную папку при КАЖДОМ
// запуске. Когда внутри были 18 тыс. файлов runtime, окно появлялось через
// 132 с — каждый раз (замер 26.09, Dev/MEASUREMENTS.md). Один архив внутри
// приложения копировался за секунды, но трижды за запуск (~2,8 ГБ в %TEMP%);
// в хвосте exe его распаковщик не трогает вовсе (этап 6), а долгая
// распаковка случается один раз. Заодно байткод Python (.pyc) создаётся один
// раз и остаётся между запусками.

import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { pipeline } from "node:stream/promises";

import { log } from "./log";
import type { AppPaths } from "./paths";

const STAMP_FILE = ".stamp";

function readStamp(file: string): string | undefined {
  try {
    return fs.readFileSync(file, "utf-8").trim();
  } catch {
    return undefined;
  }
}

/** Нужно ли разворачивать: нет runtime или он от другой версии exe. */
export function runtimeIsCurrent(paths: AppPaths): boolean {
  if (!paths.runtimeArchive) return true; // из исходников — build/runtime как есть
  const wanted = readStamp(paths.runtimeArchive.stamp);
  const have = readStamp(path.join(paths.runtimeDir, STAMP_FILE));
  return wanted !== undefined && wanted === have;
}

async function renameWithRetry(from: string, to: string): Promise<void> {
  // Антивирус сразу после распаковки проверяет новые файлы и держит их
  // открытыми — переименование папки на Windows в это время даёт EPERM/EBUSY.
  for (let attempt = 1; ; attempt++) {
    try {
      await fs.promises.rename(from, to);
      return;
    } catch (err) {
      const code = (err as NodeJS.ErrnoException).code;
      if (attempt >= 20 || (code !== "EPERM" && code !== "EBUSY" && code !== "EACCES")) throw err;
      await new Promise((r) => setTimeout(r, 500));
    }
  }
}

const OVERLAY_MAGIC = Buffer.from("AGENTRAG-RUNTIME", "ascii");

/**
 * Скопировать runtime.7z из хвоста exe в отдельный файл (формат —
 * scripts/append-runtime.mjs). Разом распаковать его из exe 7-Zip не умеет:
 * в exe до него лежит ещё один 7z-архив — само приложение.
 */
async function extractOverlay(
  exe: string,
  dest: string,
  onShare: (share: number) => void,
  signal: AbortSignal,
): Promise<void> {
  const fd = await fs.promises.open(exe, "r");
  let offset: number;
  let length: number;
  try {
    const { size } = await fd.stat();
    const trailer = Buffer.alloc(32);
    await fd.read(trailer, 0, 32, size - 32);
    offset = Number(trailer.readBigUInt64LE(0));
    length = Number(trailer.readBigUInt64LE(8));
    if (!trailer.subarray(16).equals(OVERLAY_MAGIC) || offset + length + 32 !== size) {
      throw new Error(`в ${path.basename(exe)} нет встроенной среды — exe собран без scripts/append-runtime.mjs или повреждён`);
    }
  } finally {
    await fd.close();
  }
  const source = fs.createReadStream(exe, { start: offset, end: offset + length - 1 });
  let done = 0;
  source.on("data", (chunk) => {
    done += chunk.length;
    onShare(done / length);
  });
  await pipeline(source, fs.createWriteStream(dest), { signal }); // закрыли окно — копирование обрывается, выход не ждёт
}

/** Доля полосы прогресса на копирование из exe: с флешки оно идёт заметно, с SSD — секунду-две. */
const COPY_SHARE = 15;

/**
 * Среда живёт на диске компьютера (exe на флешке) — убрать с флешки то, что
 * осталось от прежних сборок: недоразвёрнутую runtime.unpacking (с флешки она
 * писалась часами — её могли прервать) и скопированный архив. Готовую runtime/
 * не трогаем — её удалит сам пользователь.
 *
 * Отдельным процессом Windows (rd), а не fs.rm: тысячи медленных удалений на
 * флешке заняли весь пул потоков Node, и копирование среды из exe стояло на
 * 0 байт (замер 30.09). Процесс отвязан — доработает и после выхода. Вызывать
 * после развёртывания среды, чтобы не спорить с ним за флешку.
 */
export function removeLeftoversNearExe(paths: AppPaths): void {
  for (const name of ["runtime.unpacking", "runtime.7z"]) {
    const target = path.join(paths.dataDir, name);
    if (!fs.existsSync(target)) continue;
    const command = name.endsWith(".7z") ? `del /f /q "${target}"` : `rd /s /q "${target}"`;
    const child = spawn("cmd.exe", ["/d", "/s", "/c", `"${command}"`], {
      detached: true,
      windowsHide: true,
      windowsVerbatimArguments: true,
      stdio: "ignore",
    });
    child.on("error", (err) => log("WARN", "runtime", `не удалось убрать ${target}: ${String(err)}`));
    child.unref();
    log("INFO", "runtime", `убираю остаток рядом с exe (в фоне): ${target}`);
  }
}

/**
 * Развернуть runtime.7z в paths.runtimeDir. Сначала во временную папку рядом,
 * потом переименование: оборвись распаковка на середине (закрыли окно, кончилось
 * место) — старый runtime цел или его нет вовсе, но не бывает «наполовину».
 */
export async function unpackRuntime(
  paths: AppPaths,
  onProgress: (percent: number) => void,
  signal: AbortSignal,
): Promise<void> {
  const archive = paths.runtimeArchive!;
  const stamp = readStamp(archive.stamp);
  if (!stamp) throw new Error(`нет метки версии ${archive.stamp}`);
  const tmp = `${paths.runtimeDir}.unpacking`;
  await fs.promises.mkdir(path.dirname(paths.runtimeDir), { recursive: true }); // %LOCALAPPDATA%\AgentRAG — может ещё не быть
  await fs.promises.rm(tmp, { recursive: true, force: true });
  const started = Date.now();
  let file = archive.file;
  const copied = `${paths.runtimeDir}.7z`;
  if (!file) {
    if (!archive.overlayExe) throw new Error("не найден архив встроенной среды");
    log("INFO", "runtime", `копирую среду из хвоста ${archive.overlayExe}`);
    await extractOverlay(archive.overlayExe, copied, (share) => onProgress(Math.floor(share * COPY_SHARE)), signal);
    file = copied;
  }
  const base = file === copied ? COPY_SHARE : 0;
  const report = (percent: number) => onProgress(base + Math.floor((percent * (100 - base)) / 100));
  log("INFO", "runtime", `разворачиваю ${file} → ${paths.runtimeDir}`);

  await new Promise<void>((resolve, reject) => {
    // -bsp1 — проценты в stdout, -bso0 — без списка файлов
    const proc = spawn(archive.sevenZip, ["x", file, `-o${tmp}`, "-y", "-bsp1", "-bso0"], {
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
      signal, // окно закрыли посреди распаковки — 7-Zip останавливается
    });
    const errors: string[] = [];
    // 7-Zip перерисовывает строку прогресса через \r или \b, а не \n
    proc.stdout.on("data", (chunk: Buffer) => {
      const matches = chunk.toString("latin1").match(/(\d{1,3})%/g);
      if (matches) report(Number.parseInt(matches[matches.length - 1], 10));
    });
    readline.createInterface({ input: proc.stderr }).on("line", (line) => errors.push(line));
    proc.on("error", reject);
    proc.on("exit", (code) => {
      if (code === 0) resolve();
      else reject(new Error(`7-Zip: код ${code}. ${errors.join(" ").trim() || "Возможно, не хватает места на диске."}`));
    });
  });

  await fs.promises.rm(copied, { force: true });
  fs.writeFileSync(path.join(tmp, STAMP_FILE), stamp);
  await fs.promises.rm(paths.runtimeDir, { recursive: true, force: true });
  await renameWithRetry(tmp, paths.runtimeDir);
  log("INFO", "runtime", `развёрнут за ${((Date.now() - started) / 1000).toFixed(1)} с, метка ${stamp}`);
}
