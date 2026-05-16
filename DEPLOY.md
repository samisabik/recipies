# Deploy on Raspberry Pi

LAN-only, single-family deploy. Assumes a fresh Raspberry Pi (4 / 5,
**64-bit** Raspberry Pi OS Bookworm or later) and that you want **zsh +
pyenv** like on your Mac.

## 1. Pi prep

```bash
sudo apt update && sudo apt upgrade -y
# zsh + git + everything pyenv needs to compile Python
sudo apt install -y zsh git curl build-essential libssl-dev zlib1g-dev \
    libbz2-dev libreadline-dev libsqlite3-dev libncursesw5-dev \
    xz-utils tk-dev libxml2-dev libxmlsec1-dev libffi-dev liblzma-dev
```

Make zsh the default shell for your user, then log out / back in:

```bash
chsh -s $(which zsh)
```

Rename the Pi from `raspberrypi` to `kitchen` so it's reachable at
`kitchen.local`:

```bash
sudo hostnamectl set-hostname kitchen
sudo sed -i 's/raspberrypi/kitchen/g' /etc/hosts
sudo systemctl restart avahi-daemon
```

Set a static IP for the Pi in your router so the URL stays put.

## 2. pyenv

```zsh
curl -fsSL https://pyenv.run | bash
```

Add this to `~/.zshrc`:

```zsh
export PYENV_ROOT="$HOME/.pyenv"
[[ -d $PYENV_ROOT/bin ]] && export PATH="$PYENV_ROOT/bin:$PATH"
eval "$(pyenv init - zsh)"
eval "$(pyenv virtualenv-init -)"
```

Reload:

```zsh
exec zsh
```

## 3. Get the project onto the Pi

From your **Mac**, in the project root:

```zsh
rsync -avz --exclude '.venv' --exclude '__pycache__' --exclude '.DS_Store' \
    --exclude '.python-version' \
    ./ kitchen.local:~/recipies/
```

(`rsync` is preinstalled on macOS and Raspberry Pi OS. Same idea as `scp -r`,
but it skips junk and lets you re-run the same command for updates.)

Then on the **Pi**:

```zsh
cd ~/recipies
```

## 4. Python + virtualenv via pyenv

Compiling Python on a Pi takes ~10 min — go make tea.

```zsh
pyenv install 3.13.5
pyenv virtualenv 3.13.5 recipies
pyenv local recipies                    # writes .python-version
pip install --upgrade pip
pip install -r requirements.txt
```

`curl_cffi` ships an ARM64 wheel — installs in seconds. If pip falls back
to building from source, you're on 32-bit Pi OS — switch to 64-bit and
retry.

## 5. Secrets

Two env vars:

- `ANTHROPIC_API_KEY` — required, used by the Generate page.
- `GENERATE_PASSWORD` — optional. If set, the Generate page asks for it
  before allowing recipe generation. Leave unset to disable the gate.

Put them in `/etc/recipies.env`, restricted so only you and the service
can read it:

```zsh
sudo tee /etc/recipies.env >/dev/null <<EOF
ANTHROPIC_API_KEY=sk-ant-...
GENERATE_PASSWORD=pick-a-password
EOF
sudo chown root:$USER /etc/recipies.env
sudo chmod 640 /etc/recipies.env
```

## 6. systemd service

The streamlit binary lives inside the pyenv virtualenv. Find its absolute
path once and hard-code it in the unit:

```zsh
pyenv which streamlit
# → /home/<you>/.pyenv/versions/recipies/bin/streamlit
```

Create `/etc/systemd/system/recipies.service` (substitute your username
and the path above):

```ini
[Unit]
Description=Recipies (Streamlit weekly cookbook)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/recipies
EnvironmentFile=/etc/recipies.env
ExecStart=/home/pi/.pyenv/versions/recipies/bin/streamlit run app.py \
    --server.address 0.0.0.0 \
    --server.port 8501 \
    --server.headless true \
    --browser.gatherUsageStats false
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Enable + start:

```zsh
sudo systemctl daemon-reload
sudo systemctl enable --now recipies.service
sudo systemctl status recipies.service       # should be "active (running)"
journalctl -u recipies.service -f            # tail logs (Ctrl-C to exit)
```

## 7. Use it

Raspberry Pi OS runs Avahi (mDNS) out of the box, so the Pi is reachable
by hostname from any Mac / iPhone / modern Windows / Linux device on the
same LAN. With the rename in step 1, the URL is:

```
http://kitchen.local:8501
```

IP fallback (if mDNS is blocked on your network): `hostname -I` on the
Pi gives you the LAN IP, then visit `http://<that-ip>:8501`.

## 8. Optional — drop the `:8501` from the URL

Use Caddy as a reverse proxy on port 80 so `http://kitchen.local`
just works.

```zsh
sudo apt install -y caddy
```

Replace `/etc/caddy/Caddyfile` with:

```caddyfile
:80 {
    reverse_proxy 127.0.0.1:8501
}
```

Apply:

```zsh
sudo systemctl restart caddy
```

That's it. Streamlit keeps listening on 8501 (don't change the systemd
unit), Caddy handles the websocket upgrade Streamlit needs, and the URL
becomes:

```
http://kitchen.local
```

If you want HTTPS too (so links don't break when WhatsApp / Chrome /
Safari auto-upgrade `http://` → `https://`), see section 9.

