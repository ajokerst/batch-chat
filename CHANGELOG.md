# Changelog

## 1.0.1 - 2026-12-24

- Pictures and other binary files in an uploaded zip no longer use up the 10 MB text limit, so text files after them are sent.
- Code blocks marked `c#`, `c++` or with extra words after the language are saved as files again. One such block used to stop the blocks after it from being saved too.
- After Stop + Summarize, Retry no longer sends the tasks you stopped to the paid API.
- Costs in the project panel are no longer drawn as a math formula.

## 1.0.0 - 2026-12-23 - First public version

The page still shows its existing interface version, v5.1.

### Safer defaults
- The web page is published on 127.0.0.1 only, and the database is not published at all.
- The database password comes only from `.env`; Compose will not start without it.
- The Cloudflare tunnel is now opt-in (`--profile tunnel`).
- Optional app password with a lockout. The app refuses to start if exposed without one.
- The API key is kept out of logs and error messages.
- Markdown images in model output are no longer loaded by the browser.

### Fixes
- Your prompt could be sorted after its own reply and be left out of the request.
- Attached files stayed in the upload box and were sent (and billed) again with the next message.
- A closing `</think>` tag was never recognised.
- "Max previous messages" was saved but ignored.
- The compression mode setting was ignored for chats.
- A failed or interrupted submission could be retried forever or left "queued" forever. It is no longer resent automatically when it may already have reached Anthropic.
- A batch in progress marked every queued chat message as in progress.
- One error while collecting results could leave later batches failing, or count project spend twice.
- Expired, canceled and failed results now show a readable reason; cut-off answers are marked.
- Deleting a project with a batch in flight left the worker retrying that batch forever.
- "Switch to cheaper model" had no effect on tasks already planned.
- "Retry / Continue" after a planning failure finished the project without planning it.
- The planner's per-task output limit was ignored.
- Failed tasks are now mentioned in the final summary.
- The worker never recorded its heartbeat, so its health check always failed.
- A long heading above a code block could crash the page every time the chat was opened.
- Very large zip files could exhaust memory; unreadable or unsupported files were dropped silently.
- A fresh image build installed a PyArrow version that does not work with the pinned Streamlit.
- Auto-refresh stopped after about an hour, although batches can take longer.

### Changed
- Models and prices live in `models.json`. Prices are blank until you fill them in.
- A project whose model has no price pauses for confirmation, because its budget cannot be enforced.
- Added "Delete all data".
- Attachments are limited to 20 MB per file.
- Removed the one-off SQLite migration, verify, rollback and JSON backup scripts, and unused tables and code.
