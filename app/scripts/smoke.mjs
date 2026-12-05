// Сквозная проверка приложения целиком — без рук.
//
//   node scripts/smoke.mjs [путь\к\AgentRAG.exe] [--scenario status|wizard|chat]
//
//   status (по умолчанию) — окно, бэкенд, ChromaDB, docling, корректный выход.
//   wizard — первый запуск и замена ключа на локальном каталоге моделей.
//            Проверяет выбор модели при несовпадении со старой и шифрование ключа.
//   chat   — чат с настоящей моделью на копии eval/corpus: вопрос, запись,
//            «Отменить». Ключ — в переменной окружения LLM_API_KEY (в поля
//            окна его не вводим).
//   settings — страница «Модель»: значения профиля, список моделей с сервера,
//            правка температуры → сохранение → перезапуск бэкенда → значение
//            действует. Снимок страницы — в папку отчёта (путь печатается).
//            Нужен LLM_API_KEY в окружении.
//   attachments — вложения: отказ для архива, фото чека, запись с оригиналом, отмена.
//   sync   — облако: локальный WebDAV-сервер (wsgidav из backend/.venv) с
//            выдуманным логином; страница «Облако» заполняется, проверяется и
//            сохраняется; заметки уходят в облако; заметка «из Obsidian»
//            приходит сюда и находится агентом; запись агента уходит в облако.
//            Нужен LLM_API_KEY в окружении. Mail.ru не трогает.
//   voice  — голосовой ввод: вместо микрофона Chromium подаёт eval/voice/posev.wav
//            («Посев образцов три, четыре, пять и шесть на среду LB»); 🎤 → запись →
//            ■ → текст в поле, не отправлен; Esc отменяет запись. Модель — в
//            build/runtime/models/gigaam. Ключ модели не нужен (подставляется выдуманный:
//            без ключа вместо чата был бы мастер).
//   journal — локальные профили, выдача задания, исходный лист, запись и поиск. Без ключа.
//
// Без exe все сценарии работают на свежей временной папке данных
// (AGENT_DESKTOP_DATA_DIR), чтобы не трогать dev-data. Приложение запускается
// с отладочным портом Chromium; окно читается и нажимается по протоколу
// DevTools. Код выхода 0 — всё прошло.

import { spawn } from "node:child_process";
import fs from "node:fs";
import { createServer } from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import electronPath from "electron";

const PORT = 9333;
const appDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repo = path.resolve(appDir, "..");
const args = process.argv.slice(2);
const scenarioAt = args.indexOf("--scenario");
const scenario = scenarioAt >= 0 ? args[scenarioAt + 1] : "status";
// путь к exe — первый аргумент, который не флаг и не значение --scenario
const exe = args.find((a, i) => !a.startsWith("--") && !(scenarioAt >= 0 && i === scenarioAt + 1));
if (!["status", "wizard", "chat", "settings", "attachments", "sync", "voice", "journal"].includes(scenario)) throw new Error(`нет сценария ${scenario}`);
if (exe && !fs.existsSync(exe)) throw new Error(`нет файла ${exe}`);

const started = Date.now();
const elapsed = () => ((Date.now() - started) / 1000).toFixed(1);
const say = (text) => console.log(`[${elapsed()} с] ${text}`);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// --- запуск ---

const env = { ...process.env };
let dataDir;
let isolatedExe;
// Из исходников — всегда своя временная папка: в dev-data может работать
// приложение автора (npm run dev), и второй экземпляр на тех же данных сразу выходит.
if (!exe) {
  dataDir = fs.mkdtempSync(path.join(os.tmpdir(), `agentrag-smoke-${scenario}-`));
  env.AGENT_DESKTOP_DATA_DIR = dataDir;
} else if (["journal", "wizard"].includes(scenario)) {
  // Portable хранит данные рядом с exe. Изолируем даже первый запуск и распаковку.
  dataDir = fs.mkdtempSync(path.join(os.tmpdir(), `agentrag-smoke-${scenario}-`));
  isolatedExe = path.join(dataDir, path.basename(exe));
  fs.copyFileSync(exe, isolatedExe);
}
if (["wizard", "journal"].includes(scenario)) delete env.LLM_API_KEY;
if (scenario === "journal") {
  delete env.JAVA_HOME;
  const pathKey = Object.keys(env).find((key) => key.toLowerCase() === "path") ?? "Path";
  env[pathKey] = (env[pathKey] ?? "").split(path.delimiter)
    .filter((dir) => !fs.existsSync(path.join(dir.replace(/^"|"$/g, ""), "java.exe"))).join(path.delimiter);
}
if (scenario === "voice" && !env.LLM_API_KEY) env.LLM_API_KEY = "smoke-voice-not-a-real-key"; // чат вместо мастера; модель не нужна
const SPEECH = path.join(repo, "eval", "voice", "posev.wav");
if (["chat", "settings", "attachments", "sync"].includes(scenario)) {
  if (!env.LLM_API_KEY) throw new Error(`сценарий ${scenario}: нужен LLM_API_KEY в окружении`);
}
if (["chat", "attachments", "sync"].includes(scenario)) {
  if (dataDir) fs.cpSync(path.join(repo, "eval", "corpus"), path.join(dataDir, "workspace"), { recursive: true });
}

