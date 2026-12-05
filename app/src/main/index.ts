// main-процесс Electron: пути, окно, протокол app://, бэкенд, выход.

import { app, BrowserWindow, ipcMain, Menu, net, protocol, session, shell } from "electron";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

import type { BackendState, StartupTimings } from "../shared/types";
import { Backend } from "./backend";
import { closeLog, log, openLog } from "./log";
import { redirectElectronPaths, resolvePaths } from "./paths";
import { removeLeftoversNearExe, runtimeIsCurrent, unpackRuntime } from "./runtime";
import { Secrets } from "./secrets";
import { cleanPortableLeftovers } from "./tempclean";

const round = (s: number) => Math.round(s * 100) / 100;

const paths = resolvePaths();
redirectElectronPaths(paths); // до app.ready — иначе Electron успеет создать %APPDATA%\AgentRAG
openLog(paths.logDir);
log("INFO", "main", `старт, режим ${paths.mode}, данные: ${paths.dataDir}`);

// Окно грузится по своему протоколу app://renderer, а не file://: у file://
// нет нормального origin (для CORS бэкенда это «null» — его прислала бы любая
// локальная страница), и с него можно читать любые файлы диска.
const RENDERER_ORIGIN = "app://renderer";
const DEV_URL = process.env.VITE_DEV_SERVER_URL;
protocol.registerSchemesAsPrivileged([
  { scheme: "app", privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);

// Окно может ходить только в свой бэкенд на 127.0.0.1; скриптов со стороны нет.
const CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src http://127.0.0.1:*",
  "object-src 'none'",
  "base-uri 'none'",
  "frame-ancestors 'none'",
].join("; ");

const timings: StartupTimings = {};
const origins = DEV_URL ? [RENDERER_ORIGIN, new URL(DEV_URL).origin] : [RENDERER_ORIGIN];
const secrets = new Secrets(paths.dataDir);
// Сохранённый ключ главнее. Переменная окружения LLM_API_KEY — запасной путь
// для разработки и автопроверок (как .env в agent-rag): так ключ не приходится
// вводить в окно руками.
// Пароль WebDAV — так же: сохранённый окном, запасной — WEBDAV_PASSWORD (проверки на локальном сервере).
const backend = new Backend(paths, origins, () => ({
  LLM_API_KEY: secrets.get("llmApiKey") ?? process.env.LLM_API_KEY,
  WEBDAV_PASSWORD: secrets.get("webdavPassword") ?? process.env.WEBDAV_PASSWORD,
}));
let win: BrowserWindow | undefined;
let quitting = false;
const unpackAbort = new AbortController();

function backendState(): BackendState {
  return {
    status: backend.status,
    unpackPercent: backend.unpackPercent,
    url: backend.url,
    token: backend.token,
    error: backend.error,
    mode: paths.mode,
    dataDir: paths.dataDir,
    runtimeDir: paths.runtimeDir,
    runtimeLocal: paths.runtimeLocal,
    keySource: secrets.get("llmApiKey") ? "saved" : process.env.LLM_API_KEY ? "env" : "none",
    timings: { ...timings, backendReadyS: backend.readyAtS },
  };
}

/**
 * Замер запуска — в .agent/log/startup.json и electron.log. Распаковка самого
 * portable-exe идёт до старта нашего процесса и изнутри не видна — её меряет
 * снаружи app/scripts/smoke.mjs (время до появления окна).
 */
let startupWritten = false;

function maybeWriteStartupRecord(): void {
  if (startupWritten || backend.status !== "ready" || timings.windowShownS === undefined) return;
  startupWritten = true;
  const record = { mode: paths.mode, at: new Date().toISOString(), ...backendState().timings };
  fs.writeFileSync(path.join(paths.logDir, "startup.json"), JSON.stringify(record, null, 2));
  log("INFO", "main", `запуск: ${JSON.stringify(record)}`);
}

function registerAppProtocol(): void {
  const root = path.resolve(paths.rendererDir);
  protocol.handle("app", async (request) => {
    const url = new URL(request.url);
    if (url.host !== "renderer") return new Response("not found", { status: 404 });
    const rel = decodeURIComponent(url.pathname === "/" ? "/index.html" : url.pathname);
    const file = path.resolve(root, "." + rel);
    // ../ в адресе не выпускает за папку окна
    if (!file.startsWith(root + path.sep)) return new Response("forbidden", { status: 403 });
    const res = await net.fetch(pathToFileURL(file).toString());
    const headers = new Headers(res.headers);
    headers.set("Content-Security-Policy", CSP);
    return new Response(res.body, { status: res.status, headers });
  });
}

function createWindow(): void {
  win = new BrowserWindow({
    width: 1100,
    height: 760,
    minWidth: 420,
    minHeight: 480,
    show: false,
    title: "AgentRAG",
    // В exe значок окна берётся из самого exe (electron-builder, win.icon); в разработке — из assets
    icon: app.isPackaged ? undefined : path.join(__dirname, "..", "..", "assets", "icon.png"),
    backgroundColor: "#f7f7f5",
    webPreferences: {
      preload: path.join(__dirname, "..", "preload", "index.js"),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
    },
  });
  win.once("ready-to-show", () => {
    win?.show();
    timings.windowShownS = round(process.uptime());
    maybeWriteStartupRecord();
  });
  // Ссылки из ответов — в системный браузер и только https; само окно
  // никуда не уходит со своей страницы.
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("https://")) void shell.openExternal(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event) => event.preventDefault());
  // Ошибки окна — в electron.log: у пользователя DevTools нет
  win.webContents.on("console-message", ({ level, message, sourceId, lineNumber }) => {
    if (level === "warning" || level === "error") {
      log(level === "error" ? "ERROR" : "WARN", "window", `${message} (${sourceId}:${lineNumber})`);
    }
  });
  win.webContents.on("render-process-gone", (_event, details) => {
    log("ERROR", "window", `процесс окна завершился: ${details.reason}`);
  });
  void win.loadURL(DEV_URL ?? `${RENDERER_ORIGIN}/index.html`);
}

