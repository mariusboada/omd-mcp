"""
Servidor MCP per al Portal Barcelona Dades (versió 3).

Autenticació amb l'API: capçalera  X-IBM-Client-Id: <ClientID>

Endpoints implementats (base: https://portaldades.ajuntament.barcelona.cat/services/backend/rest):
  GET /statistic/export?id=<id>&fileformat=CSV|EXCEL
  GET /microdata/export?id=<id>&idResource=<idResource>&language=ca|es|en

Límit de l'API: 90 crides/s o 900 crides/min (si se supera, bloquegen l'usuari).
Aquí el limitem a 600/min per marge de seguretat.

Catàleg: és un recurs de microdades del mateix portal. Es baixa i es desa a
<BCN_OUT_DIR>/catalog.csv, es renova si té més d'un dia i s'hi pot cercar amb
bcn_catalog_search.

Configuració (variables d'entorn):
  BCN_CLIENT_ID            ClientID (obligatori)
  BCN_API_BASE             opcional, URL base de l'API
  BCN_OUT_DIR              carpeta de fitxers descarregats i del catàleg (def.: ./descarregues)
  BCN_CATALOG_ID           id del catàleg (def.: a00610b6-c9d8-4518-82b6-e9987d6c7505)
  BCN_CATALOG_RESOURCE_ID  idResource del catàleg (obligatori per al catàleg; surt a "Data API")

  MCP_TRANSPORT            stdio (per defecte) o streamable-http
  MCP_HOST / MCP_PORT      on escolta en mode HTTP (def.: 127.0.0.1 / 8001)
  MCP_PUBLIC_HOST          nom públic darrere del proxy (def.: omd-mcp.muranera.cat)
  MCP_PATH                 camí de l'endpoint (def.: /mcp). Per al camí secret: /<token>/mcp

Ús des de la línia d'ordres:
  python server.py --refresh-catalog     força la descàrrega del catàleg i surt
"""
import io
import logging
import os
import re
import sys
import time
import unicodedata
from collections import deque
from pathlib import Path

import httpx
import pandas as pd
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# --- Configuració -----------------------------------------------------------

BASE = os.environ.get(
    "BCN_API_BASE",
    "https://portaldades.ajuntament.barcelona.cat/services/backend/rest",
).rstrip("/")
CLIENT_ID = os.environ.get("BCN_CLIENT_ID", "")
OUT_DIR = Path(os.environ.get("BCN_OUT_DIR", "descarregues"))
MAX_PREVIEW_ROWS = 200
MAX_CALLS_PER_MIN = 600  # molt per sota del límit oficial (900)
HTTP_RETRIES = 2         # intents addicionals davant d'errors de xarxa transitoris

CATALOG_ID = os.environ.get("BCN_CATALOG_ID", "a00610b6-c9d8-4518-82b6-e9987d6c7505")
CATALOG_RESOURCE_ID = os.environ.get("BCN_CATALOG_RESOURCE_ID", "")
CATALOG_MAX_AGE = 24 * 3600  # renovar si la còpia té més d'un dia
CATALOG_PATH = OUT_DIR / "catalog.csv"
TIPUS_ACCESSIBLES = ["estadistiques", "microdades"]

MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("MCP_PORT", "8001"))
PUBLIC_HOST = os.environ.get("MCP_PUBLIC_HOST", "omd-mcp.muranera.cat")
MCP_PATH = os.environ.get("MCP_PATH", "/mcp")
if not MCP_PATH.startswith("/"):
    MCP_PATH = "/" + MCP_PATH

logging.getLogger("httpx").setLevel(logging.WARNING)  # no embrutar els logs

mcp = FastMCP(
    "bcn-dades",
    host=MCP_HOST,
    port=MCP_PORT,
    streamable_http_path=MCP_PATH,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[PUBLIC_HOST, "127.0.0.1:*", "localhost:*"],
        allowed_origins=[
            f"https://{PUBLIC_HOST}",
            "https://claude.ai",
            "https://claude.com",
        ],
    ),
)

_calls: deque = deque()
_catalog_cache: dict = {"mtime": None, "df": None, "idx": None}


