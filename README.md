# Servidor MCP · Portal Barcelona Dades

Servidor [MCP](https://modelcontextprotocol.io) que dona a Claude accés al
[Portal Barcelona Dades](https://portaldades.ajuntament.barcelona.cat/): cerca al catàleg de continguts
i descàrrega de taules estadístiques i de microdades.

Autenticació amb l'API: només cal el **ClientID** (capçalera `X-IBM-Client-Id`).
Es demana al portal: Inicia sessió → Dades d'usuari → Sol·licitar ClientID (24-48 h laborables).

## Eines

| Eina | Què fa |
|---|---|
| `bcn_config` | Mostra la configuració activa (sense revelar el ClientID) |
| `bcn_catalog_info(force_refresh)` | Estat del catàleg: antiguitat de la còpia, files, tipus i columnes. `force_refresh=true` el torna a baixar |
| `bcn_catalog_search(query, tipus, max_results)` | Cerca al catàleg i retorna els `id` per fer servir amb les eines de descàrrega |
| `bcn_statistic_table(id, max_rows, save)` | Taula estadística en CSV: resum i, opcionalment, fitxer complet |
| `bcn_statistic_excel(id)` | Taula estadística en Excel, desada al disc |
| `bcn_microdata_resource(id, idResource, language, max_rows, save)` | Recurs CSV de microdades (es desa al disc per defecte) |

## El catàleg

L'API no té cap endpoint de catàleg, però el portal publica el seu catàleg de continguts com a **recurs
de microdades**. El servidor el baixa a `<BCN_OUT_DIR>/catalog.csv`, el renova si té més d'un dia (i, a
més, amb un temporitzador diari) i hi cerca sense distingir accents, majúscules ni singular/plural.

- La cerca puntua el títol (3), el tema (1) i la font o el territori (0,5), exigeix totes les paraules
  (si no n'hi ha cap resultat, mostra coincidències parcials) i desempata per data d'actualització.
- Per defecte només cerca `estadistiques` i `microdades`, que és el que es pot descarregar. El paràmetre
  `tipus` accepta `tots` o una llista separada per comes: `estadistiques`, `microdades`, `documents`,
  `enquestes`, `mapes`, `datastories`.
- Si l'actualització falla, es conserva l'última còpia vàlida. Abans de substituir-la es comprova que el
  fitxer baixat tingui la columna `contingut_id`.

Com fer servir els resultats:

| Tipus | `id` | Eina |
|---|---|---|
| `estadistiques` | 10 caràcters (`u0lcu3w4jw`) | `bcn_statistic_table` / `bcn_statistic_excel` directament |
| `microdades` | UUID | `bcn_microdata_resource`, que també demana l'`idResource` (**no és al catàleg**: surt a *Data API* de la pàgina de l'indicador) |
| `documents`, `enquestes`, `mapes`, `datastories` | varia | només consultables |

El catàleg mateix és un recurs de microdades: `BCN_CATALOG_ID` (per defecte
`a00610b6-c9d8-4518-82b6-e9987d6c7505`) i `BCN_CATALOG_RESOURCE_ID` (a la pàgina del catàleg → menú de
3 punts → **Data API**, camp `idResource`).

## Configuració (variables d'entorn)

| Variable | Descripció | Per defecte |
|---|---|---|
| `BCN_CLIENT_ID` | ClientID del portal (**obligatori**) | — |
| `BCN_CATALOG_RESOURCE_ID` | `idResource` del catàleg (**obligatori** per al catàleg) | — |
| `BCN_CATALOG_ID` | `id` del catàleg | `a00610b6-…-e9987d6c7505` |
| `BCN_OUT_DIR` | Carpeta de fitxers descarregats i del catàleg | `./descarregues` |
| `BCN_API_BASE` | URL base de l'API | `https://portaldades.ajuntament.barcelona.cat/services/backend/rest` |
| `MCP_TRANSPORT` | `stdio` o `streamable-http` | `stdio` |
| `MCP_HOST` / `MCP_PORT` | On escolta en mode HTTP | `127.0.0.1` / `8001` |
| `MCP_PUBLIC_HOST` | Nom públic darrere del proxy (validació de `Host`) | `omd-mcp.muranera.cat` |
| `MCP_PATH` | Camí de l'endpoint. Per al camí secret: `/<token>/mcp` | `/mcp` |

## Instal·lació local (sense Docker)

```bash
git clone https://github.com/mariusboada/omd-mcp.git && cd omd-mcp
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt        # mcp[cli]<2, httpx, pandas

export BCN_CLIENT_ID="el_teu_clientid"
export BCN_OUT_DIR="$PWD/descarregues"
export BCN_CATALOG_RESOURCE_ID="l_idResource_del_cataleg"
mkdir -p "$BCN_OUT_DIR"

python server.py --refresh-catalog     # descarrega el catàleg (surt amb codi 1 si falla)
python -c "import server; print(server.bcn_catalog_search('habitatge obra nova', max_results=3))"
python -c "import server; print(server.bcn_statistic_table('u0lcu3w4jw', 3, save=True))"
```

### Ús local amb Claude Desktop o Claude Code (stdio)

Claude Desktop (`claude_desktop_config.json`):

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

Claude Code:

```bash
claude mcp add bcn-dades \
  -e BCN_CLIENT_ID="el_teu_clientid" \
  -e BCN_OUT_DIR="/ruta/descarregues" \
  -e BCN_CATALOG_RESOURCE_ID="l_idResource_del_cataleg" \
  -- /ruta/al/.venv/bin/python /ruta/a/server.py
```

## Desplegament remot (recomanat): Docker darrere de Nginx Proxy Manager

Un contenidor que s'uneix a la xarxa d'NPM, sense publicar cap port al host. NPM hi arriba pel nom del
contenidor (`omd-mcp-server:8001`) i l'accés es protegeix amb un **camí secret**: el servidor només
respon a `/<TOKEN>/mcp`; qualsevol altre camí dona 404.

### 1. Xarxa d'NPM

```bash
docker inspect nginx-proxy-manager --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'
nano docker-compose.yml     # posa el nom a  networks.npm.name
id -u; id -g                # han de coincidir amb  user:  del compose (per defecte 1000:1000)
```

### 2. Secrets (fitxer `.env`, ignorat per git)

```bash
cp deploy/env.example .env && chmod 600 .env
echo "MCP_PATH=/$(openssl rand -hex 24)/mcp"     # copia aquesta línia a .env (només una)
nano .env                                        # BCN_CLIENT_ID, BCN_CATALOG_RESOURCE_ID, MCP_PATH
mkdir -p descarregues
```

El compose ja fixa `MCP_HOST=0.0.0.0`, `MCP_PORT=8001` i `BCN_OUT_DIR=/data` dins del contenidor.

### 3. Arrencada

```bash
docker compose up -d --build
docker logs --tail 15 omd-mcp-server             # ha d'acabar amb: Uvicorn running on http://0.0.0.0:8001
docker exec nginx-proxy-manager curl -s -o /dev/null -w "%{http_code}\n" http://omd-mcp-server:8001/mcp   # 404
docker exec omd-mcp-server python server.py --refresh-catalog                                             # Catàleg actualitzat.
```

### 4. Actualització diària del catàleg

El servidor també el renova sol si té més d'un dia; el temporitzador garanteix que es faci encara que ningú
faci cap consulta.

```bash
sudo cp deploy/omd-mcp-catalog-docker.service /etc/systemd/system/omd-mcp-catalog.service
sudo cp deploy/omd-mcp-catalog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now omd-mcp-catalog.timer
sudo systemctl start omd-mcp-catalog.service && journalctl -u omd-mcp-catalog -n 5 --no-pager
```

(L'usuari del servei, `marius`, ha de poder executar `docker` sense `sudo`.)

### 5. Cloudflare (DNS)

Registre **A** `omd-mcp` → IP pública del servidor, en mode **DNS only** (núvol gris).

### 6. Nginx Proxy Manager → Proxy Hosts → Add Proxy Host

- **Domain Names:** `omd-mcp.muranera.cat`
- **Scheme:** `http` · **Forward Hostname / IP:** `omd-mcp-server` · **Forward Port:** `8001`
- **Block Common Exploits** i **Websockets Support** activats · **Access List:** Publicly Accessible
- **SSL:** certificat Let's Encrypt nou, **Force SSL**, **HTTP/2**
- **Advanced:** `access_log off;` (perquè el token no quedi als logs d'NPM)

### 7. Prova des de fora

Millor des d'una altra xarxa (per exemple, el mòbil amb dades): alguns routers no deixen arribar a la
pròpia IP pública. Obtén l'URL al servidor (conté el token: no la deixis en captures ni missatges):

```bash
echo "https://omd-mcp.muranera.cat$(docker exec omd-mcp-server printenv MCP_PATH)"
```

Al client, enganxa **només aquesta comanda** i, quan et demani l'URL, enganxa-la i prem Enter (no mostra
res, és normal):

```bash
read -rs -p "URL completa del connector: " URL; echo
URL=$(printf '%s' "$URL" | tr -d '[:space:]"'); echo "longitud: ${#URL}"
```

Després, la prova completa (inicialitza, confirma, llista les eines i fa una cerca):

```bash
H=(-H "Content-Type: application/json" -H "Accept: application/json, text/event-stream")
SID=$(curl -sS -D - -o /dev/null -X POST "$URL" "${H[@]}" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}' \
  | grep -i '^mcp-session-id:' | awk '{print $2}' | tr -d '\r')
echo "sessió: ${SID:0:8}…"

curl -s -o /dev/null -X POST "$URL" "${H[@]}" -H "Mcp-Session-Id: $SID" \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'
curl -s -X POST "$URL" "${H[@]}" -H "Mcp-Session-Id: $SID" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | head -c 600; echo
curl -s -X POST "$URL" "${H[@]}" -H "Mcp-Session-Id: $SID" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"bcn_catalog_search","arguments":{"query":"lloguer preus","max_results":2}}}' | head -c 1500; echo
unset URL SID H
```

Diagnòstic ràpid (sense mostrar el token):

| Símptoma | Causa probable |
|---|---|
| `sessió:` buit | URL mal enganxada (espais, cometes, saltos de línia) o token diferent |
| `curl: (6) Could not resolve host` | El registre DNS no existeix o no s'ha propagat |
| `curl: (35)` o error de certificat | Falta el certificat SSL al proxy host |
| `502` | NPM no troba el contenidor (`omd-mcp-server`, port `8001`) |
| `404` amb l'URL amb token | El token no coincideix amb el de `MCP_PATH` |
| `421` | El nom de domini no coincideix amb `MCP_PUBLIC_HOST` |
| `404` sense token (`/mcp`) | **Correcte**: el camí sense token no existeix |

També es pot provar amb l'eina oficial: `npx @modelcontextprotocol/inspector` (transport *Streamable HTTP*).

### 8. Connectar-lo a Claude

- **Plans Team i Enterprise:** un propietari l'afegeix a [Organization settings → Connectors](https://claude.ai/admin-settings/connectors)
  (**Add → Custom → Web**).
- **Plans Pro i Max:** «+ Add» → «Add custom connector».
- **Nom:** el que vulguis · **URL:** l'URL completa amb el token · **Authentication:** **No sign in**
  (el servidor no fa OAuth; amb qualsevol altra opció Claude intentaria autenticar-s'hi i fallaria).
- El connector s'ha d'activar a cada conversa. Claude es connecta des de la infraestructura d'Anthropic,
  així que el servidor ha de ser accessible des d'Internet, amb HTTPS al port 443 (no s'admeten altres ports).

Prova suggerida: *«Busca al catàleg estadístiques de lloguer per districte i mostra'm les primeres files de la primera.»*

## Alternativa: systemd directament al host

Si no vols fer servir Docker: copia `deploy/env.example` a `/etc/omd-mcp/env` (`chmod 600`), instal·la
`omd-mcp.service`, `omd-mcp-catalog.service` i `omd-mcp-catalog.timer` a `/etc/systemd/system/` i activa'ls amb
`systemctl enable --now`. El servei escolta a `MCP_HOST:MCP_PORT` del host; el proxy hi ha d'arribar per IP
(cal `MCP_HOST=0.0.0.0` i una regla de firewall que només ho permeti al proxy), per això Docker és més net.

## Manteniment

```bash
docker logs -f omd-mcp-server                          # logs
git pull && docker compose up -d --build               # actualitzar el codi
docker compose restart omd-mcp-server                  # reiniciar
docker exec omd-mcp-server python server.py --refresh-catalog   # forçar el catàleg
```

- **Canviar el token** (si es filtra): nou `MCP_PATH` al `.env`, `docker compose up -d` i actualitza l'URL del connector.
- **Canviar qualsevol altra variable:** edita `.env` i fes `docker compose up -d` (un simple `restart` no rellegeix el fitxer).
- **Còpia de seguretat:** guarda el `.env` fora del repositori (gestor de contrasenyes). El token també es pot recuperar amb
  `docker exec omd-mcp-server printenv MCP_PATH` mentre el contenidor existeixi.

## Seguretat

- El token viu a l'URL: no el posis en captures, repositoris ni missatges. Sense token, tothom rep un 404.
- Qualsevol persona que tingui l'URL pot gastar crides del teu ClientID (el portal bloqueja l'usuari si se supera el límit).
  Per a un ús compartit o més exposat, la via correcta és OAuth.
- `.env` i `descarregues/` són al `.gitignore`; `deploy/env.example` és només una plantilla sense secrets.
- Per defecte el servidor valida l'encapçalament `Host` i l'`Origin` (protecció contra DNS rebinding).

## Notes i límits

- **Versió de `mcp` fixada a `<2`:** la 2.x renomena `FastMCP` a `MCPServer` i canvia altres API; aquest codi usa la 1.x.
  No facis `pip install -U "mcp[cli]"` sense el `<2`.
- **Límit de l'API:** 90 crides/s o 900/min (bloquegen l'usuari si se supera). L'script limita a 600/min i
  reintenta fins a 2 vegades davant d'errors de xarxa transitoris.
- Els `id` de les microdades surten del catàleg, però l'`idResource` de cada recurs encara s'ha d'agafar de *Data API* a la pàgina de l'indicador.
- Les crides a l'API són síncrones: una descàrrega gran bloqueja les altres peticions mentre dura.

## Estructura del projecte

```
server.py                 Servidor MCP (eines, catàleg, límit de crides)
requirements.txt          mcp[cli]<2, httpx, pandas
Dockerfile                Imatge (python:3.12-slim)
docker-compose.yml        Contenidor, xarxa d'NPM i volum de descàrregues
.dockerignore
.env                      Secrets locals (NO és a git)
descarregues/             Catàleg i fitxers descarregats (NO és a git)
deploy/
  env.example             Plantilla de variables d'entorn
  omd-mcp.service         Servei systemd (alternativa sense Docker)
  omd-mcp-catalog.service Actualització del catàleg (sense Docker)
  omd-mcp-catalog-docker.service  Actualització del catàleg (Docker, via docker exec)
  omd-mcp-catalog.timer   Temporitzador diari (05:00)
```
