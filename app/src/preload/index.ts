// Мост между окном и main. Окно не получает ни Node, ни ipcRenderer целиком —
// только эти методы. Preload работает в песочнице (sandbox: true): из
// модулей ему доступен только electron, поэтому здесь нет импортов своих
// модулей, кроме типов (они исчезают при компиляции).

import { contextBridge, ipcRenderer, type IpcRendererEvent } from "electron";

import type { AgentBridge, BackendState } from "../shared/types";

const bridge: AgentBridge = {
  getBackend: () => ipcRenderer.invoke("backend:get") as Promise<BackendState>,
  onBackendChange: (listener) => {
    const handler = (_event: IpcRendererEvent, state: BackendState) => listener(state);
    ipcRenderer.on("backend:change", handler);
    return () => ipcRenderer.removeListener("backend:change", handler);
  },
  saveApiKey: (key) => ipcRenderer.invoke("setup:save-key", key) as Promise<void>,
  restartBackend: () => ipcRenderer.invoke("backend:restart") as Promise<void>,
  saveWebdavPassword: (password) => ipcRenderer.invoke("sync:save-password", password) as Promise<void>,
};

contextBridge.exposeInMainWorld("agent", bridge);
