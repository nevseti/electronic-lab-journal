// Какой экран показать: состояние запуска → мастер ключа → чат.

import { useCallback, useEffect, useMemo, useState } from "react";

import type { BackendState } from "../shared/types";
import { createApi, type BackendInfo } from "./api";
import { Chat } from "./Chat";
import { CloudSettings } from "./CloudSettings";
import { Journal } from "./Journal";
import { ModelSettings } from "./ModelSettings";
import { Setup } from "./Setup";
import { Status } from "./Status";

export function App() {
  const [backend, setBackend] = useState<BackendState>();
  const [info, setInfo] = useState<BackendInfo>();
  const [infoError, setInfoError] = useState<string>();
  const [view, setView] = useState<"chat" | "status" | "settings" | "cloud" | "journal">("chat");
  const [cloudBack, setCloudBack] = useState<"chat" | "journal">("chat");
  const [journalQuestion, setJournalQuestion] = useState<string>();
  const consumeJournalQuestion = useCallback(() => setJournalQuestion(undefined), []);
  const showStatus = view === "status";

  useEffect(() => {
    void window.agent.getBackend().then(setBackend);
    return window.agent.onBackendChange(setBackend);
  }, []);

  // Новый адрес бэкенда (перезапуск после ввода ключа) — новый клиент API
  const ready = backend?.status === "ready";
  const api = useMemo(() => (backend && ready ? createApi(backend) : undefined), [backend?.url, ready]);

  useEffect(() => {
    if (!api) return;
    setInfoError(undefined);
    api.info().then(setInfo, (e: Error) => setInfoError(e.message));
  }, [api]);

  if (!backend) return null;
  if (!api || !info) return <Status backend={backend} api={api} info={info} infoError={infoError} />;
  if (view === "journal") {
    return (
      <Journal
        api={api}
        canSuggest={info.llm.agent_ready}
        onBack={() => setView("chat")}
        onOpenCloud={() => {
          setCloudBack("journal");
          setView("cloud");
        }}
        onAskAgent={(question) => {
          setJournalQuestion(question);
          setView("chat");
        }}
      />
    );
  }
  if (view === "cloud") {
    return <CloudSettings api={api} onBack={() => setView(cloudBack)} backLabel={cloudBack === "journal" ? "К журналу" : "К чату"} />;
  }
  if (showStatus || (info.llm.configured && !info.llm.agent_ready)) {
    return (
      <Status
        backend={backend}
        api={api}
        info={info}
        infoError={infoError}
        onBack={showStatus ? () => setView("chat") : undefined}
        onOpenJournal={() => setView("journal")}
      />
    );
  }
  if (!info.llm.configured) {
    return (
      <Setup
        api={api}
        baseUrl={info.llm.base_url}
        model={info.llm.chat_model}
        onOpenStatus={() => setView("status")}
        onOpenJournal={() => setView("journal")}
      />
    );
  }
  if (view === "settings") {
    return <ModelSettings api={api} keySource={backend.keySource} onBack={() => setView("chat")} />;
  }
  return (
    <Chat
      api={api}
      journalQuestion={journalQuestion}
      onJournalQuestionOpened={consumeJournalQuestion}
      onOpenStatus={() => setView("status")}
      onOpenSettings={() => setView("settings")}
      onOpenCloud={() => {
        setCloudBack("chat");
        setView("cloud");
      }}
      onOpenJournal={() => setView("journal")}
    />
  );
}
