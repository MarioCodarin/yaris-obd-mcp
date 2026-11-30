# yaris-obd-mcp

Server **MCP (Model Context Protocol)** locale per macOS basato su `MCPServer` (`mcp[cli]` v2) e `bleak` per collegarsi via Bluetooth Low Energy all'adattatore **Vgate iCar2 BLE** (`IOS-Vlink` / `V-LINK`) e diagnosticare la **Toyota Yaris XP130 (KSP130) 2012, 1.0 1KR-FE 69 CV Euro 5B** (targa `EN921CB`, ECU Bosch `89661-0DF10`).

> Per la guida completa su configurazione client MCP, SDK Python, flussi d'uso e riferimento degli 11 tool MCP e degli endpoint HTTP, vedi **[docs/MCP_USAGE.md](docs/MCP_USAGE.md)**.

## Dati tecnici di riferimento (verificati live sulla Yaris)

- **Protocollo:** `ISO 15765-4 CAN (11 bit ID, 500 kbaud)` → `ATSP6`
- **Mappa centraline CAN (TX → RX):**
  - **ECM (Motore 1KR-FE):** `7E0 → 7E8` | Part `DF10` | Calib `30DA4100` | CVN `0F0D1224` | Nome `ECM-EngineControl`
  - **ABS / VSC:** `7B0 → 7B8` | Part `D170` (usa Servizio Toyota `13`)
  - **Climate / Heater (HVAC):** `7C4 → 7CC` | Part `2680` (usa Servizio Toyota `13` + Mode `2120`) | DTC noto: **`B1423`** (`94 23` → *Open in Pressure Sensor Circuit / Abnormal Refrigerant Pressure*)
- **Baseline PID ECM (`7E8`) a 129.688 km:** Load `17.65%`, Coolant `55 °C` (a regime `85–95 °C`), STFT `+4.69%`, LTFT `-0.78%`, MAP `27 kPa`, RPM `859 rpm`, Timing `+20.0°`, IAT `27 °C`, Throttle `14.9%`, O2 B1S1 `0.62 V`, O2 B1S2 `0.45 V`, Runtime `70 s`, Warm-ups `29`, Dist `407 km`, Cat `193.0 °C`, Voltage `14.15 V`, AFR `14.63` (`λ 0.995`).

## Installazione e Test con `uv`

```bash
cd yaris-obd-mcp
uv sync --all-extras
uv run pytest -v
```

## Avvio e Uso Rapido

### Modalità simulata (`--mock`)
```bash
uv run yaris-obd-mcp --mock
# oppure one-shot JSON completo:
uv run yaris-obd-mcp --mock --live-check
```

### Modalità reale BLE su macOS (Vgate iCar2 BLE)
```bash
# 1. Verifica dispositivi BLE visibili
uv run yaris-obd-mcp --scan-only

# 2. Check one-shot completo su stdout JSON (quadro ON o motore acceso)
uv run yaris-obd-mcp --live-check

# 3. Avvio server MCP stdio (con filtro opzionale su nome/UUID)
uv run yaris-obd-mcp --device "IOS-Vlink"
```

> **Permessi macOS:** alla prima scansione CoreBluetooth, consenti l'accesso **Bluetooth** all'app terminale o al client MCP in *Impostazioni di Sistema → Privacy e sicurezza → Bluetooth*. Assicurati inoltre che il telefono non sia già connesso in BLE all'adattatore.

## Configurazione client MCP (es. Claude Desktop / Cursor / Antigravity)

```json
{
  "mcpServers": {
    "yaris-obd-mcp": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/yaris-obd-mcp",
        "run",
        "yaris-obd-mcp"
      ]
    }
  }
}
```

Per testare senza auto connessa, aggiungi `"--mock"` agli `args`.

## Tool MCP disponibili

| Tool | Descrizione |
| --- | --- |
| `get_connection_status` | Stato connessione, UUID GATT `notify`/`write`, voltaggio, profilo Yaris |
| `scan_ble_adapters` | Scansione CoreBluetooth macOS con evidenza dispositivi Vgate/ELM327 |
| `connect_adapter` | Connessione BLE con discovery dinamico GATT (`18f0`/`fff0`/`ffe0`) e init `ATSP6` |
| `disconnect_adapter` | Disconnessione pulita `BleakClient` |
| `read_live_telemetry` | Lettura dei 20 PID 1KR-FE (incl. `012C` EGR, `012E` EVAP) con check sui range sani |
| `read_readiness_and_mil` | Mode `0101` (MIL, DTC emissioni, monitor) + contatori guida |
| `read_ecu_info` | Mode `09` (`0904` CALID, `0906` CVN, `0902`, `090A`) + ID `7B0`/`7C4` |
| `scan_all_ecus_dtcs` | Scansione multi-centralina `7E0→7E8`, `7B0→7B8`, `7C4→7CC` (rileva `B1423`) |
| `read_hvac_diagnostics` | Diagnostica dedicata `7C4→7CC` con probing sicuro Mode `21` e note `B1423` |
| `send_raw_obd_command` | Invio comandi AT/OBD/UDS read-only (scrittura/clear bloccati di default) |
| `get_latest_synced_session` | Legge da SQLite l'ultima sessione sincronizzata dall'app iOS `YarisOBD` |