// Облако для сценария sync: папка на диске, которую раздаёт локальный WebDAV-сервер.
// Логин и пароль — выдуманные, только для этого сервера.
let dav;
let modelServer;
const testKeys = ["smoke-key-first", "smoke-key-replacement"];
const testModels = ["qwen3.8:27b", "qwen-replacement"];
if (scenario === "wizard") {
  modelServer = createServer((req, res) => {
    const i = testKeys.findIndex((key) => req.headers.authorization === `Bearer ${key}`);
    res.setHeader("Content-Type", "application/json");
    if (i < 0) {
      res.writeHead(401).end(JSON.stringify({ error: { message: "unknown key" } }));
      return;
    }
    if (req.url !== "/v1/models") {
      res.writeHead(404).end(JSON.stringify({ error: { message: "not a catalog route" } }));
      return;
    }
    res.end(JSON.stringify({ object: "list", data: [
      { id: testModels[i], object: "model", created: 0, owned_by: "smoke" },
    ] }));
  });
  await new Promise((resolve, reject) => modelServer.listen(0, "127.0.0.1", resolve).once("error", reject));
  const settingsDir = exe ? path.join(dataDir, "AgentRAG-data") : dataDir;
  fs.mkdirSync(settingsDir, { recursive: true });
  fs.writeFileSync(path.join(settingsDir, "settings.json"), JSON.stringify({
    llm: { base_url: `http://127.0.0.1:${modelServer.address().port}/v1`, chat_model: "retired-chat-model" },
  }));
}
if (scenario === "sync") {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "agentrag-cloud-"));
  const user = "smoke@example.test";
  const password = `smoke-${Math.random().toString(36).slice(2)}`;
  const python = path.join(repo, "backend", ".venv", "Scripts", "python.exe");
  const proc = spawn(python, [path.join(appDir, "scripts", "dav_server.py"), root, user, password], {
    stdio: ["ignore", "pipe", "inherit"],
  });
  const port = await new Promise((resolve, reject) => {
    proc.stdout.on("data", (chunk) => {
      const m = String(chunk).match(/DAV_READY (\d+)/);
      if (m) resolve(Number(m[1]));
    });
    proc.on("exit", (code) => reject(new Error(`WebDAV-сервер вышел с кодом ${code}`)));
  });
  dav = { root, user, password, proc, url: `http://127.0.0.1:${port}`, folder: "Заметки/AgentRAG" };
}

// Голос: Chromium вместо микрофона подаёт файл (по кругу)
const fakeMic = scenario === "voice"
  ? ["--use-fake-device-for-media-stream", `--use-file-for-fake-audio-capture=${SPEECH}`]
  : [];
const [cmd, cmdArgs] = exe
  ? [isolatedExe ?? path.resolve(exe), [`--remote-debugging-port=${PORT}`, ...fakeMic]]
  : [electronPath, [".", `--remote-debugging-port=${PORT}`, ...fakeMic]];
const launch = () => spawn(cmd, cmdArgs, { cwd: appDir, stdio: "ignore", env });
let child = launch();

async function waitFor(what, fn, timeoutS) {
  const deadline = Date.now() + timeoutS * 1000;
  for (;;) {
    try {
      const value = await fn();
      if (value) return value;
    } catch (err) {
      if (err?.fatal) throw err;
    }
    if (Date.now() > deadline) throw new Error(`не дождался: ${what} (${timeoutS} с)`);
    await sleep(500);
  }
}

async function connect() {
  const targets = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
  const page = targets.find((t) => t.type === "page");
  if (!page) return undefined;
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.onopen = resolve;
    ws.onerror = reject;
  });
  let id = 0;
  const pending = new Map();
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    pending.get(msg.id)?.(msg);
    pending.delete(msg.id);
  };
  async function send(method, params) {
    const msgId = ++id;
    const reply = new Promise((resolve) => pending.set(msgId, resolve));
    ws.send(JSON.stringify({ id: msgId, method, params }));
    return (await reply).result;
  }
  evaluateScreenshot = async (file) => {
    const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
    fs.writeFileSync(file, Buffer.from(shot.data, "base64"));
  };
  if (scenario === "journal") {
    await send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: path.join(dataDir, "downloads") });
  }
  return async function evaluate(expression) {
    const msgId = ++id;
    const reply = new Promise((resolve) => pending.set(msgId, resolve));
    ws.send(JSON.stringify({
      id: msgId, method: "Runtime.evaluate",
      params: { expression, returnByValue: true, awaitPromise: true },
    }));
    const msg = await reply;
    if (msg.result?.exceptionDetails) throw new Error(msg.result.exceptionDetails.exception?.description ?? "ошибка в окне");
    return msg.result?.result?.value;
  };
}

// --- помощники для окна ---

let evaluate;
let evaluateScreenshot;
const text = () => evaluate("document.body.innerText");
const backend = () => evaluate("window.agent.getBackend()");
// Запрос к бэкенду от имени окна — с его адресом и токеном
const apiGet = (p) => evaluate(`(async () => { const b = await window.agent.getBackend();
  const r = await fetch(b.url + ${JSON.stringify(p)}, { headers: { Authorization: "Bearer " + b.token } });
  return r.json(); })()`);
const apiPost = (p, body = {}) => evaluate(`(async () => { const b = await window.agent.getBackend();
  const r = await fetch(b.url + ${JSON.stringify(p)}, { method: "POST", body: ${JSON.stringify(JSON.stringify(body))},
    headers: { Authorization: "Bearer " + b.token, "Content-Type": "application/json" } });
  return { status: r.status, body: await r.json() }; })()`);
