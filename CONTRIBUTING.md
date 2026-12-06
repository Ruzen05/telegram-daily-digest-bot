# Contributing to Telegram Daily Digest Bot

Thank you for your interest in contributing!

## Local Setup

1. Install [uv](https://docs.astral.sh/uv/).
2. Clone the repository and install dependencies:
   ```bash
   uv sync --python 3.12
   ```
3. Run quality checks before submitting a pull request:
   ```bash
   uv run ruff format .
   uv run ruff check .
   uv run pytest -v
   ```

## Guidelines

- Keep collectors asynchronous, resilient, and decoupled from live network calls in tests (`httpx.MockTransport`).
- Escape all external text before rendering Telegram HTML (`html.escape(..., quote=True)`).
- Validate any external user-supplied URLs through `daily_digest.security.validate_public_url_async`.
- Add unit tests for every new collector, formatter rule, or bot command.
