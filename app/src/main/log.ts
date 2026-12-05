// Лог main-процесса: .agent/log/electron.log в папке данных (рядом с логом
// бэкенда). Туда же идут строки stderr бэкенда — упади он на старте в exe
// у пользователя, причина будет в файле, а не в невидимой консоли.

import fs from "node:fs";
import path from "node:path";

let stream: fs.WriteStream | undefined;

export function openLog(logDir: string): void {
  fs.mkdirSync(logDir, { recursive: true });
  stream = fs.createWriteStream(path.join(logDir, "electron.log"), { flags: "a" });
}

export function log(level: "INFO" | "WARN" | "ERROR", source: string, message: string): void {
  const line = `${new Date().toISOString()} ${level} ${source}: ${message}`;
  stream?.write(line + "\n");
  if (level === "ERROR") console.error(line);
  else console.log(line);
}

export function closeLog(): Promise<void> {
  return new Promise((resolve) => {
    if (!stream) return resolve();
    stream.end(resolve);
  });
}