// Ввод в поле React: через «родной» сеттер value + событие input, как при наборе
const typeInto = (selector, value) => evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, "value").set.call(el, ${JSON.stringify(value)});
  el.dispatchEvent(new Event("input", { bubbles: true })); return true; })()`);
const click = (selector, textPart) => evaluate(`(() => { const el = [...document.querySelectorAll(${JSON.stringify(selector)})]
  .find(e => e.textContent.includes(${JSON.stringify(textPart)})); if (!el) return false; el.click(); return true; })()`);
const agentMessages = () => evaluate(`[...document.querySelectorAll(".msg.agent:not(.thinking)")].map(m => m.innerText)`);

async function readyBackend() {
  return waitFor("бэкенд «Готов»", async () => (await backend()).status === "ready", 300);
}

// --- сценарии ---

async function status() {
  await readyBackend();
  const b = await backend();
  const info = await apiGet("/api/info");
  say("бэкенд готов");
  console.log(`   режим: ${b.mode} · данные: ${b.dataDir}`);
  console.log(`   развёртывание среды: ${b.timings.unpackS ?? "не понадобилось"} · окно: ${b.timings.windowShownS} с · бэкенд: ${b.timings.backendReadyS} с`);
  console.log(`   Python ${info.python}, torch ${info.packages.torch}, модель ${info.llm.chat_model}, ключ: ${info.llm.configured ? "есть" : "нет"}`);
  const r = await apiPost("/api/diagnostics/docling");
  if (r.status !== 200) throw new Error(`docling: ${JSON.stringify(r.body)}`);
  say(`docling: ${r.body.total_s} с (загрузка ${r.body.import_s} с, разбор ${r.body.convert_s} с)`);
  if (!r.body.markdown.includes("| С реранкером, 3 файла")) throw new Error("в разборе нет таблицы из PDF");
  console.log("OK: окно, бэкенд, ChromaDB и docling работают");
}

async function wizard() {
  await readyBackend();
  await waitFor("мастер первого запуска", async () => (await text()).includes("первый запуск"), 60);
  say("мастер первого запуска на экране");
  await typeInto("#api-key", "not-a-real-key");
  await click("button", "Проверить и сохранить");
  const rejected = await waitFor("ответ проверки ключа", async () => {
    const t = await text();
    return t.includes("не подошёл") || t.includes("нет связи") ? t : undefined;
  }, 60);
  const line = rejected.split("\n").find((l) => l.includes("не подошёл") || l.includes("нет связи"));
  say(`выдуманный ключ: «${line}»`);
  if (!line.includes("не подошёл")) throw new Error("ожидался отказ сервера моделей");

  async function saveKeyWithModel(key, model) {
    await typeInto("#api-key", key);
    await click("button", "Проверить и сохранить");
    await waitFor("модель, доступная введённому ключу", () => evaluate(`[...document.querySelectorAll("#model-for-key option")].map(option => option.value).join() === ${JSON.stringify("," + model)}`), 15);
    await evaluate(`(() => {
      const select = document.querySelector("#model-for-key");
      select.value = ${JSON.stringify(model)};
      select.dispatchEvent(new Event("change", { bubbles: true }));
    })()`);
    const before = (await backend()).url;
    await click("button", "Сохранить модель и ключ");
    await waitFor("перезапуск бэкенда с ключом", async () => {
      const b = await backend();
      return b.status === "ready" && b.url !== before;
    }, 120);
    const info = await apiGet("/api/info");
    if (!info.llm.configured || !info.llm.agent_ready || info.llm.chat_model !== model) {
      throw new Error(`после сохранения: ${JSON.stringify(info.llm)}`);
    }
  }

  await saveKeyWithModel(testKeys[0], testModels[0]);
  await waitFor("чат вместо мастера", async () => (await text()).includes("Новый чат"), 30);
  say("мастер выбрал модель из каталога введённого ключа");
  await click("button", "Настройки модели");
  await waitFor("кнопка смены ключа", () => click("button", "Заменить…"), 30);
  await saveKeyWithModel(testKeys[1], testModels[1]);
  const secrets = fs.readFileSync(path.join((await backend()).dataDir, "secrets.json"), "utf-8");
  const log = fs.readFileSync(path.join((await backend()).dataDir, ".agent", "log", "app.log"), "utf-8");
  if (testKeys.some((key) => secrets.includes(key) || log.includes(key))) throw new Error("ключ сохранён открытым текстом");
  console.log("OK: неверный ключ отклонён, первый и новый ключи применены с моделями из их каталогов");
  await checkJournalQuestion();
}

async function checkJournalQuestion() {
  const fields = { title: "Учебный осмотр", reference: "DEMO-CHAT" };
  const task = await apiPost("/api/journal/tasks", { ...fields, profile: "manager" });
  if (task.status !== 200) throw new Error("не создано тестовое задание для перехода в чат");
  const entry = await apiPost("/api/journal/entries", {
    ...fields, profile: "worker", task_id: task.body.id, date: "2026-11-22", observation: "Проверено",
  });
  if (entry.status !== 200) throw new Error("не создана тестовая запись для перехода в чат");
  const old = await apiPost("/api/sessions");
  await evaluate(`window.history.replaceState(null, "", ${JSON.stringify("?chat=" + old.body.id)})`);
  await waitFor("возврат со страницы настроек", () => click("button", "К чату"), 20);
  await waitFor("открытие журнала", () => click("button", "Лабораторный журнал"), 20);
  await waitFor("вкладка заданий", () => click(".journal-nav button", "Задания"), 20);
  await evaluate(`(() => {
    const select = document.querySelector(".journal-title select");
    select.value = "manager";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await waitFor("переход из результата в чат", () => click("button", "Спросить агента о результате"), 20);
  await waitFor("подготовленный вопрос в новом чате", () => evaluate(`(() => {
    const question = document.querySelector("textarea")?.value ?? "";
    return question.includes("DEMO-CHAT") && question.includes(${JSON.stringify(entry.body.id)})
      && !new URLSearchParams(location.search).has("chat");
  })()`), 20);
  const oldChat = await apiGet(`/api/sessions/${old.body.id}`);
  if (oldChat.turns.length !== 0 || (await apiGet("/api/sessions")).length !== 1) throw new Error("вопрос был отправлен без подтверждения");
  console.log("OK: выбранная запись открывает новый чат с подготовленным вопросом");
}

async function sendAndWait(message, timeoutS = 180) {
  const count = (await agentMessages()).length;
  await typeInto("textarea", message);
  await click("button", "Отправить");
  return waitFor(`ответ на «${message}»`, async () => {
    const all = await agentMessages();
    return all.length > count ? all[all.length - 1] : undefined;
  }, timeoutS);
}

async function chat() {
  await readyBackend();
  await waitFor("чат", async () => (await text()).includes("Новый чат"), 60);
  const dir = (await backend()).dataDir;
  const masha = path.join(dir, "workspace", "люди", "маша.md");
  const before = fs.readFileSync(masha, "utf-8");

  let t0 = Date.now();
  const answer1 = await sendAndWait("где живёт мой одногруппник?");
  say(`вопрос (${((Date.now() - t0) / 1000).toFixed(1)} с): ${answer1.split("\n")[0]}`);
  if (!/Серпухов/i.test(answer1)) throw new Error(`ожидался Серпухов: ${answer1}`);

  t0 = Date.now();
  const answer2 = await sendAndWait("запомни, что у Маши день рождения 3 октября");
  say(`запись (${((Date.now() - t0) / 1000).toFixed(1)} с): ${answer2.split("\n")[0]}`);
  if (!answer2.includes("люди/маша.md")) throw new Error(`ожидалась правка люди/маша.md: ${answer2}`);
  if (!fs.readFileSync(masha, "utf-8").includes("3 октября")) throw new Error("в файле нет даты");

  await evaluate("window.confirm = () => true"); // диалог подтверждения — «Да»
  if (!(await click("button.undo", "Отменить"))) throw new Error("нет кнопки «Отменить»");
  await waitFor("«Правка отменена»", async () => (await text()).includes("Правка отменена"), 60);
  const after = fs.readFileSync(masha, "utf-8");
  if (after.includes("3 октября")) throw new Error("после отмены дата осталась в файле");
  if (after !== before) throw new Error("после отмены файл не совпал с исходным");
  say("«Отменить»: файл вернулся к исходному");

  // Перезагрузка окна: отмена и история на месте
  await evaluate("location.reload()");
  await sleep(1500);
  evaluate = await waitFor("окно после перезагрузки", connect, 30);
  await waitFor("история после перезагрузки", async () => (await text()).includes("Правка отменена"), 60);
  say("после перезагрузки окна чат и пометка отмены на месте");
  console.log("OK: вопрос, запись и отмена правки работают на настоящей модели");
}

// «Перетащить» файл в окно: настоящий File в событии drop — тот же путь, что у мыши
function dropFile(file, name) {
  const b64 = fs.readFileSync(file).toString("base64");
  return evaluate(`(() => {
    const bytes = Uint8Array.from(atob(${JSON.stringify(b64)}), c => c.charCodeAt(0));
    const dt = new DataTransfer();
    dt.items.add(new File([bytes], ${JSON.stringify(name)}));
    const main = document.querySelector("main.main");
    main.dispatchEvent(new DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: dt }));
    main.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    return true; })()`);
}

const chips = () => evaluate(`[...document.querySelectorAll(".draft")].map(d => ({
  cls: d.className, text: d.innerText.replace(/\\s+/g, " ") }))`);

async function attachments() {
  await readyBackend();
  await waitFor("чат", async () => (await text()).includes("Новый чат"), 120);
  const dir = (await backend()).dataDir;

  // Архив — понятный отказ, отправка заблокирована, пока файл не убран
  const zip = path.join(os.tmpdir(), "архив.zip");
  fs.writeFileSync(zip, Buffer.concat([Buffer.from("PK\x03\x04"), Buffer.alloc(64)]));
  await dropFile(zip, "архив.zip");
  const bad = await waitFor("отказ для архива", async () => (await chips()).find((c) => c.cls.includes("bad")), 30);
  say(`архив: «${bad.text}»`);
  if (!bad.text.includes("ZIP")) throw new Error("ждали отказ про ZIP");
  await typeInto("textarea", "проверка");
  if (!(await evaluate(`[...document.querySelectorAll("button")].find(b => b.textContent === "Отправить").disabled`)))
    throw new Error("с файлом-ошибкой отправка должна быть заблокирована");
  await evaluate(`document.querySelector(".draft-remove").click()`);

  // Фото чека: разбор моделью, запись, оригинал во «вложения/»
  const t0 = Date.now();
  await dropFile(path.join(repo, "eval", "attachments", "фото-чек.jpg"), "фото-чек.jpg");
  const ready = await waitFor("разбор фото", async () => {
    const [c] = await chips();
    if (c?.cls.includes("bad")) throw Object.assign(new Error(c.text), { fatal: true });
    return c?.cls.includes("ok") ? c : undefined;
  }, 180);
  say(`фото разобрано за ${((Date.now() - t0) / 1000).toFixed(1)} с: «${ready.text}»`);
  const answer = await sendAndWait("сохрани чек");
  say(`ответ: ${answer.split("\n")[0]}`);
  const shot = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "agentrag-shot-")), "chat-attachment.png");
  await evaluateScreenshot(shot);
  say(`снимок чата: ${shot}`);
  const month = new Date().toISOString().slice(0, 7);
  const original = path.join(dir, "workspace", "вложения", month, "фото-чек.jpg");
  if (!fs.existsSync(original)) throw new Error(`нет оригинала ${original}`);
  if (!fs.readFileSync(`${original}.md`, "utf-8").includes("1 247,50")) throw new Error("в тексте вложения нет суммы");
  if (!answer.includes("Вложения сохранены")) throw new Error("под ответом нет «Вложения сохранены»");
  const notes = answer.match(/Изменены:\s*([^\n]+)/)?.[1] ?? "";
  say(`оригинал и текст — в вложения/${month}/, изменены: ${notes.replace("Отменить", "").trim()}`);

  // Отмена убирает и заметку-правку, и сохранённые вложения
  await evaluate("window.confirm = () => true");
  if (!(await click("button.undo", "Отменить"))) throw new Error("нет кнопки «Отменить»");
  await waitFor("«Правка отменена»", async () => (await text()).includes("Правка отменена"), 60);
  if (fs.existsSync(original) || fs.existsSync(`${original}.md`)) throw new Error("после отмены вложение осталось");
  say("«Отменить»: правка и сохранённое вложение убраны");
  console.log("OK: вложения — отказ для архива, разбор фото моделью, запись с оригиналом, отмена");
}

