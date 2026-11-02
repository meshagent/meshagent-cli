# TypeScript Workspace App

Shows why room apps matter once you need more than one feature. A private page connects to the room, chats with agents, shows meeting and file views, reads room storage, exposes a developer console, and lets Codex join the same room, so beginners can see the whole MeshAgent workspace shape.

This template intentionally opens the current room directly. It does not include project or room switching UI.

## Next Steps

1. Run locally:

   ```bash
   npm run dev
   ```

   The dev script runs through `meshagent room connect` and starts a local raw
   websocket proxy at `/.well-known/meshagent/room/connect`. Browser clients connect to that
   relative endpoint while the dev server forwards the websocket upgrade to the
   connected room using the `MESHAGENT_TOKEN` supplied to the process.

   Open the printed loopback URL (by default `http://127.0.0.1:3000`). The proxy
   accepts only local callers, and browser connections must come from the same
   origin as that URL. Do not expose this development server through a public
   reverse proxy or port-forward; use the private deployment below for sharing.

   The dev server requires an SDK that exports `attachLocalRoomWebSocketProxy`.
   If an older installed SDK lacks that export, run `npm update @meshagent/meshagent-node`
   after the updated helper has been published. Startup fails before listening
   with an older helper. Existing lockfiles must also be updated.

2. Start Codex in the same room from another terminal:

   ```bash
   npm run codex
   ```

   This command joins a `codex` agent with `--thread-storage codex`, so new
   conversations in the Chat tab use Codex's native thread ids instead of room
   dataset thread documents. Install the Python Codex integration first if your
   MeshAgent CLI environment does not already include it:

   ```bash
   pip install meshagent-codex
   ```

3. Deploy:

   ```bash
   npm run deploy
   ```

Open the deployed private route from a room-authenticated browser session. The client connects to `./.well-known/meshagent/room/connect` and exposes chat, meeting, and file views for that room. Run `npm run codex` against the same room when you want the Chat tab to talk to Codex.
