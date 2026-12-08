import { ErrorContent, JsonContent, Meshagent } from "@meshagent/meshagent";

const api = new Meshagent({ baseUrl: window.location.origin });
const toolkit = api.room().toolkit("room-todos");
const form = document.querySelector("#add-task");
const title = document.querySelector("#title");
const status = document.querySelector("#status");
const list = document.querySelector("#tasks");
let currentTasks = [];

function render(tasks) {
  currentTasks = tasks;
  const items = tasks.map((task) => {
    const item = document.createElement("li");
    const label = document.createElement("label");
    const check = document.createElement("input");
    check.type = "checkbox";
    check.checked = Boolean(task.done);
    check.addEventListener("change", async () => {
      if (!(await update({ action: "set_done", id: task.id, done: check.checked }))) {
        check.checked = Boolean(task.done);
      }
    });
    const text = document.createElement("span");
    text.textContent = task.title;
    label.append(check, text);

    const remove = document.createElement("button");
    remove.textContent = "Delete";
    remove.setAttribute("aria-label", `Delete ${task.title}`);
    remove.addEventListener("click", () => update({ action: "delete", id: task.id }));
    item.append(label, remove);
    return item;
  });
  list.replaceChildren(...items);
  status.textContent = tasks.length ? "" : "No tasks yet.";
}

async function update(args) {
  const controls = document.querySelectorAll("#add-task button, #add-task input, #tasks button, #tasks input");
  controls.forEach((control) => { control.disabled = true; });
  status.textContent = args.action === "list" ? "Loading tasks…" : "Saving…";
  try {
    const result = await toolkit.invoke("todos", new JsonContent({ json: args }));
    if (result instanceof ErrorContent) throw new Error(result.text);
    if (!(result instanceof JsonContent)) throw new Error("Unexpected toolkit response");
    const tasks = result.json.task
      ? [result.json.task, ...currentTasks].slice(0, 200)
      : result.json.tasks;
    render(tasks);
    return true;
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Could not reach the todo toolkit.";
    return false;
  } finally {
    controls.forEach((control) => { control.disabled = false; });
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = title.value.trim();
  if (text && await update({ action: "add", title: text, return_task: true })) title.value = "";
  title.focus();
});

const assistantLauncher = document.querySelector("#assistant-launcher");
const assistantPanel = document.querySelector("#assistant-panel");
const assistantClose = document.querySelector("#assistant-close");
const assistantStatus = document.querySelector("#assistant-status");
const assistantChat = document.querySelector("#assistant-chat");
let assistant;

assistantLauncher.addEventListener("click", async () => {
  if (assistantPanel.open) {
    assistantPanel.close();
    return;
  }

  assistantPanel.show();
  assistantLauncher.setAttribute("aria-expanded", "true");
  assistantClose.focus();
  if (assistant) return;

  assistantStatus.textContent = "Loading chat…";
  try {
    assistant = import("./assistant.js").then(({ mountTodoAssistant }) => {
      mountTodoAssistant(assistantChat, () => update({ action: "list" }));
    });
    await assistant;
    assistantStatus.textContent = "";
  } catch {
    assistant = undefined;
    assistantStatus.textContent = "Could not load chat. Reload the page to try again.";
  }
});

assistantClose.addEventListener("click", () => assistantPanel.close());
assistantPanel.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !event.defaultPrevented) assistantPanel.close();
});
assistantPanel.addEventListener("close", () => {
  if (assistantPanel.open) return;
  assistantLauncher.setAttribute("aria-expanded", "false");
  assistantLauncher.focus();
});

await update({ action: "list" });
