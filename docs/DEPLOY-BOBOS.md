# Deploying Bob (BobOS) on a Google Cloud VM

One VM runs Bob in Docker, behind Caddy for HTTPS. You push to GitHub; a GitHub Actions workflow logs
into the VM, pulls the commit, rebuilds and restarts Bob. Everything Bob knows lives in Docker volumes,
which survive every rebuild.

```text
GCP VM (Debian 12, static IP)
├── Caddy            https://bob.example.com → 127.0.0.1:8000
└── Docker Compose, project "bobos"
    └── web container (user bob)
        ├── /app             code, skills, built-in plugins (from the image)
        └── volumes
            ├── bobos_bob-data       → /data/client     client data, wiki, uploaded plugins
            ├── bobos_metadata-data  → /data/metadata   users, clients, conversations, jobs, schedules
            ├── bobos_secret-data    → /data/secrets    keys the Admin pasted (CONNECTION, Google Ads)
            ├── bobos_codex-data     → /data/codex      Codex sign-in and sessions
            └── bobos_claude-data    → /data/claude     Claude sessions
```

**Why a VM and not Vercel, Cloud Run or similar:** Bob is one long-running process with a job worker and the
JTBD scheduler, keeps its state on disk, runs chats and plugins for up to 30 minutes, and sandboxes plugin
runs with `bwrap`. Serverless platforms have none of these.

---

## 0. Decide first

| Decision | Recommended |
|---|---|
| **Compose project name** | `bobos`, set once in `.env` as `COMPOSE_PROJECT_NAME=bobos`. Volumes are named after it (`bobos_metadata-data`, …). **Never change it later**: a new name means new, empty volumes, and Bob would look wiped (the old data is still there under the old name). UAT on the Mac uses `bobtheos-uat`; keep them apart. |
| **Address** | A real domain, e.g. `bob.example.com`. For a first test, `STATIC_IP.nip.io` works (see 5). Google sign-in needs HTTPS. |
| **Data** | **Start fresh** (recommended): set up clients, users and plugins again; keys are pasted again by the Admin. Or copy UAT's data (see 9). |
| **Which commits deploy** | Every push to `main`, plus a manual button. A deploy restarts Bob, which **stops any chat or job running at that moment**, so push when nobody is mid-run, or deploy with the manual button. |

The repository is **public**. Pushing publishes every commit: keep keys, passwords and client names out of
tracked files (the hygiene test checks some of this).

---

## 1. Create the VM

- **Compute Engine → VM instances → Create:** `e2-standard-2` (2 vCPU, 8 GB), **Debian 12**, x86-64,
  **50 GB** balanced disk, a region near your users.
- **Network tag:** `bob-web`.
- **VPC network → IP addresses:** promote the VM's external IP to **static**.
- **Firewall rule** `allow-bob-web`: ingress, target tag `bob-web`, source `0.0.0.0/0`, TCP **80, 443**.
  (SSH 22 is open by default.) Don't open 8000.
- **Backups:** Compute Engine → **Snapshots → Snapshot schedules**: daily, keep 14 days, attach it to the
  VM's disk. This backs up all of Bob's volumes.

## 2. Install Docker and Git

SSH in (the **SSH** button in the console, or `ssh USER@STATIC_IP`), then:

```bash
sudo apt update && sudo apt install -y git curl
curl -fsSL https://get.docker.com | sudo sh        # Docker Engine + the `docker compose` plugin
sudo usermod -aG docker "$USER"                     # then log out and back in
docker compose version
```

## 3. Get Bob and write its settings

```bash
cd ~ && git clone https://github.com/razatg/bobTheOs.git bobTheOS && cd bobTheOS
cp .env.example .env && nano .env && chmod 600 .env
```

`.env` is **not in git** (it holds the admin password), so it's written by hand on the VM and kept
only there; deploys never touch it. Replace the local values from `.env.example` with:

```env
COMPOSE_PROJECT_NAME=bobos
BOB_ENVIRONMENT=production
ADMIN_IDENTIFIER=superadmin
ADMIN_PASSWORD=<a long, unique password>
ADMIN_CLIENT_NAME=<your first client's name>
BOB_PUBLIC_BASE_URL=https://bob.example.com
GOOGLE_OAUTH_REDIRECT_URI=https://bob.example.com/api/google-ads/oauth/callback
BOB_CODEX_MODEL=gpt-5.6-luna
BOB_JOB_TIMEOUT_SECONDS=2400          # a whole chat turn; the default 600 cuts off plugins allowed 30 minutes
BOB_MAX_CONCURRENT_JOBS=3             # chat turns at once; more wait their turn (see below)
BOB_DEBUG_LOGGING=false
```

