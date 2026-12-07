"""
Servidor MCP per al Portal Barcelona Dades (versió 3).

Autenticació amb l'API: capçalera  X-IBM-Client-Id: <ClientID>

Endpoints implementats (base: https://portaldades.ajuntament.barcelona.cat/services/backend/rest):
  GET /statistic/export?id=<id>&fileformat=CSV|EXCEL
  GET /microdata/export?id=<id>&idResource=<idResource>&language=ca|es|en
  GET /package_show?id=<id>  (API CKAN, sense autenticació)
                             per resoldre automàticament el recurs CSV adequat

Límit de l'API: 90 crides/s o 900 crides/min (si se supera, bloquegen l'usuari).
Aquí el limitem a 600/min per marge de seguretat.

Catàleg: és un recurs de microdades del mateix portal. Es baixa i es desa a
<BCN_OUT_DIR>/catalog.csv, es renova si té més d'un dia i s'hi pot cercar amb
bcn_catalog_search.

Configuració (variables d'entorn):
  BCN_CLIENT_ID            ClientID (obligatori)
  BCN_API_BASE             opcional, URL base de l'API
  BCN_CKAN_BASE            opcional, URL base de l'API CKAN (per resoldre recursos)
  BCN_OUT_DIR              carpeta de fitxers descarregats i del catàleg (def.: ./descarregues)
  BCN_CATALOG_ID           id del catàleg (def.: a00610b6-c9d8-4518-82b6-e9987d6c7505)
  BCN_CITATION_SOURCE      font a citar (def.: Ajuntament de Barcelona. Oficina Municipal de Dades (OMD))
  BCN_CATALOG_RESOURCE_ID  idResource del catàleg (obligatori per al catàleg; surt a "Data API")

  MCP_TRANSPORT            stdio (per defecte) o streamable-http
  MCP_HOST / MCP_PORT      on escolta en mode HTTP (def.: 127.0.0.1 / 8001)
  MCP_PUBLIC_HOST          nom públic darrere el proxy (def.: omd-mcp.muranera.cat)
  MCP_PATH                 camí de l'endpoint (def.: /mcp). Per al camí secret: /<token>/mcp
  MCP_PUBLIC_URL           URL pública base per a les descàrregues (def.: https://<MCP_PUBLIC_HOST>)
  MCP_DL_TTL               segons de validesa de les URL i dels fitxers temporals (def.: 3600)
  MCP_DL_ONCE              1 (def.) = el fitxer s'esborra en descarregar-lo; 0 = només caduca

Ús des de la línia d'ordres:
  python server.py --refresh-catalog     força la descàrrega del catàleg i surt
"""
import ast
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from urllib.parse import quote

import httpx
import pandas as pd
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse

# --- Configuració -----------------------------------------------------------

BASE = os.environ.get(
    "BCN_API_BASE",
    "https://portaldades.ajuntament.barcelona.cat/services/backend/rest",
).rstrip("/")
# API CKAN del portal (per resoldre el recurs CSV més adequat d'un dataset de microdades).
CKAN_BASE = os.environ.get(
    "BCN_CKAN_BASE",
    "https://opendata-ajuntament.barcelona.cat/data/api/3/action",
).rstrip("/")
# El portal bloqueja el User-Agent per defecte de httpx (python-httpx/X.Y.Z) amb un 502.
# Cal enviar un UA identificatiu.
USER_AGENT = os.environ.get(
    "BCN_USER_AGENT",
    "omd-mcp/1.0 (+https://github.com/mariusboada/omd-mcp)",
)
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

PORTAL_URL = "https://portaldades.ajuntament.barcelona.cat"
LICENSE_URL = f"{PORTAL_URL}/ca/quote-and-use-license"
# Font que exigeix el portal en reutilitzar les dades (revisa-la a LICENSE_URL).
CITATION_SOURCE = os.environ.get("BCN_CITATION_SOURCE", "Ajuntament de Barcelona. Oficina Municipal de Dades (OMD)")

