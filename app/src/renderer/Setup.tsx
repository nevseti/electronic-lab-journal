// Мастер первого запуска: ключ к серверу моделей. Бэкенд проверяет ключ (не
// сохраняя), main шифрует и сохраняет его и перезапускает бэкенд с ним.

import { ModelKeyForm } from "./ModelKeyForm";

import type { Api } from "./api";

export function Setup({
  api,
  baseUrl,
  model,
  onOpenStatus,
  onOpenJournal,
}: {
  api: Api;
  baseUrl: string;
  model: string;
  onOpenStatus: () => void;
  onOpenJournal: () => void;
}) {
  return (
    <main className="page">
      <header>
        <h1>AgentRAG — первый запуск</h1>
        <p className="muted">Агенту нужен ключ к серверу моделей — без него он не сможет ни искать, ни отвечать.</p>
      </header>
      <ModelKeyForm api={api} target={{ base_url: baseUrl, chat_model: model }} />
      <button className="link-button" onClick={onOpenStatus}>
        Состояние приложения
      </button>
      <button className="link-button" onClick={onOpenJournal}>Лабораторный журнал</button>
    </main>
  );
}
