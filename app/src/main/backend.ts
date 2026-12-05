// Python-бэкенд глазами main: запуск, рукопожатие, перезапуск, остановка.
// Протокол описан в backend/src/agent_rag/desktop/launch.py.

import { spawn, type ChildProcess } from "node:child_process";
import { randomBytes } from "node:crypto";
import { EventEmitter } from "node:events";
import readline from "node:readline";

import type { BackendStatus } from "../shared/types";
import { log } from "./log";
import type { AppPaths } from "./paths";

const READY_PREFIX = "AGENT_BACKEND_READY ";
// Первый запуск с флешки: распаковка, импорт Chroma, создание индекса.
const STARTUP_TIMEOUT_MS = 180_000;
const STOP_TIMEOUT_MS = 10_000;
// Упал — перезапускаем, но не больше 3 раз за минуту: если он падает сразу
// после старта, бесконечный цикл перезапусков только спрячет ошибку.
const MAX_RESTARTS = 3;
const RESTART_WINDOW_MS = 60_000;
const STDERR_TAIL = 20;

export interface BackendEvents {
  change: [];
}

export class Backend extends EventEmitter<BackendEvents> {
  readonly token = randomBytes(32).toString("base64url"); // 43 символа
  status: BackendStatus = "stopped";
  unpackPercent?: number;
  url?: string;
  error?: string;
  readyAtS?: number;

  private child?: ChildProcess;
  private stopping = false;
  private restarts: number[] = [];
  private stderrTail: string[] = [];
  private startupTimer?: NodeJS.Timeout;

  constructor(
    private readonly paths: AppPaths,
    private readonly allowedOrigins: string[],
    /** секреты для окружения бэкенда — читаются заново при каждом запуске */
    private readonly secretEnv: () => Record<string, string | undefined>,
  ) {
    super();
  }

  start(): void {
    this.stopping = false;
    this.setStatus(this.status === "restarting" ? "restarting" : "starting");
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      // Свои переменные Python у пользователя не должны ломать встроенный:
      // PYTHONHOME увёл бы его в чужую стандартную библиотеку, а пакеты из
      // пользовательского site-packages подмешались бы к нашим.
      PYTHONHOME: undefined,
      // Байткод (.pyc) среда пишет один раз и дальше берёт готовый; с чужим
      // PYTHONDONTWRITEBYTECODE=1 docling грузился 17 с вместо 5 — каждый раз (30.09).
      PYTHONDONTWRITEBYTECODE: undefined,
      PYTHONPATH: this.paths.backendSrc,
      PYTHONNOUSERSITE: "1",
      // Не искать модули в рабочей папке (папка данных): с флешки каждый import
      // сначала опрашивал её — загрузка docling 17 с против 5 с (замер 30.09).
      // Заодно из папки данных нельзя подсунуть свой модуль. Наследуют и воркеры.
      PYTHONSAFEPATH: "1",
      PYTHONUTF8: "1",
      // Модели docling — в сборке; в интернет за ними не ходим.
      HF_HUB_OFFLINE: "1",
      HF_HUB_DISABLE_TELEMETRY: "1",
      PATH: `${this.paths.gitCmdDir};${process.env.PATH ?? ""}`,
      AGENT_DATA_DIR: this.paths.dataDir,
      AGENT_RUNTIME_DIR: this.paths.runtimeDir,
      AGENT_JOURNAL_REPORT_JAR: this.paths.journalReportJar,
      AGENT_DESKTOP_TOKEN: this.token,
      AGENT_ALLOWED_ORIGINS: this.allowedOrigins.join(","),
      AGENT_PARENT_PID: String(process.pid),
      // Ключ — только в окружении процесса: на диск открытым текстом не попадает
      ...this.secretEnv(),
    };
    log("INFO", "backend", `запуск: ${this.paths.pythonExe} -m agent_rag desktop`);
    const child = spawn(this.paths.pythonExe, ["-m", "agent_rag", "desktop"], {
      env,
      cwd: this.paths.dataDir,
      windowsHide: true,
      // stdin бэкенду не нужен; за смертью Electron он следит по PID
      stdio: ["ignore", "pipe", "pipe"],
    });
    this.child = child;
    this.stderrTail = [];

