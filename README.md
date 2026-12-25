# Amenity

Amenity is a Discord bot with utility, AI, crypto, reminder, template, game, GitHub, and moderation-style helper commands. It is built with `discord.py` and loads command modules from the `cogs/` directory.

![Amenity](https://github.com/xevfx/amenity/blob/main/assets/bot/banner.png)

## Requirements

- Python 3.12 or newer
- A Discord application and bot token
- The Server Members intent enabled for the bot in the Discord Developer Portal
- Optional API keys/Secrets for AI, crypto, GitHub, and webhook logging features

## Setup

1. Clone the repository and enter the project directory.

   ```bash
   git clone https://github.com/xevfx/amenity.git
   cd amenity
   ```

2. Create and activate a virtual environment.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

   On Windows PowerShell:

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

3. Install dependencies.

   ```bash
   python -m pip install --upgrade pip
   pip install -r requirements.txt
   ```

4. Create your environment file.

   ```bash
   cp .env.example .env
   ```

5. Edit `.env` and add at least your Discord bot token.

   ```env
   TOKEN=your_discord_bot_token
   ```

6. Start the bot.

   ```bash
   python main.py
   ```

## Configuration

The bot reads settings from `.env` with `python-dotenv`.

| Variable | Required | Purpose |
| --- | --- | --- |
| `TOKEN` | Yes | Discord bot token used to log in. |
| `GUILD_ID` | No | Leave empty for global command sync. Set a guild ID to sync a development copy there instead. |
| `USAGE_HOOK` | No | Discord webhook URL for command usage logs. |
| `ERROR_HOOK` | No | Discord webhook URL for command error logs. |
| `SUGGESTION_HOOK` | No | Discord webhook URL where `/suggestion` messages are sent. |
| `REPORT_HOOK` | No | Discord webhook URL where `/report` messages are sent. |
| `GH_TOKEN` or `GITHUB_TOKEN` | No | GitHub token for GitHub-related commands. |
| `GROQ_API_KEY` / `GROQ` | No | Groq API key or alias used by AI commands. |
| `GOOGLE_API_KEY` / `GOOGLE` | No | Google API key or alias used by AI commands. |
| `OPENROUTER_API_KEY` / `OPENROUTER` | No | OpenRouter API key or alias used by AI commands. |
| `POLLINATIOAI` | No | Optional AI provider setting used by AI commands. |
| `BLOCKCYPHER_TOKEN` | No | Optional BlockCypher token for crypto commands. |
| `ETHERSCAN_API_KEY` | No | Optional Etherscan API key for crypto commands. |
| `BSCSCAN_API_KEY` | No | Optional BscScan API key for crypto commands. |
| `TAVILY_API_KEY` (or `TAVILY_KEY`) | No | Tavily API key required by the premium `/search` command. |

Keep `.env` private. Do not commit real tokens or API keys.

When deploying, add `TAVILY_API_KEY` as a runtime environment variable/secret in
the host's service settings (a local `.env` file is not shipped with the
application). Paste only the key value, without quotes. `TAVILY_KEY` is also
accepted for hosts that use that secret name.

## Discord Bot Setup

1. Open the Discord Developer Portal.
2. Create an application, then create a bot for it.
3. Copy the bot token into `TOKEN` in `.env`.
4. Enable the Server Members Intent. The bot requests it at startup.
5. Invite the bot with the `applications.commands` scope and the permissions your commands need.

Slash commands are the primary interface and are synced when the bot starts. For compatibility, message commands run only when the message starts with an explicit mention of the bot; there is no regular text prefix. Message Content Intent is not required for this mention-only fallback.

## Development

Run the offline suite with Python 3.12 or newer. The startup test loads all extensions in a temporary directory and mocks Discord command registration. No bot token or API keys are needed.

```bash
pytest
```

Run the command workflow test only:

```bash
pytest tests/test_command_workflow.py
```

Run linting:

```bash
ruff check .
```

Format code:

```bash
ruff format .
```

The command workflow test writes a report to:

```text
artifacts/command-workflow-report.json
```

Optional test limits can be adjusted with:

```bash
COMMAND_TEST_MAX_SECONDS=5.0 COMMAND_TEST_MAX_RSS_DELTA_MB=128.0 pytest
```

### Performance checks

Run the local benchmarks from the repository root.

```bash
python -m benchmarks.hot_paths
```

The script reports median wall times over seven runs for 100,000 cache hits, 1,000 missing command mentions, and cold autocomplete over 1,000 templates. It also counts requests when 30 callers share a failing upstream service. It uses temporary SQLite and JSON files. Compare results on the same machine and Python version. These timings exclude Discord and network latency.

### Runtime and storage

- Run blocking SQLite operations through `asyncio.to_thread`. The `core.database.database` context manager commits or rolls back and closes the connection. Use `immediate=True` for read-modify-write operations.
- Use `core.workers.run_cpu` for image processing and other CPU-heavy work. Its queue and execution time are bounded separately from the database workers.
- The shared cache holds up to 4,096 entries. Concurrent callers share a load, including transient failures. A result rejected by `cache_if` is retried on the next independent request. Invalidate after a successful write.
- Reminders check for due work every 30 seconds. Idle checks skip SQLite until the next known deadline or a five-minute refresh. Inserting a reminder through the bot updates the deadline immediately. Run one reminder dispatcher per database to avoid duplicate sends.

## Project Structure

```text
api/        Shared helpers for HTTP, logging, pagination, parsing, and UI components.
cogs/       Discord command modules loaded automatically at startup.
core/       Bot lifecycle, checks, help, cache, workers, and SQLite storage.
benchmarks/ Offline cache, command mention, and template benchmarks.
data/       Local SQLite databases used by bot features.
docs/       Generated or maintained documentation artifacts.
tests/      Pytest suite.
main.py     Application entry point.
```

## Troubleshooting

- `TOKEN not found in environment variables.`: create `.env` and set `TOKEN`.
- Commands do not appear immediately: global Discord application command sync can take time to propagate.
- Message commands do not respond: start the message with an explicit mention of the bot.
- Import errors: activate the virtual environment and rerun `pip install -r requirements.txt`.
- Webhook logs are missing: check that `USAGE_HOOK` and `ERROR_HOOK` are valid Discord webhook URLs.
- Suggestion/report feedback is missing: check that `SUGGESTION_HOOK`/`REPORT_HOOK` are set to valid Discord webhook URLs.

## License

This project is licensed under the terms in [LICENSE](LICENSE).
