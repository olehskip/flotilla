# Security Policy

## Reporting a vulnerability

Do not open a public issue or pull request for security vulnerabilities.

Report vulnerabilities privately through GitHub Security Advisories on the repository (or directly to the maintainer, Oleh Skip). Include:

- A clear description of the issue and affected component (`flotilla serve`, runner/driver, shims, web UI, Telegram bot, or VS Code extension).
- Minimal reproduction steps or proof of concept.
- Potential impact and any suggested mitigation.

We will acknowledge reports promptly and coordinate a fix before public disclosure.

## Security model and scope

Flotilla runs local agent sessions on a host you control. Key security boundaries include:

- **Network exposure and authentication:** `flotilla serve` binds `127.0.0.1:8005` by default. If you bind a non-loopback address via `FLOTILLA_BIND`, protect it on a trusted network or behind TLS/VPN. The web API requires HTTP Basic authentication backed by a salted scrypt hash in `state/passwd` (mode `600`), and state-changing `POST` requests enforce same-origin checks.
- **File permissions:** `state/` is created mode `700`; `state/flotilla.db`, sockets, `state/passwd`, `state/telegram.json`, and `state/client-errors.log` are mode `600`.
- **Environment isolation:** `flotilla/server.py` strips serve-only secrets and network settings (`SERVE_ONLY_ENV`, including `FLOTILLA_BIND`, `FLOTILLA_PORT`, `FLOTILLA_TELEGRAM_TOKEN`, `FLOTILLA_TELEGRAM_API`, and `FLOTILLA_TELEGRAM_CHAT_ID`) from spawned session environments.
- **Untrusted session inputs:** Remote SSH host records written by `bin/ssh` are validated strictly against `FLOTILLA_SSH_HOSTS` and safe path rules before `serve` connects under `BatchMode=yes` without relaxing host key verification. Artifact and image reads enforce canonical path containment and symlink checks (`O_NOFOLLOW`).
- **Delegate path guards:** Edit-mode delegates are constrained to their workspace roots and blocked from modifying `state/`, `graph.json`, and any directories listed in `FLOTILLA_PROTECTED_DIRS`.

## Secret handling

- Never commit `.env`, `.env.*`, `local/flotilla.env`, `state/`, or real tokens (Telegram, GitLab, LLM provider keys, SSH keys).
- Store `FLOTILLA_TELEGRAM_TOKEN` in `$FLOTILLA_HOME/.env` (mode `600`) or pass it only to `flotilla serve`.
- Store GitLab credentials in environment variables (`GITLAB_URL`, `GITLAB_TOKEN`) or an external mode-`600` file referenced by `FLOTILLA_GITLAB_ENV`.