## 9. Optional — HTTPS so WhatsApp links don't break

The problem: modern mobile browsers (Chrome / Safari "HTTPS-First")
upgrade `http://...` to `https://...` before the request leaves the
phone. Sending `http://kitchen.local` via WhatsApp ends with the
recipient's browser trying `https://kitchen.local`, finding nothing on
443, and showing a security warning. Three escape hatches:

- **`http://192.168.x.x` (the IP literal)** — bare IPs aren't
  auto-upgraded by most mobile browsers. Free, instant, ugly. Try it
  first if you don't mind the URL.
- **Tailscale** — real cert on a `*.ts.net` name, but the partner needs
  the Tailscale app installed and logged in. Cleanest if she's willing.
- **Real cert on a free public domain** — partner just clicks the link,
  no app install. Documented below.

`kitchen.local` (mDNS) can never get a publicly-trusted cert — public
CAs won't issue for `.local`. You need a name in a public TLD.
Skip [duckdns.org](https://www.duckdns.org); its nameservers fail ACME
validation often enough to be a chronic source of pain. Use
[desec.io](https://desec.io) — free, reliable, supported by a Caddy DNS
plugin.

### 9a. Set up desec.io

1. Sign up at https://desec.io (email + password, free).
2. **Domains** → **Create Domain** → enter a `dedyn.io` subdomain
   (e.g. `kitchen.dedyn.io`). This becomes your URL.
3. Click into the new domain → add a record:
   - **subname**: blank (= the apex)
   - **type**: A
   - **records**: your Pi's LAN IP (`hostname -I` on the Pi)
   - **TTL**: 3600
4. **Token Management** → **Create Token** → copy the token.

The A record pointing at a private IP is fine — DNS-01 challenges use
TXT records to prove ownership, not the A record. The world resolves
the name to your LAN IP, but only devices on your LAN can actually
reach it. No port forwarding, nothing exposed externally.

### 9b. Replace Caddy with a desec-enabled build

The apt-installed Caddy doesn't include the desec DNS plugin. Grab a
prebuilt binary that does:

```zsh
sudo systemctl stop caddy
sudo curl -L -o /tmp/caddy "https://caddyserver.com/api/download?os=linux&arch=arm64&p=github.com/caddy-dns/desec"
sudo chmod +x /tmp/caddy
sudo mv /tmp/caddy /usr/bin/caddy
sudo apt-mark hold caddy
/usr/bin/caddy list-modules | grep desec   # → dns.providers.desec
```

`apt-mark hold` stops apt from clobbering the custom binary on upgrade.

### 9c. Caddyfile

Paste in one shot (replace `kitchen.dedyn.io` with your subdomain and
`YOUR_DESEC_TOKEN` with the token from step 9a):

```zsh
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
kitchen.dedyn.io {
    tls {
        dns desec {
            token YOUR_DESEC_TOKEN
        }
        resolvers 1.1.1.1 8.8.8.8
    }
    reverse_proxy 127.0.0.1:8501
}
EOF
```

Two non-obvious bits:

- `dns desec { token ... }` is the **block** form. The inline form
  `dns desec TOKEN` fails to parse — different version of the plugin
  expects different syntax, the block form works.
- `resolvers 1.1.1.1 8.8.8.8` makes Caddy bypass the Pi's local DNS
  resolver when checking TXT propagation, which otherwise SERVFAILs on
  some networks.

### 9d. Issue the cert

```zsh
sudo systemctl restart caddy
sudo journalctl -u caddy -f
```

Within 30–60s: `certificate obtained successfully` from
`acme-v02.api.letsencrypt.org`. Ctrl-C to detach.

Test from the Mac:

```zsh
curl -sI https://kitchen.dedyn.io | head -1
```

`HTTP/2 200` = done. Send `https://kitchen.dedyn.io` via WhatsApp —
green lock, no warnings, just works.

The cert auto-renews every ~60 days. Nothing to do.

## 10. Updating

From your **Mac**, in the project root:

```zsh
rsync -avz --exclude '.venv' --exclude '__pycache__' --exclude '.DS_Store' \
    --exclude '.python-version' --exclude 'data/' --exclude 'prompts/' \
    ./ kitchen.local:~/recipies/
```

`data/` and `prompts/` are excluded so you don't overwrite the Pi's
accumulated DB or any prompt edits made via the UI.

Then on the **Pi**:

```zsh
cd ~/recipies
pip install -r requirements.txt             # in case deps changed
sudo systemctl restart recipies.service
```

## Notes

- **Database** lives at `data/recipes.db`. Back it up by copying the file —
  it's the only state. Everything else is recreatable.
- **Prompt edits** from the UI write to `prompts/cookbook_brief.md`. They
  survive restarts. They do **not** survive a `git pull` that overwrites
  the file — keep that in mind.
- **No auth on the other pages.** Fine on a trusted LAN. If you ever
  expose this externally, put it behind Tailscale or Caddy with basic
  auth at minimum. (HTTPS via section 9 is LAN-only — a private IP A
  record means the domain is unreachable from outside the network.)
- **API costs**: each "Next week" generation is one Sonnet call (~7k
  cached system tokens + small user prompt + ~5k output). The
  `GENERATE_PASSWORD` is your spend cap.
