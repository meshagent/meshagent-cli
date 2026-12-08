# SQLite Todo App

A todo list backed by a room toolkit and a SQLite database, with a room-managed assistant that can list and change the tasks. The site signs users in with MeshAgent IAP.

You need Node.js and npm. The `postcreate` hook installs dependencies when you scaffold the project. If you generate it with `--ignore-scripts`, run `npm install` when you're ready. Edit `site/` for the browser app and `toolkits/todos.yaml` for the tool. Use `meshagent run build` to build locally. Deploy installs dependencies and builds through `scripts.predeploy` before it looks for `dist/`. Use the deployed URL to test sign-in and toolkit calls.

Sign in to MeshAgent, select your project, and use an existing room or create one.

```bash
meshagent rooms create todos --if-not-exists
```

Set `sites[0].domain` in `.meshagent/deploy.yaml` to a hostname available to your project. Run `meshagent config get domains.pages` to find the deployment's pages domain.

```bash
meshagent deploy describe .
meshagent deploy . --room todos
```

Deploy applies the numbered SQL files under `migrations/`, configures the toolkit and `todo-assistant`, and publishes the site. Add a new migration file when changing the schema. Edit `agents/todo-assistant.yaml` to select a model available in your project or change the assistant's instructions.

Open the published URL and sign in. The browser SDK uses the site's origin and the IAP session cookie to call the toolkit. The toolkit uses the signed-in caller's room permissions for SQLite. Room access, permission to invoke the toolkit, and SQLite write access are required to add, complete, or delete tasks. The list is shared in the room with callers who have SQLite read access.

Open **Todo assistant** in the bottom-right corner and try “Add a task called Review the room deploy,” then “Show my open tasks.” The panel uses `MultiThreadView` and `AgentThread` from `@meshagent/meshagent-tailwind`. The assistant can invoke `room-todos` through its own allowlist. Its calls carry the signed-in user as `context.on_behalf_of` and use that user's room data permissions for SQLite. The todo list is shared and assistant threads are scoped to each participant.
