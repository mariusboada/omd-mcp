# Servidor MCP · Portal Barcelona Dades

Autenticació: només cal el **ClientID** (capçalera `X-IBM-Client-Id`).
Es demana al portal: Inicia sessió → Dades d'usuari → Sol·licitar ClientID (24-48 h laborables).

## Eines
| Eina | Què fa |
|---|---|
| `bcn_config` | Mostra la configuració activa |
| `bcn_statistic_table(id, max_rows, save)` | Taula estadística en CSV (resum + opcionalment fitxer) |
| `bcn_statistic_excel(id)` | Taula estadística en Excel, desada al disc |
| `bcn_microdata_resource(id, idResource, language, max_rows, save)` | Recurs CSV de microdades |

Els `id` s'obtenen a la pàgina de cada indicador: menú de 3 punts → **Data API**.

## Instal·lació
```bash
python -m venv .venv && source .venv/bin/activate
pip install "mcp[cli]" httpx pandas
export BCN_CLIENT_ID="el_teu_clientid"
mcp dev server.py
```

## Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "bcn-dades": {
      "command": "/ruta/al/.venv/bin/python",
      "args": ["/ruta/a/server.py"],
      "env": { "BCN_CLIENT_ID": "el_teu_clientid", "BCN_OUT_DIR": "/ruta/descarregues" }
    }
  }
}
```

## Notes
- Límit de l'API: 90 crides/s o 900/min (bloquegen l'usuari si se supera). L'script limita a 600/min.
- No hi ha endpoint de catàleg: cal saber l'`id` de cada taula.
- Prova ràpida: `bcn_statistic_table("u0lcu3w4jw")` (exemple de la documentació).
