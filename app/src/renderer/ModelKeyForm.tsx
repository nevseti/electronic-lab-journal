import { useState, type FormEvent } from "react";

import type { Api, LlmChoice } from "./api";

export function ModelKeyForm({ api, target, onCancel }: {
  api: Api;
  target: Pick<LlmChoice, "base_url" | "chat_model">;
  onCancel?: () => void;
}) {
  const [key, setKey] = useState("");
  const [shown, setShown] = useState(false);
  const [busy, setBusy] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [model, setModel] = useState("");
  const [message, setMessage] = useState<{ text: string; error?: boolean }>();

  async function submit(event: FormEvent) {
    event.preventDefault();
    const value = key.trim();
    if (!value || busy) return;
    setBusy(true);
    setMessage(undefined);
    const choice = { base_url: target.base_url, chat_model: model || target.chat_model };
    try {
      const check = await api.checkKey(value, choice);
      if (!check.ok) {
        setModels(check.models);
        setModel("");
        setMessage({ text: check.detail, error: !check.models.length });
        return;
      }
      if (choice.chat_model !== target.chat_model) {
        const current = await api.getSettings();
        await api.saveSettings({ llm: { ...current.llm, ...choice }, profiles: current.profiles });
      }
      setMessage({ text: "Ключ принят. Запускаю агента…" });
      await window.agent.saveApiKey(value);
      setKey("");
    } catch (error) {
      setMessage({ text: (error as Error).message, error: true });
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className={onCancel ? undefined : "card setup"} onSubmit={submit}>
      {!onCancel && <label htmlFor="api-key">API-ключ для <code>{target.base_url}</code></label>}
      <div className={onCancel ? "inline" : "key-row"}>
        <input
          id="api-key"
          aria-label="API-ключ"
          type={shown ? "text" : "password"}
          value={key}
          onChange={(e) => {
            setKey(e.target.value);
            setModels([]);
            setModel("");
            setMessage(undefined);
          }}
          disabled={busy}
          autoComplete="off"
          spellCheck={false}
          autoFocus
        />
        {!onCancel && <button type="button" className="secondary" onClick={() => setShown((s) => !s)}>
          {shown ? "Скрыть" : "Показать"}
        </button>}
      </div>
      {message && <p className={message.error ? "error" : "ok"} role={message.error ? "alert" : "status"}>{message.text}</p>}
      {models.length > 0 && (
        <label>
          Модель для нового ключа
          <select id="model-for-key" value={model} onChange={(e) => setModel(e.target.value)} disabled={busy} required>
            <option value="" disabled>Выберите модель</option>
            {models.map((item) => <option key={item} value={item}>{item}</option>)}
          </select>
        </label>
      )}
      <div className="inline">
        <button type="submit" disabled={busy || !key.trim() || (models.length > 0 && !model)}>
          {busy ? "Проверяю…" : models.length ? "Сохранить модель и ключ" : "Проверить и сохранить"}
        </button>
        {onCancel && <button type="button" className="secondary" disabled={busy} onClick={onCancel}>Отмена</button>}
      </div>
      {!onCancel && <p className="muted small">
        Ключ хранится в папке данных рядом с программой, зашифрованным средствами Windows.
      </p>}
    </form>
  );
}
