// Всё общение окна с бэкендом; формы ответов повторяют модели из
// backend/src/agent_rag/desktop/server.py. Адрес и токен запуска окно
// получает от main через preload; токен уходит в каждом запросе.

import type { BackendState } from "../shared/types";

export interface BackendInfo {
  python: string;
  platform: string;
  data_dir: string;
  runtime_dir: string | null;
  timings: Record<string, number>;
  llm: { configured: boolean; base_url: string; chat_model: string; agent_ready: boolean; error: string | null };
  packages: Record<string, string | null>;
  docling_models: boolean;
  voice: VoiceStatus;
}

export interface DoclingCheck {
  status: string;
  import_s: number;
  convert_s: number;
  total_s: number;
  markdown: string;
}

export interface KeyCheck {
  ok: boolean;
  detail: string;
  models: string[];
}

export interface SessionInfo {
  id: string;
  created_at: string;
  updated_at: string;
  title: string; // первое сообщение; у пустого чата — ""
  turns: number;
}

/** Вложение хода: path — куда код сохранил оригинал; null — в заметки не попало. */
export interface AttachmentRef {
  name: string;
  path: string | null;
}

export interface Turn {
  n: number;
  at: string;
  user: string;
  answer: string;
  sources: string[];
  changed_files: string[];
  can_undo: boolean;
  undone: boolean;
  attachments: AttachmentRef[];
}

/** Вложение во входящих — backend/src/agent_rag/ingest/store.py, AttachmentInfo. */
export interface Attachment {
  id: string;
  name: string;
  kind: string;
  size: number;
  status: "processing" | "ready" | "error";
  error: string | null;
  method: string | null;
  pages: number;
  chars: number;
  seconds: number;
  warnings: string[];
}

export interface Answer {
  n: number;
  answer: string;
  sources: string[];
  changed_files: string[];
  can_undo: boolean;
  model_calls: number;
  seconds: number;
  attachments: AttachmentRef[];
}

export interface Undo {
  n: number;
  commit: string | null;
  files: string[];
}

/** Профиль запроса к модели — backend/src/agent_rag/settings.py, RequestProfile. null — не передавать. */
export interface RequestProfile {
  name: string;
  context_window: number;
  safety_margin: number;
  max_tokens: number | null;
  temperature: number | null;
  top_p: number | null;
  top_k: number;
  repetition_penalty: number | null;
  presence_penalty: number | null;
  thinking: "off" | "on" | "request";
  structured_output: "json_object" | "json_schema";
  parallel_tool_calls: boolean;
}

export interface LlmChoice {
  base_url: string;
  chat_model: string;
  profile: string;
}

export interface ModelSettings {
  llm: LlmChoice;
  profiles: Record<string, RequestProfile>;
  builtin: Record<string, RequestProfile>;
  key_saved: boolean;
}

/** Раздел «Облако» — backend/src/agent_rag/desktop/user_settings.py, SyncIn. Пароль — не здесь. */
export interface SyncSettings {
  enabled: boolean;
  base_url: string;
  folder: string;
  username: string;
  interval_s: number;
}

/** GET /api/sync: настройки и как прошла последняя синхронизация. */
export interface SyncStatus {
  settings: SyncSettings;
  password_saved: boolean;
  agent_ready: boolean;
  configured: boolean;
  enabled: boolean;
  running?: boolean;
  last_at?: string | null;
  last_ok_at?: string | null;
  ok?: boolean | null;
  summary?: string;
  error?: string;
  conflicts?: string[];
  /** проход остановлен: удалил бы слишком много — ждёт «да» */
  mass_delete?: { local: number; remote: number } | null;
}

export interface SyncReport {
  summary: string;
  uploaded: string[];
  downloaded: string[];
  deleted_local: string[];
  deleted_remote: string[];
  conflicts: string[];
  skipped: string[];
  errors: string[];
}

/** Голосовой ввод — backend/src/agent_rag/voice/service.py, VoiceService.status. */
export interface VoiceStatus {
  available: boolean; // модель есть в сборке
  loaded: boolean;
  loading: boolean;
  model: string;
  max_seconds: number;
  error: string | null;
}

/** Замена для словаря голоса: как распознаётся → как правильно. */
export interface VoiceTerm {
  wrong: string;
  right: string;
}

export interface VoiceText {
  text: string;
  audio_s: number;
  seconds: number;
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
  }
}

export type JournalProfile = "manager" | "worker";

export interface JournalFields {
  title: string;
  reference: string;
  date: string;
  observation: string;
  result: string;
}

export interface JournalEntry extends JournalFields {
  id: string;
  revision: string;
  task_id: string | null;
  source: { name: string; filename: string } | null;
}

export interface JournalTask {
  id: string;
  title: string;
  reference: string;
  description: string;
  created: string;
  entry_id: string | null;
}

export interface JournalReport {
  rows: { issued: string; reference: string; title: string; completed: boolean; entry_date: string | null; result: string; source: string }[];
  total: number;
  completed: number;
  waiting: number;
  without_result: number;
  unreadable: { entries: number; tasks: number };
  csv: string;
}

export type Api = ReturnType<typeof createApi>;

