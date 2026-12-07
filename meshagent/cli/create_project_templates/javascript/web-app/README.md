# SQLite Todo App

A small HTML and CSS todo list backed by a room toolkit and a SQLite database. The signed-in browser calls the toolkit through the site's origin and the toolkit uses the caller's room permissions.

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

Deploy creates the `room_todos` database and applies the numbered SQL files under `migrations/` before publishing the toolkit and site. Add a new file when changing the schema so existing rooms can upgrade.

Open the published URL and sign in. The browser SDK uses the site's origin and the IAP session cookie to call the toolkit. The toolkit uses the signed-in caller's room permissions for SQLite. Room access, permission to invoke the toolkit, and SQLite write access are required to add, complete, or delete tasks. The list is shared in the room with callers who have SQLite read access.
