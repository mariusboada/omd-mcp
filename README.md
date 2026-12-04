# Servidor MCP · Portal Barcelona Dades

Autenticació amb l'API: només cal el **ClientID** (capçalera `X-IBM-Client-Id`).
Es demana al portal: Inicia sessió → Dades d'usuari → Sol·licitar ClientID (24-48 h laborables).

## Eines
| Eina | Què fa |
|---|---|
| `bcn_config` | Mostra la configuració activa |
| `bcn_catalog_info(force_refresh)` | Estat del catàleg (data de la còpia, files, tipus, columnes) |
| `bcn_catalog_search(query, tipus, max_results)` | Cerca al catàleg i retorna els `id` per fer servir amb les eines de descàrrega |
| `bcn_statistic_table(id, max_rows, save)` | Taula estadística en CSV (resum + opcionalment fitxer) |
| `bcn_statistic_excel(id)` | Taula estadística en Excel, desada al disc |
| `bcn_microdata_resource(id, idResource, language, max_rows, save)` | Recurs CSV de microdades |

## Catàleg
El catàleg és un recurs de microdades del portal
(`a00610b6-c9d8-4518-82b6-e9987d6c7505`). Es baixa a `<BCN_OUT_DIR>/catalog.csv`
i es renova automàticament si té més d'un dia (a més del temporitzador diari).

- `estadistiques` → l'`id` serveix directament a `bcn_statistic_table` / `bcn_statistic_excel`.
- `microdades` → l'`id` serveix a `bcn_microdata_resource`, que també necessita l'`idResource`
  (no és al catàleg; surt a "Data API" de la pàgina de l'indicador).
- `documents`, `enquestes`, `mapes`, `datastories` només són consultables (no tenen eina de descàrrega).

L'`idResource` del propi catàleg s'obté igual: pàgina del catàleg → menú de 3 punts → Data API.

## Instal·lació
```bash
git clone https://github.com/mariusboada/omd-mcp.git && cd omd-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export BCN_CLIENT_ID="el_teu_clientid"
export BCN_OUT_DIR="/home/marius/descarregues_bcn"
export BCN_CATALOG_RESOURCE_ID="l_idResource_del_cataleg"
mkdir -p "$BCN_OUT_DIR"

python server.py --refresh-catalog          # descarrega el catàleg
python -c "import server; print(server.bcn_catalog_search('habitatge obra nova'))"
```

## Mode local (stdio) · Claude Desktop / Claude Code
```json
{
  "mcpServers": {
    "bcn-dades": {
      "command": "/ruta/al/.venv/bin/python",
      "args": ["/ruta/a/server.py"],
      "env": {
        "BCN_CLIENT_ID": "el_teu_clientid",
        "BCN_OUT_DIR": "/ruta/descarregues",
        "BCN_CATALOG_RESOURCE_ID": "l_idResource_del_cataleg"
      }
    }
  }
}
```

## Mode remot (HTTPS) · https://omd-mcp.muranera.cat/<TOKEN>/mcp
L'accés es protegeix amb un **camí secret** gestionat pel mateix servidor (`MCP_PATH`): només
respon a `/<TOKEN>/mcp`; qualsevol altre camí dona 404. El proxy (Nginx Proxy Manager) no necessita
cap configuració especial.

### 1. Servei al servidor
```bash
sudo mkdir -p /etc/omd-mcp
sudo cp deploy/env.example /etc/omd-mcp/env
sudo chmod 600 /etc/omd-mcp/env
echo "MCP_PATH=/$(openssl rand -hex 24)/mcp"      # copia aquesta línia al fitxer
sudo nano /etc/omd-mcp/env                          # ClientID, rutes, MCP_PATH...

sudo cp deploy/omd-mcp.service deploy/omd-mcp-catalog.service deploy/omd-mcp-catalog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now omd-mcp.service omd-mcp-catalog.timer
systemctl status omd-mcp --no-pager
```

Prova local (substitueix `TOKEN`):
```bash
curl -i http://127.0.0.1:8001/mcp                  # 404 (sense token)
curl -i -X POST http://127.0.0.1:8001/TOKEN/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'
```

### 2. Nginx Proxy Manager → Proxy Hosts → Add
- **Domain Names:** `omd-mcp.muranera.cat`
- **Scheme:** `http` · **Forward Hostname / IP:** IP LAN de la màquina on corre `omd-mcp` · **Forward Port:** `8001`
- Activa **Block Common Exploits** i **Websockets Support**.
- Pestanya **SSL:** certificat Let's Encrypt, **Force SSL** i **HTTP/2 Support**.
- Pestanya **Advanced** (opcional, perquè el token no quedi als logs d'NPM): `access_log off;`

Si NPM corre en Docker o en un altre equip, `127.0.0.1` no serveix com a Forward Host: fes servir la IP
LAN del servidor i posa `MCP_HOST=0.0.0.0` a `/etc/omd-mcp/env`. Llavors convé limitar el port 8001
a la IP d'NPM (p. ex. `sudo ufw allow from 192.168.1.100 to any port 8001`).

Comprovacions des de fora:
```bash
curl -i https://omd-mcp.muranera.cat/mcp          # ha de donar 404
curl -i https://omd-mcp.muranera.cat/TOKEN/mcp    # 405/406 = arriba al servidor; 502 = NPM no arriba al servei
```
Una petició directa a `IP:8001` des d'un altre equip dona 421 (host no permès): és normal; per provar-ho
afegeix `-H "Host: omd-mcp.muranera.cat"`.

### 3. Connector a claude.ai
Configuració → Connectors → Afegeix un connector personalitzat → `https://omd-mcp.muranera.cat/<TOKEN>/mcp`

**Canviar el token** (si es filtra): nou valor de `MCP_PATH` a `/etc/omd-mcp/env`, `sudo systemctl restart omd-mcp`
i actualitza l'URL del connector.

**Seguretat:** el token viu a l'URL; no el posis en captures, repositoris ni missatges. Per a un ús
més ampli o compartit, la via correcta és OAuth.

## Notes
- Límit de l'API: 90 crides/s o 900/min (bloquegen l'usuari si se supera). L'script limita a 600/min
  i reintenta fins a 2 vegades davant d'errors de xarxa transitoris.
- No hi ha endpoint de catàleg a l'API: per això es fa servir el recurs de microdades.
- Si l'actualització del catàleg falla, es conserva l'última còpia vàlida.
