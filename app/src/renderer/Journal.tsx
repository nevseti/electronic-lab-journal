import { useEffect, useState, type FormEvent, type ReactNode } from "react";

import type { Api, Attachment, JournalEntry, JournalFields, JournalProfile, JournalTask } from "./api";
import { SyncBadge } from "./CloudSettings";
import { JournalReportView } from "./JournalReport";
import "./journal.css";

type Editor = { kind: "entry"; entry?: JournalEntry; task?: JournalTask } | { kind: "task" } | { kind: "report" };

const day = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeZone: "UTC" });
const localDate = () => new Date().toLocaleDateString("sv-SE");
const blankTask = { title: "", reference: "", description: "" };

export function Journal({ api, canSuggest, onBack, onOpenCloud, onAskAgent }: {
  api: Api;
  canSuggest: boolean;
  onBack: () => void;
  onOpenCloud: () => void;
  onAskAgent: (question: string) => void;
}) {
  const [profile, setProfile] = useState<JournalProfile>(() =>
    localStorage.getItem("journal-profile") === "manager" ? "manager" : "worker");
  const [data, setData] = useState<Awaited<ReturnType<Api["journal"]>>>();
  const [panel, setPanel] = useState<"entries" | "tasks">("entries");
  const [query, setQuery] = useState("");
  const [entryId, setEntryId] = useState<string>();
  const [taskId, setTaskId] = useState<string>();
  const [editor, setEditor] = useState<Editor>();
  const [notice, setNotice] = useState("");
  const [problem, setProblem] = useState("");
  const [downloading, setDownloading] = useState(false);

  useEffect(() => {
    let active = true;
    api.journal().then(
      (value) => { if (active) setData(value); },
      (error: Error) => { if (active) setProblem(error.message); },
    );
    return () => { active = false; };
  }, [api]);

  const words = query.toLocaleLowerCase("ru").trim().split(/\s+/).filter(Boolean);
  const entries = (data?.entries ?? []).filter((item) => {
    const text = [item.title, item.reference, item.date, item.observation, item.result].join(" ").toLocaleLowerCase("ru");
    return words.every((word) => text.includes(word));
  });
  const selected = entries.find((entry) => entry.id === entryId) ?? entries[0];
  const tasks = data?.tasks ?? [];
  const selectedTask = tasks.find((task) => task.id === taskId) ?? tasks[0];
  const taskResult = selectedTask?.entry_id
    ? data?.entries.find((entry) => entry.id === selectedTask.entry_id)
    : undefined;

  function selectProfile(next: JournalProfile) {
    setProfile(next);
    localStorage.setItem("journal-profile", next);
    setNotice("");
  }

  function editEntry(entry: JournalEntry) {
    setNotice("");
    setEditor({ kind: "entry", entry });
  }

  async function refresh() {
    setProblem("");
    try {
      setData(await api.journal());
    } catch (error) {
      setProblem((error as Error).message);
    }
  }

  function savedEntry(entry: JournalEntry) {
    setData((current) => current && ({
      ...current,
      entries: [entry, ...current.entries.filter((item) => item.id !== entry.id)]
        .sort((a, b) => b.date.localeCompare(a.date) || b.id.localeCompare(a.id)),
      tasks: current.tasks.map((task) => task.id === entry.task_id ? { ...task, entry_id: entry.id } : task),
    }));
    setEditor(undefined);
    setQuery("");
    setEntryId(entry.id);
    if (panel === "tasks" && entry.task_id) setTaskId(entry.task_id);
    setNotice(entry.task_id ? "Запись сохранена. Задание выполнено." : "Запись сохранена.");
  }

  async function download(entry: JournalEntry) {
    if (!entry.source) return;
    setDownloading(true);
    setProblem("");
    try {
      const url = URL.createObjectURL(await api.journalSource(entry.id));
      const link = document.createElement("a");
      link.href = url;
      link.download = entry.source.name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setDownloading(false);
    }
  }

  function askAboutResult(entry: JournalEntry) {
    onAskAgent(`Что зафиксировали по записи «${entry.reference}» и какой итог? Ответь по карточке «лабораторный-журнал/${entry.id}/запись.md» и укажи источник.`);
  }

  return (
    <main className="journal">
      <header className="journal-header">
        <button className="link-button" disabled={Boolean(editor)} onClick={onBack}>← Назад</button>
        {!editor && <SyncBadge api={api} onOpen={onOpenCloud} />}
      </header>
      <div className="journal-title">
        <h1>Лабораторный журнал</h1>
        <label>Локальный профиль
          <select value={profile} disabled={Boolean(editor)} onChange={(e) => selectProfile(e.target.value as JournalProfile)}>
            <option value="worker">Лаборант</option>
            <option value="manager">Руководитель</option>
          </select>
        </label>
      </div>
      <nav className="journal-nav" aria-label="Лабораторный журнал">
        <div>
          <button className="link-button" aria-current={panel === "entries" ? "page" : undefined}
            disabled={Boolean(editor)} onClick={() => setPanel("entries")}>Записи</button>
          <button className="link-button" aria-current={panel === "tasks" ? "page" : undefined}
            disabled={Boolean(editor)} onClick={() => setPanel("tasks")}>Задания</button>
        </div>
        <button className="link-button" disabled={Boolean(editor)} onClick={() => void refresh()}>Обновить</button>
      </nav>
      {problem && <p className="journal-error" role="alert">{problem}</p>}
      {data && (data.unreadable.entries > 0 || data.unreadable.tasks > 0) && (
        <p className="journal-error" role="alert">
          Не удалось прочитать часть журнала. Пропущено записей — {data.unreadable.entries}, заданий — {data.unreadable.tasks}.
          Имена файлов указаны в журнале приложения.
        </p>
      )}
      {notice && <p className="journal-success" role="status">{notice}</p>}
      {!data && !problem && <p className="muted">Загружаю журнал…</p>}
      {editor?.kind === "entry" && (
        <EntryForm api={api} canSuggest={canSuggest} editor={editor} onCancel={() => setEditor(undefined)} onSave={savedEntry} />
      )}
      {editor?.kind === "task" && (
        <TaskForm api={api} onCancel={() => setEditor(undefined)} onSave={(task) => {
          setData((current) => current && ({ ...current, tasks: [task, ...current.tasks] }));
          setTaskId(task.id);
          setEditor(undefined);
          setNotice("Задание выдано лаборанту.");
        }} />
      )}
      {editor?.kind === "report" && <JournalReportView api={api} onBack={() => setEditor(undefined)} />}
      {data && !editor && panel === "entries" && (
        <>
          <div className="journal-tools">
            <input type="search" aria-label="Поиск записей" placeholder="Название, номер партии или наблюдение"
              value={query} onChange={(e) => setQuery(e.target.value)} />
            {profile === "worker" && <button className="journal-primary" onClick={() => {
              setNotice("");
              setEditor({ kind: "entry" });
            }}>Новая запись</button>}
          </div>
          {selected ? (
            <div className="journal-grid">
              <ul className="journal-list" aria-label="Записи журнала">
                {entries.map((entry) => (
                  <li key={entry.id}>
                    <button aria-pressed={entry.id === selected.id} onClick={() => setEntryId(entry.id)}>
                      <span>{entry.title}</span><small>{entry.reference} · {day.format(new Date(entry.date))}</small>
                    </button>
                  </li>
                ))}
              </ul>
              <article className="journal-card" key={selected.id}>
                <div className="journal-card-title">
                  <h2>{selected.title}</h2>
                  {profile === "worker" && <button className="link-button" onClick={() => editEntry(selected)}>Редактировать</button>}
                </div>
                <p className="journal-meta">{selected.reference} · {day.format(new Date(selected.date))}</p>
                <EntryResult entry={selected} downloading={downloading} onDownload={() => void download(selected)} />
              </article>
            </div>
          ) : (
            <div className="journal-card muted">{words.length ? "По запросу ничего не найдено." : "В журнале пока нет записей."}</div>
          )}
        </>
      )}
      {data && !editor && panel === "tasks" && (
        <>
          {profile === "manager" && <div className="journal-tools">
            <button className="journal-primary" onClick={() => {
              setNotice("");
              setEditor({ kind: "task" });
            }}>Выдать задание</button>
            <button className="journal-secondary" onClick={() => {
              setNotice("");
              setProblem("");
              setEditor({ kind: "report" });
            }}>Сформировать сводку</button>
          </div>}
          {selectedTask ? (
            <div className="journal-grid journal-task-grid">
              <ul className="journal-list" aria-label="Список заданий">
                {tasks.map((task) => (
                  <li key={task.id}>
                    <button aria-pressed={task.id === selectedTask.id} onClick={() => {
                      setNotice("");
                      setTaskId(task.id);
                    }}>
                      <span>{task.title}</span>
                      <small className="journal-task-row">{task.reference}<TaskStatus task={task} /></small>
                    </button>
                  </li>
                ))}
              </ul>
              <article className="journal-card journal-task-detail" key={selectedTask.id} aria-label="Выбранное задание">
                <div className="journal-card-title">
                  <h2>{selectedTask.title}</h2>
                  <TaskStatus task={selectedTask} />
                </div>
                <p className="journal-meta">{selectedTask.reference} · Исполнитель: лаборант</p>
                {selectedTask.description && <p className="journal-text">{selectedTask.description}</p>}
                {taskResult ? (
                  <section className="journal-task-result" aria-labelledby="journal-task-result">
                    <div className="journal-card-title">
                      <h3 id="journal-task-result">Результат задания</h3>
                      {profile === "worker" && <button className="link-button" onClick={() => editEntry(taskResult)}>Редактировать запись</button>}
                    </div>
                    <p className="journal-meta">{taskResult.reference} · {day.format(new Date(taskResult.date))}</p>
                    <EntryResult entry={taskResult} downloading={downloading} onDownload={() => void download(taskResult)}>
                      {profile === "manager" && canSuggest && (
                        <button className="journal-primary" onClick={() => askAboutResult(taskResult)}>Спросить агента о результате</button>
                      )}
                    </EntryResult>
                  </section>
                ) : profile === "worker" ? (
                  <button className="journal-primary" onClick={() => {
                    setNotice("");
                    setEditor({ kind: "entry", task: selectedTask });
                  }}>Заполнить результат</button>
                ) : <p className="journal-task-pending muted">Лаборант ещё не сохранил результат.</p>}
              </article>
            </div>
          ) : <div className="journal-card muted">Выданных заданий пока нет.</div>}
        </>
      )}
    </main>
  );
}