async function startBackend(): Promise<void> {
  if (!runtimeIsCurrent(paths)) {
    const started = process.uptime();
    backend.markUnpacking(0);
    try {
      await unpackRuntime(paths, (percent) => backend.markUnpacking(percent), unpackAbort.signal);
    } catch (err) {
      if (quitting) return;
      log("ERROR", "runtime", `не развернулся: ${String(err)}`);
      backend.fail(`Не удалось развернуть встроенную среду: ${(err as Error).message}`);
      return;
    }
    timings.unpackS = round(process.uptime() - started);
  }
  // Уборка флешки — только когда среда уже на месте: иначе спорит с копированием за флешку
  if (paths.runtimeLocal) removeLeftoversNearExe(paths);
  if (!quitting) backend.start();
}

// Разрешения окну: только микрофон (голосовой ввод, этап 7) и только нашей странице.
// По умолчанию Electron молча разрешает всё — камеру, экран, уведомления; нам это не нужно.
function restrictPermissions(): void {
  session.defaultSession.setPermissionRequestHandler((_wc, permission, callback, details) => {
    const types = "mediaTypes" in details ? (details.mediaTypes ?? []) : [];
    const audioOnly = permission === "media" && types.length > 0 && types.every((t) => t === "audio");
    const allowed = audioOnly && isOurWindow(details.requestingUrl);
    if (!allowed) log("WARN", "main", `отказано в разрешении: ${permission} ${types.join(",")} для ${details.requestingUrl}`);
    callback(allowed);
  });
  session.defaultSession.setPermissionCheckHandler(
    (_wc, permission, origin, details) =>
      permission === "media" && details.mediaType !== "video" && isOurWindow(origin),
  );
}

function isOurWindow(frameUrl: string | undefined): boolean {
  if (!frameUrl) return false;
  // Не URL.origin: для app:// Node считает схему нестандартной и отдаёт
  // origin "null" — так первый запрос окна отклонялся как «чужое окно».
  const url = new URL(frameUrl);
  return origins.includes(`${url.protocol}//${url.host}`);
}

if (!app.requestSingleInstanceLock()) {
  // Второй экземпляр на тех же данных запустил бы второй бэкенд, а встроенная
  // ChromaDB не рассчитана на запись из двух процессов.
  log("WARN", "main", "уже запущен другой экземпляр — выхожу");
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win?.isMinimized()) win.restore();
    win?.focus();
  });

  void app.whenReady().then(() => {
    timings.appReadyS = round(process.uptime());
    if (app.isPackaged) Menu.setApplicationMenu(null);
    registerAppProtocol();
    restrictPermissions();

    ipcMain.handle("backend:get", (event) => {
      if (!isOurWindow(event.senderFrame?.url)) throw new Error("чужое окно");
      return backendState();
    });
    // Мастер первого запуска: окно уже проверило ключ через бэкенд
    // (/api/setup/check-key); main его шифрует, сохраняет и перезапускает
    // бэкенд — ключ попадает к нему только через окружение процесса.
    ipcMain.handle("setup:save-key", async (event, key: unknown) => {
      if (!isOurWindow(event.senderFrame?.url)) throw new Error("чужое окно");
      if (typeof key !== "string" || !key.trim() || key.length > 1000) throw new Error("пустой или странный ключ");
      secrets.set("llmApiKey", key.trim());
      await backend.restart();
    });
    // Страница «Модель» сохранила settings.json через бэкенд — применяем перезапуском
    // Страница «Облако»: окно проверило подключение через бэкенд, main шифрует пароль.
    // Бэкенд получит его при перезапуске, который окно просит сразу после сохранения настроек.
    ipcMain.handle("sync:save-password", (event, password: unknown) => {
      if (!isOurWindow(event.senderFrame?.url)) throw new Error("чужое окно");
      if (typeof password !== "string" || !password || password.length > 1000) throw new Error("пустой или странный пароль");
      secrets.set("webdavPassword", password);
    });
    ipcMain.handle("backend:restart", async (event) => {
      if (!isOurWindow(event.senderFrame?.url)) throw new Error("чужое окно");
      await backend.restart();
    });
    backend.on("change", () => {
      // При выходе окно закрыто раньше, чем остановится бэкенд; отправка в
      // уничтоженное окно бросает исключение — и выход зависал (замер 26.09).
      if (win && !win.isDestroyed()) win.webContents.send("backend:change", backendState());
      maybeWriteStartupRecord();
    });

    // Окно — сразу: при первом запуске оно показывает ход распаковки среды
    createWindow();
    void startBackend();
    // Уборка за распаковщиком portable-exe — в фоне, запуск не ждёт (tempclean.ts)
    if (paths.mode === "portable") void cleanPortableLeftovers(path.dirname(process.execPath));
    if (paths.runtimeLocal) {
      log("INFO", "main", `exe на флешке или сетевом диске — среда на диске компьютера: ${paths.runtimeDir}`);
    }
  });

  app.on("window-all-closed", () => app.quit());

  app.on("before-quit", (event) => {
    if (quitting) return;
    event.preventDefault();
    quitting = true;
    unpackAbort.abort();
    void (async () => {
      await backend.stop();
      log("INFO", "main", "выход");
      await closeLog();
      app.exit(0);
    })();
  });
}
