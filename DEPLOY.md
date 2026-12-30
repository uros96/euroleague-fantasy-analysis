# Deploying to Google Cloud

One small virtual machine with Docker: the app, a SQLite database on disk and Caddy for HTTPS.
Cloud Run is a poor fit here: it has no persistent disk for SQLite and stops the background refresh.

The free tier covers one `e2-micro` machine and 30 GB of standard disk, but only in `us-west1`,
`us-central1` and `us-east1`. Check in the calculator whether the public IPv4 address is billed, and
turn on a budget alert (Billing → Budgets & alerts).

## 1. The machine (on your computer)

```bash
gcloud config set project MY_PROJECT
gcloud compute addresses create elf-ip --region us-east1
gcloud compute instances create elf --zone us-east1-b --machine-type e2-micro \
  --image-family debian-12 --image-project debian-cloud \
  --boot-disk-size 30GB --boot-disk-type pd-standard --address elf-ip --tags elf-web
gcloud compute firewall-rules create elf-web --allow tcp:80,tcp:443 --target-tags elf-web
gcloud compute addresses describe elf-ip --region us-east1 --format 'value(address)'
```

## 2. Check the data sources

Some sites reject data-center addresses, so check this before the rest. Both lines should print
`200`:

```bash
gcloud compute ssh elf --zone us-east1-b --command '
for u in https://api-live.euroleague.net/v2/competitions/E/seasons/E2026/games \
  https://basketnews.com/news-212393-euroleague-injury-report-updated.html; do
  curl -s -o /dev/null -w "%{http_code}\n" -A fantasy-stats/1.0 "$u"; done'
```

## 3. Docker (on the machine)

```bash
gcloud compute ssh elf --zone us-east1-b
curl -fsSL https://get.docker.com | sudo sh
mkdir -p ~/elf/data && exit
```

## 4. Code and database (on your computer, from the project folder)

Stop the local service first. The database is copied with a command that gives a valid copy even
while it is in use.

```bash
.venv/bin/python -c "import sqlite3; a=sqlite3.connect('data/elf.db'); b=sqlite3.connect('/tmp/elf.db'); a.backup(b); b.close()"
gcloud compute scp --recurse --zone us-east1-b \
  Dockerfile .dockerignore compose.yaml Caddyfile pyproject.toml README.md elf elf:~/elf/
gcloud compute scp --zone us-east1-b /tmp/elf.db elf:~/elf/data/elf.db
rm /tmp/elf.db
```

## 5. Start (on the machine)

Without a domain use `IP.sslip.io`, e.g. `203.0.113.7.sslip.io`. With a domain, enter it instead and
point its DNS A record to the IP.

```bash
cd ~/elf
cat > .env <<EOF
ELF_HOST=203.0.113.7.sslip.io
ELF_PASSWORD=$(openssl rand -base64 18)
ELF_UID=$(id -u)
ELF_GID=$(id -g)
EOF
chmod 600 .env && cat .env      # store the password in a password manager
sudo docker compose up -d --build
sudo docker compose ps
```

Open `https://ELF_HOST` and log in.

## Maintenance

- **New version:** repeat the code `scp` from step 4 (**without the database**, the one on the server
  is now the main one), then `sudo docker compose up -d --build`.
- **Backups:** the service makes a daily copy in `data/backup` and keeps 14. Download them now and
  then: `gcloud compute scp --zone us-east1-b --recurse elf:~/elf/data/backup ./copies`.
- **Reviewing rounds with Claude Code:** download the latest copy and run
  `ELF_DB=copies/backup/elf-DATE.db .venv/bin/elf review`.
- **Errors:** `sudo docker compose logs app --tail 50`.
- **Changing the password:** edit `.env`, then `sudo docker compose up -d`. This logs out every device.

# Phone access without a public server

The app keeps running on your own computer and the phone reaches it through a private Tailscale
network. Nothing is open to the internet, and both devices use the same database. The computer must
stay switched on, awake and online. Check first that you may install it on that computer.

1. Install Tailscale on the computer and the phone and sign in to the same account on both.
2. On the computer run `tailscale status --json | grep DNSName` to see its full name, and add to `.env`
   (the name without the last dot, the password with at least 12 characters):

   ```bash
   ELF_HOST=computer.tailnet-name.ts.net
   ELF_PASSWORD=...
   ```

3. Start `.venv/bin/elf serve`, then `sudo tailscale serve --bg http://127.0.0.1:8000`.
4. On the phone, with Wi-Fi off, open `https://ELF_HOST` and log in. Try saving something as well.

Do not use `tailscale funnel`, which makes the address public. Do not copy the database between
devices or keep it in a synced folder: one running app with one database is what keeps it shared.