## HTTP API (`yaris-obd-api`) + SQLite + OpenRouter Claude Haiku

Il server espone anche un bridge HTTP REST (FastAPI + Uvicorn) con persistenza SQLite e integrazione OpenRouter (`anthropic/claude-haiku-5.5` di default):

- **Avvio locale HTTP:**
  ```bash
  cp .env.example .env
  # imposta YARIS_API_KEY e OPENROUTER_API_KEY in .env
  uv run yaris-obd-api
  ```
- **Endpoint** (tutti protetti da `X-API-Key` tranne `/health`):
  - `GET /health` (pubblico)
  - `GET /api/obd/{status,telemetry,dtcs,readiness,hvac,freeze-frame,ecu-info}`
  - `POST /api/sessions/sync`, `GET /api/sessions`, `GET /api/sessions/{id}`
  - `POST /api/maintenance/log-entry` (genera riga Markdown per `04_Registro_interventi.md`)
  - `POST /api/ai/analyze` (chiama OpenRouter Claude Haiku con telemetria/DTC o confronto `compare_session_id`; testo in italiano semplice, mai domande, ultima riga `Cosa fare adesso:`)
  - `POST /api/ai/session-review` (revisione di fine sessione in JSON rigoroso: `health` = salute auto, `coaching` = stile di guida, `summary`)
  - `GET /api/trends?metric=ltft|stft|voltage|coolant&days=30` (media per sessione nel tempo)
  - `GET /api/dtc-history` (per codice: `first_seen`, `last_seen`, `sessions_count`)
  - `GET /api/logs/errors` (ultime righe WARNING/ERROR del log rotativo)
- **Guard rail su `/api/ai/*`:** limite per IP (default 20/ora, `YARIS_AI_RATE_PER_HOUR`) e tetto globale giornaliero UTC (default 300, `YARIS_AI_DAILY_CAP`); oltre soglia risposta `429` con header `Retry-After`.
- **Tracciabilità AI:** ogni chiamata AI, anche fallita, è salvata in `ai_analyses` (`kind` = `analyze`/`session_review`, `status` = `ok`/`error`, `error`). Ogni anomalia di OpenRouter (non-200, contenuto vuoto, JSON non valido) produce un `WARNING` in `error.log` con status, body troncato a 500 caratteri, modello e `finish_reason`.
- **Variabili AI:** `OPENROUTER_API_KEY`, `OPENROUTER_MODEL`, `OPENROUTER_MAX_TOKENS` (default 1500; se la risposta è tagliata e vuota il server riprova una volta con il doppio, max 3000).

Contratto completo degli endpoint HTTP e dei guard rail: **[docs/MCP_USAGE.md, sezione 7](docs/MCP_USAGE.md)**.

### Deploy in produzione

Reverse proxy Caddy con TLS automatico (`https://37-27-13-233.sslip.io` → `127.0.0.1:8095`), servizio systemd con utente non-root `yarisobd`, firewall `ufw` e backup SQLite notturno: segui i passi ordinati in **[deploy/README-deploy.md](deploy/README-deploy.md)** (file: `deploy/Caddyfile.example`, `deploy/yaris-obd-api.service`, `deploy/backup.sh`). In produzione imposta `YARIS_HOST=127.0.0.1` e `YARIS_OBD_MOCK=0`.

### Configurazione `OPENROUTER_API_KEY` sul VPS

Imposta `OPENROUTER_API_KEY` nel file `/opt/yaris-obd-mcp/.env` (proprietario `root:yarisobd`, modo `640`) e riavvia il servizio dedicato `yaris-obd-api`, che gira come utente `yarisobd`:

```bash
systemctl restart yaris-obd-api && systemctl status yaris-obd-api --no-pager
```

### App iOS SwiftUI (`YarisOBD`)

Il client nativo iOS 17+ si trova nella repository dedicata `YarisOBD` e comunica via HTTPS verso `https://37-27-13-233.sslip.io` (Caddy → `127.0.0.1:8095`), protetto da header `X-API-Key` salvato in Keychain. La porta `8095` non è più esposta pubblicamente.