- **How many chats at once.** With the container on both CPUs (`docker-compose.yml`), 3 turns run at
  once and the rest wait briefly ("waiting for the next available worker"). In a test of 5 turns at once on
  one CPU, every turn finished but each took 1.5–2.3 minutes with the CPU pinned, and memory peaked at
  1.15 GB. Raise this only with more vCPUs; scheduled jobs share the same slots.

- **Always set `ADMIN_PASSWORD`.** Without it, `docker-compose.yml` falls back to a default that is public
  in the repository.
- **There is no setting that turns the sandbox off.** Codex's shell, Claude's shell and every plugin run
  are always inside `bwrap`, and Bob refuses to start if it can't run (section 4). Never pass Codex
  `--dangerously-bypass-approvals-and-sandbox`, and never run the container `--privileged` or with
  `seccomp=unconfined`, to get past a sandbox error: without the sandbox, the AI can read every key the
  Admin pasted.

## 4. Build, start and check the sandbox

```bash
docker compose build
docker compose up -d
docker compose ps
curl -fsS http://127.0.0.1:8000/api/health          # {"status":"ok"}
```

**Preflight** (all must pass):

| Check | Command | Expected |
|---|---|---|
| Project name | `docker volume ls \| grep bobos_` | five `bobos_…` volumes |
| Sandbox starts | `docker compose exec web bwrap --ro-bind / / --unshare-all --die-with-parent true && echo ok` | `ok` |
| Launcher | `docker compose exec web ls -l /app/bob` | the file is listed |
| Internet | `docker compose exec web curl -sI https://codeload.github.com \| head -1` | an `HTTP/` line |

Bob runs the same sandbox check when it starts. If it fails, the container stops and `docker compose
logs web` shows `Bob's sandbox (bwrap) cannot start in this container: …`.

### If the sandbox check fails

`bwrap` needs to create Linux namespaces inside the container. Three things can stop it; check them in order.

1. **Docker's syscall filter (seccomp).** Docker's default filter blocks the calls `bwrap` makes. This was
   the cause on the first VM, and it is why Codex was once run with its sandbox turned off.
   `docker-compose.yml` fixes it with `docker/seccomp-bwrap.json`: Docker's default profile plus only those
   calls (`docker/make_seccomp_profile.py` explains how it's built; regenerate it after a Docker major
   upgrade). Check that the container was started with it:
   `docker inspect bobos-web-1 --format '{{json .HostConfig.SecurityOpt}}'` lists `seccomp=…`.
   Error when missing: `No permissions to create a new namespace`.
