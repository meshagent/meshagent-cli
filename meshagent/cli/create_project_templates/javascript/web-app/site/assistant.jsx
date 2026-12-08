import { TurnEnded, WebSocketChatClient } from "@meshagent/meshagent-agents";
import { AgentThread, MultiThreadView } from "@meshagent/meshagent-tailwind/chat";
import { createRoot } from "react-dom/client";

export function mountTodoAssistant(element, refreshTasks) {
  const url = new URL("/.well-known/meshagent/room/agents/todo-assistant/messages", location.origin);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const chatClient = new WebSocketChatClient({ url });
  let refreshedTurnId;

  function refreshAfterTurn(_threadPath, events) {
    const completed = events.findLast(({ message }) => message instanceof TurnEnded)?.message;
    if (!completed || completed.error || completed.turnId === refreshedTurnId) return;
    refreshedTurnId = completed.turnId;
    void refreshTasks();
  }

  createRoot(element).render(
    <MultiThreadView
      agentName="todo-assistant"
      chatClient={chatClient}
      centerComposer={false}
      emptyStateTitle="Ask about your tasks"
      emptyStateDescription=""
      builder={(path) => (
        <AgentThread
          agentName="todo-assistant"
          chatClient={chatClient}
          path={path}
          loadThread={false}
          onEventsChanged={refreshAfterTurn}
        />
      )}
    />,
  );

  window.addEventListener("pagehide", (event) => {
    if (!event.persisted) void chatClient.stop();
  });
}
