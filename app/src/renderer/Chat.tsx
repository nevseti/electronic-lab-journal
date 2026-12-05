// Чат с агентом — перенос web/src/App.tsx из agent-rag. Новое: «Отменить»
// под ответом, после которого агент что-то записал (этап 2), вложения —
// скрепка, перетаскивание, вставка из буфера (этап 4), голос — 🎤 справа (этап 7).

import { useCallback, useEffect, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from "react";

import { SyncBadge } from "./CloudSettings";
import type { Api, Attachment, AttachmentRef, SessionInfo, Turn, VoiceTerm } from "./api";
import { formatElapsed, useVoice } from "./voice";

type AgentMessage = {
  kind: "agent";
  n?: number; // номер хода — для отмены; у ответа с ошибкой его нет
  text: string;
  sources: string[];
  changed: string[];
  saved: AttachmentRef[]; // вложения, которые код сохранил в заметки
  seconds?: number;
  canUndo: boolean;
  undone: boolean;
  undoError?: string;
};

type Message = { kind: "user"; text: string; files: string[] } | AgentMessage | { kind: "error"; text: string };

/** Файл, прикреплённый к ещё не отправленному сообщению. */
type Draft = { key: number; name: string; uploading: boolean; att?: Attachment; error?: string };

const MAX_FILES = 10;
const KIND_TEXT: Record<string, string> = {
  pdf: "PDF", image: "фото", docx: "Word", pptx: "презентация", xlsx: "Excel", html: "веб-страница",
  markdown: "Markdown", text: "текст",
};
const METHOD_TEXT: Record<string, string> = {
  docling: "docling", "docling+vlm": "docling + модель (сканы)", vlm: "прочитано моделью", text: "как есть",
};

function fromTurns(turns: Turn[]): Message[] {
  return turns.flatMap((t): Message[] => [
    { kind: "user", text: t.user, files: t.attachments.map((a) => a.name) },
    {
      kind: "agent",
      n: t.n,
      text: t.answer,
      sources: t.sources,
      changed: t.changed_files,
      saved: t.attachments.filter((a) => a.path),
      canUndo: t.can_undo,
      undone: t.undone,
    },
  ]);
}

// Открытый чат живёт в адресе (?chat=…): перезагрузка окна (Ctrl+R) его не теряет.
function chatFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get("chat");
}

function setChatInUrl(id: string | null) {
  const url = new URL(window.location.href);
  if (id) url.searchParams.set("chat", id);
  else url.searchParams.delete("chat");
  window.history.replaceState(null, "", url);
}

const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric",
  month: "short",
  hour: "2-digit",
  minute: "2-digit",
});

function turnsLabel(n: number): string {
  const last = n % 10;
  const lastTwo = n % 100;
  if (last === 1 && lastTwo !== 11) return `${n} ход`;
  if (last >= 2 && last <= 4 && (lastTwo < 12 || lastTwo > 14)) return `${n} хода`;
  return `${n} ходов`;
}

