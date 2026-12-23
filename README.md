# Self-Hosted Anki Sync + Read-Only MCP Stack

Written entirely with AI

A self-hosted [Anki](https://apps.ankiweb.net/) sync server paired with a read-only [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server so AI clients like Gemini can query your decks, cards, FSRS state, and review stats over OAuth 2.0.

## Architecture

* **`anki-sync-server-enhanced`** — Self-hosted Anki sync server with write access to `collection.anki2` and media files.
* **`anki-nginx`** — Reverse proxy in front of the sync server (`127.0.0.1:8080`) that buffers chunked request bodies to prevent `HttpError { code: 303 }` during media syncs behind Tailscale Funnel's Go proxy.
* **`anki-mcp`** — Read-only FastMCP server (`127.0.0.1:8000`) secured with Google OAuth 2.0 + Dynamic Client Registration. Mounts the Anki data volume read-only and copies `collection.anki2` to `/tmp/anki_snapshot` whenever the file changes to avoid SQLite lock contention.
* **Tailscale Funnel** — Terminates TLS on your `*.ts.net` domain without opening firewall ports:
  * `:443` → `http://127.0.0.1:8000` (`anki-mcp`)
  * `:8443` → `http://127.0.0.1:8080` (`anki-nginx` → `anki-sync-server-enhanced`)

### Available MCP Tools
* `list_decks` — Deck list with card counts (total, new, learning, review, suspended, leeches).
* `search_cards` — Filter cards by deck, text, tag, or minimum lapses (includes FSRS stability/difficulty).
* `get_card_details` — Full note fields, FSRS state, and recent review log for a card ID.
* `get_review_stats` — Review volume, retention rate, and study time over the past *N* days.

---

## Prerequisites

* A Linux host/VM with **Docker**, **Docker Compose**, and **Tailscale** installed.
* **HTTPS Certificates** and **Funnel** enabled in your [Tailscale Admin Console](https://login.tailscale.com/admin/).
* A Google Cloud project for OAuth 2.0 credentials.

Find your machine's Tailscale domain before starting:

```bash
tailscale status
# Example: my-host.tail12345.ts.net
```

---

## Setup

### 1. Clone the Repository

```bash
git clone <repo-url> anki-stack
cd anki-stack
```

### 2. Configure Google Cloud OAuth 2.0

1. Open **Google Cloud Console → Google Auth Platform → Branding / Audience**.
2. Set the OAuth consent screen to **External** and keep the publishing status in **Testing**.
3. Under **Audience → Test users**, add your own Gmail address.
   > Keeping the app in **Testing** mode ensures only explicitly listed test users can authenticate against your MCP server.
4. Go to **Clients → Create Client → Web application**.
5. Add the following **Authorized redirect URI**:
   ```text
   https://<your-host>.<tailnet>.ts.net/auth/callback
   ```
6. Copy the generated **Client ID** and **Client Secret**.

### 3. Create `.env`

Create a `.env` file in the repository root (excluded from Git via `.gitignore`):

```env
ANKI_SYNC_USER=your_anki_username
ANKI_SYNC_PASS=your_strong_password
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret
MCP_BASE_URL=https://<your-host>.<tailnet>.ts.net
```

> Check `docker-compose.yml` to