async function settings() {
  await readyBackend();
  await waitFor("чат", async () => (await text()).includes("Настройки модели"), 60);
  await click("button", "Настройки модели");
  await waitFor("страница «Модель»", async () => (await text()).includes("Профили API-запросов"), 30);
  const values = await evaluate(`[...document.querySelectorAll(".param")].map(p =>
    p.querySelector(".param-label").textContent + " = " + p.querySelector("input").value)`);
  say("страница «Модель» открыта, профиль «Агент»:");
  for (const v of values) console.log(`   ${v}`);
  const expected = ["Окно контекста = 131072", "Максимум ответа = 8192", "Температура = 0,2", "Top P = 0,8",
    "Top K (0 — не передавать) = 20", "Штраф за повторение = 1", "Штраф за присутствие = 0"];
  for (const e of expected) if (!values.includes(e)) throw new Error(`нет значения «${e}»`);
  const models = await waitFor("список моделей с сервера", async () => {
    const opts = await evaluate(`[...document.querySelectorAll("select")][0] ? [...[...document.querySelectorAll(".row-control select")][0].options].map(o => o.value) : []`);
    return opts.length > 1 ? opts : undefined;
  }, 60);
  say(`моделей в списке: ${models.length} (${models.join(", ")})`);
  const report = fs.mkdtempSync(path.join(os.tmpdir(), "agentrag-shot-"));
  await evaluateScreenshot(path.join(report, "model-settings.png"));
  say(`снимок страницы: ${path.join(report, "model-settings.png")}`);

  const before = (await backend()).url;
  await evaluate(`(() => { const p = [...document.querySelectorAll(".param")].find(p => p.textContent.includes("Температура"));
    const el = p.querySelector("input");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, "0,3");
    el.dispatchEvent(new Event("input", { bubbles: true })); return true; })()`);
  await waitFor("«Есть несохранённые изменения»", async () => (await text()).includes("несохранённые"), 10);
  await click(".save-bar button", "Сохранить");
  await waitFor("перезапуск бэкенда", async () => {
    const b = await backend();
    return b.status === "ready" && b.url !== before;
  }, 120);
  const saved = await waitFor("настройки после перезапуска", async () => {
    const s = await apiGet("/api/settings");
    return s?.profiles ? s : undefined;
  }, 30);
  if (saved.profiles.agent.temperature !== 0.3) throw new Error(`температура после сохранения: ${saved.profiles.agent.temperature}`);
  await waitFor("страница снова на экране", async () => (await text()).includes("Все изменения сохранены"), 30);
  say("температура 0,3 сохранена в settings.json и действует после перезапуска бэкенда");
  console.log("OK: страница «Модель» показывает профиль, список моделей, сохраняет и применяет изменения");
}

