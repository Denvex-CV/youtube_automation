# Security Policy

## Security Commitment

We take the security of **Local YouTube Automation Engine** seriously and appreciate responsible disclosure of potential vulnerabilities.

## Supported Versions

There is currently no formal versioned release or long-term support (LTS) policy. Security attention applies to the latest state of the `main` branch.

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

- **Preferred:** Use GitHub's **Private Vulnerability Reporting** ("Security" tab → "Report a vulnerability" on `https://github.com/Denvex-CV/youtube_automation`), if enabled on the repository.
- **Alternative:** If private vulnerability reporting is not enabled, open a minimal public issue asking the maintainer (`Denvex-CV`) for a private contact channel without including any exploit details, payloads, tokens, or reproduction steps.

## What to Include

When reporting privately, please include:

- A concise summary of the vulnerability.
- The affected module or file.
- Potential impact (e.g., credential exposure, unauthorized Telegram approval, path traversal).
- High-level reproduction context.
- Relevant logs with all tokens, chat IDs, and personal paths redacted.
- Suggested mitigation, if known.

## Responsible Disclosure

- Please allow the maintainer time to assess the severity, reproduce the issue, and prepare a fix before any public disclosure.
- Because this is a maintainer-run project, no fixed response or remediation SLA is guaranteed, though reports will be reviewed in good faith.

## Security Scope

Areas of particular sensitivity in this codebase include:

- **Telegram Credentials & Authorization:** `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and chat ID verification in `app/telegram/`.
- **YouTube OAuth Credentials:** `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, and `data/youtube-token.json` refresh tokens.
- **Optional Third-Party Keys:** `ELEVENLABS_API_KEY` (if configured).
- **Local Filesystem & Paths:** `RAW_DIR`, `SCHEDULED_DIR`, `DENIED_DIR`, `THUMB_DIR`, and path-traversal guards in `app/scanner/validator.py` and `app/storage/file_manager.py`.
- **SQLite Database & Metadata:** `data/automation.db` and handling of untrusted filenames, transcripts, and metadata JSON.
- **External Network Requests:** Communication with Telegram Bot API, Google OAuth, and YouTube Data API v3.

## Reporting Restrictions

When researching or reporting issues, please do **not**:

- Publish real API keys, OAuth tokens, or personal chat IDs.
- Share private user data or upload private test videos to unauthorized channels.
- Test against YouTube accounts, Telegram bots, or systems you do not own or have explicit permission to test.

## Security Disclaimer

This project has **not** undergone an independent third-party security audit and makes no guarantee of being vulnerability-free. Users are responsible for securing their local Windows machine, `.env` file, and OAuth token files.
