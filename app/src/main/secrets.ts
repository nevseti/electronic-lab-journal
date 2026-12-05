// Секреты (ключ модели, пароль WebDAV) — в AgentRAG-data/secrets.json,
// зашифрованными средствами Windows (safeStorage = DPAPI).
//
// DPAPI привязан к пользователю Windows: скопируйте папку данных на другой
// компьютер — расшифровать ключ там не выйдет, и приложение попросит его
// заново (всё остальное — заметки, чаты, индекс — переезжает целиком). Это
// цена portable: хранить ключ открытым текстом на флешке нельзя.
//
// Ключ живёт только здесь и в окружении процесса бэкенда: в settings.json,
// логах и окне его нет (окно видит его лишь пока пользователь вводит).

import { safeStorage } from "electron";
import fs from "node:fs";
import path from "node:path";

import { log } from "./log";

type SecretName = "llmApiKey" | "webdavPassword";

export class Secrets {
  private readonly file: string;

  constructor(dataDir: string) {
    this.file = path.join(dataDir, "secrets.json");
  }

  get(name: SecretName): string | undefined {
    const stored = this.read()[name];
    if (!stored) return undefined;
    try {
      return safeStorage.decryptString(Buffer.from(stored, "base64"));
    } catch (err) {
      // Папку данных перенесли на другой ПК или под другого пользователя
      log("WARN", "secrets", `${name} не расшифровывается (${String(err)}) — попрошу ввести заново`);
      return undefined;
    }
  }

  set(name: SecretName, value: string): void {
    if (!safeStorage.isEncryptionAvailable()) {
      throw new Error("шифрование Windows недоступно — ключ не сохранён");
    }
    const all = this.read();
    all[name] = safeStorage.encryptString(value).toString("base64");
    // Сначала во временный файл, потом переименование: оборвись запись —
    // старый файл цел, а не пуст.
    const tmp = `${this.file}.tmp`;
    fs.mkdirSync(path.dirname(this.file), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify(all, null, 2));
    fs.renameSync(tmp, this.file);
    log("INFO", "secrets", `${name} сохранён (зашифрован)`);
  }

  private read(): Partial<Record<SecretName, string>> {
    try {
      return JSON.parse(fs.readFileSync(this.file, "utf-8")) as Partial<Record<SecretName, string>>;
    } catch {
      return {};
    }
  }
}