async function sync() {
  await readyBackend();
  await waitFor("чат", async () => (await text()).includes("Облако: выключено"), 120);
  const { dataDir: dir, mode } = await backend();
  console.log(`   режим: ${mode} · данные: ${dir} · облако: ${dav.url} (${dav.root})`);
  const cloud = path.join(dav.root, ...dav.folder.split("/"));

  await click("button", "Облако: выключено");
  await waitFor("страница «Облако»", async () => (await text()).includes("Синхронизировать с облаком"), 30);
  const fill = (label, value) => evaluate(`(() => {
    const row = [...document.querySelectorAll(".row")].find(r => r.querySelector(".row-label").textContent === ${JSON.stringify(label)});
    const el = row.querySelector("input");
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, ${JSON.stringify(value)});
    el.dispatchEvent(new Event("input", { bubbles: true })); return true; })()`);
  await fill("Адрес WebDAV", dav.url);
  await fill("Логин", dav.user);
  await fill("Пароль", dav.password);
  await fill("Папка в облаке", dav.folder);
  await evaluate(`document.querySelector(".check input").click()`);
  await click("button", "Проверить подключение");
  const checked = await waitFor("ответ проверки", async () => {
    const line = (await text()).split("\n").find((l) => l.includes("подключение есть") || l.includes("не приняло"));
    return line;
  }, 30);
  say(`проверка: «${checked}»`);
  if (!checked.includes("папки ещё нет")) throw new Error("ожидалось «подключение есть; папки ещё нет»");

  const before = (await backend()).url;
  await click(".save-bar button", "Сохранить");
  await waitFor("перезапуск бэкенда", async () => {
    const b = await backend();
    return b.status === "ready" && b.url !== before;
  }, 120);
  say("настройки сохранены, бэкенд перезапущен");
  const secrets = fs.readFileSync(path.join(dir, "secrets.json"), "utf-8");
  if (!secrets.includes("webdavPassword") || secrets.includes(dav.password)) throw new Error("пароль не сохранён или лежит открытым");

  // Первый проход — сам, при запуске: все заметки уходят в облако
  const local = fs.readdirSync(path.join(dir, "workspace"), { recursive: true })
    .filter((f) => f.endsWith(".md") && !f.startsWith(".")).length;
  const t0 = Date.now();
  await waitFor("заметки в облаке", () => fs.existsSync(path.join(cloud, "люди", "маша.md")), 120);
  const status = await waitFor("итог первой синхронизации", async () => {
    const s = await apiGet("/api/sync");
    return s.last_ok_at ? s : undefined;
  }, 60);
  say(`первая синхронизация за ${((Date.now() - t0) / 1000).toFixed(1)} с: ${status.summary} (заметок здесь: ${local})`);
  if (fs.existsSync(path.join(cloud, ".git"))) throw new Error(".git уехал в облако");

  // «Obsidian» записал заметку в облако → «Синхронизировать сейчас» → она здесь, в git и в поиске
  fs.mkdirSync(path.join(cloud, "идеи"), { recursive: true });
  fs.writeFileSync(path.join(cloud, "идеи", "отпуск из obsidian.md"),
    "# Отпуск\n\nВ июле хочу поехать на Ладожское озеро, в Сортавалу, на неделю.\n");
  await waitFor("страница «Облако» после перезапуска", async () => (await text()).includes("Синхронизировать сейчас"), 60);
  // После перезапуска форма — из сохранённого: введённый пароль не висит в поле
  await waitFor("чистая форма после сохранения", async () =>
    !(await evaluate(`document.querySelector("input[type=password]").value.length`)) &&
    !(await text()).includes("применится после перезапуска"), 15);
  await click("button", "Синхронизировать сейчас");
  const pulled = path.join(dir, "workspace", "идеи", "отпуск из obsidian.md");
  await waitFor("заметка из облака здесь", () => fs.existsSync(pulled), 60);
  say("заметка «из Obsidian» пришла сюда");
  await waitFor("итог на странице", async () => (await text()).includes("из облака 1"), 30);
  const shot = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "agentrag-shot-")), "cloud-settings.png");
  await evaluateScreenshot(shot);
  say(`снимок страницы: ${shot}`);

  await click("button", "← К чату");
  await waitFor("чат", async () => (await text()).includes("Новый чат"), 30);
  const answer = await sendAndWait("куда я хочу поехать в отпуск в июле?");
  say(`агент: ${answer.split("\n")[0]}`);
  if (!/Сортавал|Ладож/i.test(answer)) throw new Error("агент не нашёл заметку, пришедшую из облака");

  // Запись агента уходит в облако сама, через несколько секунд
  const answer2 = await sendAndWait("допиши в заметку про отпуск: взять палатку");
  say(`запись: ${answer2.split("\n")[0]}`);
  const cloudNote = path.join(cloud, "идеи", "отпуск из obsidian.md");
  const t1 = Date.now();
  await waitFor("правка агента в облаке", () => fs.readFileSync(cloudNote, "utf-8").includes("палатк"), 60);
  say(`правка агента в облаке через ${((Date.now() - t1) / 1000).toFixed(1)} с после ответа`);
  const log = fs.readFileSync(path.join(dir, ".agent", "log", "app.log"), "utf-8");
  if (log.includes(dav.password)) throw new Error("пароль WebDAV попал в app.log");
  console.log("OK: облако — настройка в окне, заметки туда и обратно, агент видит пришедшее, его запись уходит в облако");
}

