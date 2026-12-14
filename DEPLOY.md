# Deploying Q-Tomate (hosted version) - free, with GitHub sign-in

Everyone signs in with their own GitHub account. The app clones the repo for
each run and pushes using **that person's** token, so branches and commits are
theirs. Only people with **write access** to the repo can use it.

## Before you start - one check
This app holds each user's GitHub token (with write access to your private
repo) in server memory while they're signed in, on a free third-party host.
Confirm your company's policy allows that. If your org restricts OAuth apps,
an org owner must approve it (step 2 covers this).

## 1. Put this folder in a GitHub repo
- Create a **private** repo (e.g. `q-tomate-web`) and push everything in this
  folder to it. It contains your queue names, so keep it private.
- Before pushing, copy over your **latest** `config.py` and `templates/`.
  `.streamlit/secrets.toml` is git-ignored - never commit real secrets.

## 2. Create the GitHub OAuth App
Best: create it under your **organization** (Org -> Settings -> Developer
settings -> OAuth Apps -> New). Org-owned apps are normally trusted by that org
without a separate approval step. A personal account works too.
- Application name: `Q-Tomate`
- Homepage URL: your app's address (see step 3, e.g. `https://q-tomate.streamlit.app`)
- Authorization callback URL: **the same address, exactly**
- Click **Register application**, then **Generate a new client secret**.
  Keep the Client ID and the secret for step 3.

## 3. Deploy on Streamlit Community Cloud (free)
1. Go to https://share.streamlit.io and sign in with GitHub.
2. **Create app** -> pick the repo, branch `main`, main file `app.py`.
3. Open **Advanced settings**: choose your **App URL** (custom subdomain - use
   the same address you gave GitHub in step 2) and paste the **Secrets**
   (copy from `.streamlit/secrets.toml.example`, filling in real values).
4. Deploy. After the first start, in the app's **Settings -> Sharing**, make
   the app viewable by anyone with the link. That is fine: the app itself
   requires GitHub sign-in and write access before it does anything.
   (Community Cloud limits you to one *private* app; this keeps that slot free.)

## 4. Using it
Open the URL -> **Sign in with GitHub** (a new tab opens; approve; you land back
here signed in) -> pick queue types, store, region, country -> **Execute**.
The result is a pushed branch plus a link to open the pull request.

## Day-to-day changes
- New store / country codes, new templates, category changes: edit
  `config.py` / `templates/` in the app's GitHub repo and commit. The app
  redeploys itself within a minute. (The in-app list editor from the desktop
  version is intentionally not here - a hosted server's disk is temporary.)

## Troubleshooting
| Symptom | Fix |
|---|---|
| "This app isn't fully configured" | A secret is missing - compare with `secrets.toml.example`. |
| GitHub says redirect_uri mismatch | The callback URL in the OAuth App must equal `redirect_uri` exactly. |
| "has no access to repo" after signing in | Not on the repo, or the org hasn't approved the OAuth App - ask an org owner (Org settings -> Third-party access). |
| "behind SAML single sign-on" | On the GitHub authorize page click **Authorize** next to the org, then sign in again. |
| App shows "Zzzz / wake up" | Free apps sleep after inactivity; click the button, it restarts in ~30s. |
| "git is not installed" | Make sure `packages.txt` (contains `git`) is in the repo, then reboot the app. |
| Someone left the team | Remove their write access to the repo; their token stops working for it. They can also revoke at github.com/settings/applications. |

## How sign-in is protected (for your security review)
- Sign-in uses GitHub's standard OAuth web flow with a signed, expiring `state`.
- The token lives only in that browser session's server memory; it is never
  written to disk or logs, is passed to git through an environment variable
  (not the command line), and is scrubbed from any error text.
- Each run clones into its own temporary folder, deleted afterwards.
- Access = push permission on the configured repo (optionally narrowed by `allowed_users`).
