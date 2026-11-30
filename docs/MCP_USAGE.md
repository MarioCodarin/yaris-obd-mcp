# Guida all'integrazione e utilizzo dell'app via MCP (`yaris-obd-mcp`)

Questa guida descrive come collegare client MCP (Claude Desktop, Cursor, VS Code / Antigravity, o un'app Python custom) al server **`yaris-obd-mcp`**, il flusso diagnostico consigliato sul veicolo e il riferimento completo degli 11 tool MCP esposti. Il server HTTP REST (`yaris-obd-api`) usato dall'app iOS è descritto alla sezione 7.

---

## 1. Configurazione Client MCP (`stdio`)

`yaris-obd-mcp` espone un server MCP locale su trasporto **`stdio`** (`stdin`/`stdout` per JSON-RPC 2.0, logging diagnostico esclusivamente su `stderr`).

### Claude Desktop / Cursor / VS Code / Antigravity

Aggiungi il blocco seguente nel file di configurazione MCP del tuo client (es. `~/Library/Application Support/Claude/claude_desktop_config.json`, `~/.cursor/mcp.json` oppure `.mcp.json`):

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

### Variabili d'ambiente e flag CLI utili

| Flag CLI | Variabile ENV | Effetto |
| --- | --- | --- |
| `--mock` | `YARIS_OBD_MOCK=1` | Usa il simulatore deterministico tarato su Yaris 1KR-FE + `B1423` (senza auto/BLE) |
| `--device "<nome\|UUID>"` | `YARIS_OBD_DEVICE` | Filtra il dispositivo target (es. `"IOS-Vlink"` o UUID CoreBluetooth macOS) |
| `--auto-connect` | `YARIS_OBD_AUTO_CONNECT=1` | Tenta la connessione BLE subito allo startup del server (`lifespan`) |
| `--scan-only` | — | CLI one-shot: stampa in JSON i dispositivi BLE rilevati e termina |
| `--live-check` | — | CLI one-shot: connette ed esegue telemetria + readiness + ECU info + scan DTC + HVAC |
| — | `YARIS_OBD_ALLOW_WRITE=1` | Abilita comandi non read-only in `send_raw_obd_command` (disattivato di default) |

> **Consiglio per client desktop:** in modalità live, lascia `--auto-connect` disattivato così il server MCP si avvia istantaneamente anche quando il Mac è lontano dall'auto; l'assistente chiamerà `scan_ble_adapters` / `connect_adapter` quando sei in auto.

---

## 2. Esempio di integrazione da App Python (`mcp` Client SDK)

Se stai costruendo un'app o uno script Python che consuma questo MCP server:

```python
import asyncio
import json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run_diagnostic_session() -> None:
    server_params = StdioServerParameters(
        command="uv",
        args=["--directory", "/path/to/yaris-obd-mcp", "run", "yaris-obd-mcp", "--mock"],
    )
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # 1. Verifica stato connessione
            status = await session.call_tool("get_connection_status", {})
            print("Status:", status.structured_content)

            # 2. Scansione multi-centralina (ECM 7E0, ABS 7B0, HVAC 7C4)
            dtcs = await session.call_tool("scan_all_ecus_dtcs", {})
            print("DTCs:", json.dumps(dtcs.structured_content, indent=2))

            # 3. Telemetria motore 1KR-FE
            telemetry = await session.call_tool("read_live_telemetry", {"group": "engine"})
            print("Telemetry:", json.dumps(telemetry.structured_content, indent=2))


if __name__ == "__main__":
    asyncio.run(run_diagnostic_session())
```

---

## 3. Flusso Operativo Consigliato (App / Assistente AI)

Quando un utente chiede una diagnosi tramite LLM/app:

1. **Controllo stato:** chiama `get_connection_status`.
2. **Connessione (se `connected == false`):**
   - Chiama `scan_ble_adapters` (opzionale se vuoi mostrare i dispositivi con `is_probable_obd: true`, es. `IOS-Vlink` su servizio `000018f0-...`).
   - Chiama `connect_adapter` (es. con `device_hint="IOS-Vlink"` oppure senza parametri per auto-selezione).
3. **Diagnostica multi-centralina:**
   - `scan_all_ecus_dtcs` per ECM (`7E0→7E8`), ABS/VSC (`7B0→7B8`) e Climate/HVAC (`7C4→7CC`).
   - Se emergono codici HVAC (es. `B1423`), chiama `read_hvac_diagnostics` per note tecniche e probing Mode `21`.
4. **Analisi motore & emissioni:**
   - `read_live_telemetry(group="all")` per tutti i 20 PID verificati (oppure `engine`, `fuel_trim`, `electrical`, `emissions`).
   - `read_readiness_and_mil` per MIL, monitor readiness Euro 5B e contatori guida (`0130`, `0131`, `011F`).
   - `read_ecu_info` per `Calibration ID` (`30DA4100`), `CVN` (`0F0D1224`) e nome ECU (`ECM-EngineControl`).
5. **Chiusura pulita:** `disconnect_adapter` prima di spegnere il quadro o passare all'app sul telefono.

---

## 4. Riferimento Completo dei Tool MCP

### Gestione Connessione BLE

#### `get_connection_status()`
Restituisce `AdapterStatus` con: `mode` (`ble`/`mock`), `connected`, `device_name`, `device_address`, `service_uuid`, `notify_char_uuid`, `write_char_uuid`, `write_with_response`, `protocol`, `elm_version`, `adapter_voltage` (`ATRV`) e `vehicle_profile` completo della Yaris XP130.

#### `scan_ble_adapters(timeout_seconds: float = 5.0)`
Esegue uno scan CoreBluetooth su macOS e restituisce la lista `BLEDeviceInfo` ordinata mettendo prima i dispositivi `is_probable_obd: true` (Vgate, `IOS-Vlink`, `V-LINK`, `OBDII`, servizi `18f0`/`fff0`/`ffe0`).

#### `connect_adapter(device_hint: str | None = None, timeout_seconds: float = 10.0)`
Scopre dinamicamente la coppia di caratteristiche GATT `notify` + `write`/`write-without-response`, avvia le notifiche ed esegue l'init ELM327 (`ATZ`, `ATE0`, `ATL0`, `ATS1`, `ATH1`, `ATCAF1`, `ATAT1`, `ATSP6`, warm-up `0100`).

#### `disconnect_adapter()`
Disabilita le notifiche GATT e chiude il `BleakClient`.

---

### Telemetria & Readiness ECM (`7E0 → 7E8`)

#### `read_live_telemetry(group: "all" | "engine" | "fuel_trim" | "electrical" | "emissions" = "all", pids: list[str] | None = None)`
Legge i 20 PID verificati del 1.0 1KR-FE (o un sottoinsieme validato nel formato `01XX`) e confronta i valori con la baseline sana:

- **`engine`:** `0104` Load, `0105` Coolant, `010B` MAP, `010C` RPM, `010D` Speed, `010E` Timing, `010F` IAT, `0111` Throttle
- **`fuel_trim`:** `0106` STFT B1, `0107` LTFT B1, `0114` O2 B1S1, `0115` O2 B1S2, `0144` Commanded AFR/Lambda
- **`electrical`:** `0142` Voltage (`13.7–14.6 V` motore acceso, `12.2–13.0 V` quadro ON), `011F` Runtime, `0130` Warm-ups, `0131` Distance
- **`emissions`:** `0114`, `0115`, `012C` EGR, `012E` EVAP Purge, `013C` Catalyst Temp, `0144`, `0130`, `0131`

#### `read_readiness_and_mil()`
Decodifica Mode `0101` (spia MIL, conteggio DTC emissioni, 7 monitor spark-ignition: `Misfire`, `Fuel System`, `Components`, `Catalyst`, `Oxygen Sensor`, `Oxygen Sensor Heater`, `EGR / VVT System`) più `0130`, `0131`, `011F`.

#### `read_ecu_info(include_secondary_ecus: bool = True)`
Esegue Mode `09` su ECM (`0904` CALID → `30DA4100`, `0906` CVN → `0F0D1224`, `0902` VIN, `090A` Nome → `ECM-EngineControl`) e legge il part number su `7B0` e `7C4`.

---

### Diagnostica Multi-Centralina & HVAC

#### `scan_all_ecus_dtcs()`
Interroga in sessione serializzata (`ecu_session` con ripristino automatico header `7DF` in `finally`):
- **ECM (`7E0 → 7E8`):** Mode `03` (confermati), `07` (pendenti), `0A` (permanenti) + UDS `19 02 FF`.
- **ABS / VSC (`7B0 → 7B8`):** UDS `19 02` con fallback automatico su Servizio Toyota `13`.
- **Climate / HVAC (`7C4 → 7CC`):** UDS `19 02` con fallback automatico su Servizio Toyota `13` (decodifica `0x9423` → **`B1423`**).

#### `read_hvac_diagnostics(mode21_pids: list[str] | None = None)`
Diagnostica dedicata alla centralina `7C4 → 7CC`: legge i DTC (`B1423`), sonda in sicurezza i PID Mode `21` (`2101`, `2110`, `2120`, `2121`, `2129`, `2130`, `213C`; sulla Yaris 2012 `2120` risponde `61 20 44 00 00 09`, gli altri rispondono `7F 21 12` gestito senza errori) e fornisce checklist operativa per `B1423`.

---

### Comando Raw (Read-Only Guardrail)

#### `send_raw_obd_command(command: str, tx_header: str | None = None, rx_header: str | None = None)`
Consente richieste diagnostiche custom validando rigorosamente gli input:
- Accetta solo ASCII single-line (blocca `\r`, `\n`, `\t`, `\0` e caratteri non-ASCII).
- `tx_header` e `rx_header` devono essere identificativi CAN validi a 3 o 8 caratteri hex.
- Con `allow_write = False` (default), consente solo:
  - Comandi AT sicuri: `ATI`, `ATRV`, `ATDP`, `ATDPN`, `AT@1`.
  - Servizi OBD/UDS in sola lettura: `01`, `02`, `03`, `07`, `09`, `0A`, `13`, `19`, `21`, `22`.
  - **Servizi di scrittura/cancellazione** (`04`, `14`, `10`, `11`, `27`, `2E`, `2F`, `31`, ecc.) sono bloccati.

#### `get_latest_synced_session(source: "ble" | "remote_http" | "mock" | "any" = "ble")`
Legge dal database SQLite locale (`/opt/yaris-obd-mcp/data/yaris_obd.db` o `YARIS_DB_PATH`) l'ultima sessione completa sincronizzata dall'app iOS `YarisOBD`.

---

## 5. Risoluzione Problemi macOS CoreBluetooth

- **Adattatore non trovato in `--scan-only`:**
  1. Verifica che il quadro sia su **ON** e premi il tastino di wake-up sul Vgate iCar2 BLE (LED accesi).
  2. Chiudi app OBD o disattiva momentaneamente il Bluetooth sull'iPhone: il BLE accetta **un solo client alla volta** e smette di fare advertising quando è già connesso al telefono.
  3. Controlla i permessi Bluetooth del terminale / client MCP in *Impostazioni di Sistema → Privacy e sicurezza → Bluetooth*.
- **Differenza tra `ATRV` e `0142`:** è normale che `ATRV` sull'adattatore Vgate legga ~`0.7–0.8 V` in meno rispetto al PID `0142` (`Control Module Voltage`) letto direttamente dalla ECU.
---

## 6. Log Errori Persistente (App iOS + Server VPS)

Il server scrive un log rotativo JSON-line con **solo `WARNING` / `ERROR` / `CRITICAL`**, e lo espone all'app iOS via `GET /api/logs/errors`. L'app a sua volta scrive il proprio log locale in `Application Support/yaris_error_log.jsonl` (max 500 righe, esportabile dallo Share Sheet).

### Preparazione directory sul VPS

```bash
sudo mkdir -p /opt/yaris-obd-mcp/logs
sudo chown yarisobd:yarisobd /opt/yaris-obd-mcp/logs
sudo chmod 750 /opt/yaris-obd-mcp/logs
sudo systemctl restart yaris-obd-api
```

Il servizio systemd `yaris-obd-api` gira come utente non-root `yarisobd` (vedi `deploy/yaris-obd-api.service` e `deploy/README-deploy.md`); l'hardening systemd rende scrivibili solo `data/` e `logs/`. Se la directory non è scrivibile il server resta comunque operativo: l'handler viene saltato con un `WARNING` su stderr e `/api/logs/errors` risponde `[]`.

### File e rotazione

| File | Contenuto |
| --- | --- |
| `/opt/yaris-obd-mcp/logs/error.log` | log corrente (max 2 MB) |
| `error.log.1 … error.log.5` | backup ruotati (6 file × 2 MB = max 12 MB totali) |

Directory personalizzabile con `YARIS_LOG_DIR` nel `.env`. Ogni riga è un JSON autonomo:

```json
{"ts": "2026-11-29T12:04:11", "level": "ERROR", "logger": "yaris_obd_mcp.api", "msg": "Unhandled RuntimeError on /api/sessions/sync: ..."}
```

### Endpoint `GET /api/logs/errors`

- Protetto da `X-API-Key` (stessa chiave dell'app).
- `limit` da `1` a `500`, default `100`.
- Legge `error.log` **e** i backup `.1 … .5`, restituisce le righe più recenti per prime (`ts`, `level`, `logger`, `msg`).
- Le righe malformate vengono scartate, mai un `500`.

```bash
curl -s -H "X-API-Key: $YARIS_API_KEY" "https://37-27-13-233.sslip.io/api/logs/errors?limit=50" | jq
```

### Verifica rapida

```bash
# 1. Genera un 5xx non gestito e controlla che finisca nel file.
#    Una X-API-Key errata NON viene loggata: è una HTTPException 401,
#    gestita da ExceptionMiddleware prima del handler globale.
sudo tail -n 5 /opt/yaris-obd-mcp/logs/error.log

# 2. I test coprono handler globale, quoting, surrogate, rotazione e limit
uv run pytest -q tests/test_api_storage_ai.py -k "error_log or unhandled"
```

---

## 7. HTTP REST API (`yaris-obd-api`) usata dall'app iOS

Base URL di produzione: `https://37-27-13-233.sslip.io` (Caddy con TLS automatico davanti a `127.0.0.1:8095`). Tutte le rotte tranne `GET /health` richiedono l'header `X-API-Key` (`401` se manca o è errato, `503` se la chiave non è configurata sul server).

### Rotte disponibili

| Metodo | Rotta | Descrizione |
| --- | --- | --- |
| GET | `/health` | Stato servizio (pubblico) |
| GET | `/api/obd/{status,telemetry,dtcs,readiness,hvac,freeze-frame,ecu-info}` | Ultimo dato reale sincronizzato (o simulato se `YARIS_OBD_MOCK=1`) |
| POST | `/api/sessions/sync` | Salva una sessione con campioni e DTC |
| GET | `/api/sessions`, `/api/sessions/{id}` | Elenco e dettaglio sessioni |
| POST | `/api/maintenance/log-entry` | Riga Markdown per il registro interventi |
| POST | `/api/ai/analyze` | Analisi testuale (italiano semplice) |
| POST | `/api/ai/session-review` | Revisione di fine sessione, JSON rigoroso |
| GET | `/api/trends` | Andamento per sessione di `ltft`/`stft`/`voltage`/`coolant` |
| GET | `/api/dtc-history` | Storico per codice DTC |
| GET | `/api/logs/errors` | Log errori del server |

### Regole del modello AI (valide per `analyze` e `session-review`)

L'LLM **non fa mai domande** e non chiede altre informazioni: spiega soltanto dati e termini, in italiano semplice, espande ogni sigla alla prima occorrenza, usa paragrafi brevi, non inventa valori e, se un dato manca, lo dichiara con una frase affermativa. Il server rimuove comunque le frasi interrogative residue. `analyze` termina sempre con una riga `Cosa fare adesso: ...`.

### `POST /api/ai/session-review`

Request (solo `summary` è obbligatorio; `summary` è un oggetto libero non vuoto, max 20.000 caratteri JSON):

```json
{
  "session_id": 12,
  "client_session_uuid": "7F3C...",
  "summary": {
    "duration_min": 34, "distance_km": 21.4, "avg_speed_kmh": 38, "score": 82,
    "cold_stress_count": 1, "lugging_count": 3, "optimal_band_percent": 61,
    "max_coolant_c": 91, "min_voltage_v": 13.1, "avg_stft": 1.2, "avg_ltft": -0.8,
    "dtcs": ["B1423"], "highlights": ["3 episodi sotto 1750 giri"], "odometer_km": 130012
  },
  "language": "it"
}
```

Response `200`:

```json
{
  "health": {
    "headline": "...", "status": "ok | attention | urgent",
    "findings": [{"title": "...", "detail": "...", "action": "..."}]
  },
  "coaching": {
    "headline": "...", "score_comment": "...",
    "points": [{"title": "...", "detail": "..."}]
  },
  "summary": "...",
  "model": "anthropic/claude-haiku-5.5",
  "analysis_id": 57
}
```

- Salute dell'auto (`health`) e stile di guida (`coaching`) sono tenuti separati; massimo 4 `findings` e 4 `points`.
- L'LLM usa solo i numeri presenti in `summary`. Criteri 1KR-FE: lugging sotto ~1750 giri con carico alto, motore freddo max 3000 giri finché il liquido non arriva a 85 °C, ricarica intelligente 12,8–14,4 V considerata normale.
- Il server chiede JSON (`response_format: json_object`), toglie code fence e testo extra, e se il JSON non è utilizzabile ritenta una volta; poi risponde `502` e registra il corpo ricevuto nel log errori.
- Il risultato è salvato in `ai_analyses` con `kind='session_review'`, `session_id` e `client_session_uuid` se forniti. `session_id` inesistente → `404`. Body non valido (summary vuoto/troppo grande) → `422`.

### `POST /api/ai/analyze`

Invariato nel contratto (`prompt`, `session_id`, `compare_session_id`, `include_latest_snapshot`, `telemetry`, `dtcs` → `analysis_id`, `session_id`, `timestamp`, `model`, `prompt`, `response`). Il tetto `max_tokens` di default è ora 1500.

### Robustezza della chiamata a OpenRouter

- Testo estratto da `message.content` (stringa o lista di parti); se vuoto, dai campi `reasoning` / `reasoning_content` / `reasoning_details`.
- `finish_reason == "length"` con contenuto vuoto: un solo retry con `max_tokens` raddoppiato (max 3000).
- `429`, `5xx`, timeout ed errori di rete: un solo retry dopo un breve backoff (rispetta `Retry-After`, max 5 s).
- Ogni non-200, contenuto vuoto o JSON non valido scrive un `WARNING` in `error.log` con status, body troncato a 500 caratteri, modello e `finish_reason` (visibile con `GET /api/logs/errors`).
- I tentativi falliti sono salvati in `ai_analyses` con `status='error'` e il testo dell'errore; i riusciti con `status='ok'`:

```bash
sqlite3 /opt/yaris-obd-mcp/data/yaris_obd.db \
  "SELECT id, kind, status, model, substr(error,1,80) FROM ai_analyses ORDER BY id DESC LIMIT 10;"
```

### Guard rail su `/api/ai/*`

- Limite per IP: `YARIS_AI_RATE_PER_HOUR` (default `20`, finestra scorrevole di 1 ora), condiviso tra `analyze` e `session-review`.
- Tetto globale: `YARIS_AI_DAILY_CAP` (default `300` chiamate per giorno UTC).
- Oltre soglia: `429` con header `Retry-After` (secondi) e `detail` in italiano. Le richieste non autenticate non consumano quota. I contatori sono in memoria e si azzerano al riavvio.
- Dietro Caddy l'IP reale arriva da `X-Forwarded-For` (uvicorn si fida di `127.0.0.1`).

### `GET /api/trends`

Parametri: `metric` (obbligatorio: `ltft`, `stft`, `voltage`, `coolant`), `days` (1-365, default 30), `source` (opzionale, es. `ble` per escludere sessioni `mock`). Per ogni sessione nella finestra restituisce la media dei campioni salvati; se una sessione non ha campioni usa il valore nel `summary_json` (`ltft`, `voltage_v`, `coolant_temp_c`); le sessioni senza valore sono saltate. Ordine: dalla più vecchia.

```json
{"metric": "ltft", "unit": "%", "days": 30, "count": 2, "min": -0.8, "max": 3.0, "avg": 1.1,
 "points": [{"session_id": 3, "timestamp": "2026-11-10T09:00:00+00:00", "source": "ble", "value": 3.0, "sample_count": 12}]}
```

### `GET /api/dtc-history`

Parametro `limit` (1-1000, default 200). Un elemento per codice, dal più recente visto:

```json
[{"code": "B1423", "first_seen": "2026-11-01T08:00:00+00:00", "last_seen": "2026-11-28T19:30:00+00:00",
  "sessions_count": 5, "ecus": ["Climate / Heater (HVAC)"], "description": "Open in Pressure Sensor Circuit ..."}]
```
