# Deploy di `yaris-obd-api` sul VPS (nginx + systemd + utente non-root)

Questi file sono **modelli**: nulla viene eseguito dal repository. Esegui i passi nell'ordine indicato, da `root` (o con `sudo`) sul VPS. Host pubblico: `yaris.37-27-13-233.sslip.io` (risolve a `37.27.13.233`). L'API ascolta solo su `127.0.0.1:8095`; l'unico ingresso pubblico è `nginx` su 80/443 (mentre `deploy/Caddyfile.example` rimane come alternativa se si usa Caddy).

| File | Destinazione sul VPS |
| --- | --- |
| `deploy/nginx-yaris-api.conf` | `/etc/nginx/sites-available/yaris-api` (link in `sites-enabled`) |
| `deploy/yaris-obd-api.service` | `/etc/systemd/system/yaris-obd-api.service` |
| `deploy/backup.sh` | `/opt/yaris-obd-mcp/deploy/backup.sh` (cron utente `yarisobd`) |

## 0. Prerequisiti e backup di sicurezza

```bash
apt-get update && apt-get install -y sqlite3 ufw curl debian-keyring debian-archive-keyring apt-transport-https gnupg
# Backup consistente PRIMA di toccare qualunque cosa (DB e .env attuali)
mkdir -p /root/yaris-predeploy
sqlite3 /opt/yaris-obd-mcp/data/yaris_obd.db ".backup '/root/yaris-predeploy/yaris_obd.db'"
cp -a /opt/yaris-obd-mcp/.env /root/yaris-predeploy/.env
cp -a /etc/systemd/system/yaris-obd-api.service /root/yaris-predeploy/ 2>/dev/null || true
```

Installa Caddy (repository ufficiale) se non presente:

```bash
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list
apt-get update && apt-get install -y caddy
```

## 1. Crea l'utente di servizio non-root

```bash
useradd --system --home-dir /opt/yaris-obd-mcp --no-create-home --shell /usr/sbin/nologin yarisobd
```

## 2. Porta il codice sul VPS e crea il virtualenv

```bash
cd /opt/yaris-obd-mcp
git pull --ff-only        # oppure rsync del repository in /opt/yaris-obd-mcp
# Il virtualenv deve usare un Python di sistema (>= 3.11): con ProtectHome=yes systemd non vede /root o /home.
UV_PYTHON_PREFERENCE=only-system uv sync --frozen --no-dev
YARIS_LOG_DIR=/tmp/yaris-import-check .venv/bin/python -c "import yaris_obd_mcp.api_server; print('import ok')"
```

## 3. Proprietà e permessi (`chown` / `chmod`)

Il codice resta di `root` (sola lettura per il servizio); solo `data/` e `logs/` sono scrivibili da `yarisobd`.

```bash
mkdir -p /opt/yaris-obd-mcp/{data,logs,backups}
chown -R root:root /opt/yaris-obd-mcp
chown -R yarisobd:yarisobd /opt/yaris-obd-mcp/data /opt/yaris-obd-mcp/logs /opt/yaris-obd-mcp/backups
chmod 750 /opt/yaris-obd-mcp/data /opt/yaris-obd-mcp/logs /opt/yaris-obd-mcp/backups
chown root:yarisobd /opt/yaris-obd-mcp/.env
chmod 640 /opt/yaris-obd-mcp/.env
chmod 755 /opt/yaris-obd-mcp/deploy/backup.sh
# i file SQLite esistenti (db, -wal, -shm) devono appartenere all'utente di servizio
chown yarisobd:yarisobd /opt/yaris-obd-mcp/data/yaris_obd.db* 2>/dev/null || true
```

## 4. Ruota la chiave API e aggiorna `.env`

```bash
NEWKEY="$(openssl rand -hex 32)"; echo "$NEWKEY"      # copiala: serve nell'app iOS
sed -i "s|^YARIS_API_KEY=.*|YARIS_API_KEY=$NEWKEY|" /opt/yaris-obd-mcp/.env
```

Poi modifica `/opt/yaris-obd-mcp/.env` e verifica queste righe (vedi `.env.example`):

```ini
YARIS_HOST=127.0.0.1
YARIS_PORT=8095
YARIS_OBD_MOCK=0                 # niente più dati simulati: senza sessioni reali le rotte /api/obd/* rispondono 503
YARIS_DB_PATH=/opt/yaris-obd-mcp/data/yaris_obd.db
YARIS_LOG_DIR=/opt/yaris-obd-mcp/logs
OPENROUTER_API_KEY=...           # se la chiave OpenRouter è mai stata esposta, ruotala dal pannello OpenRouter
OPENROUTER_MODEL=anthropic/claude-haiku-5.5
OPENROUTER_MAX_TOKENS=1500
YARIS_AI_RATE_PER_HOUR=20
YARIS_AI_DAILY_CAP=300
```

