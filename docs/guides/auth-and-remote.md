# Authentication, Remote Access, and Integrations

Flotilla defaults to loopback-only local login so a fresh clone is safe on a shared machine. This guide covers configuring persistent local settings, choosing an authentication mode for remote access, enabling Telegram topics, and pairing the VS Code extension.

## Machine-local configuration (`local/flotilla.env`)

Keep machine-specific settings outside git by copying the template at the repository root:

```bash
mkdir -p local
cp flotilla.env.example local/flotilla.env
```

`local/` is git-ignored. `flotilla up`, `flotilla serve`, `flotilla deploy`, and `flotilla land` automatically load `local/flotilla.env` when `FLOTILLA_HOME` is unset or inside the checkout. Explicitly exported shell variables always win, and session subprocesses (`runner`, `mcp-tools`) never reload serve-only variables. Set `FLOTILLA_NO_LOCAL_ENV=1` to disable loading.

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `FLOTILLA_BIND` / `FLOTILLA_PORT` | `127.0.0.1` / `8005` | HTTP bind address and port |
| `FLOTILLA_AUTH_MODE` | auto (`oidc` or `local`) | Authentication mode (`local`, `basic`, `oidc`, `proxy`) |
| `FLOTILLA_PUBLIC_URL` | unset | External base URL for OIDC callbacks and Telegram board links |
| `FLOTILLA_FORWARDED_ALLOW_IPS` | unset | Trusted reverse-proxy IPs/CIDRs (required for `proxy` mode) |
| `FLOTILLA_HARNESS` | unset (disabled) | Optional instructions file checked for session staleness |
| `FLOTILLA_HARNESS_TREE` | auto (`.git` check) | `1`/`true` hashes parent tree, `0`/`false` hashes file only |
| `FLOTILLA_PROTECTED_DIRS` | unset | Colon-separated directories edit-mode delegates cannot modify |
| `FLOTILLA_SSH_HOSTS` | unset (disabled) | Comma-separated globs of SSH hosts tagged by `bin/ssh` and polled by serve |
| `FLOTILLA_GITLAB_ENV` | unset | Optional env file with `GITLAB_URL` and `GITLAB_TOKEN` |
| `FLOTILLA_PROMPT_OVERLAY` | unset | Optional markdown/text file appended to every session's speaking contract |

See the [configuration template](../../flotilla.env.example) and [API reference](../api.md) for more options.

### Example local settings

```bash
FLOTILLA_BIND=127.0.0.1
FLOTILLA_PORT=8005
FLOTILLA_PUBLIC_URL=https://flotilla.example.com
FLOTILLA_HARNESS=~/workspace-rules/CLAUDE.md
FLOTILLA_PROTECTED_DIRS=~/workspace-rules
FLOTILLA_SSH_HOSTS=*.remote.example.com
FLOTILLA_GITLAB_ENV=~/.config/flotilla/gitlab.env
FLOTILLA_TELEGRAM_CHAT_ID=-1001234567890
FLOTILLA_PROMPT_OVERLAY=~/flotilla/local/prompt-overlay.md
```

## Authentication modes (`FLOTILLA_AUTH_MODE`)

`flotilla serve` validates auth configuration before binding HTTP and exits `1` on invalid settings. Four modes are supported:

### 1. `local` (default)

Serves a browser sign-in page backed by `state/passwd` (created with `uv run flotilla passwd`), issues HMAC-SHA256 signed `HttpOnly` `flotilla_session` cookies with sliding renewal, and retains HTTP Basic compatibility for scripts and API clients.

- Auto-generates `state/auth_cookie_secret` if `FLOTILLA_AUTH_COOKIE_SECRET` is unset.
- Sets the `Secure` cookie attribute automatically when `FLOTILLA_PUBLIC_URL` starts with `https://` or when served over HTTPS (`FLOTILLA_AUTH_HTTPS_ONLY` overrides).

### 2. `basic`

Pure HTTP Basic authentication against `state/passwd` without cookie login routes. Set:

```bash
FLOTILLA_AUTH_MODE=basic
```

### 3. `oidc` (Authentik, Keycloak, Okta, or any standard OIDC provider)

Uses Authorization Code flow with PKCE (`S256`), asymmetric-only JWKS verification, and signed session cookies.

1. Register an OAuth2/OIDC application in your identity provider (for example Authentik, Keycloak, or Okta):
   - **Redirect URI:** `<FLOTILLA_PUBLIC_URL>/auth/callback` (e.g. `https://flotilla.example.com/auth/callback`)
   - **Grant type:** Authorization Code with PKCE (`S256`)
   - **Scopes:** `openid profile email` (add `groups` if filtering by group)
