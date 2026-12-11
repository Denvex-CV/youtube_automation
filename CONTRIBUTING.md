# Contributing to Local YouTube Automation Engine

Thank you for your interest in contributing to **Local YouTube Automation Engine**.

## Welcome and Purpose

This project aims to provide a reliable, restart-safe local Windows pipeline for inspecting raw videos, generating thumbnails, obtaining two-step Telegram approval, and scheduling YouTube uploads. Contributions that improve reliability, clarity, and documentation are welcome.

## Types of Contributions

You can participate in several ways:

- **Documentation improvements:** Clarifying setup steps, fixing typos, or improving examples.
- **Bug reports:** Reporting reproducible defects in file scanning, state transitions, scheduling, or API handling.
- **Feature suggestions:** Proposing focused improvements that fit a local, human-in-the-loop workflow.
- **User experience feedback:** Sharing friction points in `setup.bat`, CLI output, or Telegram messages.
- **Security reports:** Reporting suspected vulnerabilities privately per [SECURITY.md](SECURITY.md).

## Before Contributing

1. Read the [README](README.md) to understand the current architecture and scope.
2. Check existing GitHub issues to avoid duplicate reports.
3. For substantial changes or new integrations, open an issue to discuss the proposal with the maintainer before investing significant implementation effort.

## Issue Guidelines

When opening a bug report or feature request, please include:

- A clear, specific title and summary.
- **Expected behavior** vs. **actual behavior**.
- Environment details (Windows version, Python version, FFmpeg version).
- Sanitized logs or error messages (**never** include `.env` values, tokens, OAuth JSON, or personal paths/chat IDs).

## Pull Request Guidelines

- Keep pull requests focused on a single concern.
- Ensure existing automated tests pass (`python -m pytest -v`) and add tests for new behavior where applicable.
- Do not include `.env`, `data/`, `logs/`, `.venv/`, or real credentials in any commit.
- Update documentation whenever CLI flags, configuration variables, or workflows change.

## Documentation Standards

- Use clear, accurate technical prose without marketing exaggeration.
- Keep Markdown formatting consistent and verify all internal links.
- Do not document unimplemented or unverified features as working.
- Never include real API keys, tokens, or personal data in examples.

## Review and Maintainer Authority

All issues and pull requests are subject to review and acceptance by the repository maintainer (`Denvex-CV`). Submitting a contribution does not guarantee acceptance or a specific release timeline.

## Code of Conduct

This repository does not currently have a separate `CODE_OF_CONDUCT.md` file. Contributors are expected to communicate respectfully and constructively. Adding a formal `CODE_OF_CONDUCT.md` (such as the Contributor Covenant) is recommended as a future repository publishing step if external collaboration grows.