**Aggiorna la nuova `YARIS_API_KEY` nell'app iOS** (Impostazioni → chiave API / Keychain), altrimenti ogni richiesta risponderà `401`.

## 5. Installa e avvia il servizio systemd

```bash
systemctl stop yaris-obd-api 2>/dev/null || true       # ferma il vecchio processo (se girava come root)
cp /opt/yaris-obd-mcp/deploy/yaris-obd-api.service /etc/systemd/system/yaris-obd-api.service
systemctl daemon-reload
systemctl enable --now yaris-obd-api
systemctl status yaris-obd-api --no-pager
journalctl -u yaris-obd-api -n 30 --no-pager
ss -tlnp | grep 8095          # deve mostrare 127.0.0.1:8095, NON 0.0.0.0:8095
```

Se il servizio non parte, le opzioni di hardening più probabili da allentare in ordine: `MemoryDenyWriteExecute=yes`, `SystemCallFilter=...`, `ProtectHome=yes` (se il Python del venv sta sotto `/root` o `/home`).

## 6. nginx + Let's Encrypt (TLS automatico)

```bash
certbot certonly --webroot -w /var/www/certbot -d yaris.37-27-13-233.sslip.io --cert-name yaris-api
cp /opt/yaris-obd-mcp/deploy/nginx-yaris-api.conf /etc/nginx/sites-available/yaris-api
ln -sf /etc/nginx/sites-available/yaris-api /etc/nginx/sites-enabled/yaris-api
nginx -t && systemctl reload nginx
```

## 7. Firewall `ufw` (ordine importante: prima SSH, poi `enable`)

```bash
ufw allow OpenSSH            # oppure: ufw allow 22/tcp  — NON saltare, o ti chiudi fuori
ufw allow 80/tcp
ufw allow 443/tcp
ufw delete allow 8095/tcp 2>/dev/null || true    # la porta diretta non deve più essere esposta
ufw default deny incoming
ufw default allow outgoing
ufw --force enable
ufw status verbose
```

L'API non è più raggiungibile da `http://37.27.13.233:8095`: aggiorna l'URL base nell'app iOS a `https://yaris.37-27-13-233.sslip.io`.

## 8. Backup notturno (conserva gli ultimi 14)

```bash
sudo -u yarisobd crontab -l 2>/dev/null | { cat; echo "17 3 * * * /opt/yaris-obd-mcp/deploy/backup.sh >> /opt/yaris-obd-mcp/logs/backup.log 2>&1"; } | sudo -u yarisobd crontab -
sudo -u yarisobd /opt/yaris-obd-mcp/deploy/backup.sh      # prova manuale
ls -l /opt/yaris-obd-mcp/backups
```

Per ripristinare: ferma il servizio, `gunzip -c backups/yaris_obd-<data>.db.gz > data/yaris_obd.db`, `chown yarisobd:yarisobd`, riavvia.

## 9. Verifica end-to-end

```bash
H=https://yaris.37-27-13-233.sslip.io
curl -s $H/health                                                      # {"status":"ok",...,"mode":"sync"|"ble"}
curl -s -o /dev/null -w "%{http_code}\n" $H/api/sessions               # 401 (nessuna chiave)
curl -s -H "X-API-Key: $NEWKEY" "$H/api/sessions?limit=1"              # 200
curl -s -H "X-API-Key: $NEWKEY" "$H/api/trends?metric=ltft&days=30"
curl -s -H "X-API-Key: $NEWKEY" "$H/api/dtc-history"
curl -s -H "X-API-Key: $NEWKEY" -H "Content-Type: application/json" \
     -d '{"summary":{"duration_min":20,"score":80}}' "$H/api/ai/session-review"
curl -s -H "X-API-Key: $NEWKEY" "$H/api/logs/errors?limit=20"          # WARNING OpenRouter con status/body se qualcosa fallisce
sqlite3 /opt/yaris-obd-mcp/data/yaris_obd.db \
  "SELECT id,kind,status,substr(error,1,80) FROM ai_analyses ORDER BY id DESC LIMIT 5;"
```

Da fuori, `nc -zv 37.27.13.233 8095` deve fallire.

## Rollback

```bash
systemctl stop yaris-obd-api
cp /root/yaris-predeploy/.env /opt/yaris-obd-mcp/.env
cp /root/yaris-predeploy/yaris_obd.db /opt/yaris-obd-mcp/data/yaris_obd.db
ufw allow 8095/tcp         # solo se devi tornare al vecchio accesso diretto
```
