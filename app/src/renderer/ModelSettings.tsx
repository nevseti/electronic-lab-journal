// Страница «Модель»: подключение к серверу моделей и профили параметров
// запроса — по образцу страницы настроек с фото руководителя. Сохраняется
// общей кнопкой внизу: бэкенд пишет settings.json, Electron перезапускает
// бэкенд, и новые значения начинают действовать.
//
// Почему у каждого параметра такое значение — Dev/ARCHITECTURE.md,
// «Параметры LLM»; подсказки у полей — короткая версия.

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";

import { ModelKeyForm } from "./ModelKeyForm";

import type { BackendState } from "../shared/types";
import type { Api, LlmChoice, ModelSettings as Loaded, RequestProfile } from "./api";

type Form = { llm: LlmChoice; profiles: Record<string, RequestProfile> };

const THINKING: Record<RequestProfile["thinking"], string> = {
  off: "Выключен",
  on: "Включён",
  request: "Определяется вызовом",
};

const OUTPUT: Record<RequestProfile["structured_output"], string> = {
  json_object: "JSON-объект",
  json_schema: "Строгая схема (XGrammar)",
};

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T;
const fmt = (n: number | null) => (n === null ? "" : String(n).replace(".", ","));

const KEY_SOURCE: Record<BackendState["keySource"], string> = {
  saved: "сохранён, зашифрован",
  env: "из переменной окружения LLM_API_KEY (для разработки)",
  none: "не задан",
};

