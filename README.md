# Batch Chat for the Claude API

A self-hosted web page for chatting with Claude models through Anthropic's Message Batches API, where replies arrive later instead of instantly. It is for one person who has their own API key and is happy to wait for batch processing, and it can also split a larger request into tasks and run them as a batch.

This is an unofficial project. It is not affiliated with, endorsed by, or sponsored by Anthropic. "Claude" and "Anthropic" are trademarks of Anthropic.

![A sample project split into four tasks, with the estimated and actual cost of each](docs/screenshots/project.png)

*Sample data.*

## How it works

Four containers: a Streamlit web page, a background worker that submits and collects batches every 15 seconds, a PostgreSQL database, and (only if you ask for it) a Cloudflare tunnel.

- **Chat**: each message becomes a request in a batch. The reply appears when the batch ends, usually within an hour and at most 24 hours. Code blocks can be downloaded as files.
- **Project**: a local [Ollama](https://ollama.com) model splits your request into tasks, Claude models run the tasks as a batch, and the Ollama model combines the results. Project mode needs Ollama.

## Requirements

- Docker with Docker Compose v2.
- An Anthropic API key with credit. Every message you send costs money.
- For project mode and history compression: Ollama running on the same computer.

## Install and run

1. Get the code and open a terminal in its folder (the one containing `docker-compose.yml`).
2. Copy the example settings file.
   - macOS or Linux: `cp .env.example .env`
   - Windows PowerShell: `Copy-Item .env.example .env`
3. Open `.env` in a text editor.
4. In your browser, sign in to the Anthropic Console, open API keys, create a key, and copy it.
5. Paste it after `ANTHROPIC_API_KEY=`.
6. After `POSTGRES_PASSWORD=` type a long random string of letters and numbers.
7. Optional: after `APP_PASSWORD=` type a password for the web page. Save the file.
8. Optional, to see costs and use project budgets: open `models.json`. From Anthropic's pricing page, copy each model's **Batch API** input and output price in US dollars per million tokens into `batch_input_usd_per_mtok` and `batch_output_usd_per_mtok` (plain numbers, replacing `null`). Save.
9. Run `docker compose up -d --build`.
10. Run `docker compose ps` and wait until `frontend` and `worker` show `healthy`.
11. Open <http://127.0.0.1:8501> on the same computer.

To stop: `docker compose down`. Your data is kept. To see what the worker is doing: `docker compose logs -f worker`.

## Using it

### Chat
1. In the left sidebar, click **Chat**.
2. Open **Thread Settings** and pick a model under **Execution model**.
3. Optional: set **Max previous messages** (0 means all) and click **Save Thread Settings**.
4. Optional: click **Browse files** to attach files.
5. Type in the box at the bottom and press Enter.
6. Wait. The page refreshes by itself; you can also close it and come back.
7. To save a code block, click **Download** next to the code file under the reply.

### Project
1. Start Ollama and download the model named in **Ollama model** (default: `ollama pull llama3.1:8b`).
2. Click **Project** in the sidebar.
3. Open **Thread Settings**; set the model, budget, warning threshold and agent mode.
4. Type the whole request and press Enter. Attached files are **not** used in project mode.
5. If the run pauses with a warning, click **Retry / Continue**, **Stop + Summarize**, or **Switch to ...** (the cheaper model).

### Deleting data
- One conversation: click the bin next to it in the sidebar. There is no confirmation.
- Everything: open **Delete data** in the sidebar, tick the box, click **Delete all data**.

## Settings

`.env`:

| Name | Required | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | yes | Your API key. |
| `POSTGRES_PASSWORD` | yes | Password for the bundled database. |
| `APP_PASSWORD` | when exposed | Password for the web page. |
| `BIND_ADDRESS` | no | Host address the page is published on. Default `127.0.0.1`. |
| `CLOUDFLARE_TUNNEL_TOKEN` | no | Token for the optional tunnel. |

`models.json`: `default_model`, `cheaper_model` (used by the Switch button), and the model list with prices. The model menu comes from the API's model list; the file is used if that call fails. Price edits apply without a restart.

Sidebar **Global Settings** (click **Save Global Settings**):

| Setting | Meaning |
|---|---|
| Default project budget, warning % | A project pauses when estimated or actual spend reaches this share of the budget. |
| Compression mode, trigger | `off` sends older messages as text; `auto` and `always` both ask Ollama to summarize them once they are larger than a quarter of the trigger (at least 1500 tokens). |
| Recent raw messages to keep | Messages older than this are folded into one block. |
| Ollama base URL, model | Where the local model is. |
| Batch max output tokens | Output limit per chat reply. Project tasks are also capped at 2048. |

## Access from other devices

The password is a basic safeguard only: one shared password, no user accounts, and no encryption of its own. After five wrong guesses sign-in is locked for 60 seconds for everyone. **Do not put this on the internet without a real authenticating proxy** (for example Cloudflare Access, or a reverse proxy with its own login and HTTPS). Anyone who gets in can spend your API credit, read your conversations and change the Ollama URL.

Local network:
1. In `.env`, set `APP_PASSWORD` and `BIND_ADDRESS=0.0.0.0`.
2. Run `docker compose up -d`.
3. On the other device open `http://<this computer's address>:8501`.

Cloudflare tunnel:
1. In the Cloudflare dashboard, create a tunnel and copy its token.
2. Give the tunnel a public hostname that points to `http://frontend:8501`.
3. Protect that hostname with a Cloudflare Access policy.
4. In `.env`, set `APP_PASSWORD` and `CLOUDFLARE_TUNNEL_TOKEN`.
5. Run `docker compose --profile tunnel up -d`.

## What is stored, and where

- **PostgreSQL** (Docker volume `postgres_data`): settings, prompts, replies, project tasks, batch IDs, token counts. Not encrypted. The API key is not stored there (unless you type it into a message).
- **`data/` folder**: uploaded files and generated code files.
- **Anthropic**: what you send, and batch results for a limited time under Anthropic's terms. Deleting here does not delete anything there, and batches already submitted still run and are billed.
- **Ollama**: in project mode and compression, text is sent to the Ollama URL you set.

`docker compose down -v` also deletes the database volume. To back up the database: `docker compose exec postgres pg_dump -U claude claudechat > backup.sql`, and copy the `data/` folder.

## Known limitations

- Run exactly one worker. All users of the page share one set of conversations.
- If a submission's outcome is unknown (timeout or server error), the app does not resend it. Check the Console, then send again yourself.
- Costs are estimates from your `models.json` prices and ignore prompt-caching rates. Without a price no cost is shown.
- Project token estimates are rough. A project can exceed its budget, because the check happens before the first batch and after results arrive.
- Images (JPEG, PNG, GIF, WebP), PDFs, UTF-8 text files and zips of text files are sent. Other files are replaced by a note. Unpacked zip text is limited to 10 MB.
- Attachments on messages older than "Recent raw messages to keep" are no longer sent.
- A very large set of requests can exceed the Batch API's size limit and fail together.

## Upgrading an older install

Let running batches finish first. The database is upgraded on start. An existing database volume keeps its old password; change it to match `.env` with `docker compose exec postgres psql -U claude -d claudechat -c "\password claude"`. Data still in a SQLite file is not imported.

## Troubleshooting

| Problem | What to do |
|---|---|
| Compose says to set a variable | Fill it in `.env`. |
| `frontend` keeps restarting | `docker compose logs frontend`. "Refusing to start" means you need `APP_PASSWORD`. |
| "password authentication failed" | The volume has an older password. See Upgrading, or `docker compose down -v` to start empty (deletes all data). |
| Reply stays "pending" | `docker compose logs worker`. Check the key and credit. |
| Reply starts with "Error:" | The text gives the reason; fix it and send again. |
| Project shows a planning error | Check that Ollama is running and the model is downloaded. On Linux, Ollama must listen on an address containers can reach (`OLLAMA_HOST`). |

## Development

Tests use a fake Anthropic client and a real PostgreSQL database **that they empty**. With Python 3.11:

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://user:password@localhost:5432/cbtest python -m pytest -q
```

## License

MIT. See [LICENSE](LICENSE).
