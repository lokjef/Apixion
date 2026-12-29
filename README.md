# Apixion

**A self-hosted Telegram AI agent powered by a local LLM.** Apixion combines tool use, persistent memory (RAG), document search, MCP integrations, scheduled tasks, Agent Skills, and isolated Docker workspaces.

[Русская документация](README.ru.md) · [Security policy](SECURITY.md) · [Contributing](CONTRIBUTING.md)

> **Current backend status:** this release includes a KoboldCpp client and is tested against KoboldCpp's OpenAI-compatible API. Other servers may work only if they implement the endpoints and request/response behavior Apixion uses; Ollama, llama.cpp server, and other backends are not officially supported by this release.

## Features

- Telegram interface with per-user access control and administrator commands.
- Multi-step agent loop with native tool calling (model/template compatibility matters).
- Persistent conversation history and long-term memory using embeddings, lexical fallback, and hybrid retrieval.
- Automatic indexing and retrieval for supported text documents, PDF, and DOCX files.
- Internet search through KoboldCpp's built-in web-search endpoint.
- MCP integrations over HTTP/SSE and controlled `docker exec`-based servers.
- Built-in, shared, and per-user Agent Skills.
- Per-user Docker sandboxing with resource limits and restricted container privileges.
- Scheduled and one-off tasks stored in SQLite.
- File delivery and document handling through Telegram.

## Requirements

- Python 3.11 or newer.
- Docker Engine or Docker Desktop, with the Docker CLI available, for sandbox features.
- A running KoboldCpp instance exposing its OpenAI-compatible API. An embedding model/API is needed for semantic RAG; lexical retrieval remains available as a fallback.
- A Telegram bot token from [@BotFather](https://t.me/BotFather).

Apixion is a self-hosted application, not a hosted service. You run the bot, model server, and (optionally) Docker on your own machine or server.

## Quick start

1. Clone the repository and enter its directory:

   ```bash
   git clone https://github.com/lokjef/Apixion.git
   cd Apixion
   ```

2. Create and activate a virtual environment:

   ```bash
   # Linux/macOS
   python -m venv .venv
   source .venv/bin/activate
   ```
   ```bash
   # Windows PowerShell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```

3. Install dependencies and create your local configuration:

   ```bash
   # Linux/macOS
   python -m pip install --upgrade pip
   pip install -r requirements.txt
   cp .env.example .env
   ```
   ```bash
   # Windows PowerShell
   python -m pip install --upgrade pip
   pip install -r requirements.txt
   python -m venv .venv
   Copy-Item .env.example .env
   ```

4. Edit `.env` and set at least:

   ```dotenv
   TELEGRAM_TOKEN=your-telegram-bot-token
   ALLOWED_USER_IDS=your_numeric_telegram_user_id
   KOBOLD_URL=http://127.0.0.1:5001
   ```

   Keep `ADMIN_USER_IDS` empty to make the first allowed user the administrator, or set it explicitly. Do not commit `.env`, database files, user workspaces, or MCP configuration.

5. Start KoboldCpp with a model and configuration suitable for your hardware. Example (adjust the model path and GPU options):

   ```bash
   koboldcpp --model /path/to/model.gguf --contextsize 32768 --websearch --jinja
   ```

   Set `KOBOLD_URL` to the server's actual API base URL.

6. Start Apixion:

   ```bash
   python agent.py
   ```

   On first startup, Apixion attempts to build its sandbox image from `Dockerfile.sandbox`. If Docker is unavailable, the bot can start, but sandbox-dependent tools will not be available.

## Configuration

All supported environment variables and their defaults are documented in [`.env.example`](.env.example). Important settings:

| Variable | Purpose |
|---|---|
| `TELEGRAM_TOKEN` | Telegram bot token (secret) |
| `ALLOWED_USER_IDS` | Comma-separated Telegram user IDs allowed to use the bot |
| `ADMIN_USER_IDS` | Optional administrator IDs; defaults to the first allowed ID |
| `KOBOLD_URL` | KoboldCpp API base URL |
| `KOBOLD_API_KEY` | Optional bearer token for the model API |
| `TOOL_MODE` | `native` for native tool calling; `text` for diagnostic fallback |
| `CTX_SIZE`, `MAX_NEW_TOKENS` | Context and generation limits |
| `SANDBOX_NETWORK`, `SANDBOX_USER_NETWORK` | Container network policies |
| `MCP_ADMIN_ONLY` | Restrict MCP tools to administrators (enabled by default) |
| `MCP_ALLOW_HOST_STDIO` | Allow MCP processes on the host (disabled by default) |
| `RAG_AUTO`, `RAG_MIN_SCORE` | Automatic retrieval and relevance threshold |

Restart Apixion after changing `.env` unless a setting is explicitly changed through an administrator command.

## RAG and documents

Apixion retrieves relevant memory and document fragments and adds them to the model context. Text files, DOCX, and text-based PDFs are supported by the current document-ingestion path. Scanned PDFs without a text layer and image OCR are not supported by this release. Semantic retrieval depends on the configured embedding endpoint/model; lexical fallback is available when embeddings cannot be used.

## Telegram commands

| Command | Description |
|---|---|
| `/start`, `/help` | Show help |
| `/reset` | Clear the current conversation history |
| `/stop` | Request cancellation of the current turn |
| `/undo` | Remove the last user/assistant exchange from history |
| `/status` | Show context, Docker, and MCP status |
| `/memory` | View long-term memory; supports deletion and clearing subcommands |
| `/docs` | List indexed documents |
| `/rag <query>` | Inspect retrieval results and scores |
| `/mcp` | List configured MCP servers |
| `/mcp_add`, `/mcp_remove` | Manage MCP servers (administrator) |
| `/sandbox_reset` | Recreate the personal sandbox |
| `/cron` | List scheduled tasks; supports task deletion |
| `/auto` | Manage the auto-responder (administrator) |
| `/env`, `/restart` | Change allowed settings or restart (administrator) |
| `/update` | Apply an administrator-provided update archive/file |

The bot is designed primarily for private Telegram chats, not shared group conversations. Access is restricted by `ALLOWED_USER_IDS`.

## Security

- Run Apixion under a dedicated, unprivileged operating-system account.
- Keep `.env`, `mcp_servers.json`, `data/`, and `workspace/` private and backed up securely.
- Do not expose the Telegram bot to users you do not trust; allowed users may be able to invoke powerful tools.
- Keep MCP permissions narrow. Host-side MCP stdio execution is disabled by default; enabling it runs processes with the bot user's OS privileges.
- Treat Docker sandboxing as defense in depth, not as a virtual machine or a guarantee against container escapes. Never mount the Docker socket, host home directory, SSH keys, or secrets into the sandbox.
- Do not put credentials in prompts, Skills, documents, logs, or repository files.
- Review the [security policy](SECURITY.md) before reporting a vulnerability.

See the detailed Russian documentation in [README.ru.md](README.ru.md) for additional operational notes, MCP examples, sandbox details, and task behavior.

## Development and tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile *.py
```

The GitHub Actions workflow runs the unit test suite and syntax compilation on pushes and pull requests. Tests do not replace integration testing with a real Telegram bot, KoboldCpp instance, and Docker daemon.

Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apixion is distributed under the MIT License. See [LICENSE](LICENSE).