export function ModelSettings({
  api,
  keySource,
  onBack,
}: {
  api: Api;
  keySource: BackendState["keySource"];
  onBack: () => void;
}) {
  const [loaded, setLoaded] = useState<Loaded>();
  const [form, setForm] = useState<Form>();
  const [selected, setSelected] = useState<string>();
  const [models, setModels] = useState<string[]>([]);
  const [modelsError, setModelsError] = useState<string>();
  const [problem, setProblem] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [note, setNote] = useState<string>();

  const load = useCallback(async () => {
    const s = await api.getSettings();
    setLoaded(s);
    setForm({ llm: clone(s.llm), profiles: clone(s.profiles) });
    setSelected(s.llm.profile);
  }, [api]);

  const refreshModels = useCallback(
    async (baseUrl: string) => {
      setModelsError(undefined);
      try {
        setModels((await api.listModels(baseUrl)).models);
      } catch (e) {
        setModelsError((e as Error).message);
      }
    },
    [api],
  );

  useEffect(() => {
    load().catch((e: Error) => setProblem(e.message));
  }, [load]);
  useEffect(() => {
    if (loaded) void refreshModels(loaded.llm.base_url);
  }, [loaded, refreshModels]);

  const dirty = useMemo(
    () => !!loaded && !!form && JSON.stringify(form) !== JSON.stringify({ llm: loaded.llm, profiles: loaded.profiles }),
    [loaded, form],
  );

  if (!loaded || !form || !selected) {
    return (
      <main className="page">
        <button className="link-button back" onClick={onBack}>
          ← К чату
        </button>
        {problem ? <p className="error">{problem}</p> : <p className="muted">Загружаю настройки…</p>}
      </main>
    );
  }

  const profile = form.profiles[selected];
  const builtin = loaded.builtin[selected];
  const setLlm = (patch: Partial<LlmChoice>) => setForm({ ...form, llm: { ...form.llm, ...patch } });
  const setProfile = (patch: Partial<RequestProfile>) =>
    setForm({ ...form, profiles: { ...form.profiles, [selected]: { ...profile, ...patch } } });

  function addProfile() {
    const id = `custom-${Date.now().toString(36)}`;
    setForm({ ...form!, profiles: { ...form!.profiles, [id]: { ...profile, name: `Копия: ${profile.name}` } } });
    setSelected(id);
  }

  function deleteProfile() {
    const rest = { ...form!.profiles };
    delete rest[selected!];
    const fallback = form!.llm.profile === selected ? "agent" : form!.llm.profile;
    setForm({ llm: { ...form!.llm, profile: fallback }, profiles: rest });
    setSelected(fallback);
  }

  async function save() {
    setSaving(true);
    setProblem(undefined);
    setNote(undefined);
    try {
      await api.saveSettings(form!);
      setNote("Сохранено. Перезапускаю агента, чтобы применить…");
      // Бэкенд перезапустится с новым settings.json; окно на это время покажет
      // состояние запуска и вернётся сюда
      await window.agent.restartBackend();
    } catch (e) {
      setProblem((e as Error).message);
      setNote(undefined);
    } finally {
      setSaving(false);
    }
  }

  const margin = profile.safety_margin || Math.ceil((profile.context_window * 3) / 100);
  const modelOptions = models.includes(form.llm.chat_model) ? models : [form.llm.chat_model, ...models];

  return (
    <main className="page settings-page">
      <button className="link-button back" onClick={onBack}>
        ← К чату
      </button>
      <h1>Модель</h1>
      <p className="muted">Подключение языковой модели и параметры выполнения запросов агента.</p>

      <section className="card">
        <h2>Подключение</h2>
        <Row label="LLM Endpoint (OpenAI-совместимый)">
          <input value={form.llm.base_url} onChange={(e) => setLlm({ base_url: e.target.value.trim() })} spellCheck={false} />
        </Row>
        <Row label="API-ключ">
          <KeyReplace api={api} target={loaded.llm} status={KEY_SOURCE[keySource]} blocked={dirty} />
        </Row>
        <Row
          label="Модель"
          hint={
            modelsError ??
            "Окно контекста каталог моделей нашему ключу не показывает (/model/info — 403) — оно задаётся в профиле."
          }
          hintIsError={!!modelsError}
        >
          <div className="inline">
            <select value={form.llm.chat_model} onChange={(e) => setLlm({ chat_model: e.target.value })}>
              {modelOptions.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            <button type="button" className="secondary" onClick={() => void refreshModels(form.llm.base_url)} title="Обновить список моделей">
              ⟳
            </button>
          </div>
        </Row>
      </section>

      <section className="card">
        <h2>
          Профили API-запросов
          <span className="spacer" />
          <button type="button" className="secondary small-button" onClick={addProfile} title="Новый профиль — копия текущего">
            +
          </button>
          <button
            type="button"
            className="secondary small-button"
            onClick={deleteProfile}
            disabled={!!builtin}
            title={builtin ? "Встроенный профиль удалить нельзя — можно сбросить" : "Удалить профиль"}
          >
            🗑
          </button>
        </h2>
        <Row label="Активный профиль" hint="Этот профиль агент использует для всех запросов к модели.">
          <select value={form.llm.profile} onChange={(e) => setLlm({ profile: e.target.value })}>
            {Object.entries(form.profiles).map(([id, p]) => (
              <option key={id} value={id}>
                {p.name}
              </option>
            ))}
          </select>
        </Row>
        <Row label="Редактировать профиль">
          <select value={selected} onChange={(e) => setSelected(e.target.value)}>
            {Object.entries(form.profiles).map(([id, p]) => (
              <option key={id} value={id}>
                {p.name}
                {id === form.llm.profile ? " — активный" : ""}
              </option>
            ))}
          </select>
        </Row>
        <Row label="Название профиля">
          <input value={profile.name} onChange={(e) => setProfile({ name: e.target.value })} />
        </Row>

        <div className="param-grid">
          <NumberField
            key={`${selected}-cw`}
            label="Окно контекста"
            value={profile.context_window}
            integer
            required
            onChange={(v) => setProfile({ context_window: v ?? 131072 })}
            hint="Сколько токенов модель обрабатывает за запрос: вход и ответ вместе. На сервере — 131 072."
          />
          <NumberField
            key={`${selected}-mt`}
            label="Максимум ответа"
            value={profile.max_tokens}
            integer
            onChange={(v) => setProfile({ max_tokens: v })}
            hint="Потолок длины ответа. Ответ агента — JSON на 2–4 тыс. токенов; потолок — на случай зацикливания. Пусто — не передавать."
          />
          <NumberField
            key={`${selected}-sm`}
            label="Страховой запас токенов"
            value={profile.safety_margin}
            integer
            required
            onChange={(v) => setProfile({ safety_margin: v ?? 0 })}
            hint={`Поправка на неточный подсчёт токенов. 0 — 3% окна (сейчас ${margin.toLocaleString("ru-RU")}). Не помещается — ответ урезается.`}
          />
          <NumberField
            key={`${selected}-t`}
            label="Температура"
            value={profile.temperature}
            onChange={(v) => setProfile({ temperature: v })}
            hint="Случайность выбора слов: 0 — всегда самое вероятное. Агенту нужна точность (дословные правки, JSON). Пусто — умолчание сервера."
          />
          <NumberField
            key={`${selected}-tp`}
            label="Top P"
            value={profile.top_p}
            onChange={(v) => setProfile({ top_p: v })}
            hint="Отбросить маловероятный «хвост» вариантов. 0,8 — как рекомендует Qwen без рассуждений."
          />
          <NumberField
            key={`${selected}-tk`}
            label="Top K (0 — не передавать)"
            value={profile.top_k}
            integer
            required
            onChange={(v) => setProfile({ top_k: v ?? 0 })}
            hint="Не больше K вариантов слова на каждом шаге."
          />
          <NumberField
            key={`${selected}-rp`}
            label="Штраф за повторение"
            value={profile.repetition_penalty}
            onChange={(v) => setProfile({ repetition_penalty: v })}
            hint="Больше 1 — штраф словам, уже бывшим во входе. Вредно: правка обязана дословно повторить текст заметки. Оставить 1."
          />
          <NumberField
            key={`${selected}-pp`}
            label="Штраф за присутствие"
            value={profile.presence_penalty}
            onChange={(v) => setProfile({ presence_penalty: v })}
            hint="Больше 0 — штраф повторам в ответе. Вредно для правок: новый текст содержит старый. Оставить 0."
          />
        </div>

        <Row
          label="Режим размышления"
          hint="Выключен — замер agent-rag: качество не хуже, в 3–4 раза быстрее. «Определяется вызовом» — по настройкам агента для каждого вызова."
        >
          <select value={profile.thinking} onChange={(e) => setProfile({ thinking: e.target.value as RequestProfile["thinking"] })}>
            {Object.entries(THINKING).map(([v, label]) => (
              <option key={v} value={v}>
                {label}
              </option>
            ))}
          </select>
        </Row>
        <Row
          label="Формат итогового ответа"
          hint="JSON-объект — модель пишет JSON сама. Строгая схема — форму ответа гарантирует грамматика сервера (XGrammar)."
        >
          <select
            value={profile.structured_output}
            onChange={(e) => setProfile({ structured_output: e.target.value as RequestProfile["structured_output"] })}
          >
            {Object.entries(OUTPUT).map(([v, label]) => (
              <option key={v} value={v}>
                {label}
              </option>
            ))}
          </select>
        </Row>
        <label className="check">
          <input
            type="checkbox"
            checked={profile.parallel_tool_calls}
            onChange={(e) => setProfile({ parallel_tool_calls: e.target.checked })}
          />
          Разрешать параллельные вызовы инструментов
          <span className="muted small"> — без них сервер отдаёт только первый поиск из нескольких (проверено)</span>
        </label>
        {builtin && (
          <button
            type="button"
            className="link-button"
            onClick={() => setProfile(clone(builtin))}
            disabled={JSON.stringify(profile) === JSON.stringify(builtin)}
          >
            Сбросить профиль к встроенным значениям
          </button>
        )}
      </section>

      <div className="save-bar">
        <span className={problem ? "error" : "muted"}>
          {problem ?? note ?? (dirty ? "Есть несохранённые изменения" : "Все изменения сохранены")}
        </span>
        <span className="spacer" />
        <button type="button" className="secondary" disabled={!dirty || saving} onClick={() => void load()}>
          Отменить
        </button>
        <button type="button" disabled={!dirty || saving} onClick={() => void save()}>
          {saving ? "Сохраняю…" : "Сохранить"}
        </button>
      </div>
    </main>
  );
}

export function Row({
  label,
  hint,
  hintIsError,
  children,
}: {
  label: string;
  hint?: string;
  hintIsError?: boolean;
  children: ReactNode;
}) {
  return (
    <div className="row">
      <div className="row-label">{label}</div>
      <div className="row-control">
        {children}
        {hint && <div className={hintIsError ? "hint error" : "hint"}>{hint}</div>}
      </div>
    </div>
  );
}

/** Число с запятой или точкой; пусто — null («не передавать»), если поле не обязательное. */
function NumberField({
  label,
  value,
  onChange,
  hint,
  integer,
  required,
}: {
  label: string;
  value: number | null;
  onChange: (v: number | null) => void;
  hint: string;
  integer?: boolean;
  required?: boolean;
}) {
  const [text, setText] = useState(fmt(value));
  const [bad, setBad] = useState(false);

  function commit(raw: string) {
    setText(raw);
    const trimmed = raw.trim().replace(",", ".");
    if (trimmed === "") {
      setBad(!!required);
      if (!required) onChange(null);
      return;
    }
    const n = Number(trimmed);
    const ok = Number.isFinite(n) && (!integer || Number.isInteger(n));
    setBad(!ok);
    if (ok) onChange(n);
  }

  return (
    <label className="param">
      <span className="param-label">{label}</span>
      <input
        value={text}
        inputMode={integer ? "numeric" : "decimal"}
        onChange={(e) => commit(e.target.value)}
        className={bad ? "invalid" : undefined}
        placeholder={required ? undefined : "не передавать"}
      />
      <span className="hint">{hint}</span>
    </label>
  );
}

/** Замена ключа для сохранённого подключения. */
function KeyReplace({
  api,
  target,
  status,
  blocked,
}: {
  api: Api;
  target: LlmChoice;
  status: string;
  blocked: boolean;
}) {
  const [open, setOpen] = useState(false);
  if (!open) {
    return (
      <div className="inline">
        <span className="muted">{status}</span>
        <button
          type="button"
          className="secondary"
          disabled={blocked}
          title={blocked ? "Сначала сохраните или отмените изменения на странице" : undefined}
          onClick={() => setOpen(true)}
        >
          Заменить…
        </button>
      </div>
    );
  }

  return <ModelKeyForm api={api} target={target} onCancel={() => setOpen(false)} />;
}
