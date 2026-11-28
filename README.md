# yaris-obd-mcp

Server **MCP (Model Context Protocol)** locale per macOS basato su `MCPServer` (`mcp[cli]` v2) e `bleak` per collegarsi via Bluetooth Low Energy all'adattatore **Vgate iCar2 BLE** (`IOS-Vlink` / `V-LINK`) e diagnosticare la **Toyota Yaris XP130 (KSP130) 2012, 1.0 1KR-FE 69 CV Euro 5B** (targa `EN921CB`, ECU Bosch `89661-0DF10`).

> Per la guida completa su configurazione client MCP, SDK Python, flussi d'uso e riferimento dei 10 tool, vedi **[docs/MCP_USAGE.md](docs/MCP_USAGE.md)**.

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
| `read_live_telemetry` | Lettura dei 18 PID 1KR-FE (o sottogruppi) con check sui range sani |
| `read_readiness_and_mil` | Mode `0101` (MIL, DTC emissioni, monitor) + contatori guida |
| `read_ecu_info` | Mode `09` (`0904` CALID, `0906` CVN, `0902`, `090A`) + ID `7B0`/`7C4` |
| `scan_all_ecus_dtcs` | Scansione multi-centralina `7E0→7E8`, `7B0→7B8`, `7C4→7CC` (rileva `B1423`) |
| `read_hvac_diagnostics` | Diagnostica dedicata `7C4→7CC` con probing sicuro Mode `21` e note `B1423` |
| `send_raw_obd_command` | Invio comandi AT/OBD/UDS read-only (scrittura/clear bloccati di default) |
| `get_latest_synced_session` | Legge da SQLite l'ultima sessione sincronizzata dall'app iOS `YarisOBD` |

## HTTP API (`yaris-obd-api`) + SQLite + OpenRouter Claude Haiku

Il server espone anche un bridge HTTP REST (FastAPI + Uvicorn) con persistenza SQLite e integrazione OpenRouter (`anthropic/claude-3.5-haiku`):

- **Avvio locale HTTP:**
  ```bash
  cp .env.example .env
  # imposta YARIS_API_KEY e OPENROUTER_API_KEY in .env
  uv run yaris-obd-api
  ```
- **Endpoint principali:**
  - `GET /health` (pubblico)
  - `GET /api/obd/{status,telemetry,dtcs,readiness,hvac,freeze-frame}` (protetti da `X-API-Key`)
  - `POST /api/sessions/sync`, `GET /api/sessions`, `GET /api/sessions/{id}`
  - `POST /api/maintenance/log-entry` (genera riga Markdown per `04_Registro_interventi.md`)
  - `POST /api/ai/analyze` (chiama OpenRouter Claude Haiku con telemetria/DTC e salva in `ai_analyses`)

### Configurazione `OPENROUTER_API_KEY` sul VPS (`37.27.13.233:8095`)

Per abilitare le analisi AI sul VPS in produzione, imposta la tua chiave OpenRouter in `/opt/yaris-obd-mcp/.env` e riavvia **solo** `yaris-obd-api`:

```bash
ssh root@37.27.13.233 'sed -i "s|^OPENROUTER_API_KEY=.*|OPENROUTER_API_KEY=sk-or-v1-INSERISCI_QUI_LA_TUA_CHIAVE|" /opt/yaris-obd-mcp/.env && systemctl restart yaris-obd-api && systemctl status yaris-obd-api --no-pager'
```

### App iOS SwiftUI (`YarisOBD`)

Il client nativo iOS 17+ si trova nella repository dedicata `/Users/mariocodarin/Documents/Yaris/ios-app/YarisOBD` e include in `YarisOBD/Info.plist`:
- `NSBluetoothAlwaysUsageDescription` per il Vgate iCar2 BLE
- `NSAppTransportSecurity` → `NSExceptionDomains` → `37.27.13.233` (`NSExceptionAllowsInsecureHTTPLoads = true`) per HTTP diretto verso la porta `8095`.
