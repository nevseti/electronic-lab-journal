// Страница «Облако»: подключение к WebDAV (Облако Mail.ru) и ход синхронизации.
// Сохраняется как страница «Модель»: бэкенд пишет раздел sync в settings.json,
// пароль шифрует main (safeStorage), затем перезапуск бэкенда.
//
// Как устроена синхронизация и почему так — Dev/ARCHITECTURE.md, «WebDAV».

import { useCallback, useEffect, useState } from "react";

import type { Api, SyncSettings, SyncStatus } from "./api";
import { Row } from "./ModelSettings";

const time = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const when = (iso?: string | null) => (iso ? time.format(new Date(iso)) : "");

export function CloudSettings({ api, onBack, backLabel = "К чату" }: { api: Api; onBack: () => void; backLabel?: string }) {
  const [status, setStatus] = useState<SyncStatus>();
  const [form, setForm] = useState<SyncSettings>();
  const [password, setPassword] = useState("");
  const [problem, setProblem] = useState<string>();
  const [check, setCheck] = useState<{ ok: boolean; text: string }>();
  const [checking, setChecking] = useState(false);
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [runError, setRunError] = useState<string>();

  const refresh = useCallback(async () => {
    const s = await api.syncStatus();
    setStatus(s);
    return s;
  }, [api]);

  // Новый api — бэкенд перезапущен (в том числе после «Сохранить»): форма — заново из
  // сохранённого, введённый пароль забывается. Страница при перезапуске не всегда
  // пересоздаётся, поэтому сбрасываем явно (прогон smoke 29.09 застал старую форму).
  useEffect(() => {
    setPassword("");
    setCheck(undefined);
    refresh().then(
      (s) => setForm({ ...s.settings }),
      (e: Error) => setProblem(e.message),
    );
    // Фоновая синхронизация идёт сама — статус обновляется, пока страница открыта
    const timer = setInterval(() => void refresh().catch(() => undefined), 5000);
    return () => clearInterval(timer);
  }, [refresh]);

  if (!status || !form) {
    return (
      <main className="page">
        <button className="link-button back" onClick={onBack}>
          ← {backLabel}
        </button>
        {problem ? <p className="error">{problem}</p> : <p className="muted">Загружаю настройки…</p>}
      </main>
    );
  }

  const set = (patch: Partial<SyncSettings>) => setForm({ ...form, ...patch });
  const dirty = JSON.stringify(form) !== JSON.stringify(status.settings) || password !== "";
  const needPassword = form.enabled && !status.password_saved && !password;

  async function runCheck() {
    setChecking(true);
    setCheck(undefined);
    try {
      const r = await api.syncCheck({ base_url: form!.base_url, folder: form!.folder, username: form!.username, password });
      setCheck({ ok: r.ok, text: r.message });
    } catch (e) {
      setCheck({ ok: false, text: (e as Error).message });
    } finally {
      setChecking(false);
    }
  }

  async function save() {
    setSaving(true);
    setProblem(undefined);
    try {
      await api.saveSyncSettings(form!);
      if (password) await window.agent.saveWebdavPassword(password);
      // Бэкенд перезапустится с новыми настройками и паролем; окно покажет запуск и вернётся к чату
      await window.agent.restartBackend();
    } catch (e) {
      setProblem((e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  async function runNow(confirmDelete = false) {
    setRunning(true);
    setRunError(undefined);
    try {
      await api.syncRun(confirmDelete);
    } catch (e) {
      setRunError((e as Error).message);
    } finally {
      setRunning(false);
      await refresh().catch(() => undefined);
    }
  }

  return (
    <main className="page settings-page">
      <button className="link-button back" onClick={onBack}>
        ← {backLabel}
      </button>
      <h1>Облако</h1>
      <p className="muted">
        Заметки синхронизируются с папкой в облаке по WebDAV в обе стороны. Эту же папку открывает Obsidian — правки
        оттуда приходят сюда, а записи агента уходят туда. Главная копия — на этом компьютере: без сети всё работает, а
        облако догонит при следующей синхронизации.
      </p>

      <section className="card">
        <h2>Подключение</h2>
        <label className="check">
          <input type="checkbox" checked={form.enabled} onChange={(e) => set({ enabled: e.target.checked })} />
          Синхронизировать с облаком
        </label>
        <Row label="Адрес WebDAV" hint="Облако Mail.ru — https://webdav.cloud.mail.ru">
          <input value={form.base_url} onChange={(e) => set({ base_url: e.target.value.trim() })} spellCheck={false} />
        </Row>
        <Row label="Логин" hint="У Mail.ru — адрес почты целиком.">
          <input value={form.username} onChange={(e) => set({ username: e.target.value })} spellCheck={false} autoComplete="off" />
        </Row>
        <Row
          label="Пароль"
          hint={
            "Пароль для внешнего приложения (Mail.ru: Настройки аккаунта → Безопасность → Пароли для внешних приложений), " +
            "не пароль от почты. Хранится зашифрованным средствами Windows."
          }
        >
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder={status.password_saved ? "сохранён — введите, чтобы заменить" : ""}
            autoComplete="off"
          />
        </Row>
        <Row label="Папка в облаке" hint="Только эта папка: остальные файлы облака приложение не видит. В Obsidian — та же папка.">
          <input value={form.folder} onChange={(e) => set({ folder: e.target.value })} spellCheck={false} />
        </Row>
        <Row label="Сверяться каждые, мин" hint="Правки агента уходят в облако через несколько секунд после записи, не дожидаясь этого срока.">
          <input
            type="number"
            min={1}
            max={1440}
            value={Math.round(form.interval_s / 60)}
            onChange={(e) => set({ interval_s: Math.max(1, Number(e.target.value) || 1) * 60 })}
          />
        </Row>
        <div className="inline">
          <button
            type="button"
            className="secondary"
            disabled={checking || !form.username.trim() || (!password && !status.password_saved)}
            onClick={() => void runCheck()}
          >
            {checking ? "Проверяю…" : "Проверить подключение"}
          </button>
        </div>
        {check && <div className={check.ok ? "hint ok" : "hint error"}>{check.text}</div>}
      </section>

      <section className="card">
        <h2>Синхронизация</h2>
        <SyncDetails status={status} />
        {status.mass_delete && (
          <div className="warn-box">
            Синхронизация остановлена: она удалила бы много файлов
            {status.mass_delete.local ? ` здесь (${status.mass_delete.local})` : ""}
            {status.mass_delete.remote ? ` в облаке (${status.mass_delete.remote})` : ""}. Так бывает, если в настройках
            не та папка. Если удаление задумано — подтвердите; удалённое здесь 30 дней лежит в .agent/sync/trash.
            <div className="inline">
              <button type="button" disabled={running} onClick={() => void runNow(true)}>
                Да, удалить
              </button>
            </div>
          </div>
        )}
        <div className="inline">
          <button type="button" disabled={!status.configured || running || status.running} onClick={() => void runNow()}>
            {running || status.running ? "Синхронизирую…" : "Синхронизировать сейчас"}
          </button>
        </div>
        {runError && <div className="hint error">{runError}</div>}
      </section>

      <section className="card">
        <h2>Obsidian</h2>
        <ol className="steps">
          <li>В Obsidian: Настройки → Сторонние плагины → Обзор → «Remotely Save» → установить и включить.</li>
          <li>
            В настройках плагина: сервис <b>WebDAV</b>, адрес <code>{form.base_url}</code>, тот же логин и пароль для
            внешнего приложения, <i>Remote Base Directory</i> — <code>{form.folder}</code>.
          </li>
          <li>«Check» — проверить подключение, затем синхронизировать кнопкой плагина (или включить автосинхронизацию).</li>
        </ol>
        <p className="hint">
          Служебные папки (.obsidian, .trash) и история правок (git) в облако не уходят. Правили одну заметку и здесь,
          и в Obsidian — обе версии сохранятся: облачная рядом, с пометкой «конфликт облако» и датой.
        </p>
      </section>

      <div className="save-bar">
        <button type="button" disabled={!dirty || saving || needPassword} onClick={() => void save()}>
          {saving ? "Сохраняю…" : "Сохранить"}
        </button>
        <button
          type="button"
          className="secondary"
          disabled={!dirty || saving}
          onClick={() => {
            setForm({ ...status.settings });
            setPassword("");
          }}
        >
          Отменить изменения
        </button>
        {needPassword && <span className="hint error">нужен пароль</span>}
        {problem && <span className="hint error">{problem}</span>}
        {!problem && dirty && !needPassword && <span className="hint">применится после перезапуска агента (несколько секунд)</span>}
      </div>
    </main>
  );
}

function SyncDetails({ status }: { status: SyncStatus }) {
  if (!status.agent_ready) return <p className="muted">Агент не запущен — синхронизация начнётся вместе с ним.</p>;
  if (!status.configured) return <p className="muted">Выключена. Заполните подключение, включите и сохраните.</p>;
  if (!status.last_at) return <p className="muted">{status.running ? "Идёт первая синхронизация…" : "Ещё не запускалась."}</p>;
  return (
    <div>
      {status.ok ? (
        <p>
          Последняя: {when(status.last_at)} — {status.summary}
        </p>
      ) : (
        <p className="error">
          {when(status.last_at)}: {status.error}
          {status.last_ok_at ? ` (последняя удачная — ${when(status.last_ok_at)})` : ""}
        </p>
      )}
      {status.ok && status.error && <p className="hint error">Не записались: {status.error}</p>}
      {!!status.conflicts?.length && (
        <div className="hint">
          Конфликты — облачная версия сохранена рядом:
          <ul>
            {status.conflicts.map((c) => (
              <li key={c}>
                <code>{c}</code>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/** Строка в боковой панели чата: что с облаком. Клик — страница «Облако». */
export function SyncBadge({ api, onOpen }: { api: Api; onOpen: () => void }) {
  const [status, setStatus] = useState<SyncStatus>();

  useEffect(() => {
    const load = () => void api.syncStatus().then(setStatus, () => undefined);
    load();
    const timer = setInterval(load, 15000);
    return () => clearInterval(timer);
  }, [api]);

  let text = "Облако: выключено";
  let className = "sync-badge";
  if (status?.configured) {
    if (status.running) text = "Облако: синхронизирую…";
    else if (status.mass_delete) [text, className] = ["Облако: нужно подтверждение", "sync-badge bad"];
    else if (status.ok === false) [text, className] = ["Облако: нет связи", "sync-badge bad"];
    else if (status.last_ok_at) [text, className] = [`Облако: ${when(status.last_ok_at)}`, "sync-badge ok"];
    else text = "Облако: ждёт первой синхронизации";
  }
  return (
    <button className={`link-button ${className}`} onClick={onOpen} title={status?.error || status?.summary || undefined}>
      {text}
    </button>
  );
}