function sizeText(bytes: number): string {
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} КБ`;
  return `${(bytes / 1024 / 1024).toFixed(1).replace(".", ",")} МБ`;
}

export function Chat({
  api,
  journalQuestion,
  onJournalQuestionOpened,
  onOpenStatus,
  onOpenSettings,
  onOpenCloud,
  onOpenJournal,
}: {
  api: Api;
  journalQuestion?: string;
  onJournalQuestionOpened: () => void;
  onOpenStatus: () => void;
  onOpenSettings: () => void;
  onOpenCloud: () => void;
  onOpenJournal: () => void;
}) {
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  // null — новый чат: на сервере его ещё нет, он создаётся первым сообщением.
  // Иначе каждый клик «Новый чат» оставлял бы в списке пустой чат.
  const [current, setCurrent] = useState<string | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [dragging, setDragging] = useState(false);
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const textArea = useRef<HTMLTextAreaElement>(null);
  const nextKey = useRef(1);
  // Что распознал голос в текущем сообщении: при отправке сравнивается с отправленным —
  // поправленные руками слова окно предлагает запомнить в словарь замен
  const recognized = useRef("");
  const [learn, setLearn] = useState<VoiceTerm[]>([]);
  // Распознанное — в конец поля, не отправляется: человек сначала проверяет текст
  const voice = useVoice(api, (text) => {
    recognized.current = recognized.current ? `${recognized.current} ${text}` : text;
    setInput((prev) => (prev.trim() ? `${prev.trimEnd()} ${text}` : text));
    requestAnimationFrame(() => {
      const ta = textArea.current;
      if (!ta) return;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    });
  });

  const refreshList = useCallback(async () => {
    try {
      setSessions(await api.listSessions());
      setProblem(null);
    } catch (error) {
      setProblem((error as Error).message);
    }
  }, [api]);

  const openChat = useCallback(
    async (id: string | null) => {
      setCurrent(id);
      setChatInUrl(id);
      if (id === null) {
        setMessages([]);
        return;
      }
      try {
        setMessages(fromTurns((await api.getSession(id)).turns));
        setProblem(null);
      } catch (error) {
        setMessages([]);
        setCurrent(null);
        setChatInUrl(null);
        setProblem((error as Error).message);
      }
    },
    [api],
  );

  useEffect(() => {
    void refreshList();
  }, [refreshList]);

  useEffect(() => {
    if (journalQuestion) {
      void openChat(null);
      setInput(journalQuestion);
      textArea.current?.focus();
      onJournalQuestionOpened();
      return;
    }
    const id = chatFromUrl();
    if (id) void openChat(id);
  }, [journalQuestion, onJournalQuestionOpened, openChat]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
  }, [messages, pending]);

  // Разбор идёт в фоне на бэкенде — спрашиваем статус раз в секунду, пока идёт
  const processing = drafts.some((d) => d.att?.status === "processing");
  const draftsNow = useRef(drafts);
  draftsNow.current = drafts;
  useEffect(() => {
    if (!processing) return;
    const timer = setInterval(() => {
      for (const d of draftsNow.current) {
        if (d.att?.status !== "processing") continue;
        const id = d.att.id;
        api.attachment(id).then(
          (att) => setDrafts((now) => now.map((x) => (x.att?.id === id ? { ...x, att } : x))),
          () => undefined, // следующий опрос попробует снова
        );
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [processing, api]);

  function addFiles(files: File[]) {
    const room = MAX_FILES - drafts.length;
    if (files.length > room) setProblem(`к одному сообщению — не больше ${MAX_FILES} файлов`);
    for (const file of files.slice(0, Math.max(0, room))) {
      const key = nextKey.current++;
      setDrafts((all) => [...all, { key, name: file.name || "вставка.png", uploading: true }]);
      api.upload(file).then(
        (att) => setDrafts((all) => all.map((d) => (d.key === key ? { ...d, uploading: false, att } : d))),
        (error: Error) =>
          setDrafts((all) => all.map((d) => (d.key === key ? { ...d, uploading: false, error: error.message } : d))),
      );
    }
  }

  function onDrop(event: DragEvent) {
    event.preventDefault();
    setDragging(false);
    if (!pending) addFiles([...event.dataTransfer.files]);
  }

  function onPaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    // скриншот из буфера (Win+Shift+S, затем Ctrl+V) — как вложение
    if (event.clipboardData.files.length > 0) {
      event.preventDefault();
      addFiles([...event.clipboardData.files]);
    }
  }

  const notReady = drafts.some((d) => d.uploading || d.att?.status === "processing");
  const failed = drafts.some((d) => d.error || d.att?.status === "error");
  const canSend = !pending && !notReady && !failed && (input.trim() !== "" || drafts.length > 0);

  async function send() {
    const text = input.trim();
    if (!canSend) return;
    const files = drafts.map((d) => d.att!);
    if (recognized.current) {
      const heard = recognized.current;
      recognized.current = "";
      api
        .voiceCorrections(heard, text)
        .then((r) => setLearn(r.proposals))
        .catch(() => undefined); // не вышло — просто не предложим
    }
    setInput("");
    setDrafts([]);
    setPending(true);
    setMessages((m) => [...m, { kind: "user", text, files: files.map((f) => f.name) }]);
    try {
      let id = current;
      if (id === null) {
        id = (await api.newSession()).id;
        setCurrent(id);
        setChatInUrl(id);
      }
      const answer = await api.send(
        id,
        text,
        files.map((f) => f.id),
      );
      setMessages((m) => [
        ...m,
        {
          kind: "agent",
          n: answer.n,
          text: answer.answer,
          sources: answer.sources,
          changed: answer.changed_files,
          saved: answer.attachments.filter((a) => a.path),
          seconds: answer.seconds,
          canUndo: answer.can_undo,
          undone: false,
        },
      ]);
    } catch (error) {
      setMessages((m) => [...m, { kind: "error", text: `Не получилось: ${(error as Error).message}` }]);
    } finally {
      setPending(false);
      void refreshList();
    }
  }

  async function undo(n: number, files: string[]) {
    if (current === null) return;
    const ok = window.confirm(
      `Отменить правку агента?\n\nВернётся как было: ${files.join(", ")}.\nВаши ручные правки этих файлов сохранятся.`,
    );
    if (!ok) return;
    const update = (patch: Partial<AgentMessage>) =>
      setMessages((all) => all.map((m) => (m.kind === "agent" && m.n === n ? { ...m, ...patch } : m)));
    setPending(true);
    try {
      await api.undo(current, n);
      update({ undone: true, canUndo: false, undoError: undefined });
    } catch (error) {
      update({ undoError: (error as Error).message });
    } finally {
      setPending(false);
    }
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    // isComposing: Enter, который завершает ввод через IME, — не отправка
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      void send();
    }
  }

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="sidebar-brand">AgentRAG</div>
        {/* Пока агент думает, чат не переключить: ответ пришёл бы не туда. */}
        <button className="new-chat" onClick={() => void openChat(null)} disabled={pending}>
          + Новый чат
        </button>
        <nav className="chats" aria-label="Чаты">
          {sessions.map((s) => (
            <button
              key={s.id}
              className={s.id === current ? "chat active" : "chat"}
              onClick={() => void openChat(s.id)}
              disabled={pending}
              title={s.title}
            >
              <span className="chat-title">{s.title || "Пустой чат"}</span>
              <span className="chat-meta">
                {dateFormat.format(new Date(s.updated_at))} · {turnsLabel(s.turns)}
              </span>
            </button>
          ))}
        </nav>
        <button className="link-button" onClick={onOpenJournal}>Лабораторный журнал</button>
        <SyncBadge api={api} onOpen={onOpenCloud} />
        <button className="link-button" onClick={onOpenSettings}>
          Настройки модели
        </button>
        <button className="link-button" onClick={onOpenStatus}>
          Состояние приложения
        </button>
      </aside>

      <main
        className={dragging ? "main dragging" : "main"}
        onDragOver={(e) => {
          e.preventDefault();
          if (!pending) setDragging(true);
        }}
        onDragLeave={(e) => {
          if (e.currentTarget === e.target) setDragging(false);
        }}
        onDrop={onDrop}
      >
        {dragging && <div className="drop-hint">Отпустите файлы — они прикрепятся к сообщению</div>}
        {problem && (
          <div className="problem" role="alert">
            {problem}
          </div>
        )}
        <div className="messages">
          {messages.length === 0 && !pending && (
            <div className="empty">
              <h1>Помощник по заметкам</h1>
              <p>Задайте вопрос по своим записям, сохраните новый факт или разберите вложение.</p>
              <div className="chat-starters" role="group" aria-label="Действия в новом чате">
                <button
                  type="button"
                  disabled={Boolean(input.trim())}
                  onClick={() => {
                    setInput("Найди в заметках ");
                    textArea.current?.focus();
                  }}
                >
                  <strong>Найти в заметках</strong>
                  <span>Получить ответ с указанием источников</span>
                </button>
                <button
                  type="button"
                  disabled={Boolean(input.trim())}
                  onClick={() => {
                    setInput("Запомни, что ");
                    textArea.current?.focus();
                  }}
                >
                  <strong>Записать новое</strong>
                  <span>Создать заметку или дополнить существующую</span>
                </button>
                <button type="button" disabled={drafts.length >= MAX_FILES} onClick={() => fileInput.current?.click()}>
                  <strong>Прикрепить файл</strong>
                  <span>Загрузить фото, PDF или документ</span>
                </button>
              </div>
            </div>
          )}
          {messages.map((message, i) => (
            <MessageView key={i} message={message} busy={pending} onUndo={undo} />
          ))}
          {pending && (
            <div className="msg agent thinking" aria-live="polite">
              Агент думает<span className="dots" />
            </div>
          )}
          <div ref={bottom} />
        </div>
        {drafts.length > 0 && (
          <div className="drafts" aria-label="Прикреплённые файлы">
            {drafts.map((d) => (
              <DraftChip
                key={d.key}
                draft={d}
                api={api}
                onRemove={() => setDrafts((all) => all.filter((x) => x.key !== d.key))}
              />
            ))}
          </div>
        )}
        {learn.length > 0 && (
          <div className="voice-learn" aria-label="Запомнить исправления голоса">
            {learn.map((term) => (
              <div key={term.wrong} className="voice-learn-row">
                <span>
                  Голос: запомнить, что «<b>{term.wrong}</b>» — это «<b>{term.right}</b>»?
                </span>
                <button
                  type="button"
                  className="link-button"
                  onClick={() => {
                    api.voiceAddTerm(term).catch((e: Error) => setProblem(`Не запомнено: ${e.message}`));
                    setLearn((all) => all.filter((t) => t !== term));
                  }}
                >
                  Запомнить
                </button>
                <button
                  type="button"
                  className="link-button"
                  onClick={() => setLearn((all) => all.filter((t) => t !== term))}
                >
                  Не надо
                </button>
              </div>
            ))}
          </div>
        )}
        {(voice.state === "recording" || voice.state === "recognizing" || voice.error) && (
          <div className={voice.error ? "voice-status bad" : "voice-status"} role="status" aria-live="polite">
            {voice.state === "recording" && (
              <>
                <span className="rec-dot" /> Запись {formatElapsed(voice.elapsed)} из {formatElapsed(voice.maxSeconds)} ·
                ■ — распознать, Esc — отменить
              </>
            )}
            {voice.state === "recognizing" && <>Распознаю речь…</>}
            {voice.state !== "recording" && voice.state !== "recognizing" && voice.error && (
              <>
                {voice.error}
                <button type="button" className="link-button" onClick={voice.clearError}>
                  Скрыть
                </button>
              </>
            )}
          </div>
        )}
        <form
          className="composer"
          onSubmit={(event) => {
            event.preventDefault();
            void send();
          }}
        >
          <button
            type="button"
            className="attach"
            title="Прикрепить файлы: фото, PDF, Word, Excel, PowerPoint, HTML"
            onClick={() => fileInput.current?.click()}
            disabled={pending || drafts.length >= MAX_FILES}
          >
            📎
          </button>
          <input
            ref={fileInput}
            type="file"
            multiple
            hidden
            onChange={(e) => {
              addFiles([...(e.target.files ?? [])]);
              e.target.value = "";
            }}
          />
          <textarea
            ref={textArea}
            value={input}
            onChange={(event) => {
              setInput(event.target.value);
              if (!event.target.value.trim()) recognized.current = ""; // стёр всё — сравнивать не с чем
            }}
            onKeyDown={onKeyDown}
            onPaste={onPaste}
            placeholder="Напишите сообщение…"
            aria-label="Сообщение"
            title="Enter — отправить, Shift+Enter — новая строка"
            rows={1}
            autoFocus
          />
          {voice.state !== "off" && (
            <button
              type="button"
              className={voice.state === "recording" ? "voice recording" : "voice"}
              title={
                voice.state === "recording"
                  ? "Закончить и распознать (Esc — отменить)"
                  : "Надиктовать: нажмите, говорите, нажмите ещё раз — текст появится в поле"
              }
              aria-label={voice.state === "recording" ? "Закончить запись" : "Голосовой ввод"}
              onClick={voice.toggle}
              disabled={voice.state === "starting" || voice.state === "recognizing"}
            >
              {voice.state === "recording" ? "■" : voice.state === "recognizing" ? "…" : "🎤"}
            </button>
          )}
          <button
            type="submit"
            disabled={!canSend}
            title={notReady ? "Файлы ещё разбираются" : failed ? "Уберите файлы с ошибкой" : undefined}
          >
            Отправить
          </button>
        </form>
      </main>
    </div>
  );
}

function DraftChip({ draft, api, onRemove }: { draft: Draft; api: Api; onRemove: () => void }) {
  const att = draft.att;
  let status: string;
  let tone = "";
  if (draft.uploading) status = "загружаю…";
  else if (draft.error) [status, tone] = [draft.error, "bad"];
  else if (!att) status = "";
  else if (att.status === "processing") status = "разбираю…";
  else if (att.status === "error") [status, tone] = [att.error ?? "ошибка", "bad"];
  else {
    const pages = att.pages > 1 ? ` · ${att.pages} стр.` : "";
    status = `${KIND_TEXT[att.kind] ?? att.kind} · ${METHOD_TEXT[att.method ?? ""] ?? att.method}${pages} · ${att.chars.toLocaleString("ru-RU")} симв.`;
    tone = att.warnings.length ? "warn" : "ok";
  }
  const title = att
    ? [`${att.name}, ${sizeText(att.size)}`, att.seconds ? `разобран за ${att.seconds.toFixed(1)} с` : "", ...att.warnings]
        .filter(Boolean)
        .join("\n")
    : draft.name;
  return (
    <div className={`draft ${tone}`} title={title}>
      <span className="draft-name">{draft.name}</span>
      <span className="draft-status">
        {(draft.uploading || att?.status === "processing") && <span className="dots" />}
        {status}
      </span>
      {att?.status === "ready" && (
        <button
          type="button"
          className="draft-peek"
          title="Показать текст, который увидит агент"
          onClick={async () => {
            const { markdown } = await api.attachmentText(att.id);
            window.alert(markdown.length > 3000 ? markdown.slice(0, 3000) + "\n\n[…]" : markdown);
          }}
        >
          текст
        </button>
      )}
      <button type="button" className="draft-remove" onClick={onRemove} aria-label={`Убрать ${draft.name}`}>
        ×
      </button>
    </div>
  );
}

function MessageView({
  message,
  busy,
  onUndo,
}: {
  message: Message;
  busy: boolean;
  onUndo: (n: number, files: string[]) => void;
}) {
  // Текст — только текстом, не HTML: в ответ попадает содержимое заметок,
  // и так никакой <script> из них не выполнится (React экранирует сам).
  if (message.kind === "user")
    return (
      <div className="msg user">
        {message.text}
        {message.files.length > 0 && (
          <div className="msg-files">
            {message.files.map((name) => (
              <span key={name} className="file-chip">
                📎 {name}
              </span>
            ))}
          </div>
        )}
      </div>
    );
  if (message.kind === "error")
    return (
      <div className="msg error" role="alert">
        {message.text}
      </div>
    );
  const hasMeta =
    message.sources.length > 0 ||
    message.changed.length > 0 ||
    message.saved.length > 0 ||
    message.seconds !== undefined ||
    message.undone;
  return (
    <div className="msg agent">
      <div className="text">{message.text}</div>
      {hasMeta && (
        <div className="meta">
          {message.sources.length > 0 && (
            <div>
              <span className="label">Источники:</span>
              {message.sources.map((path) => (
                <code key={path}>{path}</code>
              ))}
            </div>
          )}
          {message.changed.length > 0 && (
            <div className={message.undone ? "changed undone" : "changed"}>
              <span className="label">Изменены:</span>
              {message.changed.map((path) => (
                <code key={path}>{path}</code>
              ))}
              {message.canUndo && message.n !== undefined && (
                <button
                  className="undo"
                  disabled={busy}
                  onClick={() => onUndo(message.n!, message.changed)}
                  title="Откатить правку агента в этом ответе"
                >
                  Отменить
                </button>
              )}
            </div>
          )}
          {message.saved.length > 0 && (
            <div className={message.undone ? "saved undone" : "saved"}>
              <span className="label">Вложения сохранены:</span>
              {message.saved.map((a) => (
                <code key={a.path} title={`полный текст — ${a.path}.md`}>
                  {a.path}
                </code>
              ))}
            </div>
          )}
          {message.undone && <div className="undone-note">Правка отменена — файлы вернулись как были.</div>}
          {message.undoError && <div className="undo-error">Не отменено: {message.undoError}</div>}
          {message.seconds !== undefined && (
            <div className="time">{message.seconds.toFixed(1).replace(".", ",")} с</div>
          )}
        </div>
      )}
    </div>
  );
}
