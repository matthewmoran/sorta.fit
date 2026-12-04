# GitHub App Authentication

Sorta.Fit can post its pull request reviews as a GitHub App (a bot such as `sorta-fit-bot[bot]`) instead of as you. This solves one specific problem: GitHub does not let you approve your own pull request. The code runner opens PRs with your normal GitHub credentials, so without a second identity the review runner cannot approve them. The merge runner only merges PRs whose review decision is `APPROVED`, so it then waits for a human approval.

## Overview

Without a GitHub App, every GitHub operation uses whatever the `gh` CLI and git are logged in as, usually your personal account. When the review runner tries to approve or request changes on a PR you authored, GitHub refuses, and the runner falls back to posting the review as an ordinary PR comment marked `[APPROVED]` or `[CHANGES REQUESTED]`. A comment is not a review, so the PR never reaches `APPROVED`.

With a GitHub App configured:

- The code runner still pushes branches and opens PRs as you.
- The review runner submits its reviews (`gh pr review`), and its fallback comments, as the bot. Since the bot is not the PR author, approvals and change requests work.
- The merge runner then sees a real `APPROVED` decision and can merge.
- The app only needs pull request access, and the token it uses is short-lived and refreshed every polling cycle.

The token is deliberately not used for anything else. If PRs were opened as the bot, the bot could not review them either.

## Setup

### 1. Register a GitHub App

On GitHub, go to **Settings > Developer settings > GitHub Apps > New GitHub App** (or the same page under your organization's settings).

- **Name:** for example `sorta-fit-bot`. This is the name reviews appear under.
- **Homepage URL:** any valid URL. GitHub requires one; Sorta.Fit does not use it.
- **Webhooks:** clear **Active**. Sorta.Fit polls; it does not receive GitHub events.
- **Callback URL:** leave empty.

### 2. Set permissions

Under **Repository permissions**, grant:

| Permission | Access | Used for |
|------------|--------|----------|
| Pull requests | Read and write | Submitting reviews and posting review comments |

Leave everything else at **No access**. Sorta.Fit never pushes, opens PRs or merges with the app token, so the app does not need write access to repository contents.

### 3. Install the app

1. On the app's settings page, click **Install App**.
2. Choose the repository (or repositories) Sorta.Fit works on.
3. Confirm.

### 4. Collect the credentials

1. **App ID:** the number shown on the app's **General** settings page.
2. **Private key:** click **Generate a private key** on the same page and save the downloaded `.pem` file somewhere safe. `*.pem` is gitignored in the sorta.fit folder, but a location outside any repository is better.
3. **Installation ID:** open the installation (for a personal account, **Settings > Applications > Installed GitHub Apps**, then **Configure**). The number at the end of the URL, for example `https://github.com/settings/installations/12345678`, is the installation ID.

### 5. Configure Sorta.Fit

Add the three values to `.env` by hand. The setup wizard does not have fields for them, but it keeps them when it saves.

```bash
GH_APP_ID=123456
GH_APP_INSTALLATION_ID=78901234
GH_APP_PRIVATE_KEY_PATH=/absolute/path/to/sorta-fit-bot.pem
```

Set all three or none. If none is set, GitHub App authentication is off and everything uses your default `gh` login. If only some are set, Sorta.Fit logs an error naming the missing ones (see [Failure behavior](#failure-behavior)).

## How it works

### Token generation

`sortafit/gh_auth.py` does the exchange with PyJWT and requests:

1. `generate_github_app_token()` reads the private key and signs a JWT with RS256. The JWT's issuer is the App ID, it is backdated 60 seconds to allow for clock skew, and it expires after 5 minutes (GitHub accepts at most 10).
2. It sends the JWT to `POST https://api.github.com/app/installations/{installation_id}/access_tokens` with a 30-second timeout and expects `201 Created` with a `token` in the body.
3. `refresh_gh_token(config)` stores that installation token on `config.gh_app_token`. It is kept in memory only; it is not written to disk and not exported to the process environment.

### Where the token is used

`ReviewRunner._gh_review_env()` in `sortafit/runners/review.py` copies the environment and sets `GH_TOKEN` to the app token for two subprocesses only: `gh pr review` and, if that fails, the fallback `gh pr comment`. Fetching the PR diff, pushing, opening PRs and merging all keep using your default credentials.

### Refresh cycle

`run_loop()` in `sortafit/loop.py` calls `refresh_gh_token(config)` at the start of every polling cycle, after taking `.automation.lock` and before the `cycle_started` event and any runner:

```
Cycle starts
  -> lock acquired
  -> refresh_gh_token(config)        new installation token on config.gh_app_token
  -> cycle_started event
  -> runners run                     review runner posts reviews as the bot
  -> cycle_completed event
  -> lock released, sleep until the next cycle
```

GitHub installation tokens expire after one hour. Because a new one is minted every cycle, the token in use is always recent.

### Failure behavior

| Situation | What happens |
|-----------|--------------|
| No `GH_APP_*` setting is set | Nothing to do. Reviews are posted with your default `gh` login. |
| All three set and the token is minted | Reviews are posted as the bot. |
| `GH_APP_ID` and `GH_APP_INSTALLATION_ID` set, but the key path is empty, the key file is missing, or GitHub rejects the request | An error is logged and the whole cycle is skipped: no runner runs and a `cycle_completed` event with `outcome: auth_failed` is written. The next cycle tries again. This keeps the review runner from silently posting as you when you asked for the bot. |
| Some settings set, but `GH_APP_ID` or `GH_APP_INSTALLATION_ID` is missing | An error names the missing settings, a warning says Sorta.Fit is falling back to default auth, and the cycle runs with your default `gh` login. |

## Security

- **Private key.** Keep the `.pem` file outside any repository, or at least rely on the `*.pem` ignore rule, and restrict it on macOS/Linux with `chmod 600 /path/to/key.pem`. Never commit it.
- **Short-lived tokens.** Installation tokens expire after an hour and only exist in the running process.
- **Minimal permissions.** Pull requests read and write is all the app needs.
- **No logging.** The token and the JWT are never printed. The only log line on success is `GitHub App token refreshed (sorta-fit-bot)`.

See [Security Model](security.md) for the rest of Sorta.Fit's protections.

## Verifying the setup

### Check that a token can be minted

From the sorta.fit folder, with the package installed:

```bash
python -c "from sortafit.config import load_config; from sortafit.gh_auth import refresh_gh_token; c = load_config(); refresh_gh_token(c); print('token minted' if c.gh_app_token else 'no token')"
```

`token minted` means the App ID, installation ID and key work. Otherwise the error logged just above the last line says what failed. The command prints neither the token nor any other secret.

### Check a real review

Make sure `review` is in `RUNNERS_ENABLED`, move a card whose PR Sorta.Fit opened into the review lane, and let the loop run (`python -m sortafit`). On the PR, the review should appear under the app's name (for example `sorta-fit-bot[bot]`) as a formal approval or change request, not as a comment.