# --- Utilitats --------------------------------------------------------------

def _throttle() -> None:
    """Limitador senzill de crides per minut."""
    now = time.monotonic()
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if len(_calls) >= MAX_CALLS_PER_MIN:
        time.sleep(max(0.0, 60 - (now - _calls[0])))
    _calls.append(time.monotonic())


def _get(endpoint: str, params: dict) -> httpx.Response | str:
    """GET autenticat. Retorna Response o un missatge d'error (str)."""
    if not CLIENT_ID:
        return "Error: falta la variable d'entorn BCN_CLIENT_ID."
    last_err = ""
    for attempt in range(HTTP_RETRIES + 1):
        _throttle()
        try:
            r = httpx.get(
                f"{BASE}/{endpoint}",
                params=params,
                headers={"X-IBM-Client-Id": CLIENT_ID},
                timeout=60,
                follow_redirects=True,
            )
        except httpx.HTTPError as e:
            last_err = f"Error de xarxa: {e}"
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code != 200:
            # Segons la doc, els errors venen com a JSON amb el detall.
            return f"Error HTTP {r.status_code}: {r.text[:500]}"
        return r
    return last_err


def _safe_name(s: str) -> str:
    """Neteja un identificador per fer-lo servir en un nom de fitxer."""
    return re.sub(r"[^\w.-]", "_", s)


def _save(content: bytes, name: str) -> str:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / name
    path.write_bytes(content)
    return str(path.resolve())


def _read_csv_bytes(content: bytes, **kwargs) -> pd.DataFrame:
    """Llegeix un CSV (coma per defecte; prova ';' si surt tot en una columna)."""
    text = content.decode("utf-8-sig")
    df = pd.read_csv(io.StringIO(text), **kwargs)
    if len(df.columns) == 1 and ";" in str(df.columns[0]):
        df = pd.read_csv(io.StringIO(text), sep=";", **kwargs)
    return df


def _csv_summary(content: bytes, max_rows: int, saved: str | None = None) -> str:
    try:
        df = _read_csv_bytes(content)
    except pd.errors.EmptyDataError:
        return "L'API ha retornat un CSV buit."
    head = df.head(max_rows)
    out = [
        f"Files: {len(df)} · Columnes: {len(df.columns)}",
        f"Columnes: {list(df.columns)}",
    ]
    if saved:
        out.append(f"Fitxer desat a: {saved}")
    out.append(f"Primeres {len(head)} files (CSV):")
    out.append(head.to_csv(index=False))
    if len(df) > len(head):
        out.append(f"... [{len(df) - len(head)} files més no mostrades]")
    return "\n".join(out)


