// Состояние приложения: запуск (развёртывание среды, ошибка бэкенда), время
// запуска, версии, модель, проверка docling. При запуске — вместо чата,
// потом — по кнопке «Состояние приложения».

import { useState } from "react";

import type { BackendState } from "../shared/types";
import type { Api, BackendInfo, DoclingCheck } from "./api";

const STATUS_TEXT: Record<BackendState["status"], string> = {
  unpacking: "Первый запуск: разворачиваю среду…",
  starting: "Запускается…",
  ready: "Готов",
  restarting: "Перезапускается…",
  failed: "Ошибка",
  stopped: "Остановлен",
};

const MODE_TEXT: Record<BackendState["mode"], string> = {
  portable: "portable",
  unpacked: "распакованная сборка",
  dev: "из исходников",
};

function seconds(value: number | undefined): string {
  return value === undefined ? "—" : `${value.toFixed(2).replace(".", ",")} с`;
}

export function Status({
  backend,
  api,
  info,
  infoError,
  onBack,
  onOpenJournal,
}: {
  backend: BackendState;
  api?: Api;
  info?: BackendInfo;
  infoError?: string;
  onBack?: () => void;
  onOpenJournal?: () => void;
}) {
  const [docling, setDocling] = useState<DoclingCheck>();
  const [doclingError, setDoclingError] = useState<string>();
  const [doclingBusy, setDoclingBusy] = useState(false);

  async function runDocling() {
    if (!api) return;
    setDoclingBusy(true);
    setDoclingError(undefined);
    setDocling(undefined);
    try {
      setDocling(await api.checkDocling());
    } catch (e) {
      setDoclingError((e as Error).message);
    } finally {
      setDoclingBusy(false);
    }
  }

  const t = backend.timings;
  return (
    <main className="page">
      <header>
        {onBack && (
          <button className="link-button back" onClick={onBack}>
            ← К чату
          </button>
        )}
        <h1>AgentRAG</h1>
        {onOpenJournal && <button className="link-button" onClick={onOpenJournal}>Лабораторный журнал</button>}
        <p className="muted">
          Режим: {MODE_TEXT[backend.mode]} · данные: <code>{backend.dataDir}</code>
        </p>
        {backend.runtimeLocal && (
          <p className="muted">
            Программа запущена с флешки или сетевого диска, поэтому встроенная среда (~1,5 ГБ) развёрнута на этом
            компьютере — <code>{backend.runtimeDir}</code>: с флешки она разворачивалась бы часами. Заметки, чаты и
            настройки — на флешке. Папку среды можно удалить, при следующем запуске она развернётся заново.
          </p>
        )}
      </header>

      <section className="card">
        <h2>
          Бэкенд <span className={`pill pill-${backend.status}`}>{STATUS_TEXT[backend.status]}</span>
        </h2>
        {backend.error && <p className="error">{backend.error}</p>}
        {backend.status === "unpacking" && (
          <div className="unpack">
            <p className="muted">
              Встроенный Python, модели и git разворачиваются в папку данных рядом с программой. Это нужно один раз —
              следующие запуски будут быстрыми.
            </p>
            <progress max={100} value={backend.unpackPercent ?? 0} /> {backend.unpackPercent ?? 0}%
          </div>
        )}
        <dl className="grid">
          <dt>Развёртывание среды</dt>
          <dd>{t.unpackS === undefined ? "не понадобилось" : seconds(t.unpackS)}</dd>
          <dt>Electron готов</dt>
          <dd>{seconds(t.appReadyS)}</dd>
          <dt>Окно показано</dt>
          <dd>{seconds(t.windowShownS)}</dd>
          <dt>Бэкенд готов</dt>
          <dd>{seconds(t.backendReadyS)}</dd>
          <dt>Из них агент и индекс</dt>
          <dd>{seconds(info?.timings.open_runtime_s)}</dd>
        </dl>
        <p className="muted small">
          Время — от запуска процесса Electron. Распаковка portable-exe идёт раньше и сюда не входит.
        </p>
      </section>

      {infoError && <p className="error">Сведения о бэкенде: {infoError}</p>}
      {info && (
        <section className="card">
          <h2>Внутри</h2>
          <dl className="grid">
            <dt>Модель</dt>
            <dd>
              {info.llm.chat_model} · <code>{info.llm.base_url}</code>
            </dd>
            <dt>Ключ</dt>
            <dd>{info.llm.configured ? "сохранён" : "не введён"}</dd>
            <dt>Агент</dt>
            <dd>{info.llm.agent_ready ? "готов" : (info.llm.error ?? "не запущен")}</dd>
            <dt>Python</dt>
            <dd>{info.python}</dd>
            {Object.entries(info.packages).map(([name, version]) => (
              <Row key={name} name={name} value={version ?? "нет"} />
            ))}
            <dt>Модели docling</dt>
            <dd>{info.docling_models ? "на месте" : "нет"}</dd>
            <dt>Голосовой ввод</dt>
            <dd>
              {info.voice.available
                ? `${info.voice.model}, ${info.voice.loaded ? "загружена" : "загрузится по нажатию 🎤"}`
                : "модели нет в сборке"}
              {info.voice.error && ` · ошибка: ${info.voice.error}`}
            </dd>
          </dl>
        </section>
      )}

      {api && (
        <section className="card">
          <h2>Docling</h2>
          <p className="muted">
            Разбирает встроенный PDF (заголовки, таблица, две колонки) отдельным процессом, без сети — так будут
            разбираться вложения.
          </p>
          <button onClick={runDocling} disabled={backend.status !== "ready" || doclingBusy}>
            {doclingBusy ? "Разбираю…" : "Проверить docling"}
          </button>
          {doclingError && <p className="error">{doclingError}</p>}
          {docling && (
            <>
              <p>
                Готово за {seconds(docling.total_s)}: загрузка docling и torch {seconds(docling.import_s)}, разбор{" "}
                {seconds(docling.convert_s)}.
              </p>
              <pre className="markdown">{docling.markdown}</pre>
            </>
          )}
        </section>
      )}
    </main>
  );
}

function Row({ name, value }: { name: string; value: string }) {
  return (
    <>
      <dt>{name}</dt>
      <dd>{value}</dd>
    </>
  );
}