    readline.createInterface({ input: child.stdout! }).on("line", (line) => {
      if (line.startsWith(READY_PREFIX)) {
        const { port } = JSON.parse(line.slice(READY_PREFIX.length)) as { port: number };
        clearTimeout(this.startupTimer);
        this.url = `http://127.0.0.1:${port}`;
        this.readyAtS ??= Math.round(process.uptime() * 100) / 100;
        this.error = undefined;
        log("INFO", "backend", `готов: ${this.url}`);
        this.setStatus("ready");
      } else {
        log("INFO", "backend", line);
      }
    });
    readline.createInterface({ input: child.stderr! }).on("line", (line) => {
      this.stderrTail.push(line);
      if (this.stderrTail.length > STDERR_TAIL) this.stderrTail.shift();
      log("INFO", "backend", line);
    });

    child.on("error", (err) => {
      // Не нашёлся python.exe и т. п. — событие exit в этом случае не придёт
      log("ERROR", "backend", `не запустился: ${err.message}`);
      this.fail(`не запустился: ${err.message}`);
    });
    child.on("exit", (code, signal) => this.onExit(child, code, signal));

    this.startupTimer = setTimeout(() => {
      log("ERROR", "backend", `нет готовности за ${STARTUP_TIMEOUT_MS / 1000} с — останавливаю`);
      child.kill();
    }, STARTUP_TIMEOUT_MS);
  }

  private onExit(child: ChildProcess, code: number | null, signal: NodeJS.Signals | null): void {
    if (child !== this.child) return;
    clearTimeout(this.startupTimer);
    this.url = undefined;
    if (this.stopping) {
      log("INFO", "backend", `остановлен (код ${code})`);
      this.setStatus("stopped");
      return;
    }
    const reason = `бэкенд завершился (код ${code ?? signal})`;
    log("ERROR", "backend", `${reason}; последние строки:\n${this.stderrTail.join("\n")}`);
    const now = Date.now();
    this.restarts = this.restarts.filter((t) => now - t < RESTART_WINDOW_MS);
    if (this.restarts.length >= MAX_RESTARTS) {
      this.fail(`${reason}. Перезапуски не помогли — подробности в .agent/log/electron.log`);
      return;
    }
    this.restarts.push(now);
    this.setStatus("restarting");
    setTimeout(() => this.start(), 1000);
  }

  /** Идёт развёртывание встроенной среды — бэкенд ещё не запускали. */
  markUnpacking(percent: number): void {
    if (this.status === "unpacking" && this.unpackPercent === percent) return;
    this.unpackPercent = percent;
    this.setStatus("unpacking");
  }

  fail(message: string): void {
    this.error = message;
    this.setStatus("failed");
  }

  /** Перезапуск с новыми секретами — после ввода ключа в мастере. */
  async restart(): Promise<void> {
    await this.stop();
    this.restarts = [];
    this.start();
  }

  /** Мягкая остановка через API, по таймауту — kill. */
  async stop(): Promise<void> {
    const child = this.child;
    const hasExited = () => child!.exitCode !== null || child!.signalCode !== null;
    if (!child || hasExited()) return;
    this.stopping = true;
    // Проверка hasExited() внутри — на случай, если процесс уже вышел, а
    // событие exit мы пропустили: иначе ждали бы его вечно.
    const exited = new Promise<void>((resolve) => {
      if (hasExited()) resolve();
      else child.once("exit", () => resolve());
    });
    if (this.url) {
      try {
        await fetch(`${this.url}/api/shutdown`, {
          method: "POST",
          headers: { Authorization: `Bearer ${this.token}`, "Content-Type": "application/json" },
          body: "{}",
          signal: AbortSignal.timeout(3000),
        });
      } catch (err) {
        log("WARN", "backend", `мягкая остановка не удалась: ${String(err)}`);
      }
    }
    const timeout = new Promise<"timeout">((resolve) =>
      setTimeout(() => resolve("timeout"), STOP_TIMEOUT_MS),
    );
    if ((await Promise.race([exited, timeout])) === "timeout") {
      log("WARN", "backend", "не остановился вовремя — kill");
      child.kill();
      await exited;
    }
  }

  private setStatus(status: BackendStatus): void {
    this.status = status;
    try {
      this.emit("change");
    } catch (err) {
      // Упавший подписчик не должен ломать управление процессом: исключение
      // из обработчика exit оборвало бы остальные обработчики этого события.
      log("ERROR", "backend", `обработчик смены статуса упал: ${String(err)}`);
    }
  }
}