async function voice() {
  await readyBackend();
  await waitFor("чат", async () => (await text()).includes("Новый чат"), 60);
  await waitFor("кнопка 🎤", () => evaluate(`!!document.querySelector("button.voice")`), 30);
  const status = await apiGet("/api/voice");
  if (!status.available) throw new Error(`модели речи нет: ${JSON.stringify(status)}`);
  say(`🎤 на месте, модель ${status.model}, загружена: ${status.loaded}`);
  const field = () => evaluate(`document.querySelector("textarea").value`);
  const pressMic = () => evaluate(`(() => { const b = document.querySelector("button.voice"); b.click(); return b.textContent; })()`);

  // Esc во время записи — отмена: поле не меняется
  await pressMic();
  await waitFor("запись идёт", async () => (await text()).includes("Запись 0:"), 20);
  await evaluate(`window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }))`);
  await waitFor("запись отменена", async () => !(await text()).includes("Запись 0:"), 10);
  if ((await field()) !== "") throw new Error("после Esc в поле что-то появилось");
  say("Esc отменяет запись, поле пустое");

  // Запись ~6,5 с (файл 5,8 с идёт по кругу) → ■ → текст в поле
  await typeInto("textarea", "Заметка:");
  await pressMic();
  await waitFor("запись идёт", async () => (await text()).includes("Запись 0:"), 20);
  await sleep(6500);
  const stopAt = Date.now();
  await pressMic();
  const value = await waitFor("текст в поле", async () => {
    const v = await field();
    return v.length > "Заметка:".length ? v : undefined;
  }, 60);
  say(`распознано за ${((Date.now() - stopAt) / 1000).toFixed(1)} с после ■: «${value}»`);
  if (!value.startsWith("Заметка: ")) throw new Error("текст должен встать после уже набранного");
  const low = value.toLowerCase();
  if (!(low.includes("посев") && low.includes("образц"))) throw new Error("распознано не то");
  const sent = await evaluate(`document.querySelectorAll(".msg.user").length`);
  if (sent !== 0) throw new Error("текст ушёл агенту сам — должен ждать проверки человеком");
  const after = await apiGet("/api/voice");
  if (!after.loaded) throw new Error("модель не загружена после распознавания");

  // Обучение словаря: человек поправил «Эльбы» → «LB» и отправил — окно предлагает запомнить
  if (!/эльбы/i.test(value)) throw new Error("в распознанном нет «Эльбы» — сценарию нечего исправлять");
  await typeInto("textarea", value.replace(/эльбы/i, "LB"));
  await click("button", "Отправить"); // ключ выдуманный — ответа модели не будет, это не важно
  await waitFor("предложение «Запомнить»", async () => (await text()).includes("запомнить, что"), 30);
  const offer = (await text()).split("\n").find((l) => l.includes("запомнить, что"));
  say(`предложено: ${offer}`);
  if (!(await click(".voice-learn-row button", "Запомнить"))) throw new Error("нет кнопки «Запомнить»");
  const termsFile = path.join((await backend()).dataDir, "voice_terms.txt");
  await waitFor("замена в voice_terms.txt", () => /эльбы -> LB/i.test(fs.readFileSync(termsFile, "utf-8")), 10);
  await pressMic();
  await waitFor("запись идёт", async () => (await text()).includes("Запись 0:"), 20);
  await sleep(6500);
  await pressMic();
  const again = await waitFor("второй текст в поле", async () => (await field()).trim() || undefined, 60);
  say(`после «Запомнить»: «${again}»`);
  if (!again.includes("LB") || /эльбы/i.test(again)) throw new Error("словарь не применился");
  const log = fs.readFileSync(path.join((await backend()).dataDir, ".agent", "log", "app.log"), "utf-8");
  const line = log.split("\n").filter((l) => l.includes("голос:") || l.includes("модель речи")).slice(-2);
  line.forEach((l) => console.log(`   ${l.trim()}`));
  console.log("OK: голос — 🎤, запись, текст в поле без отправки, Esc отменяет, исправление запоминается в словарь");
}

