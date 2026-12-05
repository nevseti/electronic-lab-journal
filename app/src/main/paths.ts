// Где что лежит — в трёх режимах запуска (Dev/ARCHITECTURE.md, «Portable»).
//
// portable  — AgentRAG.exe, собранный целью `portable` electron-builder. При
//             каждом запуске он распаковывает себя во временную папку, а путь
//             к самому exe передаёт в PORTABLE_EXECUTABLE_DIR. Данные и
//             развёрнутая среда (runtime/) — в AgentRAG-data рядом с exe.
// unpacked  — та же сборка, запущенная из распакованной папки (win-unpacked):
//             данные рядом с AgentRAG.exe.
// dev       — из исходников (npm run dev): данные в dev-data/ в корне
//             репозитория, Python и модели — build/runtime, бэкенд — backend/src.

import { app } from "electron";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const DATA_DIR_NAME = "AgentRAG-data";

export interface AppPaths {
  mode: "portable" | "dev" | "unpacked";
  dataDir: string;
  /** развёрнутая встроенная среда: python/, git/, models/ */
  runtimeDir: string;
  /** среда на диске компьютера, а не рядом с exe (exe на флешке или сетевом диске) */
  runtimeLocal: boolean;
  /**
   * Архив среды; в разработке его нет — build/runtime как есть. У portable-exe
   * архив — в хвосте самого exe (overlayExe, scripts/append-runtime.mjs); file —
   * отдельный runtime.7z в resources (сборка вида dir, если его туда положили).
   */
  runtimeArchive?: { file?: string; overlayExe?: string; stamp: string; sevenZip: string };
  backendSrc: string;
  rendererDir: string;
  logDir: string;
  pythonExe: string;
  journalReportJar: string;
  gitCmdDir: string;
}

export function resolvePaths(): AppPaths {
  const portableDir = process.env.PORTABLE_EXECUTABLE_DIR;
  let mode: AppPaths["mode"];
  let dataDir: string;
  let runtimeDir: string;
  let runtimeArchive: AppPaths["runtimeArchive"];
  let backendSrc: string;
  let runtimeLocal = false;

  if (app.isPackaged) {
    mode = portableDir ? "portable" : "unpacked";
    const exeDir = portableDir ?? path.dirname(process.execPath);
    dataDir = path.join(exeDir, DATA_DIR_NAME);
    // Среда — рядом с данными, а не во временной папке portable-exe:
    // разворачивается один раз (runtime.ts). Но с флешки или сетевого диска —
    // на диск компьютера: 18,7 тыс. мелких файлов флешка писала ~1 файл/с
    // (2–3 часа вместо 30 с, замер 30.09), и Python грузился бы с неё при
    // каждом запуске. Заметки, чаты и настройки при этом остаются рядом с exe.
    runtimeLocal = mode === "portable" && isSlowDrive(exeDir);
    runtimeDir = runtimeLocal ? localRuntimeDir() : path.join(dataDir, "runtime");
    const separate = path.join(process.resourcesPath, "runtime.7z");
    runtimeArchive = {
      file: fs.existsSync(separate) ? separate : undefined,
      overlayExe: process.env.PORTABLE_EXECUTABLE_FILE,
      stamp: path.join(process.resourcesPath, "runtime.stamp"),
      sevenZip: path.join(process.resourcesPath, "7zr.exe"),
    };
    backendSrc = path.join(process.resourcesPath, "backend", "src");
  } else {
    mode = "dev";
    const repo = path.resolve(__dirname, "..", "..", "..");
    // AGENT_DESKTOP_DATA_DIR — свежая папка для автопроверок (scripts/smoke.mjs),
    // чтобы они не трогали dev-data. В собранном exe не действует: там данные
    // всегда рядом с exe.
    dataDir = process.env.AGENT_DESKTOP_DATA_DIR ?? path.join(repo, "dev-data");
    runtimeDir = path.join(repo, "build", "runtime");
    backendSrc = path.join(repo, "backend", "src");
  }

  return {
    mode,
    dataDir,
    runtimeDir,
    runtimeLocal,
    runtimeArchive,
    backendSrc,
    rendererDir: path.join(__dirname, "..", "renderer"),
    logDir: path.join(dataDir, ".agent", "log"),
    pythonExe: path.join(runtimeDir, "python", "python.exe"),
    journalReportJar: app.isPackaged
      ? path.join(process.resourcesPath, "journal-report.jar")
      : path.resolve(runtimeDir, "..", "pack", "journal-report.jar"),
    gitCmdDir: path.join(runtimeDir, "git", "cmd"),
  };
}

/**
 * exe на флешке или сетевом диске? .NET DriveInfo отвечает одним словом
 * (Removable / Network / Fixed) на любом языке Windows — в отличие от fsutil,
 * который на русской Windows пишет по-русски. ~0,3 с, только в portable-режиме.
 * Не вышло узнать — считаем диск обычным: так было до этапа 6.
 */
function isSlowDrive(dir: string): boolean {
  const root = path.parse(path.resolve(dir)).root;
  if (root.startsWith("\\\\")) return true; // \\сервер\папка — сетевой путь
  try {
    const type = execFileSync(
      "powershell.exe",
      ["-NoProfile", "-NonInteractive", "-Command", `[IO.DriveInfo]::new('${root.replace(/'/g, "''")}').DriveType`],
      { encoding: "utf-8", timeout: 5000, windowsHide: true },
    ).trim();
    return type === "Removable" || type === "Network";
  } catch {
    return false;
  }
}

/** Среда на диске компьютера: %LOCALAPPDATA%\AgentRAG\runtime — кеш, его можно удалить, развернётся заново. */
function localRuntimeDir(): string {
  const base = process.env.LOCALAPPDATA ?? path.join(os.homedir(), "AppData", "Local");
  return path.join(base, "AgentRAG", "runtime");
}

/**
 * Все пути Electron — в папку данных, до app.ready. Иначе Electron создаст
 * %APPDATA%\AgentRAG (кеш, localStorage, логи), а portable-программа не
 * должна оставлять следов в системе.
 */
export function redirectElectronPaths(p: AppPaths): void {
  // Кеш и данные сессии Chromium — рядом со средой: с флешки при выходе он
  // сбрасывал их ~20 с (замер 30.09). В них нет ничего пользовательского.
  const electronDir = p.runtimeLocal ? path.join(path.dirname(p.runtimeDir), "electron") : path.join(p.dataDir, "electron");
  app.setPath("userData", electronDir);
  app.setPath("sessionData", electronDir);
  app.setPath("crashDumps", path.join(electronDir, "crashes"));
  app.setAppLogsPath(p.logDir);
}
