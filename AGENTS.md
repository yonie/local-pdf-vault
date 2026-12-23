# LocalPDFVault

Searchable archive of a folder of PDFs. A local vision model (Ollama) reads every page and writes a
summary per document. Used through the web UI and, by AI assistants, through MCP.

The goal of every change: each document gets a proper summary that is useful in the index and in
MCP. Reading problems must not lead to errors or lost data.

## Design decisions

### Documents are read with vision, not from the PDF text layer (Ronald, 2026-12-22)

Page images go to the vision model. Do not replace this with text-layer extraction
(`page.get_text()`) as a speed or accuracy optimisation.

- A text layer may hold only part of a document, which gives weird summaries.
- Text alone misses the marketing, logo, layout and images that are part of the communication.
- Speed is not so important: this is an archival tool.

### The model is `muse-glimmer-1.5-unbound` (Ronald, 2026-12-22)

Make problems work with this model before considering another one. What it needs:

- `think: false`. With thinking on, hidden reasoning uses up the output limit and answers come back
  empty or cut off.
- Long text as plain text, one page per call. JSON only for the short summary.
- No thinking while reading pages. `think: false` is only the lowest level for Glimmer models, so
  `vision.py` starts the answer itself (`DIRECT_PROMPT`), only for the renderer it was made for. Other
  models get a normal request. Measured on ten pages: 3.6 -> 5.6 pages a minute, equally accurate.
  Summaries still think.
- Name every allowed value in the prompt. Ollama's `format` only restricts the answer; the model never
  sees the list. With four types named as examples, 288 of 970 documents ended up as `other`.
- Help with loops. Separator lines on till receipts (`v v v v`, `- - - -`) make it repeat forever until
  Ollama aborts. The prompt asks for `---`; after a loop the retry uses a repeat penalty. Not always:
  the penalty causes small reading errors.
- One request at a time, and patience: the timeout counts silence, including the wait behind other
  users of the same Ollama server.

## How it works

- `src/services/indexer.py`: one background thread does all indexing. Before each document it picks
  the most urgent work: requested, new, failed, then outdated.
- `src/services/scanner.py`: lists the vault; reads one PDF (transcribe pages, then summarise).
- `src/services/vision.py`: prompts, Ollama calls, checks on the answers.
- `src/database/`: SQLite. `pdf_metadata` has one row per document (content hash), `vault_files` one
  row per file, so copies share a document.
- `src/web/`: Flask routes. `mcp.py` holds the assistant tools; `mcp_server.py` only passes MCP calls
  on to the web app.

## Rules that protect the data

- Only the web app opens the database. A second process on the host does not see the container's
  locks.
- Mount the database directory, never the single `.db` file: the journal would stay behind in the
  container.
- An empty or partly unreadable vault never removes documents: the drive is probably not connected.
- A failed read never overwrites metadata from an earlier success.
- `OllamaUnavailable` means wait and try again; only `AnalysisError` counts against a document
  (3 times, then it waits for the user).

## Changing things

- Different summary prompt or fields: raise `INDEX_VERSION` only. "Update Index" then makes new summaries
  from the stored text (seconds per document).
- Different page prompt or page handling: raise `INDEX_VERSION` and set `READ_VERSION` to it. That re-reads the whole
  vault, which takes days.
- Different tables: raise `SCHEMA_VERSION` and extend `_migrate()`.
- Tests: `python -m pytest`, lint: `python -m ruff check .`. Tests never reach a real model.
- No personal data in tests or screenshots; use made-up documents.
