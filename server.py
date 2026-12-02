"""
Servidor MCP per al Portal Barcelona Dades (versió 2, amb la documentació real de l'API).

Autenticació: capçalera  X-IBM-Client-Id: <ClientID>
  (no cal usuari ni token; el ClientID es demana des de "Dades d'usuari" al portal).

Endpoints implementats (base: https://portaldades.ajuntament.barcelona.cat/services/backend/rest):
  GET /statistic/export?id=<id>&fileformat=CSV|EXCEL
  GET /microdata/export?id=<id>&idResource=<idResource>&language=ca|es|en

Límit de l'API: 90 crides/s o 900 crides/min (si se supera, bloquegen l'usuari).
Aquí el limitem a 600/min per marge de seguretat.

Configuració (variables d'entorn):
  BCN_CLIENT_ID   el teu ClientID (obligatori)
  BCN_API_BASE    opcional, per canviar la URL base
  BCN_OUT_DIR     carpeta on desar fitxers descarregats (per defecte ./descarregues)
"""
import io
import os
import time
from collections import deque
from pathlib import Path

import httpx
import pandas as pd
from mcp.server.fastmcp import FastMCP

BASE = os.environ.get(
    "BCN_API_BASE",
    "https://portaldades.ajuntament.barcelona.cat/services/backend/rest",
).rstrip("/")
CLIENT_ID = os.environ.get("BCN_CLIENT_ID", "")
OUT_DIR = Path(os.environ.get("BCN_OUT_DIR", "descarregues"))
MAX_PREVIEW_ROWS = 200
MAX_CALLS_PER_MIN = 600  # molt per sota del límit oficial (900)

mcp = FastMCP("bcn-dades")
_calls: deque = deque()


def _throttle() -> None:
    """Limitador senzill de crides per minut."""
    now = time.monotonic()
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if len(_calls) >= MAX_CALLS_PER_MIN:
        time.sleep(60 - (now - _calls[0]))
    _calls.append(time.monotonic())


def _get(endpoint: str, params: dict) -> httpx.Response | str:
    """GET autenticat. Retorna Response o un missatge d'error (str)."""
    if not CLIENT_ID:
        return "Error: falta la variable d'entorn BCN_CLIENT_ID."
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
        return f"Error de xarxa: {e}"
    if r.status_code != 200:
        # Segons la doc, els errors venen com a JSON amb el detall.
        return f"Error HTTP {r.status_code}: {r.text[:500]}"
    return r


def _csv_summary(content: bytes, max_rows: int, saved: str | None = None) -> str:
    df = pd.read_csv(io.StringIO(content.decode("utf-8-sig")))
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


def _save(content: bytes, name: str) -> str:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / name
    path.write_bytes(content)
    return str(path.resolve())


@mcp.tool()
def bcn_config() -> dict:
    """Mostra la configuració activa (sense revelar el ClientID)."""
    return {"base_url": BASE, "client_id_set": bool(CLIENT_ID), "out_dir": str(OUT_DIR)}


@mcp.tool()
def bcn_statistic_table(id: str, max_rows: int = 50, save: bool = False) -> str:
    """
    Descarrega una TAULA ESTADÍSTICA del portal en CSV i en mostra un resum.

    id: identificador de la taula (a la pàgina de l'indicador, menú de 3 punts
        al costat de la taula -> "Data API"; p. ex. "u0lcu3w4jw").
    max_rows: files a mostrar (màx. 200).
    save: si és true, desa el CSV complet a la carpeta de descàrregues.
    """
    r = _get("statistic/export", {"id": id, "fileformat": "CSV"})
    if isinstance(r, str):
        return r
    saved = _save(r.content, f"statistic_{id}.csv") if save else None
    return _csv_summary(r.content, min(max_rows, MAX_PREVIEW_ROWS), saved)


@mcp.tool()
def bcn_statistic_excel(id: str) -> str:
    """Descarrega una taula estadística en format Excel i la desa al disc."""
    r = _get("statistic/export", {"id": id, "fileformat": "EXCEL"})
    if isinstance(r, str):
        return r
    return f"Fitxer desat a: {_save(r.content, f'statistic_{id}.xlsx')}"


@mcp.tool()
def bcn_microdata_resource(
    id: str, idResource: str, language: str = "ca", max_rows: int = 50, save: bool = True
) -> str:
    """
    Descarrega el CSV d'un recurs de MICRODADES i en mostra un resum.
    Els fitxers de microdades poden ser molt grans: per defecte es desa al disc
    i només es mostra una mostra.

    id: identificador de l'indicador de microdades.
    idResource: identificador del recurs (a "Data API", dins la URL).
    language: ca | es | en.
    """
    if language not in ("ca", "es", "en"):
        return "Error: language ha de ser ca, es o en."
    r = _get("microdata/export", {"id": id, "idResource": idResource, "language": language})
    if isinstance(r, str):
        return r
    saved = _save(r.content, f"microdata_{id}_{idResource}.csv") if save else None
    return _csv_summary(r.content, min(max_rows, MAX_PREVIEW_ROWS), saved)


if __name__ == "__main__":
    mcp.run()  # transport stdio
