// Общие типы main ↔ preload ↔ окно. Только типы: preload в песочнице не
// может импортировать наши модули во время выполнения.

export type BackendStatus = "unpacking" | "starting" | "ready" | "restarting" | "failed" | "stopped";

export interface StartupTimings {
  /** сколько заняло развёртывание runtime.7z (только первый запуск или новая версия exe) */
  unpackS?: number;
  /** секунд с запуска процесса Electron до готовности main (app.whenReady) */
  appReadyS?: number;
  /** … до показа окна */
  windowShownS?: number;
  /** … до строки готовности бэкенда */
  backendReadyS?: number;
}

export interface BackendState {
  status: BackendStatus;
  /** 0–100, пока status = unpacking */
  unpackPercent?: number;
  /** http://127.0.0.1:<порт>, когда status = ready */
  url?: string;
  /** токен запуска для заголовка Authorization */
  token?: string;
  error?: string;
  mode: "portable" | "dev" | "unpacked";
  dataDir: string;
  /** где развёрнута встроенная среда */
  runtimeDir: string;
  /** среда на диске компьютера, а не рядом с exe (exe запущен с флешки или сетевого диска) */
  runtimeLocal: boolean;
  /** откуда ключ модели: сохранён мастером (зашифрован), из окружения (разработка) или нет */
  keySource: "saved" | "env" | "none";
  timings: StartupTimings;
}

export interface AgentBridge {
  getBackend(): Promise<BackendState>;
  onBackendChange(listener: (state: BackendState) => void): () => void;
  /** сохранить ключ модели (зашифрованно) и перезапустить бэкенд с ним */
  saveApiKey(key: string): Promise<void>;
  /** перезапустить бэкенд — применить сохранённые настройки (settings.json) */
  restartBackend(): Promise<void>;
  /** сохранить пароль WebDAV (зашифрованно); применяется перезапуском бэкенда */
  saveWebdavPassword(password: string): Promise<void>;
}