2. **AppArmor** (Debian and Ubuntu hosts have it on; a Mac doesn't, so this is untested). Docker's
   default AppArmor profile forbids mounts, which `bwrap` needs. Symptoms: the error mentions `mount` or
   `Permission denied`, and `sudo dmesg | grep -i 'apparmor.*denied'` shows `docker-default`. Fix: add
   `- apparmor=unconfined` under `security_opt` in `docker-compose.yml` (the seccomp profile,
   `no-new-privileges` and the unprivileged `bob` user stay in force), commit it, and redeploy.
3. **The VM's kernel** blocks unprivileged user namespaces (rare on Debian 12):
   `sudo sysctl -w kernel.unprivileged_userns_clone=1`, and on Ubuntu 24.04 also
   `kernel.apparmor_restrict_unprivileged_userns=0`; persist both in `/etc/sysctl.d/`.

After each change: `docker compose up -d --force-recreate`, then re-run the preflight.

## 5. HTTPS with Caddy

Point a DNS **A record** for `bob.example.com` at the static IP (or use `STATIC_IP.nip.io` for a test), then:

```bash
sudo apt install -y caddy
echo 'bob.example.com {
    reverse_proxy 127.0.0.1:8000
}' | sudo tee /etc/caddy/Caddyfile
sudo systemctl enable --now caddy && sudo systemctl reload caddy
```

Caddy gets and renews the certificate itself. Make sure `BOB_PUBLIC_BASE_URL` and
`GOOGLE_OAUTH_REDIRECT_URI` in `.env` use the same address, then `docker compose up -d`.

To stop port 8000 being reachable from outside even if a firewall rule is added later, set
`BOB_PORT=127.0.0.1:8000` in `.env` and `docker compose up -d`.

## 6. Sign in the brains

- **Claude** (recommended brain): on your Mac run `claude setup-token`, sign in with the Claude plan
  (Pro/Max/Team/Enterprise), and paste the `sk-ant-oat01-…` token in **Admin → Dashboard → brains**. API
  keys are refused on purpose. Set each client's brain on its overview.
- **Codex:** `docker compose exec web codex login --device-auth`, open the link on your laptop, enter the
  code. Check with `docker compose exec web codex login status`.

Both sign-ins live in volumes and survive rebuilds.

## 7. Set Bob up (Admin, in the browser)

1. Open `https://bob.example.com`, sign in as `superadmin`.
2. **Google Ads App** (if used): base URL, redirect URI (same as `.env`), OAuth client id and secret,
   developer token. Register the same redirect URI in Google Cloud → Credentials → the OAuth client.
3. **Clients:** create each client; set its brain and how its people sign in (below).
4. **USERS & ACCESS:** add users (or send invite codes), approve them, tick **Can build plugins** / **Can schedule** for those who need it.
5. **Plugins:** bring uploaded plugins again (chat: *"Add https://github.com/… as a plugin"*) and work
   through SETUP NEEDED; switch built-ins on per client.
6. **Keys:** each plugin's CONNECTION per client (database URLs, the Meta system-user token, …), then
   resources such as Meta ad accounts, and READ access for users.
7. Test as a normal user: a new chat, one real question per plugin, a follow-up in the same thread, and a
   user with NONE access being refused.

### Signing in: password or Google, per client

Each client signs in one way, chosen on **ADD CLIENT** or on the client's overview (**SIGN-IN**):

- **Password** (the default): people join with an invite code, their email and a password, or the Admin adds
  them with a temporary password.
- **Google**: people sign in with their Google account and have no Bob password. They join with an invite code
  and **CONTINUE WITH GOOGLE**, or the Admin adds their Google email on USERS & ACCESS (no password), after
  which **SIGN IN WITH GOOGLE** works for them. Optionally set the **company email domain** (`yourco.com`) so
  only those addresses get in, even with a forwarded invite.

Each account is one or the other, from when the person joins; nobody moves between them, and a client
changes method only when none of its members would be locked out (remove them first, then add them back:
their account and chats come back with the new method). The superadmin always signs in with a password.

**One-time Google setup** (Admin, before the first Google client):

1. Google Cloud → APIs & Services → **OAuth consent screen**: *Internal* if everyone is in your Google
   Workspace, else *External* with your app name. Scopes: only `openid` and `email` (no Google review).
2. **Credentials → Create OAuth client ID → Web application.** Authorised redirect URI:
   `https://bob.example.com/auth/google/callback` (the dashboard's **GOOGLE SIGN-IN** panel shows the exact
   address). You can use the Google Ads OAuth client instead, by adding this as a second redirect URI.
3. Paste the client ID and secret into **GOOGLE SIGN-IN** on the dashboard and SAVE.

Google sign-in only tells Bob who the person is. Connecting their Google Ads stays a separate step in chat.

## 8. Push to deploy

### Manual deploy (any time)

```bash
cd ~/bobTheOS && git pull --ff-only origin main && docker compose build && docker compose up -d
curl -fsS http://127.0.0.1:8000/api/health
```

### Automatic: GitHub Actions

**On the VM, once:**

```bash
ssh-keygen -t ed25519 -N "" -f ~/deploy_key -C "github-deploy"     # a key only for deploys
cat > ~/deploy.sh <<'EOF'
#!/bin/sh
set -e
cd ~/bobTheOS
git fetch origin main
git reset --hard origin/main
docker compose build
docker compose up -d
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8000/api/health && exit 0; sleep 5; done
echo "Bob did not come back healthy"; docker compose logs --tail=80 web; exit 1
EOF
chmod 700 ~/deploy.sh
# The deploy key may only run deploy.sh, nothing else:
echo "command=\"$HOME/deploy.sh\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $(cat ~/deploy_key.pub)" >> ~/.ssh/authorized_keys
ssh-keyscan -t ed25519 localhost 2>/dev/null | sed "s/^localhost/STATIC_IP/"   # copy for VM_KNOWN_HOSTS (replace STATIC_IP)
cat ~/deploy_key                                                                # copy for VM_SSH_KEY, then:
rm ~/deploy_key ~/deploy_key.pub
```

**In GitHub → the repository → Settings → Secrets and variables → Actions**, add:
`VM_HOST` (static IP), `VM_USER` (your VM user name), `VM_SSH_KEY` (the private key printed above),
`VM_KNOWN_HOSTS` (the keyscan line).

**In the repository**, `.github/workflows/deploy.yml`:

```yaml
name: Deploy
on:
  push:
    branches: [main]
  workflow_dispatch: {}          # the manual "Run workflow" button
concurrency: deploy               # one deploy at a time
jobs:
  deploy:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - name: Deploy over SSH
        env:
          KEY: ${{ secrets.VM_SSH_KEY }}
          KNOWN: ${{ secrets.VM_KNOWN_HOSTS }}
        run: |
          mkdir -p ~/.ssh && chmod 700 ~/.ssh
          printf '%s\n' "$KEY" > ~/.ssh/id_ed25519 && chmod 600 ~/.ssh/id_ed25519
          printf '%s\n' "$KNOWN" > ~/.ssh/known_hosts
          ssh ${{ secrets.VM_USER }}@${{ secrets.VM_HOST }} deploy
```

From then on: `git push origin main` → GitHub **Actions** tab shows the deploy → green when Bob is healthy
again. Red shows the last log lines.

**Roll back:** on the VM, `cd ~/bobTheOS && git reset --hard <good commit> && docker compose build && docker compose up -d`
(then push a fix; the next push deploys `main` again).

## 9. Optional: copy UAT's data instead of starting fresh

Copies clients, users, conversations, wiki, uploaded plugins and **the keys the Admin pasted** (they are
plain files in the secrets volume: handle the archive like a password and delete it afterwards). Not
copied: Codex and Claude sign-ins (sign in again, step 6).

On the Mac, with UAT stopped (`docker compose -p bobtheos-uat stop`):

```bash
for v in metadata-data bob-data secret-data; do
  docker run --rm -v bobtheos-uat_$v:/v -v "$PWD":/out alpine tar czf /out/$v.tgz -C /v .
done
scp metadata-data.tgz bob-data.tgz secret-data.tgz USER@STATIC_IP:~/
rm metadata-data.tgz bob-data.tgz secret-data.tgz
```

On the VM, after step 4 and before any setup:

```bash
cd ~/bobTheOS && docker compose stop
for v in metadata-data bob-data secret-data; do
  docker run --rm -v bobos_$v:/v -v ~:/in alpine sh -c "rm -rf /v/* && tar xzf /in/$v.tgz -C /v"
done
docker compose up -d
docker compose exec -u root web chown -R bob:bob /data/client /data/metadata /data/secrets
docker compose exec -u root web chmod 700 /data/secrets
rm ~/metadata-data.tgz ~/bob-data.tgz ~/secret-data.tgz
docker compose restart web
```

Then fix addresses in **Google Ads App** (base URL, redirect URI), sign in the brains (step 6) and test (step 7).

## 10. Day to day

```bash
docker compose ps
docker compose logs --tail=100 web
curl -fsS http://127.0.0.1:8000/api/health
docker compose exec web tail -n 50 /data/metadata/logs/bob-runtime.jsonl     # job failures and timeouts
df -h && docker system df                                                    # disk
docker image prune -f                                                        # old images after many deploys
```

- **Never** run `docker compose down -v`: `-v` deletes the volumes, which is all of Bob's data.
- **Secrets look unreadable** (`PermissionError … /data/secrets`): `docker compose exec -u root web chown -R bob:bob /data/secrets` and restart.
- **Rotate the admin password** in `.env`, then `docker compose up -d`.

## Release checklist

- [ ] `.env` has `COMPOSE_PROJECT_NAME=bobos`, a real `ADMIN_PASSWORD`, the HTTPS address twice
- [ ] Preflight table all passes, **sandbox included**
- [ ] `https://…` loads with a valid certificate; port 8000 not reachable from outside
- [ ] Claude (and/or Codex) signed in; each client's brain set
- [ ] Each client's sign-in set; for Google clients, GOOGLE SIGN-IN ready and a test person signed in
- [ ] Plugins approved, keys entered per client, users given access
- [ ] One real question per plugin answered as a normal user; NONE access refused
- [ ] A test JTBD job runs at its time
- [ ] Snapshot schedule attached to the disk
- [ ] Deploy workflow green on a test push