function TaskStatus({ task }: { task: JournalTask }) {
  return <span className={task.entry_id ? "journal-chip done" : "journal-chip"}>{task.entry_id ? "Выполнено" : "Выдано"}</span>;
}

function EntryResult({ entry, downloading, onDownload, children }: {
  entry: JournalEntry;
  downloading: boolean;
  onDownload: () => void;
  children?: ReactNode;
}) {
  return <>
    <h3>Наблюдение</h3>
    <p className="journal-text">{entry.observation}</p>
    {entry.result && <><h3>Итог</h3><p className="journal-text">{entry.result}</p></>}
    {(entry.source || children) && (
      <div className="journal-actions">
        {entry.source && <button className="journal-secondary" disabled={downloading} onClick={onDownload}>
          Скачать оригинал · {entry.source.name}
        </button>}
        {children}
      </div>
    )}
  </>;
}

function TaskForm({ api, onSave, onCancel }: { api: Api; onSave: (task: JournalTask) => void; onCancel: () => void }) {
  const [fields, setFields] = useState(blankTask);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setProblem("");
    try {
      onSave(await api.assignJournalTask(fields, "manager"));
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return <form className="journal-card journal-form" onSubmit={(e) => void submit(e)}>
    <h2>Новое задание</h2>
    <p className="muted">Исполнитель: лаборант</p>
    <label>Название<input required maxLength={160} value={fields.title}
      onChange={(e) => setFields({ ...fields, title: e.target.value })} /></label>
    <label>Номер или код<input required maxLength={160} value={fields.reference}
      onChange={(e) => setFields({ ...fields, reference: e.target.value })} /></label>
    <label>Что нужно сделать<textarea maxLength={8000} rows={3} value={fields.description}
      onChange={(e) => setFields({ ...fields, description: e.target.value })} /></label>
    {problem && <p className="journal-error" role="alert">{problem}</p>}
    <div className="journal-actions">
      <button className="journal-primary" disabled={busy} type="submit">Выдать лаборанту</button>
      <button className="link-button" disabled={busy} type="button" onClick={onCancel}>Отмена</button>
    </div>
  </form>;
}

function EntryForm({ api, canSuggest, editor, onCancel, onSave }: {
  api: Api;
  canSuggest: boolean;
  editor: Extract<Editor, { kind: "entry" }>;
  onCancel: () => void;
  onSave: (entry: JournalEntry) => void;
}) {
  const { entry, task } = editor;
  const [fields, setFields] = useState<JournalFields>(() => ({
    title: entry?.title ?? task?.title ?? "",
    reference: entry?.reference ?? task?.reference ?? "",
    date: entry?.date ?? localDate(), observation: entry?.observation ?? "", result: entry?.result ?? "",
  }));
  const [dateEdited, setDateEdited] = useState(false);
  const [attachment, setAttachment] = useState<Attachment>();
  const [sourceText, setSourceText] = useState<string>();
  const [problem, setProblem] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState<"upload" | "save" | "draft" | "text">();
  const processingId = attachment?.status === "processing" ? attachment.id : undefined;

  useEffect(() => {
    if (!processingId) return;
    let active = true;
    const timer = setInterval(() => {
      void api.attachment(processingId).then((value) => {
        if (active) setAttachment((current) => current?.id === value.id ? value : current);
      }, () => undefined);
    }, 1000);
    return () => { active = false; clearInterval(timer); };
  }, [api, processingId]);

  async function attach(file: File) {
    setBusy("upload");
    setProblem("");
    try {
      setAttachment(await api.upload(file));
      setSourceText(undefined);
      setNotice("");
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(undefined);
    }
  }

  async function prepareDraft() {
    if (!attachment) return;
    setBusy("draft");
    setProblem("");
    try {
      const suggested = await api.journalDraft(attachment.id, "worker");
      setFields((current) => ({
        title: current.title || suggested.title,
        reference: current.reference || suggested.reference,
        date: dateEdited ? current.date : (suggested.date ?? current.date),
        observation: current.observation || suggested.observation,
        result: current.result || suggested.result,
      }));
      setNotice("Черновик заполнен. Сверьте поля с оригиналом перед сохранением.");
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(undefined);
    }
  }

  async function showText() {
    if (!attachment) return;
    setBusy("text");
    setProblem("");
    try {
      setSourceText((await api.attachmentText(attachment.id)).markdown);
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(undefined);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy("save");
    setProblem("");
    try {
      onSave(await api.saveJournalEntry({
        ...fields, profile: "worker", task_id: task?.id, revision: entry?.revision, attachment_id: attachment?.id,
      }, entry?.id));
    } catch (error) {
      setProblem((error as Error).message);
    } finally {
      setBusy(undefined);
    }
  }

  return <form className="journal-card journal-form" onSubmit={(e) => void submit(e)}>
    <h2>{entry ? "Редактирование записи" : task ? "Результат задания" : "Новая запись"}</h2>
    {task?.description && <p className="journal-text muted">{task.description}</p>}
    {!entry && (
      <div className="journal-upload">
        <label>Исходный лист
          <input aria-label="Исходный лист" type="file" disabled={Boolean(busy)} onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) void attach(file);
            e.target.value = "";
          }} />
        </label>
        {busy === "upload" && <p role="status">Загружаю файл…</p>}
        {attachment && <>
          <p className="journal-meta" role="status">{attachment.name} · {attachment.status === "processing" ? "Разбираю…"
            : attachment.status === "ready" ? "Текст готов" : "Текст не распознан, оригинал можно сохранить"}</p>
          {attachment.error && <p className="muted">{attachment.error}</p>}
          <div className="journal-actions">
            {attachment.status === "ready" && <>
              {canSuggest && <button className="journal-secondary" type="button" disabled={Boolean(busy)}
                onClick={() => void prepareDraft()}>{busy === "draft" ? "Готовлю черновик…" : "Предложить черновик"}</button>}
              <button className="link-button" type="button" disabled={Boolean(busy)}
                onClick={() => sourceText === undefined ? void showText() : setSourceText(undefined)}>
                {sourceText === undefined ? "Показать текст" : "Скрыть текст"}</button>
            </>}
            <button className="link-button" type="button" disabled={Boolean(busy)} onClick={() => {
              setAttachment(undefined);
              setSourceText(undefined);
            }}>Убрать файл</button>
          </div>
        </>}
        {sourceText !== undefined && <pre className="journal-extracted">{sourceText || "Текст пуст."}</pre>}
      </div>
    )}
    <fieldset disabled={Boolean(busy)}>
      <label>Название<input required maxLength={160} value={fields.title}
        onChange={(e) => setFields({ ...fields, title: e.target.value })} /></label>
      <div className="journal-field-row">
        <label>Номер или код<input required maxLength={160} value={fields.reference}
          onChange={(e) => setFields({ ...fields, reference: e.target.value })} /></label>
        <label>Дата<input required type="date" value={fields.date}
          onChange={(e) => {
            setDateEdited(true);
            setFields({ ...fields, date: e.target.value });
          }} /></label>
      </div>
      <label>Наблюдение<textarea required maxLength={8000} rows={4} value={fields.observation}
        onChange={(e) => setFields({ ...fields, observation: e.target.value })} /></label>
      <label>Итог<textarea maxLength={8000} rows={2} value={fields.result}
        onChange={(e) => setFields({ ...fields, result: e.target.value })} /></label>
    </fieldset>
    {problem && <p className="journal-error" role="alert">{problem}</p>}
    {notice && <p className="journal-success" role="status">{notice}</p>}
    <div className="journal-actions">
      <button className="journal-primary" disabled={Boolean(busy)} type="submit">
        {busy === "save" ? "Сохраняю…" : task ? "Сохранить и завершить" : "Сохранить запись"}
      </button>
      <button className="link-button" disabled={Boolean(busy)} type="button" onClick={onCancel}>Отмена</button>
    </div>
  </form>;
}
