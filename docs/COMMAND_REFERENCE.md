# Sahara Command Reference

This page lists every Sahara CLI command, grouped by purpose. Run
`sahara COMMAND --help` or `sahara GROUP COMMAND --help` for complete option
descriptions and current defaults.

## Global Options

These options appear before the command:

| Option | Purpose |
|---|---|
| `sahara --version` | Print the installed Sahara version |
| `sahara --config PATH COMMAND ...` | Use a configuration file other than `~/.sahara/config.toml` |
| `sahara --help` | Show top-level help and available commands |

## Setup and Diagnostics

| Command | Purpose |
|---|---|
| `sahara setup [--folder PATH] [--add-folder PATH ...] [-y] [--no-index] [--no-mcp] [--no-doctor] [--smoke-test] [--daemon] [--no-daemon]` | Guided onboarding: configure basic indexing, build the first index, connect Claude Desktop when detected, and verify health |
| `sahara init [--mode MODE] [--folder PATH]` | Configure a new library; omit options for the interactive wizard |
| `sahara init --mode basic --folder PATH` | Create an index-only library with no storage backend |
| `sahara init --mode local --folder PATH --storage-drive PATH` | Create a library backed by a mounted drive, NAS, or network share |
| `sahara init --mode aws --folder PATH --bucket NAME [--region REGION]` | Create a library backed by AWS S3 |
| `sahara init` | Interactively configure basic, local, AWS, MinIO, or local-plus-Glacier mode |
| `sahara doctor [--repair]` | Check configuration, folders, index state, and storage connectivity |

`--mode` accepts `basic`, `local`, `aws`, `minio`, or `local+glacier`.
Non-interactive MinIO setup is not currently supported.

`sahara setup` is the recommended first command. It composes `init`, folder
registration, the embedding-model download, indexing, and the Claude Desktop MCP
installer into one idempotent flow that defaults to basic, index-only mode and
configures no storage or answer provider. It is safe to re-run: existing
configuration, content roots, and indexes are preserved. Use `-y/--yes` with
`--folder`, `--no-index`, `--no-mcp`, and `--no-doctor` for non-interactive runs.
Add `--smoke-test` to verify indexed files, or `--daemon` to start the background
index watcher.

## Indexing and Search

These commands work in basic index-only mode and do not require optional storage.

| Command | Purpose |
|---|---|
| `sahara folder add PATH [--name NAME]` | Add a folder to the semantic index; it starts with storage sync disabled |
| `sahara folder list` | List indexed folders and their sync state |
| `sahara folder remove PATH [--force]` | Remove a non-primary folder and its local search index |
| `sahara folders` | Alias-style top-level listing of all content roots |
| `sahara models prepare` | Download and verify the local embedding model before your first index |
| `sahara index [--folder PATH] [--force \| --changed]` | Index all registered folders or one folder; `--force` re-indexes unchanged files; `--changed` skips, without reading them, files whose size and modified time match the index and whose last outcome was `indexed`, `no_text`, `unsupported` or `invalid_memory`; `failed` files are always retried; plain `sahara index` re-checks every file |
| `sahara index-report [--top N] [--sample N]` | Show indexed, unsupported, failed, missing, and unindexed content |
| `sahara remember [TEXT] [OPTIONS]` | Save captured knowledge as Markdown and index it |
| `sahara recall QUERY [OPTIONS]` | Search only managed captured memories |
| `sahara memory list/show/edit/delete/rebuild` | Manage captured-memory lifecycle |
| `sahara search QUERY [-n N] [-f PATH] [--snippet]` | Search indexed content by meaning |
| `sahara ask QUESTION [-n N] [-f PATH] [--snippet]` | Retrieve passages and optionally generate an answer with a configured provider |
| `sahara egress-log [--limit N]` | List recent answer-provider events from the local, metadata-only log (default 20) |

`sahara remember` accepts text as an argument or through standard input. Its options
include `--title`, `--source manual|web|conversation|ai-chat|mobile`, `--url`,
`--source-id`, `--idempotency-key`, and repeatable `--tag`. Duplicate retries are
matched by idempotency key, source identity, canonical URL, or content hash. The first
capture creates `~/Sahara Memory` unless `memory_folder` is configured. The folder
starts with storage sync disabled, and the Markdown file remains saved if semantic
indexing is unavailable.

`sahara recall` and `sahara memory list` support source, tag, and date filters.
`show`, `edit`, and `delete` accept a UUID or exact title. `memory rebuild` recreates
the SQLite metadata cache and semantic index from the managed Markdown files.

Answer-provider overrides:

| Option | Purpose |
|---|---|
| `--provider none\|ollama\|openai` | Override the saved provider for one question |
| `--model NAME` | Override the selected provider's model |
| `--ollama-url URL` | Override the Ollama server URL |
| `--snippet` | Show supporting source snippets even when an answer is generated |
| `--dry-run` | Show provider, destination, sources and size that would be sent, then stop |
| `--audit` | Show the same preview and ask `Send this to <destination>? [y/N]` before sending |
| `--no-confirm` | With `--audit`: skip the prompt, still print and log |
| `--show-payload` | With `--dry-run` or `--audit`: print the exact context text |

