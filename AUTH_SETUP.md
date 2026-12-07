# GitHub Authentication and Repo Extraction: Setup Guide

This patch makes "Connect with GitHub" work end to end and lists **all** repos in the
signed-in user's GitHub account (owned, collaborator and organisation repos), ready to import.

## Gaps fixed, in priority order

| # | Gap | Why it ranked here | Fix |
|---|-----|--------------------|-----|
| 1 | After GitHub login the server redirected to `:8000/` instead of the UI (`:5173`), and `.env.example` placeholders counted as real OAuth credentials | Blocked login completely | `FRONTEND_URL` setting, redirect with the token in the URL fragment, UI reads it and shows errors; placeholder values are ignored |
| 2 | Repo list silently returned `[]` on any error and was capped at 50 | This is "my repos don't show up" | Paginated fetch of all repos with clear 401/429/502 messages and a Retry button |
| 3 | One GitHub token shared by every visitor | Cross-user data leak | Token is looked up per request from the signed-in user's own account |
| 4 | Anyone could point the server at any folder (`/etc`, `~/.ssh`) | Critical security hole | Only `data/repos`, `fixtures`, previously imported repos and `GITCONTEXT_ALLOWED_ROOTS` are allowed |
| 5 | Missing `logger` in `routes.py` | Crash on a failed DB save during import | Defined |
| 6 | Chat, investigate, patch and import needed no login | Matters once hosted for others | `GITCONTEXT_REQUIRE_AUTH=1` turns on the login gate |
| 7 | Plaintext tokens, wildcard CORS with credentials, token in the query string | Hardening | Fernet encryption (`GITCONTEXT_SECRET_KEY`), CORS allow-list, fragment redirect, configurable scope |

## Steps to apply

1. Unzip this patch **over the root of your repo**. It only contains changed and new files.
2. `pip install -e ".[secure]"` (adds `cryptography` for token encryption).
3. Create a GitHub OAuth App at https://github.com/settings/developers -> *New OAuth App*:
   - Homepage URL: `http://localhost:5173`
   - Authorization callback URL: `http://localhost:8000/api/auth/github/callback`
4. `cp .env.example .env` and fill in `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`.
   Keep `FRONTEND_URL=http://localhost:5173` for dev. If you serve the built UI from the backend, leave it empty.
5. Optional but recommended: generate `GITCONTEXT_SECRET_KEY`. The command is in `.env.example`.
6. Run backend (`gitcontext serve` or `python -m gitcontext.server.app`) and frontend (`cd frontend && npm run dev`).
7. In the UI: GitHub button -> **Connect with GitHub** -> approve -> the modal reopens on **My Repositories** -> click a repo to import it.
8. Run `pytest`. The new tests are in `tests/test_auth_hardening.py`.

## Troubleshooting

- **"GitHub OAuth is not configured"**: `GITHUB_CLIENT_ID` or `GITHUB_CLIENT_SECRET` is empty or still a placeholder. Restart the backend after editing `.env`.
- **GitHub shows a 404 or "redirect_uri mismatch"**: the callback URL in your OAuth App must match `GITHUB_REDIRECT_URI` exactly.
- **Private repos missing**: the OAuth scope must include `repo` (the default). Organisations that restrict OAuth apps need an owner to approve the app.
- **Remote hosting**: set `FRONTEND_URL`, `GITHUB_REDIRECT_URI` and `CORS_ORIGINS` to your real HTTPS URLs and set `GITCONTEXT_REQUIRE_AUTH=1`.

## Known limitation (not changed)

The server keeps **one active repository in memory**, so two people using the same server at the same
moment would switch each other's open repo. Tokens and repo lists are now per user, but the active-repo
state is not. That is a larger refactor, so it's fine for local use and small teams taking turns.