export function createApi(backend: BackendState) {
  async function request(method: "GET" | "POST", path: string, body?: unknown, raw?: Blob): Promise<Response> {
    // FastAPI отвечает на ошибку проверки полей списком — склеиваем его в строку
    const describe = (detail: unknown): string | undefined =>
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((d: { loc?: unknown[]; msg?: string }) => `${(d.loc ?? []).slice(-1)}: ${d.msg}`).join("; ")
          : undefined;
    if (backend.status !== "ready" || !backend.url || !backend.token) {
      throw new ApiError("бэкенд ещё не готов");
    }
    let res: Response;
    try {
      res = await fetch(`${backend.url}${path}`, {
        method,
        headers: {
          Authorization: `Bearer ${backend.token}`,
          // Content-Type: application/json обязателен: без него API отказывает (защита от CSRF)
          // файл — телом как есть (application/octet-stream), остальное — JSON
          ...(method === "POST" ? { "Content-Type": raw ? "application/octet-stream" : "application/json" } : {}),
        },
        body: method === "POST" ? (raw ?? JSON.stringify(body ?? {})) : undefined,
      });
    } catch {
      throw new ApiError("нет связи с бэкендом — он перезапускается?");
    }
    if (!res.ok) {
      let detail = `ошибка ${res.status}`;
      try {
        const data = (await res.json()) as { detail?: unknown };
        detail = describe(data.detail) ?? detail;
      } catch {
        // тело не JSON — оставляем код ответа
      }
      throw new ApiError(detail, res.status);
    }
    return res;
  }

  async function call<T>(method: "GET" | "POST", path: string, body?: unknown, raw?: Blob): Promise<T> {
    return (await (await request(method, path, body, raw)).json()) as T;
  }

  return {
    info: () => call<BackendInfo>("GET", "/api/info"),
    checkDocling: () => call<DoclingCheck>("POST", "/api/diagnostics/docling"),
    checkKey: (key: string, target?: { base_url: string; chat_model: string }) =>
      call<KeyCheck>("POST", "/api/setup/check-key", { key, ...target }),
    getSettings: () => call<ModelSettings>("GET", "/api/settings"),
    saveSettings: (s: { llm: LlmChoice; profiles: Record<string, RequestProfile> }) =>
      call<{ saved: boolean }>("POST", "/api/settings", s),
    listModels: (baseUrl: string) =>
      call<{ models: string[] }>("GET", `/api/llm/models?base_url=${encodeURIComponent(baseUrl)}`),
    listSessions: () => call<SessionInfo[]>("GET", "/api/sessions"),
    newSession: () => call<SessionInfo>("POST", "/api/sessions"),
    getSession: (id: string) => call<{ id: string; turns: Turn[] }>("GET", `/api/sessions/${id}`),
    send: (id: string, text: string, attachments: string[] = []) =>
      call<Answer>("POST", `/api/sessions/${id}/messages`, { text, attachments }),
    upload: (file: File) =>
      call<Attachment>("POST", `/api/attachments?name=${encodeURIComponent(file.name)}`, undefined, file),
    attachment: (id: string) => call<Attachment>("GET", `/api/attachments/${id}`),
    attachmentText: (id: string) => call<{ markdown: string }>("GET", `/api/attachments/${id}/text`),
    journal: () => call<{ entries: JournalEntry[]; tasks: JournalTask[]; unreadable: { entries: number; tasks: number } }>("GET", "/api/journal"),
    journalReport: (period: { from_date: string | null; to_date: string | null; time_zone: string }) =>
      call<JournalReport>("POST", "/api/journal/report", { ...period, profile: "manager" }),
    assignJournalTask: (task: Pick<JournalTask, "title" | "reference" | "description">, profile: JournalProfile) =>
      call<JournalTask>("POST", "/api/journal/tasks", { ...task, profile }),
    saveJournalEntry: (entry: JournalFields & {
      profile: JournalProfile; task_id?: string; attachment_id?: string; revision?: string;
    }, id?: string) => call<JournalEntry>("POST", id ? `/api/journal/entries/${id}` : "/api/journal/entries", entry),
    journalDraft: (id: string, profile: JournalProfile) =>
      call<Omit<JournalFields, "date"> & { date: string | null }>("POST", "/api/journal/draft", { attachment_id: id, profile }),
    journalSource: async (id: string) => (await request("GET", `/api/journal/entries/${id}/source`)).blob(),
    voiceStatus: () => call<VoiceStatus>("GET", "/api/voice"),
    voicePrepare: () => call<VoiceStatus>("POST", "/api/voice/prepare"),
    voiceTranscribe: (wav: Blob) => call<VoiceText>("POST", "/api/voice/transcribe", undefined, wav),
    voiceCorrections: (recognized: string, sent: string) =>
      call<{ proposals: VoiceTerm[] }>("POST", "/api/voice/corrections", { recognized, sent }),
    voiceAddTerm: (term: VoiceTerm) => call<{ added: boolean }>("POST", "/api/voice/terms", term),
    syncStatus: () => call<SyncStatus>("GET", "/api/sync"),
    syncRun: (confirmDelete = false) => call<SyncReport>("POST", "/api/sync/run", { confirm_delete: confirmDelete }),
    syncCheck: (s: { base_url: string; folder: string; username: string; password: string }) =>
      call<{ ok: boolean; message: string; folder_exists?: boolean }>("POST", "/api/sync/check", s),
    saveSyncSettings: (s: SyncSettings) => call<{ saved: boolean }>("POST", "/api/settings/sync", s),
    undo: (id: string, n: number) => call<Undo>("POST", `/api/sessions/${id}/turns/${n}/undo`),
  };
}