def _norm(s: str) -> str:
    """Minúscules i sense accents, per cercar amb comoditat."""
    s = unicodedata.normalize("NFKD", str(s).lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _stem(t: str) -> str:
    """Treu la 's' final per fer coincidir singular i plural."""
    return t[:-1] if len(t) > 4 and t.endswith("s") else t


# --- Catàleg ----------------------------------------------------------------

def refresh_catalog(force: bool = False) -> str:
    """Baixa el catàleg si no existeix o té més d'un dia. Si falla, conserva l'antic."""
    if not CATALOG_RESOURCE_ID:
        return "Error: falta BCN_CATALOG_RESOURCE_ID (l'idResource del catàleg, a 'Data API')."
    if CATALOG_PATH.exists() and not force:
        if time.time() - CATALOG_PATH.stat().st_mtime < CATALOG_MAX_AGE:
            return "Catàleg al dia."

    def fail(msg: str) -> str:
        if CATALOG_PATH.exists():
            return f"No s'ha pogut actualitzar (s'usa la còpia anterior). {msg}"
        return msg

    r = _get(
        "microdata/export",
        {"id": CATALOG_ID, "idResource": CATALOG_RESOURCE_ID, "language": "ca"},
    )
    if isinstance(r, str):
        return fail(r)
    # Validació: que sigui realment el catàleg abans de substituir la còpia bona.
    try:
        probe = _read_csv_bytes(r.content, nrows=5, dtype=str)
        if "contingut_id" not in probe.columns:
            return fail("El fitxer descarregat no sembla el catàleg (falta 'contingut_id').")
    except Exception as e:  # noqa: BLE001
        return fail(f"El fitxer descarregat no és un CSV vàlid: {e}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CATALOG_PATH.with_suffix(".tmp")
    tmp.write_bytes(r.content)
    tmp.replace(CATALOG_PATH)  # escriptura atòmica
    return "Catàleg actualitzat."


def _load_catalog():
    """Retorna (df, índexs, missatge). Es recarrega només si el fitxer ha canviat."""
    msg = refresh_catalog()
    if not CATALOG_PATH.exists():
        return None, None, msg
    mtime = CATALOG_PATH.stat().st_mtime
    if _catalog_cache["mtime"] != mtime:
        df = _read_csv_bytes(CATALOG_PATH.read_bytes(), dtype=str).fillna("")
        join = lambda cols: df[cols].agg(" ".join, axis=1).map(_norm)  # noqa: E731
        _catalog_cache.update(
            mtime=mtime,
            df=df,
            idx={
                "titol": join(["contingut_titol_ca", "contingut_titol_es", "contingut_titol_en"]),
                "tema": join([c for c in df.columns if c.startswith("tema_")]),
                "resta": join([c for c in df.columns if c.startswith(("font_", "territori_"))]),
            },
        )
    return _catalog_cache["df"], _catalog_cache["idx"], msg


# --- Eines MCP --------------------------------------------------------------

@mcp.tool()
def bcn_config() -> dict:
    """Mostra la configuració activa (sense revelar el ClientID)."""
    return {
        "base_url": BASE,
        "client_id_set": bool(CLIENT_ID),
        "out_dir": str(OUT_DIR),
        "catalog_id": CATALOG_ID,
        "catalog_resource_id_set": bool(CATALOG_RESOURCE_ID),
        "catalog_file_exists": CATALOG_PATH.exists(),
    }


@mcp.tool()
def bcn_catalog_info(force_refresh: bool = False) -> str:
    """Estat del catàleg: data de la còpia, nombre de files i columnes. force_refresh=true el torna a baixar."""
    if force_refresh:
        refresh_msg = refresh_catalog(force=True)
        if not CATALOG_PATH.exists():
            return refresh_msg
    df, _, msg = _load_catalog()
    if df is None:
        return msg
    if force_refresh:
        msg = refresh_msg
    age_h = (time.time() - CATALOG_PATH.stat().st_mtime) / 3600
    by_type = df["contingut_tipus"].value_counts().to_dict() if "contingut_tipus" in df else {}
    return (
        f"{msg}\nFitxer: {CATALOG_PATH.resolve()} (fa {age_h:.1f} h)\n"
        f"Files: {len(df)} · Per tipus: {by_type}\n"
        f"Columnes: {list(df.columns)}"
    )


@mcp.tool()
def bcn_catalog_search(query: str, tipus: str = "", max_results: int = 10) -> str:
    """
    Cerca al catàleg del Portal Barcelona Dades (sense accents ni majúscules, singular o plural).

    query: paraules a cercar, p. ex. "atur districte" o "lloguer preus".
    tipus: buit = estadistiques i microdades (el que es pot descarregar). També "tots" o una
           llista separada per comes: estadistiques, microdades, documents, enquestes, mapes, datastories.

    Per a "estadistiques", l'id serveix directament a bcn_statistic_table.
    Per a "microdades", l'id serveix a bcn_microdata_resource, que també demana idResource
    (no és al catàleg: surt a "Data API" de la pàgina de l'indicador).
    """
    df, idx, msg = _load_catalog()
    if df is None:
        return msg
    tokens = [_stem(t) for t in _norm(query).split() if t]
    if not tokens:
        return "Error: cal indicar almenys una paraula."
    if not tipus:
        allowed = TIPUS_ACCESSIBLES
    elif tipus == "tots":
        allowed = list(df["contingut_tipus"].unique())
    else:
        allowed = [t.strip() for t in tipus.split(",")]
    mask = df["contingut_tipus"].isin(allowed)

    score = pd.Series(0.0, index=df.index)
    found = pd.Series(0, index=df.index)
    for tok in tokens:
        in_t = idx["titol"].str.contains(tok, regex=False)
        in_m = idx["tema"].str.contains(tok, regex=False)
        in_r = idx["resta"].str.contains(tok, regex=False)
        score += 3 * in_t + 1 * in_m + 0.5 * in_r
        found += (in_t | in_m | in_r).astype(int)

    full = mask & (found == len(tokens))
    partial = not full.any()
    sel = (mask & (found > 0)) if partial else full
    top = (
        df[sel].assign(_s=score[sel])
        .sort_values(["_s", "data_actualitzacio"], ascending=False)
        .head(min(max(max_results, 1), 25))
    )
    if top.empty:
        return f"Cap resultat per «{query}» ({', '.join(allowed)}). ({msg})"

    head = f"{len(top)} resultats per «{query}»"
    if partial:
        head += " (cap coincideix amb totes les paraules; s'ensenyen coincidències parcials)"
    out = [f"{head}. {msg}"]
    for _, r in top.iterrows():
        out.append(
            f"\n- [{r.contingut_tipus}] id={r.contingut_id}\n"
            f"  {r.contingut_titol_ca}\n"
            f"  Tema: {r.tema_subtema_detall_1_ca}"
            + (f" · {r.tema_subtema_detall_2_ca}" if r.tema_subtema_detall_2_ca else "")
            + f"\n  Territori: {r.territori_tipus_ca or '—'} · Freqüència: {r.frequencia_actualitzacio or '—'}"
            f" · Actualitzat: {r.data_actualitzacio or '—'}"
        )
    return "\n".join(out)


@mcp.tool()
def bcn_statistic_table(id: str, max_rows: int = 50, save: bool = False) -> str:
    """
    Descarrega una TAULA ESTADÍSTICA del portal en CSV i en mostra un resum.

    id: identificador de la taula (el 'contingut_id' d'una entrada 'estadistiques' del catàleg;
        p. ex. "u0lcu3w4jw").
    max_rows: files a mostrar (màx. 200).
    save: si és true, desa el CSV complet a la carpeta de descàrregues.
    """
    r = _get("statistic/export", {"id": id, "fileformat": "CSV"})
    if isinstance(r, str):
        return r
    saved = _save(r.content, f"statistic_{_safe_name(id)}.csv") if save else None
    return _csv_summary(r.content, min(max_rows, MAX_PREVIEW_ROWS), saved)


@mcp.tool()
def bcn_statistic_excel(id: str) -> str:
    """Descarrega una taula estadística en format Excel i la desa al disc."""
    r = _get("statistic/export", {"id": id, "fileformat": "EXCEL"})
    if isinstance(r, str):
        return r
    return f"Fitxer desat a: {_save(r.content, f'statistic_{_safe_name(id)}.xlsx')}"


@mcp.tool()
def bcn_microdata_resource(
    id: str, idResource: str, language: str = "ca", max_rows: int = 50, save: bool = True
) -> str:
    """
    Descarrega el CSV d'un recurs de MICRODADES i en mostra un resum.
    Els fitxers de microdades poden ser molt grans: per defecte es desa al disc
    i només es mostra una mostra.

    id: identificador de l'indicador de microdades (el 'contingut_id' al catàleg).
    idResource: identificador del recurs (a "Data API", dins la URL).
    language: ca | es | en.
    """
    if language not in ("ca", "es", "en"):
        return "Error: language ha de ser ca, es o en."
    r = _get("microdata/export", {"id": id, "idResource": idResource, "language": language})
    if isinstance(r, str):
        return r
    name = f"microdata_{_safe_name(id)}_{_safe_name(idResource)}.csv"
    saved = _save(r.content, name) if save else None
    return _csv_summary(r.content, min(max_rows, MAX_PREVIEW_ROWS), saved)


# --- Arrencada --------------------------------------------------------------

if __name__ == "__main__":
    if "--refresh-catalog" in sys.argv:
        result = refresh_catalog(force=True)
        print(result)
        sys.exit(0 if result.startswith("Catàleg") else 1)
    mcp.run(transport=os.environ.get("MCP_TRANSPORT", "stdio"))