2. Generate a cookie signing secret (at least 32 non-whitespace characters and 8 distinct characters):

   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(36))'
   ```

3. Set the OIDC variables in `local/flotilla.env` or `$FLOTILLA_HOME/.env`:

   ```bash
   FLOTILLA_AUTH_MODE=oidc
   FLOTILLA_PUBLIC_URL=https://flotilla.example.com
   FLOTILLA_AUTH_METADATA_URL=https://sso.example.com/application/o/flotilla/.well-known/openid-configuration
   FLOTILLA_AUTH_CLIENT_ID=flotilla
   # Optional for confidential clients; omit for public PKCE clients:
   FLOTILLA_AUTH_CLIENT_SECRET=<client-secret>
   FLOTILLA_AUTH_COOKIE_SECRET=<generated-secret>
   # Optional access allowlists (ANDed when both are set):
   FLOTILLA_AUTH_ALLOWED_USERS=alice@example.com
   FLOTILLA_AUTH_ALLOWED_GROUPS=engineering
   ```

When `FLOTILLA_AUTH_METADATA_URL` is configured and `FLOTILLA_AUTH_MODE` is unset, Flotilla selects `oidc` automatically unless `FLOTILLA_AUTH_DISABLED=true`.

### 4. `proxy` (trusted reverse-proxy forward-auth)

For deployments behind Caddy, Nginx, Traefik, or Authentik Outpost forward-auth. This mode is fail-closed and requires an explicit list of trusted proxy IPs or CIDRs in `FLOTILLA_FORWARDED_ALLOW_IPS` (wildcards `*` and hostnames are refused):

```bash
FLOTILLA_AUTH_MODE=proxy
FLOTILLA_PUBLIC_URL=https://flotilla.example.com
FLOTILLA_FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8
FLOTILLA_AUTH_PROXY_USER_HEADER=X-authentik-username
FLOTILLA_AUTH_PROXY_GROUPS_HEADER=X-authentik-groups
FLOTILLA_AUTH_ALLOWED_USERS=alice
FLOTILLA_AUTH_ALLOWED_GROUPS=flotilla-users
FLOTILLA_AUTH_PROXY_LOGOUT_URL=/outpost.goauthentik.io/sign_out
```

## Optional Telegram forum-topic bot

Telegram stays disabled until both `FLOTILLA_TELEGRAM_TOKEN` and a negative supergroup `FLOTILLA_TELEGRAM_CHAT_ID` are configured:

1. Create a bot via `@BotFather` and disable **Group Privacy** (`/setprivacy → Disable`).
2. Create a private Telegram supergroup with **Topics** enabled and promote the bot to administrator with **Manage Topics** and **Delete Messages**.
3. Store the token in `$FLOTILLA_HOME/.env` (mode `600`) and the negative supergroup ID in `.env` or `local/flotilla.env`:

   ```bash
   FLOTILLA_TELEGRAM_TOKEN=<bot-token>
   FLOTILLA_TELEGRAM_CHAT_ID=-1001234567890
   ```

   You can also set both variables in the environment that starts `flotilla serve`.

4. Restart `flotilla serve`, post one message in the supergroup, and approve your sender in the web board bell's **Telegram** tab.

Once linked, the bot automatically creates and maintains four topics on demand: **Questions** (`ask_user`, Claude SDK `AskUserQuestion`, structured driver questions, and secret link notices), **Approvals** (driver permission prompts, Guardrails `Ask`, and manager action approvals), **Agent alerts** (explicit `alert_user` notifications from sessions), and **Alerts** (Flotilla monitoring alerts such as tracked runs, OOM kills, usage limits, session errors, resource pressure, and unread message notices). When any input-requiring card is answered, decided, dismissed, cancelled, or fulfilled from either the web board or Telegram, the bot deletes the card, any ForceReply `Other` prompt, and (best-effort) your accepted Telegram reply message; if Telegram refuses deletion or retries are exhausted, the bot falls back to editing the card in place with its final outcome and clearing its buttons.

## Open a remote folder from the board

In **Settings → VS Code SSH host**, save the Remote-SSH alias configured on this device. **Open folders in a new window** is on by default. It adds `?windowId=_blank` to folder links. Turn it off to let VS Code choose the window. File and diff links keep their line targets. Each browser saves its own alias and switch.

## VS Code extension

The companion extension in [vscode-ext/](../../vscode-ext/README.md) connects directly over the host's local Unix socket (`state/flotilla.sock`) in VS Code Remote-SSH or local VS Code.

### Build and install

```bash
cd vscode-ext
npm run typecheck
npm run compile
python3 scripts/package_vsix.py
code --install-extension dist/flotilla-vscode.vsix
```

### Core workflow

- **Status bar & session menu:** auto-matches the active workspace folder, shows open question/permission counts, lets you pin sessions, jump to the web board (`flotilla.boardUrl`, default `http://127.0.0.1:8005`), or answer waiting prompts (`Ctrl+Alt+J` / `Cmd+Alt+J`).
- **Branch Review & GitLab MRs:** review working-tree changes, branch-to-branch diffs (`tips` or `since split`), or GitLab Merge Requests (`!24` or MR URL using `GITLAB_URL`/`GITLAB_TOKEN` or `FLOTILLA_GITLAB_ENV`) in a single deduplicated multi-diff tab.
- **Incremental review rounds & Ready for Review inbox:** checkpoint reviewed commits (**Finish Review Round** / **Review New Changes**), leave inline review comments on code and Markdown specs, and track persistent review threads (`Sent → Agent responded → Ready for verification → Resolved`).

See [vscode-ext/README.md](../../vscode-ext/README.md) for all commands, shortcuts, and settings.