MCP_HOST = os.environ.get("MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("MCP_PORT", "8001"))
PUBLIC_HOST = os.environ.get("MCP_PUBLIC_HOST", "omd-mcp.muranera.cat")
MCP_PATH = os.environ.get("MCP_PATH", "/mcp")
if not MCP_PATH.startswith("/"):
    MCP_PATH = "/" + MCP_PATH
PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", f"https://{PUBLIC_HOST}").rstrip("/")
DL_TTL = int(os.environ.get("MCP_DL_TTL", "3600"))
DL_ONCE = os.environ.get("MCP_DL_ONCE", "1").lower() not in ("0", "false", "no")
TMP_DIR = OUT_DIR / "temporals"   # fitxers de sortida en mode HTTP (s'esborren sols)
# Clau per signar les URL de descàrrega: derivada dels secrets, no es revela mai.
_DL_KEY = hashlib.sha256(f"{CLIENT_ID}|{MCP_PATH}|dl".encode()).digest()

logging.getLogger("httpx").setLevel(logging.WARNING)  # no embrutar els logs

mcp = FastMCP(
    "bcn-dades",
    instructions=(
        "Totes les respostes d'aquest servidor acaben amb un bloc «FONTS I CITA» amb les fonts usades i "
        "les condicions d'ús del Portal Barcelona Dades. Inclou sempre aquest bloc, tal com és, al final de "
        "la resposta a l'usuari, i no alteris el sentit de les dades."
    ),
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
                headers={"X-IBM-Client-Id": CLIENT_ID, "User-Agent": USER_AGENT},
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


def _ckan_get(endpoint: str, params: dict) -> dict | str:
    """GET al CKAN amb User-Agent explícit i reintents. Retorna `result` o un error."""
    headers = {
        # El portal bloqueja el UA per defecte de httpx (python-httpx/X.Y.Z) amb un 502.
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    last_err = ""
    for attempt in range(3):
        try:
            r = httpx.get(
                f"{CKAN_BASE}/{endpoint}",
                params=params,
                headers=headers,
                timeout=30,
                follow_redirects=True,
            )
        except httpx.HTTPError as e:
            last_err = f"Error de xarxa consultant CKAN: {e}"
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code in (502, 503, 504):
            last_err = f"CKAN ha retornat {r.status_code} (temporal)."
            time.sleep(2.0 * (attempt + 1))
            continue
        if r.status_code != 200:
            return f"Error HTTP {r.status_code} consultant CKAN: {r.text[:300]}"
        try:
            payload = r.json()
        except ValueError:
            return f"Resposta no-JSON de CKAN: {r.text[:200]}"
        if not payload.get("success"):
            return f"CKAN ha retornat success=false: {payload.get('error')}"
        return payload.get("result") or {}
    return last_err


def _safe_name(s: str) -> str:
    """Neteja un identificador per fer-lo servir en un nom de fitxer."""
    return re.sub(r"[^\w.-]", "_", s)


def _save(content: bytes, name: str) -> str:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / name
    path.write_bytes(content)
    return str(path.resolve())


def _http_mode() -> bool:
    return os.environ.get("MCP_TRANSPORT", "stdio") != "stdio"


def _sweep_tmp() -> int:
    """Esborra els fitxers temporals caducats. Retorna quants n'ha esborrat."""
    if not TMP_DIR.exists():
        return 0
    limit = time.time() - (DL_TTL + 60)
    removed = 0
    for f in TMP_DIR.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < limit:
                f.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _remove(path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _sweeper() -> None:
    """Fil de fons: neteja periòdica, per si ningú descarrega mai un fitxer."""
    while True:
        time.sleep(600)
        _sweep_tmp()


def _save_output(content: bytes, name: str) -> str:
    """
    Desa un fitxer de sortida d'una eina.
    - Mode local (stdio): a BCN_OUT_DIR, i hi queda (és el que l'usuari vol).
    - Mode HTTP: a BCN_OUT_DIR/temporals amb un nom únic; s'esborra en descarregar-lo o en caducar.
    """
    if not _http_mode():
        return _save(content, name)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    _sweep_tmp()
    stem, ext = os.path.splitext(name)
    path = TMP_DIR / f"{stem}_{secrets.token_hex(4)}{ext}"
    path.write_bytes(content)
    return str(path.resolve())


def _sign(name: str, exp: int) -> str:
    return hmac.new(_DL_KEY, f"{name}|{exp}".encode(), hashlib.sha256).hexdigest()


def _download_url(path: str) -> str | None:
    """URL temporal i signada per baixar un fitxer desat (només en mode HTTP)."""
    if not _http_mode() or not CLIENT_ID:
        return None
    name = Path(path).name
    exp = int(time.time()) + DL_TTL
    return f"{PUBLIC_URL}/dl/{quote(name)}?exp={exp}&sig={_sign(name, exp)}"


def _saved_line(path: str) -> str:
    """Text per dir on és el fitxer desat, sense enganyar el client amb una ruta que no pot obrir."""
    url = _download_url(path)
    if url:
        return (
            f"Fitxer temporal al servidor ({Path(path).name}); no és accessible des d'una ruta local. "
            f"Descàrrega directa, vàlida {DL_TTL // 60} min"
            + (" i d'un sol ús (s'esborra del servidor en baixar-lo: carrega'l a la sessió, p. ex. amb "
               "read.csv / pd.read_csv, i no el tornis a baixar)" if DL_ONCE
               else " (read.csv / pd.read_csv la poden llegir)")
            + f": {url}"
        )
    return f"Fitxer desat a: {path}"


def _read_csv_bytes(content: bytes, **kwargs) -> pd.DataFrame:
    """Llegeix un CSV (coma per defecte; prova ';' si surt tot en una columna)."""
    text = content.decode("utf-8-sig")
    df = pd.read_csv(io.StringIO(text), **kwargs)
    if len(df.columns) == 1 and ";" in str(df.columns[0]):
        df = pd.read_csv(io.StringIO(text), sep=";", **kwargs)
    return df


def _df_summary(df: pd.DataFrame, max_rows: int, saved: str | None = None,
                notes: list[str] | None = None) -> str:
    head = df.head(max_rows)
    out = [
        f"Files: {len(df)} · Columnes: {len(df.columns)}",
        f"Columnes: {list(df.columns)}",
    ]
    if saved:
        out.append(_saved_line(saved))
    out.extend(notes or [])
    out.append(f"Primeres {len(head)} files (CSV):")
    out.append(head.round(4).to_csv(index=False))
    if len(df) > len(head):
        out.append(f"... [{len(df) - len(head)} files més no mostrades]")
    return "\n".join(out)


def _csv_summary(content: bytes, max_rows: int, saved: str | None = None) -> str:
    try:
        df = _read_csv_bytes(content)
    except pd.errors.EmptyDataError:
        return "L'API ha retornat un CSV buit."
    return _df_summary(df, max_rows, saved)


def _norm(s: str) -> str:
    """Minúscules i sense accents, per cercar amb comoditat."""
    s = unicodedata.normalize("NFKD", str(s).lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _stem(t: str) -> str:
    """Treu la 's' final per fer coincidir singular i plural."""
    return t[:-1] if len(t) > 4 and t.endswith("s") else t


def _clean_list(v) -> str:
    """Converteix "['A', 'B']" (llista de Python en text) en "A, B"."""
    v = str(v).strip()
    if v.startswith("[") and v.endswith("]"):
        try:
            items = ast.literal_eval(v)
            if isinstance(items, (list, tuple)):
                return ", ".join(str(i) for i in items)
        except (ValueError, SyntaxError):
            pass
    return v


# --- Filtres per a taules grans ---------------------------------------------

def _match_column(df: pd.DataFrame, name: str) -> str:
    """Troba una columna pel nom exacte, sense accents/majúscules o per fragment únic."""
    cols = list(df.columns)
    if name in cols:
        return name
    n = _norm(name)
    exact = [c for c in cols if _norm(c) == n]
    if len(exact) == 1:
        return exact[0]
    part = [c for c in cols if n in _norm(c)]
    if len(part) == 1:
        return part[0]
    raise ValueError(f"Columna «{name}» no trobada o ambigua. Columnes: {cols}")


def _time_col(df: pd.DataFrame) -> str:
    for c in df.columns:
        if str(c).startswith("Dim-00") or "TEMPS" in str(c).upper():
            return c
    raise ValueError(f"No trobo la columna de temps. Columnes: {list(df.columns)}")


def _apply_filters(df: pd.DataFrame, filtres: str) -> pd.DataFrame:
    """filtres: 'columna=valor1|valor2;altra=valor' (sense distingir accents ni majúscules)."""
    for part in [p for p in filtres.split(";") if p.strip()]:
        if "=" not in part:
            raise ValueError(f"Filtre sense «=»: «{part.strip()}». Format: columna=valor;altra=valor")
        col, vals = part.split("=", 1)
        real = _match_column(df, col.strip())
        wanted = {_norm(v.strip()) for v in vals.split("|")}
        keep = df[real].astype(str).map(_norm).isin(wanted)
        if not keep.any():
            avail = sorted(map(str, df[real].dropna().unique()))[:15]
            raise ValueError(f"Cap fila amb {real}={vals.strip()}. Valors possibles: {avail}")
        df = df[keep]
    return df


def _keep_last_period(df: pd.DataFrame):
    tc = _time_col(df)
    last = df[tc].max()  # ISO 8601: l'ordre alfabètic és l'ordre cronològic
    return df[df[tc] == last], last


def _sort(df: pd.DataFrame, ordena: str) -> pd.DataFrame:
    asc = not ordena.startswith("-")
    col = _match_column(df, ordena.lstrip("-+").strip())
    return df.sort_values(col, ascending=asc, kind="stable")


def _profile(df: pd.DataFrame, saved: str | None = None) -> str:
    """Resum de columnes i valors, per saber què filtrar."""
    out = [f"Files: {len(df)} · Columnes: {len(df.columns)}"]
    if saved:
        out.append(_saved_line(saved))
    for c in df.columns:
        sr = df[c]
        n = sr.nunique(dropna=True)
        if n <= 25:
            vals = sorted(map(str, sr.dropna().unique()))
            out.append(f"- {c} ({n} valors): " + " | ".join(v[:40] for v in vals))
        elif pd.api.types.is_numeric_dtype(sr):
            out.append(f"- {c}: numèric, de {sr.min()} a {sr.max()}")
        else:
            vals = sorted(map(str, sr.dropna().unique()))
            out.append(f"- {c}: {n} valors diferents, de {vals[0][:40]} a {vals[-1][:40]}")
    return "\n".join(out)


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


def _ensure_cache() -> bool:
    """Carrega el catàleg de disc a memòria (si ha canviat). No fa cap crida a l'API."""
    if not CATALOG_PATH.exists():
        return False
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
    return True


def _load_catalog():
    """Retorna (df, índexs, missatge). Renova el catàleg si cal i el recarrega si ha canviat."""
    msg = refresh_catalog()
    if not _ensure_cache():
        return None, None, msg
    return _catalog_cache["df"], _catalog_cache["idx"], msg


# --- Fonts i cita (condicions d'ús del portal) --------------------------------

TIPUS_LABEL = {
    "estadistiques": "estadística", "microdades": "microdades", "datastories": "datastory",
    "documents": "document", "enquestes": "enquesta", "mapes": "mapa",
}


def _content_url(tipus: str, cid: str) -> str:
    """Enllaç a la fitxa del contingut. Per a tipus sense ruta coneguda, la portada del portal."""
    if tipus == "estadistiques":
        return f"{PORTAL_URL}/ca/estad%C3%ADstiques/{cid}"
    if tipus == "microdades":
        return f"{PORTAL_URL}/ca/microdades/{cid}"
    if tipus == "datastories":
        return f"{PORTAL_URL}/datastories/{cid}"
    if tipus == "documents" and cid.startswith("oai:"):
        return f"https://bcnroc.ajuntament.barcelona.cat/jspui/handle/{cid.split(':')[-1]}"
    return f"{PORTAL_URL}/ca/"


def _entry_from_row(r) -> dict:
    cid, tipus = str(r["contingut_id"]).strip(), str(r["contingut_tipus"]).strip()
    title = next((str(r[c]) for c in ("contingut_titol_ca", "contingut_titol_es", "contingut_titol_en") if str(r[c]).strip()), "")
    return {
        "tipus": tipus, "id": cid, "title": title,
        "font": _clean_list(r["font_ca"]) if "font_ca" in r else "",
        "updated": str(r.get("data_actualitzacio", "")),
        "url": _content_url(tipus, cid),
    }


def _source_entry(cid: str, tipus_hint: str) -> dict:
    """Entrada de font per a un id: amb dades del catàleg si hi és, i si no, amb el mínim."""
    try:
        if _ensure_cache():
            df = _catalog_cache["df"]
            m = df[df["contingut_id"].str.strip() == cid.strip()]
            if len(m):
                return _entry_from_row(m.iloc[0])
    except Exception:  # noqa: BLE001 - les fonts mai no han de trencar l'eina
        pass
    return {"tipus": tipus_hint, "id": cid, "title": "", "font": "", "updated": "",
            "url": _content_url(tipus_hint, cid)}


def _catalog_entry() -> dict:
    updated = ""
    if CATALOG_PATH.exists():
        updated = time.strftime("%Y-%m-%d", time.localtime(CATALOG_PATH.stat().st_mtime))
    return {"tipus": "microdades", "id": CATALOG_ID, "updated": updated,
            "title": "Catàleg de continguts del Portal Barcelona Dades", "font": "",
            "url": _content_url("microdades", CATALOG_ID)}


def _format_source(n: int, e: dict) -> str:
    """Format estandarditzat:
    [n] Font. «Títol» [tipus; id X]. Barcelona Dades[, Ajuntament...], any. URL (consultat el AAAA-MM-DD)."""
    font = (e.get("font") or "").strip().rstrip(".") or CITATION_SOURCE.rstrip(".")
    distribuidor = "" if "ajuntament de barcelona" in _norm(font) else f", {CITATION_SOURCE.rstrip('.')}"
    year = (e.get("updated") or "")[:4] or "sense data"
    title = f"«{e['title']}» " if e.get("title") else ""
    label = TIPUS_LABEL.get(e["tipus"], e["tipus"])
    today = time.strftime("%Y-%m-%d")
    return f"[{n}] {font}. {title}[{label}; id {e['id']}]. Barcelona Dades{distribuidor}, {year}. {e['url']} (consultat el {today})."


def _with_sources(text: str, entries: list[dict]) -> str:
    """Afegeix al final de la resposta el bloc de fonts i condicions d'ús."""
    try:
        lines = ["", "────────", "FONTS I CITA (Portal Barcelona Dades)"]
        lines += [_format_source(i, e) for i, e in enumerate(entries, 1)]
        lines += [
            f"Condicions d'ús i llicència: {LICENSE_URL}",
            "Reutilització: cita la font («Ajuntament de Barcelona. Oficina Municipal de Dades (OMD)» o la que consta "
            "a la fitxa) i no n'alteris el sentit. La llicència de cada contingut és a la seva fitxa (p. ex. CC BY 4.0).",
        ]
        return text.rstrip() + "\n" + "\n".join(lines)
    except Exception:  # noqa: BLE001
        return text


# --- Resolució del recurs CSV més adequat (CKAN) -----------------------------

def _is_csv_resource(resource: dict) -> bool:
    """Considera CSV si `format` és CSV o si la URL acaba en .csv."""
    if (resource.get("format") or "").strip().upper() == "CSV":
        return True
    url = (resource.get("url") or "").lower().split("?")[0]
    return url.endswith(".csv")


def _score_resource(resource: dict) -> tuple:
    """Puntuació heurística (punts, data de modificació) per triar el millor CSV."""
    name = (resource.get("name") or "").lower()
    desc = (resource.get("description") or "").lower()
    text = f"{name} {desc}"
    pts = 0
    if "microdades" in text or "microdata" in text:
        pts += 5
    if "dades" in text:
        pts += 2
    if any(w in text for w in ("principal", "complet", "total")):
        pts += 2
    if "csv" in text:
        pts += 1
    if resource.get("datastore_active"):
        pts += 3
    last_mod = resource.get("last_modified") or resource.get("metadata_modified") or ""
    return (pts, last_mod)


def _find_best_microdata_resource(dataset_id: str) -> tuple[dict | None, str]:
    """Retorna (recurs, error): el recurs CSV més adequat del dataset segons CKAN."""
    result = _ckan_get("package_show", {"id": dataset_id})
    if isinstance(result, str):
        return None, result
    resources = result.get("resources") or []
    csvs = [r for r in resources if _is_csv_resource(r)]
    if not csvs:
        formats = sorted({(r.get("format") or "?").upper() for r in resources})
        return None, (
            f"El dataset '{dataset_id}' no té cap recurs en CSV "
            f"(formats disponibles: {', '.join(formats) or 'cap'})."
        )
    return max(csvs, key=_score_resource), ""


# --- Eines MCP --------------------------------------------------------------

@mcp.tool()
def bcn_config() -> dict:
    """Mostra la configuració activa (sense revelar el ClientID)."""
    return {
        "base_url": BASE,
        "ckan_base": CKAN_BASE,
        "user_agent": USER_AGENT,
        "client_id_set": bool(CLIENT_ID),
        "out_dir": str(OUT_DIR),
        "catalog_id": CATALOG_ID,
        "catalog_resource_id_set": bool(CATALOG_RESOURCE_ID),
        "catalog_file_exists": CATALOG_PATH.exists(),
    }


@mcp.tool()
def bcn_catalog_info(force_refresh: bool = False) -> str:
    """Estat del catàleg: data de la còpia, nombre de files i columnes. force_refresh=true el torna a baixar.
    La resposta acaba amb un bloc «FONTS I CITA»: inclou-lo sempre a la resposta final."""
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
    text = (
        f"{msg}\nFitxer: {CATALOG_PATH.resolve()} (fa {age_h:.1f} h)\n"
        f"Files: {len(df)} · Per tipus: {by_type}\n"
        f"Columnes: {list(df.columns)}"
    )
    return _with_sources(text, [_catalog_entry()])


@mcp.tool()
def bcn_catalog_search(query: str, tipus: str = "", max_results: int = 10) -> str:
    """
    Cerca al catàleg del Portal Barcelona Dades (sense accents ni majúscules, singular o plural).

    query: paraules a cercar, p. ex. "atur districte" o "lloguer preus".
    tipus: buit = estadistiques i microdades (el que es pot descarregar). També "tots" o una
           llista separada per comes: estadistiques, microdades, documents, enquestes, mapes, datastories.

    Per a "estadistiques", l'id serveix directament a bcn_statistic_table.
    Per a "microdades", l'id serveix a bcn_microdata_resource. El paràmetre idResource és
    opcional: si s'omet, es tria automàticament el recurs CSV més adequat consultant
    l'API CKAN del portal (package_show). També es pot consultar la llista de recursos amb
    bcn_microdata_list_resources.

    La resposta acaba amb un bloc «FONTS I CITA» (fonts usades, enllaços i condicions d'ús):
    inclou-lo sempre a la resposta final.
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
        return _with_sources(f"Cap resultat per «{query}» ({', '.join(allowed)}). ({msg})", [_catalog_entry()])

    head = f"{len(top)} resultats per «{query}»"
    if partial:
        head += " (cap coincideix amb totes les paraules; s'ensenyen coincidències parcials)"
    out = [f"{head}. {msg}"]
    for _, r in top.iterrows():
        out.append(
            f"\n- [{r.contingut_tipus}] id={str(r.contingut_id).strip()}\n"
            f"  {r.contingut_titol_ca}\n"
            f"  Tema: {_clean_list(r.tema_subtema_detall_1_ca)}"
            + (f" · {_clean_list(r.tema_subtema_detall_2_ca)}" if r.tema_subtema_detall_2_ca else "")
            + f"\n  Territori: {_clean_list(r.territori_tipus_ca) or '—'} · Freqüència: {r.frequencia_actualitzacio or '—'}"
            f" · Actualitzat: {r.data_actualitzacio or '—'}"
        )
    return _with_sources("\n".join(out), [_catalog_entry()] + [_entry_from_row(r) for _, r in top.iterrows()])


@mcp.tool()
def bcn_statistic_table(
    id: str,
    max_rows: int = 50,
    save: bool = False,
    filtres: str = "",
    ultim_periode: bool = False,
    ordena: str = "",
    explora: bool = False,
) -> str:
    """
    Descarrega una TAULA ESTADÍSTICA del portal en CSV i en mostra un resum.
    Les taules poden tenir milers de files i només se'n poden mostrar 200: per respondre
    preguntes concretes (p. ex. "l'últim any per districte") cal filtrar abans de mostrar.

    id: identificador de la taula (el 'contingut_id' d'una entrada 'estadistiques' del catàleg).
    max_rows: files a mostrar (màx. 200).
    save: si és true, desa el CSV complet (sense filtrar) i en dona una URL de descàrrega temporal i d'un
        sol ús (el fitxer NO és accessible des d'una ruta local; per carregar-lo, fes servir la URL).
    explora: si és true, no mostra files sinó les columnes i els seus valors possibles.
        Es fa servir primer per saber què filtrar.
    filtres: 'columna=valor1|valor2;altra=valor'. No distingeix accents ni majúscules.
        Exemple: 'Dim-01:TERRITORI (type)=Districte;TIME_TYPE=Any'.
    ultim_periode: si és true, es queda només amb el període més recent (després d'aplicar els filtres).
    ordena: nom de columna per ordenar; amb '-' al davant, de gran a petit (p. ex. '-VALUE').

    Recepta per a "l'últim període disponible": explora=true, després filtres=... i ultim_periode=true.

    La resposta acaba amb un bloc «FONTS I CITA» (font, enllaç a la fitxa i condicions d'ús):
    inclou-lo sempre a la resposta final.
    """
    r = _get("statistic/export", {"id": id, "fileformat": "CSV"})
    if isinstance(r, str):
        return r
    saved = _save_output(r.content, f"statistic_{_safe_name(id)}.csv") if save else None
    try:
        df = _read_csv_bytes(r.content)
    except pd.errors.EmptyDataError:
        return "L'API ha retornat un CSV buit."
    entry = _source_entry(id, "estadistiques")
    if explora:
        return _with_sources(_profile(df, saved), [entry])

    total = len(df)
    notes: list[str] = []
    try:
        if filtres.strip():
            df = _apply_filters(df, filtres)
            notes.append(f"Filtres: {filtres.strip()}")
        if ultim_periode:
            df, last = _keep_last_period(df)
            notes.append(f"Només l'últim període: {last}")
        if ordena.strip():
            df = _sort(df, ordena.strip())
            notes.append(f"Ordenat per: {ordena.strip()}")
    except ValueError as e:
        return f"Error: {e}"
    if notes:
        notes.insert(0, f"Files originals: {total} → resultat: {len(df)}")
    return _with_sources(_df_summary(df, min(max_rows, MAX_PREVIEW_ROWS), saved, notes), [entry])


@mcp.tool()
def bcn_statistic_excel(id: str) -> str:
    """Descarrega una taula estadística en format Excel, la desa al servidor i en dona una URL de descàrrega temporal.
    La resposta acaba amb un bloc «FONTS I CITA»: inclou-lo sempre a la resposta final."""
    r = _get("statistic/export", {"id": id, "fileformat": "EXCEL"})
    if isinstance(r, str):
        return r
    return _with_sources(_saved_line(_save_output(r.content, f'statistic_{_safe_name(id)}.xlsx')),
                         [_source_entry(id, "estadistiques")])


@mcp.tool()
def bcn_microdata_list_resources(id: str) -> str:
    """
    Llista els recursos d'un dataset de microdades i indica quin es triaria automàticament.
    Útil per inspeccionar abans de descarregar o per depurar el dataset.

    id: identificador de l'indicador de microdades (el 'contingut_id' al catàleg).

    La resposta acaba amb un bloc «FONTS I CITA»: inclou-lo sempre a la resposta final.
    """
    result = _ckan_get("package_show", {"id": id})
    if isinstance(result, str):
        return _with_sources(f"Error: {result}", [_source_entry(id, "microdades")])
    resources = result.get("resources") or []
    best, _err = _find_best_microdata_resource(id)
    best_id = best["id"] if best else None
    lines = [f"Dataset «{result.get('title') or id}» · {len(resources)} recursos:"]
    for r in resources:
        rid = r.get("id") or "?"
        mark = "  ← triat" if rid == best_id else ""
        csv_tag = "CSV" if _is_csv_resource(r) else (r.get("format") or "?")
        lines.append(f"- {rid} [{csv_tag}] {r.get('name') or '(sense nom)'}{mark}")
    return _with_sources("\n".join(lines), [_source_entry(id, "microdades")])


@mcp.tool()
def bcn_microdata_resource(
    id: str,
    idResource: str = "",
    language: str = "ca",
    max_rows: int = 50,
    save: bool = True,
) -> str:
    """
    Descarrega el CSV d'un recurs de MICRODADES i en mostra un resum.
    Els fitxers de microdades poden ser molt grans: per defecte es desa al servidor i només es
    mostra una mostra. La resposta inclou una URL de descàrrega temporal per carregar-lo
    (el fitxer NO és accessible des d'una ruta local).

    id: identificador de l'indicador de microdades (el 'contingut_id' al catàleg).
    idResource: identificador del recurs (a "Data API", dins la URL).
        OPCIONAL: si s'omet o és buit, es tria automàticament el recurs CSV més adequat
        consultant l'API CKAN (package_show). Això evita haver de buscar-lo a mà a la
        fitxa de l'indicador.
    language: ca | es | en.

    La resposta acaba amb un bloc «FONTS I CITA»: inclou-lo sempre a la resposta final.
    """
    if language not in ("ca", "es", "en"):
        return "Error: language ha de ser ca, es o en."

    auto_selected = False
    resource_info: dict = {}
    if not idResource.strip():
        resource_info, err = _find_best_microdata_resource(id)
        if err:
            return _with_sources(f"Error: {err}", [_source_entry(id, "microdades")])
        idResource = resource_info["id"]
        auto_selected = True

    r = _get("microdata/export", {"id": id, "idResource": idResource, "language": language})
    if isinstance(r, str):
        return r
    name = f"microdata_{_safe_name(id)}_{_safe_name(idResource)}.csv"
    saved = _save_output(r.content, name) if save else None
    summary = _csv_summary(r.content, min(max_rows, MAX_PREVIEW_ROWS), saved)
    if auto_selected:
        rname = resource_info.get("name") or "(sense nom)"
        summary = (
            f"Recurs triat automàticament: id={idResource} · «{rname}» · format CSV\n" + summary
        )
    return _with_sources(summary, [_source_entry(id, "microdades")])


# --- Descàrrega de fitxers desats (URL signades i temporals) -----------------

@mcp.custom_route("/dl/{name}", methods=["GET"])
async def descarrega(request: Request):
    """Serveix un fitxer temporal només amb una signatura vàlida i no caducada (i l'esborra si DL_ONCE)."""
    name = request.path_params.get("name", "")
    try:
        exp = int(request.query_params.get("exp", "0"))
    except ValueError:
        exp = 0
    sig = request.query_params.get("sig", "")
    ok = hmac.compare_digest(sig.encode(), _sign(name, exp).encode())
    if not ok or exp < time.time():
        return PlainTextResponse("No autoritzat", status_code=403)
    base = TMP_DIR.resolve()
    path = (base / Path(name).name).resolve()
    if path.parent != base or path.suffix not in (".csv", ".xlsx") or not path.is_file():
        return PlainTextResponse("No trobat", status_code=404)
    task = BackgroundTask(_remove, path) if DL_ONCE else None   # s'esborra un cop enviat
    return FileResponse(path, filename=path.name, background=task)


# --- Arrencada --------------------------------------------------------------

if __name__ == "__main__":
    if "--refresh-catalog" in sys.argv:
        result = refresh_catalog(force=True)
        print(result)
        sys.exit(0 if result.startswith("Catàleg") else 1)
    if _http_mode():
        _sweep_tmp()  # restes d'abans d'un reinici
        threading.Thread(target=_sweeper, daemon=True).start()
    mcp.run(transport=os.environ.get("MCP_TRANSPORT", "stdio"))