async function journal() {
  await readyBackend();
  const running = await backend();
  const expectedData = exe ? path.join(dataDir, "AgentRAG-data") : dataDir;
  if (running.mode !== (exe ? "portable" : "dev") || path.resolve(running.dataDir) !== path.resolve(expectedData)) {
    throw new Error("окно не использует тестовую папку журнала");
  }
  say(`режим: ${running.mode}, открыта свежая папка данных`);
  await waitFor("кнопка журнала", () => click("button", "Лабораторный журнал"), 30);
  await waitFor("открытие журнала", async () => (await text()).includes("Локальный профиль"), 30);
  const selectProfile = (profile) => evaluate(`(() => {
    const select = document.querySelector(".journal select");
    select.value = ${JSON.stringify(profile)};
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);

  await selectProfile("manager");
  await click(".journal-nav button", "Задания");
  await waitFor("выдача задания", () => click("button", "Выдать задание"), 15);
  await typeInto(".journal-form input:first-of-type", "Осмотр упаковки");
  await typeInto(".journal-form label:nth-of-type(2) input", "DEMO-042");
  await typeInto(".journal-form textarea", "Проверить состояние упаковки и читаемость маркировки.");
  await click(".journal-form button", "Выдать лаборанту");
  await waitFor("задание сохранено", async () => (await text()).includes("Задание выдано лаборанту"), 15);
  const queued = await apiPost("/api/journal/tasks", { profile: "manager", title: "Сверка", reference: "DEMO-043" });
  if (queued.status !== 200) throw new Error("не удалось создать второе тестовое задание");
  await click(".journal-nav button", "Обновить");
  await waitFor("выбор второго задания", () => click(".journal-task-grid .journal-list button", "DEMO-043"), 15);
  await waitFor("состояние задания без результата", () => evaluate(`document.querySelector(".journal-task-detail")?.innerText.includes("Лаборант ещё не сохранил результат")`), 15);
  await click(".journal-task-grid .journal-list button", "DEMO-042");

  await selectProfile("worker");
  await click("button", "Заполнить результат");
  const name = "учебный-лист.txt";
  const source = fs.readFileSync(path.join(repo, "eval", "journal", name), "utf-8");
  await evaluate(`(() => {
    const input = document.querySelector('.journal input[type=file]');
    const data = new DataTransfer();
    data.items.add(new File([${JSON.stringify(source)}], ${JSON.stringify(name)}, { type: "text/plain" }));
    input.files = data.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await waitFor("разбор исходного листа", async () => (await text()).includes("Текст готов"), 30);
  await click("button", "Показать текст");
  await waitFor("распознанный текст", async () => (await text()).includes("не читается маркировка"), 15);
  await typeInto(".journal-form textarea", "У одной упаковки не читается маркировка.");
  await typeInto(".journal-form label:last-child textarea", "Упаковка отложена для повторной проверки.");
  await click("button", "Сохранить и завершить");
  await waitFor("сохранённый результат", async () => (await text()).includes("Задание выполнено"), 15);
  await click(".journal-nav button", "Записи");
  await typeInto(".journal input[type=search]", "другая партия");
  await waitFor("поиск исключил запись", async () => (await text()).includes("По запросу ничего не найдено"), 15);
  await typeInto(".journal input[type=search]", "DEMO-042");
  await waitFor("карточка найдена по номеру партии", async () => (await text()).includes("Скачать оригинал"), 15);
  await click("button", "Скачать оригинал");
  const downloaded = path.join(dataDir, "downloads", name);
  await waitFor("кнопка скачала исходный лист", () => fs.existsSync(downloaded), 20);
  if (fs.readFileSync(downloaded, "utf-8") !== source) throw new Error("скачанный лист отличается от оригинала");

  await click(".journal-nav button", "Задания");
  await selectProfile("manager");
  await waitFor("результат остаётся на экране задания", () => evaluate(`(() => {
    const detail = document.querySelector(".journal-task-detail");
    return detail?.innerText.includes("Проверить состояние упаковки")
      && detail.querySelector(".journal-task-result")?.innerText.includes("Упаковка отложена")
      && document.querySelector(".journal-task-grid button[aria-pressed='true']")?.textContent.includes("DEMO-042");
  })()`), 15);
  if (process.env.AGENT_JOURNAL_SCREENSHOT) await evaluateScreenshot(process.env.AGENT_JOURNAL_SCREENSHOT);
  const { entries, tasks } = await apiGet("/api/journal");
  if (entries.length !== 1 || tasks.find((task) => task.reference === "DEMO-042")?.entry_id !== entries[0].id) throw new Error("результат не связан с заданием");
  const original = path.join((await backend()).dataDir, "workspace", "лабораторный-журнал", entries[0].id, "лист.txt");
  if (fs.readFileSync(original, "utf-8") !== source) throw new Error("оригинал не сохранён");
  await checkJournalReport(true);
  await click("button", "К заданиям");
  await selectProfile("worker");
  await click(".journal-nav button", "Записи");
  await click("button", "Новая запись");
  await typeInto(".journal-form fieldset input", "Осмотр рабочего места");
  await typeInto(".journal-field-row input", "МЕСТО-02");
  await typeInto(".journal-form textarea", "В журнале две независимые записи.");
  await click("button", "Сохранить запись");
  await waitFor("новая карточка без задания", async () => (await text()).includes("В журнале две независимые записи."), 15);
  await click("button", "Редактировать");
  await typeInto(".journal-form textarea", "Рабочее место осмотрено повторно.");
  await click("button", "Сохранить запись");
  await waitFor("правка сохранена", async () => (await text()).includes("Запись сохранена.") && !(await text()).includes("Редактирование записи"), 15);
  await closeWindow();
  child = launch();
  evaluate = await waitFor("окно после повторного запуска", connect, 120);
  await readyBackend();
  await waitFor("вход после перезапуска", () => click("button", "Лабораторный журнал"), 30);
  await waitFor("обе записи после перезапуска", () => evaluate("document.querySelectorAll('.journal-list li').length === 2"), 30);
  await typeInto(".journal input[type=search]", "повторно место-02");
  await waitFor("сохранённая правка найдена", () => evaluate("document.querySelector('.journal-card h2')?.textContent === 'Осмотр рабочего места'"), 15);
  const restored = await apiGet("/api/journal");
  if (restored.tasks.find((task) => task.reference === "DEMO-042")?.entry_id !== entries[0].id || restored.entries.length !== 2) throw new Error("после перезапуска исчезла связь с заданием");
  await selectProfile("manager");
  await click(".journal-nav button", "Задания");
  await checkJournalReport(false);
  console.log("OK: два профиля, выбор задания и результат на одном экране, исходный лист, сохранение после перезапуска");
}

async function checkJournalReport(download) {
  await waitFor("вход в сводку", () => click("button", "Сформировать сводку"), 15);
  await click(".journal-report-filters button", "Сформировать");
  await waitFor("два задания в сводке Java", () => evaluate(`(() => {
    const counts = [...document.querySelectorAll(".journal-report-counts dd")].map((node) => node.textContent);
    return counts.join() === "2,1,1,0";
  })()`), 15);
  const database = path.join((await backend()).dataDir, ".agent", "journal", "report.sqlite3");
  if (fs.readFileSync(database).subarray(0, 16).toString("ascii") !== "SQLite format 3\0") {
    throw new Error("сводка не создала SQLite-базу журнала");
  }
  if (download) {
    if (process.env.AGENT_REPORT_SCREENSHOT) await evaluateScreenshot(process.env.AGENT_REPORT_SCREENSHOT);
    await click(".journal-report button", "Скачать CSV");
    const filename = path.join(dataDir, "downloads", "Сводка по заданиям.csv");
    await waitFor("CSV сохранён", () => fs.existsSync(filename), 20);
    const csv = fs.readFileSync(filename, "utf-8");
    if (!csv.startsWith("\uFEFFДата выдачи;") || !csv.includes('"DEMO-042";"Осмотр упаковки";"Выполнено"')
      || !csv.includes('"DEMO-043";"Сверка";"Ожидает результата"')) throw new Error("CSV не соответствует сводке");
    if (process.env.AGENT_REPORT_CSV) fs.copyFileSync(filename, process.env.AGENT_REPORT_CSV);
  }
  console.log("OK: SQLite и сводка Java, два задания, одно выполнено и одно ожидает");
}

// --- ход проверки ---

async function closeWindow() {
  const ev = await connect();
  await ev("window.close()").catch(() => {});
  const closedAt = Date.now();
  await waitFor("выход Electron", async () => {
    try {
      await fetch(`http://127.0.0.1:${PORT}/json/version`);
      return false;
    } catch {
      return true;
    }
  }, 30);
  say(`Electron вышел через ${((Date.now() - closedAt) / 1000).toFixed(1)} с после закрытия окна`);
  await waitFor("завершение exe", () => child.exitCode !== null, 600);
}

let failed = false;
try {
  evaluate = await waitFor("окно приложения", connect, 600);
  say("окно доступно");
  await { status, wizard, chat, settings, attachments, sync, voice, journal }[scenario]();
} catch (err) {
  failed = true;
  console.error(`ОШИБКА: ${err.message}`);
  if (scenario === "journal" && evaluate) console.error("Окно тестового журнала:", await text().catch(() => "недоступно"));
} finally {
  // Закрываем как пользователь (крестиком): main мягко останавливает бэкенд
  // и выходит. Не вышел за 30 с — это ошибка (так нашли зависание выхода).
  try {
    await closeWindow();
  } catch (err) {
    failed = true;
    console.error(`ОШИБКА при выходе: ${err.message}`);
    child.kill();
  }
  if (dav) {
    dav.proc.kill();
    if (!failed) fs.rmSync(dav.root, { recursive: true, force: true });
  }
  modelServer?.close();
  if (dataDir && !failed) fs.rmSync(dataDir, { recursive: true, force: true });
  else if (dataDir) console.log(`данные проверки оставлены для разбора: ${dataDir}`);
  process.exit(failed ? 1 : 0);
}