The egress log is local and metadata-only: it keeps the query text, source paths and
sizes, never snippet text. Redaction and MCP-side previews do not exist yet. See
[What leaves your machine](../SECURITY.md#what-leaves-your-machine).

## MCP

| Command | Purpose |
|---|---|
| `sahara mcp install-claude` | Merge read-only Sahara tools into the detected Claude Desktop configuration |
| `sahara mcp install-claude --enable-memory-write` | Also enable create-only local memory capture |
| `sahara mcp install-claude --claude-config PATH --executable PATH` | Override automatic config or executable detection |
| `sahara mcp serve` | Run read-only MCP retrieval, including `sahara_recall`, over stdio |
| `sahara mcp serve --enable-memory-write` | Also expose `sahara_remember` over local stdio |
| `sahara mcp serve --transport http --auth-token TOKEN` | Run authenticated streamable HTTP MCP on `127.0.0.1:8765` |

Useful `mcp serve` options:

| Option | Purpose |
|---|---|
| `--transport stdio\|http\|streamable-http\|sse` | Choose the MCP transport |
| `--host HOST` / `--port PORT` | Set the HTTP or SSE bind address |
| `--auth-token TOKEN` | Require a bearer token; also available as `SAHARA_MCP_AUTH_TOKEN` |
| `--allow-tool TOOL` | Expose only one named tool; repeat to allow several |
| `--allow-storage-prefix PREFIX` | Restrict MCP to one indexed folder scope; repeatable |
| `--max-snippet-chars N` | Limit text returned per snippet or chunk |
| `--enable-memory-write` | Enable create-only memory capture; valid only with stdio |
| `--allow-insecure-http` | Disable bearer-token enforcement for temporary local experiments |

Remote transports require authentication unless `--allow-insecure-http` is explicitly
used. They never expose memory writes. Binding beyond loopback prints a security warning.

`sahara_recall` is read-only and enabled by default. The optional `sahara_remember`
tool requires `explicit_user_request=true`, a non-empty idempotency key, and text no
longer than 20,000 characters. It returns `saved_and_indexed`,
`saved_index_pending`, or `already_saved`.

## Optional Storage

### Configure Storage

| Command | Purpose |
|---|---|
| `sahara storage configure local --drive PATH` | Attach a mounted drive, NAS, or network share to an existing library |
| `sahara storage configure aws --bucket NAME [--region REGION]` | Attach AWS S3 to an existing library |
| `sahara storage status` | Show the active backend, sync-root count, and offloaded-file count |
| `sahara storage disable [--force]` | Disable sync without deleting already stored data |
| `sahara folder sync PATH --enable` | Enable storage sync for an indexed folder |
| `sahara folder sync PATH --disable` | Keep indexing a folder but stop syncing it |

Storage configuration is validated before it is saved. Adding storage does not
automatically enable sync for existing content roots.

### Synchronize

| Command | Purpose |
|---|---|
| `sahara sync [--dry-run] [--verify] [--wait] [-f PATH]` | Run bidirectional synchronization |
| `sahara push [--dry-run] [--verify] [-f PATH]` | Upload local changes without pulling |
| `sahara pull [--dry-run] [--wait] [-f PATH]` | Download remote changes without pushing |
| `sahara status` | Show pending changes without applying them |
| `sahara diff` | Alias for `sahara status` |

`--folder PATH` limits an operation to one registered sync root. `--wait` is retained
for restore-aware workflows.

### Offload and Restore Local Space

| Command | Purpose |
|---|---|
| `sahara offload PATH` | Verify the stored plaintext checksum, retain search metadata, and remove the local source |
| `sahara fetch PATH` | Restore an intentionally offloaded file and verify its checksum |

Ordinary filesystem deletion is not treated as offload.

## Tracked Files and History

These commands operate on storage-tracked files.

| Command | Purpose |
|---|---|
| `sahara ls [PREFIX] [-l] [--tier TIER] [--all]` | List tracked files, optionally with metadata or across all registered folders |
| `sahara rm PATH [--force] [--local]` | Delete a tracked file; `--local` keeps the S3 copy |
| `sahara mv SRC DST` | Move a file in the primary folder and S3 |
| `sahara history [PATH] [--limit N]` | Show synchronization history globally or for one path |

`sahara rm` and `sahara mv` are currently S3-oriented commands. Use ordinary
filesystem tools plus `sahara sync` for local-drive workflows.

## Conflicts

| Command | Purpose |
|---|---|
| `sahara conflicts` | List unresolved synchronization conflicts |
| `sahara resolve [PATH] [--keep local\|remote\|backup]` | Resolve one conflict or run resolution using the selected strategy |

The default resolution strategy is `backup`.

## AWS Archival and Restore

These commands require AWS S3 storage classes; they are not available for local-drive
or MinIO backends.

| Command | Purpose |
|---|---|
| `sahara archive [PATHS] [--older-than DAYS] [--storage-class CLASS] [--dry-run] [--force] [--folder PATH]` | Move selected, old, or all tracked files into another S3 storage class |
| `sahara restore PATH [--days N] [--tier TIER]` | Request temporary access to a Glacier object |
| `sahara restore-status [PATH]` | Check one restore or all pending restores |
| `sahara restore-download PATH` | Download an object after its Glacier restore is ready |
| `sahara usage` | Report current S3 storage usage and estimated cost |
| `sahara usage --simulate [COST OPTIONS]` | Estimate cost from supplied storage and request volumes |

Archive storage classes are `DEEP_ARCHIVE`, `GLACIER_IR`, and `STANDARD`. Restore
tiers are `Expedited`, `Standard`, and `Bulk`.

## Encryption

Encryption applies to optional storage uploads, not the local semantic index.

| Command | Purpose |
|---|---|
| `sahara encryption setup` | Enable AES-256-GCM storage encryption and save the passphrase in the OS keyring |
| `sahara encryption rotate` | Re-encrypt existing S3 objects with a new passphrase |

Rotation currently operates on S3-backed files. Review [SECURITY.md](../SECURITY.md)
before relying on encrypted storage.

## Background Daemon

| Command | Purpose |
|---|---|
| `sahara daemon start [--autostart]` | Start background watching and synchronization |
| `sahara daemon stop` | Stop the daemon |
| `sahara daemon status` | Show running and paused state plus PID and log paths |
| `sahara daemon pause` | Pause synchronization without stopping the process |
| `sahara daemon resume` | Resume a paused daemon |
| `sahara daemon logs [-n LINES] [--follow]` | Show or follow daemon logs |

The daemon is not required for manual indexing, search, or MCP.

## Configuration

| Command | Purpose |
|---|---|
| `sahara config show` | Print every loaded configuration value |
| `sahara config get KEY` | Print one configuration value |
| `sahara config set KEY VALUE` | Save one configuration value |

The default file is `~/.sahara/config.toml`. Use the global
`sahara --config PATH ...` option for another library or configuration.

API keys and bearer tokens should remain in environment variables or a secret manager,
not in Sahara's TOML file.

### Ask: your records and answer endpoint

| Key | Default | Purpose |
|---|---|---|
| `owner_name` | empty | Your name as written in your documents; comma-separated variants allowed (`"Mira Kestrel, M Kestrel"`). `sahara ask` uses it to tell your records from family members' when several hold similar values, and asks you to set it when it cannot tell. It is never sent to a provider |
| `openai_base_url` | empty (`https://api.openai.com/v1`) | An OpenAI-compatible endpoint, such as a gateway, for `answer_provider = "openai"`. Must be https unless it is a loopback address |
| `openai_api_key_env` | empty (`OPENAI_API_KEY`) | Name of the environment variable that holds the key for that endpoint. The key itself never goes in the TOML file |

### OCR (images and scanned PDFs)

| Key | Default | Purpose |
|---|---|---|
| `ocr_enabled` | `false` | Read text from `.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`, `.bmp` and `.webp` images, and from scanned pages of PDFs, wherever indexing runs |
| `ocr_backend` | `auto` | `auto` (`vision` if available, then `tesseract`), `vision` or `tesseract`; other names are rejected by `sahara config set` |

OCR runs locally and sends nothing anywhere. `vision` uses Apple's on-device Vision
framework and is available on macOS only; `tesseract` uses the local tesseract binary.
Install the `ocr` extra (`pip install 'sahara-memory[ocr]'`; on macOS it includes the
pyobjc Vision bindings), and for tesseract also the binary (`brew install tesseract` or
`apt install tesseract-ocr`), then run `sahara config set ocr_enabled true`.

`ocr_enabled` is honoured by `sahara index`, the file watcher, the daemon and the
Claude Desktop extension (`sahara mcp serve --extension`), not only by `sahara index`.

PDFs are read page by page. A page whose text layer has fewer than 20 non-whitespace
characters has its embedded images OCR'd, and the result takes that page's place, so a
mixed PDF (some text pages, some scanned) keeps its page order. Pages with enough text
are never sent to the backend. At most 50 pages per PDF are OCR'd; images over 20 MB
are skipped.

With OCR enabled, `sahara index` prints one extra line, `OCR: N files read, M skipped`,
where skipped counts oversize images, PDFs over the page cap, backend errors and empty
results. If no backend is available it prints a warning with install steps and indexes
everything else as usual. See
[What leaves your machine](../SECURITY.md#what-leaves-your-machine).

## Legacy Folder Commands

These commands predate the index-first `sahara folder ...` interface. They remain
available for compatibility with existing storage-backed workflows.

| Command | Purpose |
|---|---|
| `sahara add PATH [--as NAME] [--dest PREFIX]` | Register an additional folder with storage sync enabled |
| `sahara remove PATH [--force]` | Unregister a legacy sync target without deleting remote data |
| `sahara folders` | List current content roots and their index/sync state |

For new index-only folders, prefer `sahara folder add PATH`.
