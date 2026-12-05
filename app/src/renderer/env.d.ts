import type { AgentBridge } from "../shared/types";

declare global {
  interface Window {
    /** мост из preload */
    agent: AgentBridge;
  }
}
