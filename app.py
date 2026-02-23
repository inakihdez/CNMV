"""
CNMV Financial Data Extractor
==============================
Extrae Ingresos, EBIT y Beneficio Neto de informes XBRL de la CNMV.
Preparado para despliegue en Render.com

Variables de entorno opcionales:
    PORT → puerto del servidor (por defecto 10000 en Render)
"""

import os
import re
import io
import time
import zipfile
import logging
import requests
from xml.etree import ElementTree as ET
from flask import Flask, jsonify, render_template_string, request, Response
from flask_cors import CORS

app = Flask(__name__)
CORS(app)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

BASE_URL = "https://www.cnmv.es"
LIST_URL = f"{BASE_URL}/Portal/Consultas/IFI/ListaIFI.aspx?XBRL=S&sortDirEmi=0&sortExpEmi=Nombre"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9",
    "Referer": BASE_URL,
}

# ─────────────────────────────────────────────────────────────────
#  XBRL: elementos IFRS que buscamos (con aliases por si usan
#  versiones distintas de la taxonomía o elementos propios CNMV)
# ─────────────────────────────────────────────────────────────────
XBRL_FIELDS = {
    "revenue": {
        "label": "Ingresos",
        "tags": [
            "ifrs-full:Revenue",
            "ifrs-full:RevenueFromContractsWithCustomers",
            "ifrs-full:RevenueFromSaleOfGoods",
            "ifrs-full:GrossProfit",          # fallback
            "es-ipp:IngresosTotales",
            "es-ipp:CifraDeNegocios",
            "ipp-ci:IngresosTotales",
        ],
        "color": "#00d4aa",
    },
    "ebit": {
        "label": "EBIT",
        "tags": [
            "ifrs-full:OperatingIncomeLoss",
            "ifrs-full:ProfitLossFromOperatingActivities",
            "ifrs-full:ProfitLossBeforeIncomeTax",  # fallback
            "es-ipp:ResultadoExplotacion",
            "es-ipp:EBIT",
            "ipp-ci:ResultadoExplotacion",
        ],
        "color": "#6c63ff",
    },
    "net_profit": {
        "label": "Beneficio Neto",
        "tags": [
            "ifrs-full:ProfitLoss",
            "ifrs-full:ProfitLossAttributableToOwnersOfParent",
            "ifrs-full:NetProfitLoss",
            "es-ipp:ResultadoNeto",
            "es-ipp:BeneficioNeto",
            "ipp-ci:ResultadoNeto",
        ],
        "color": "#ff9f43",
    },
}


# ─────────────────────────────────────────────────────────────────
#  SCRAPING: lista de entidades
# ─────────────────────────────────────────────────────────────────

def get_entities():
    """Obtiene todas las entidades con informes XBRL de la CNMV."""
    resp = requests.get(LIST_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(resp.text, "lxml")

    entities = {}
    table = soup.find("table")
    if not table:
        return {}

    for row in table.find_all("tr")[1:]:
        cols = row.find_all("td")
        if len(cols) < 3:
            continue

        date_cell, name_cell, info_cell = cols[0], cols[1], cols[2]
        link = date_cell.find("a") or name_cell.find("a")
        if not link:
            continue

        href = link.get("href", "")
        nreg_match = re.search(r"nreg=(\d+)", href)
        if not nreg_match:
            continue

        nreg = nreg_match.group(1)
        name = name_cell.get_text(strip=True)
        date = date_cell.get_text(strip=True)
        info_type = info_cell.get_text(strip=True)

        if name not in entities:
            entities[name] = {"name": name, "reports": []}

        entities[name]["reports"].append({
            "nreg": nreg,
            "date": date,
            "type": info_type,
            "detail_url": f"{BASE_URL}/aldia/detalleifialdia.aspx?nreg={nreg}",
        })

    for name in entities:
        entities[name]["reports"].sort(key=lambda x: x["date"], reverse=True)

    return entities


# ─────────────────────────────────────────────────────────────────
#  SCRAPING: links de descarga XBRL para un informe
# ─────────────────────────────────────────────────────────────────

def get_xbrl_download_links(nreg: str):
    """Obtiene URLs de descarga de los ficheros XBRL para un nreg."""
    from bs4 import BeautifulSoup
    url = f"{BASE_URL}/aldia/detalleifialdia.aspx?nreg={nreg}"
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")

    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(strip=True)
        if any(ext in href.lower() for ext in [".zip", ".xbrl", ".xml"]):
            full = href if href.startswith("http") else BASE_URL + href
            links.append({"url": full, "filename": href.split("/")[-1].split("?")[0], "label": text})

    return links


# ─────────────────────────────────────────────────────────────────
#  XBRL PARSING: extraer los 3 campos financieros
# ─────────────────────────────────────────────────────────────────

def extract_financial_data(xbrl_content: bytes, filename: str = "") -> dict:
    """
    Parsea un fichero XBRL y extrae Revenue, EBIT y ProfitLoss.
    Compatible con XBRL clásico e iXBRL (XHTML con tags ix:nonFraction).
    """
    results = {k: None for k in XBRL_FIELDS}
    raw_tags_found = {}

    try:
        text = xbrl_content.decode("utf-8", errors="replace")

        # Eliminar namespaces para simplificar el parsing
        # Convertir algo como <ifrs-full:ProfitLoss ...>123</ifrs-full:ProfitLoss>
        # a un formato fácil de buscar con regex

        # Estrategia 1: regex directo en el texto XML
        for field, config in XBRL_FIELDS.items():
            for tag in config["tags"]:
                # Normalizar: ifrs-full:ProfitLoss → buscar como elemento XML con cualquier prefix
                local = tag.split(":")[-1]  # ProfitLoss

                # Patrón para XBRL clásico: <prefix:LocalName ...>valor</prefix:LocalName>
                pattern = rf'<[^>]*?:{re.escape(local)}[^>]*?contextRef="[^"]*"[^>]*?>\s*([-\d.,]+)\s*</[^>]*?:{re.escape(local)}>'
                matches = re.findall(pattern, text, re.IGNORECASE)

                # Patrón alternativo sin prefijo
                if not matches:
                    pattern2 = rf'<{re.escape(local)}[^>]*?contextRef="[^"]*"[^>]*?>\s*([-\d.,]+)\s*</{re.escape(local)}>'
                    matches = re.findall(pattern2, text, re.IGNORECASE)

                # iXBRL: <ix:nonFraction name="ifrs-full:ProfitLoss" ...>valor</ix:nonFraction>
                if not matches:
                    pattern3 = rf'name="[^"]*:{re.escape(local)}"[^>]*?>\s*([-\d.,\s]+?)\s*</[^>]*:nonFraction>'
                    matches = re.findall(pattern3, text, re.IGNORECASE)

                if matches:
                    # Tomar el valor del contexto consolidado más relevante
                    # (normalmente el más grande o el primero sin "Member")
                    vals = []
                    for m in matches:
                        clean = m.replace(" ", "").replace(",", "")
                        try:
                            vals.append(float(clean))
                        except ValueError:
                            pass

                    if vals:
                        # Tomar el valor de mayor magnitud absoluta (suele ser el consolidado)
                        best = max(vals, key=abs)
                        results[field] = best
                        raw_tags_found[field] = tag
                        break  # Ya encontramos este campo, pasar al siguiente

        # Estrategia 2: XML ElementTree para mayor precisión
        if any(v is None for v in results.values()):
            try:
                root = ET.fromstring(xbrl_content)
                ns_map = {}

                # Recopilar todos los namespaces del documento
                for elem in root.iter():
                    if "}" in elem.tag:
                        ns_uri = elem.tag.split("}")[0].lstrip("{")
                        local_name = elem.tag.split("}")[1]
                        ns_map[local_name] = ns_uri

                for field, config in XBRL_FIELDS.items():
                    if results[field] is not None:
                        continue
                    for tag in config["tags"]:
                        local = tag.split(":")[-1]
                        if local in ns_map:
                            full_tag = f"{{{ns_map[local]}}}{local}"
                            candidates = []
                            for elem in root.iter(full_tag):
                                if elem.text:
                                    try:
                                        candidates.append(float(elem.text.strip()))
                                    except ValueError:
                                        pass
                            if candidates:
                                results[field] = max(candidates, key=abs)
                                raw_tags_found[field] = tag
                                break
            except ET.ParseError:
                pass  # Puede ser iXBRL, el regex ya lo manejó

    except Exception as e:
        log.warning(f"Error parseando XBRL {filename}: {e}")

    # Formatear resultados
    formatted = {}
    for field, config in XBRL_FIELDS.items():
        val = results[field]
        formatted[field] = {
            "label": config["label"],
            "value": val,
            "value_formatted": format_currency(val) if val is not None else "N/D",
            "color": config["color"],
            "tag_found": raw_tags_found.get(field, "—"),
        }

    return formatted


def format_currency(value: float) -> str:
    """Formatea un número como moneda (miles de €)."""
    if value is None:
        return "N/D"
    abs_val = abs(value)
    sign = "-" if value < 0 else ""
    if abs_val >= 1_000_000_000:
        return f"{sign}{abs_val/1_000_000_000:.2f} B€"
    elif abs_val >= 1_000_000:
        return f"{sign}{abs_val/1_000_000:.2f} M€"
    elif abs_val >= 1_000:
        return f"{sign}{abs_val/1_000:.1f} K€"
    else:
        return f"{sign}{abs_val:,.0f} €"


def process_xbrl_zip(zip_content: bytes) -> dict:
    """Extrae y parsea archivos XBRL de dentro de un ZIP."""
    results = {}
    try:
        with zipfile.ZipFile(io.BytesIO(zip_content)) as zf:
            xbrl_files = [f for f in zf.namelist()
                          if any(f.lower().endswith(ext) for ext in [".xbrl", ".xml", ".xhtml", ".htm"])]

            for fname in xbrl_files:
                content = zf.read(fname)
                data = extract_financial_data(content, fname)
                # Guardar el resultado más completo
                filled = sum(1 for v in data.values() if v["value"] is not None)
                current_filled = sum(1 for v in results.values() if isinstance(v, dict) and v.get("value") is not None)
                if filled > current_filled:
                    results = data
                    results["_source_file"] = fname
    except zipfile.BadZipFile:
        # El contenido podría ser directamente XBRL
        results = extract_financial_data(zip_content)
    return results


# ─────────────────────────────────────────────────────────────────
#  API ROUTES
# ─────────────────────────────────────────────────────────────────

@app.route("/api/entities")
def api_entities():
    try:
        entities = get_entities()
        result = sorted([
            {
                "name": name,
                "report_count": len(data["reports"]),
                "latest_date": data["reports"][0]["date"] if data["reports"] else "",
                "reports": data["reports"],
            }
            for name, data in entities.items()
        ], key=lambda x: x["name"])
        return jsonify({"entities": result, "total": len(result)})
    except Exception as e:
        log.error(f"Error /api/entities: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/financials/<nreg>")
def api_financials(nreg):
    """Descarga el XBRL de un informe y extrae los 3 datos financieros."""
    try:
        # 1. Obtener links de descarga
        links = get_xbrl_download_links(nreg)
        if not links:
            return jsonify({"error": "No se encontraron archivos XBRL para este informe", "nreg": nreg}), 404

        # 2. Descargar el primer archivo XBRL/ZIP disponible
        for link in links:
            try:
                resp = requests.get(link["url"], headers=HEADERS, timeout=60)
                resp.raise_for_status()

                content = resp.content
                filename = link["filename"].lower()

                if filename.endswith(".zip"):
                    financial_data = process_xbrl_zip(content)
                else:
                    financial_data = extract_financial_data(content, filename)

                if any(v.get("value") is not None for v in financial_data.values() if isinstance(v, dict)):
                    return jsonify({
                        "nreg": nreg,
                        "source_url": link["url"],
                        "source_file": financial_data.pop("_source_file", link["filename"]),
                        "data": financial_data,
                    })
            except Exception as e:
                log.warning(f"Error descargando {link['url']}: {e}")
                continue

        return jsonify({
            "nreg": nreg,
            "warning": "No se pudieron extraer datos financieros. El informe puede estar en formato no soportado.",
            "available_links": links,
            "data": {k: {"label": v["label"], "value": None, "value_formatted": "N/D", "color": v["color"], "tag_found": "—"}
                     for k, v in XBRL_FIELDS.items()},
        })

    except Exception as e:
        log.error(f"Error /api/financials/{nreg}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/financials-all/<path:entity_name>")
def api_financials_all(entity_name):
    """Extrae datos financieros de todos los informes de una entidad."""
    try:
        entities = get_entities()
        matched = None
        for name, data in entities.items():
            if entity_name.lower() == name.lower() or entity_name in name:
                matched = data
                break

        if not matched:
            return jsonify({"error": f"Entidad no encontrada: {entity_name}"}), 404

        all_results = []
        for report in matched["reports"]:
            nreg = report["nreg"]
            try:
                links = get_xbrl_download_links(nreg)
                found = False
                for link in links:
                    try:
                        resp = requests.get(link["url"], headers=HEADERS, timeout=60)
                        resp.raise_for_status()
                        content = resp.content
                        fname = link["filename"].lower()
                        financial_data = process_xbrl_zip(content) if fname.endswith(".zip") else extract_financial_data(content, fname)
                        financial_data.pop("_source_file", None)

                        all_results.append({
                            "nreg": nreg,
                            "date": report["date"],
                            "type": report["type"],
                            "data": financial_data,
                        })
                        found = True
                        break
                    except Exception:
                        continue

                if not found:
                    all_results.append({
                        "nreg": nreg,
                        "date": report["date"],
                        "type": report["type"],
                        "data": None,
                        "error": "No se pudo extraer",
                    })
                time.sleep(0.5)
            except Exception as e:
                all_results.append({"nreg": nreg, "error": str(e)})

        return jsonify({"entity": matched["name"], "reports": all_results})
    except Exception as e:
        log.error(f"Error /api/financials-all: {e}")
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────────────────────────
#  FRONTEND
# ─────────────────────────────────────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>CNMV · Datos Financieros XBRL</title>
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@400;600;700;800&family=DM+Mono:wght@300;400;500&display=swap" rel="stylesheet">
<style>
:root {
  --bg: #08080f;
  --surface: #101018;
  --surface2: #181824;
  --border: #22222e;
  --border2: #2a2a3a;
  --accent: #6c63ff;
  --green: #00d4aa;
  --orange: #ff9f43;
  --red: #ff6b6b;
  --text: #e4e4f0;
  --muted: #5a5a7a;
  --font: 'Syne', sans-serif;
  --mono: 'DM Mono', monospace;
}
*{margin:0;padding:0;box-sizing:border-box}
html,body{height:100%;overflow:hidden}
body{background:var(--bg);color:var(--text);font-family:var(--mono);display:flex;flex-direction:column}

/* BG grid */
body::before{
  content:'';position:fixed;inset:0;pointer-events:none;z-index:0;
  background-image:linear-gradient(rgba(108,99,255,.04) 1px,transparent 1px),
    linear-gradient(90deg,rgba(108,99,255,.04) 1px,transparent 1px);
  background-size:48px 48px;
}

/* Header */
header{
  position:relative;z-index:10;
  display:flex;align-items:center;justify-content:space-between;
  padding:18px 32px;border-bottom:1px solid var(--border);
  flex-shrink:0;
}
.logo{display:flex;align-items:center;gap:14px}
.logo-mark{
  width:38px;height:38px;border-radius:9px;
  background:linear-gradient(135deg,var(--accent),var(--green));
  display:grid;place-items:center;
  font-family:var(--font);font-weight:800;font-size:13px;color:#fff;letter-spacing:-.5px;
}
.logo h1{font-family:var(--font);font-size:17px;font-weight:700;letter-spacing:-.3px}
.logo-sub{font-size:10px;color:var(--muted);letter-spacing:2px;text-transform:uppercase;margin-top:2px}
.live{display:flex;align-items:center;gap:7px;font-size:11px;color:var(--muted);letter-spacing:1px}
.dot{width:7px;height:7px;background:var(--green);border-radius:50%;animation:blink 2s infinite}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.3}}

/* Layout */
.layout{display:grid;grid-template-columns:340px 1fr;flex:1;overflow:hidden;position:relative;z-index:10}

/* Sidebar */
.sidebar{border-right:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden}
.sidebar-top{padding:18px 20px 14px;border-bottom:1px solid var(--border);flex-shrink:0}
.sidebar-label{font-size:10px;letter-spacing:3px;text-transform:uppercase;color:var(--muted);margin-bottom:10px}
.search{position:relative}
.search input{
  width:100%;background:var(--surface2);border:1px solid var(--border2);border-radius:8px;
  padding:9px 12px 9px 34px;color:var(--text);font-family:var(--mono);font-size:12px;outline:none;
  transition:border-color .2s;
}
.search input:focus{border-color:var(--accent)}
.search input::placeholder{color:var(--muted)}
.search-ic{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:13px;pointer-events:none}
.count{font-size:11px;color:var(--muted);margin-top:8px}
.count b{color:var(--green)}

.entity-list{flex:1;overflow-y:auto;scrollbar-width:thin;scrollbar-color:var(--border) transparent}
.entity-list::-webkit-scrollbar{width:3px}
.entity-list::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}

.entity-item{
  display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:11px 20px;cursor:pointer;border-left:3px solid transparent;
  transition:all .15s;
}
.entity-item:hover{background:var(--surface2);border-left-color:var(--accent)}
.entity-item.active{background:rgba(108,99,255,.12);border-left-color:var(--accent)}
.entity-n{font-size:11.5px;line-height:1.4;flex:1}
.badge{
  background:var(--surface);border:1px solid var(--border2);border-radius:20px;
  padding:2px 8px;font-size:10px;color:var(--muted);white-space:nowrap;flex-shrink:0;
}
.entity-item.active .badge{background:rgba(108,99,255,.2);border-color:var(--accent);color:var(--accent)}

.sidebar-loader{padding:28px 20px;text-align:center}
.spin{width:28px;height:28px;border:2px solid var(--border2);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite;margin:0 auto 12px}
@keyframes spin{to{transform:rotate(360deg)}}
.spin-txt{font-size:11px;color:var(--muted);letter-spacing:1px}

/* Content */
.content{display:flex;flex-direction:column;overflow:hidden}

.empty{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;color:var(--muted);text-align:center;padding:48px}
.empty-ic{font-size:44px;opacity:.25}
.empty h2{font-family:var(--font);font-size:19px;font-weight:700;color:var(--text);opacity:.35}
.empty p{font-size:12px;max-width:280px;line-height:1.7;letter-spacing:.5px}

/* Entity detail */
.det-header{padding:22px 36px 18px;border-bottom:1px solid var(--border);flex-shrink:0}
.det-meta{font-size:10px;letter-spacing:2.5px;text-transform:uppercase;color:var(--muted);margin-bottom:6px}
.det-title{font-family:var(--font);font-size:20px;font-weight:800;letter-spacing:-.5px;margin-bottom:16px;line-height:1.2}

.det-actions{display:flex;gap:10px;flex-wrap:wrap}
.btn{
  display:inline-flex;align-items:center;gap:7px;
  padding:9px 18px;border-radius:7px;font-family:var(--mono);font-size:12px;
  cursor:pointer;border:none;transition:all .2s;text-decoration:none;
}
.btn-primary{background:linear-gradient(135deg,var(--accent),#8b85ff);color:#fff}
.btn-primary:hover{transform:translateY(-1px);box-shadow:0 6px 20px rgba(108,99,255,.4)}
.btn-primary:disabled{opacity:.45;cursor:not-allowed;transform:none;box-shadow:none}
.btn-ghost{background:var(--surface2);color:var(--text);border:1px solid var(--border2)}
.btn-ghost:hover{border-color:var(--accent);color:var(--accent)}

/* Reports scroll area */
.reports-area{flex:1;overflow-y:auto;padding:24px 36px;scrollbar-width:thin;scrollbar-color:var(--border) transparent}
.reports-area::-webkit-scrollbar{width:3px}
.reports-area::-webkit-scrollbar-thumb{background:var(--border2);border-radius:2px}

/* Report card */
.report-card{
  background:var(--surface);border:1px solid var(--border);border-radius:12px;
  margin-bottom:16px;overflow:hidden;transition:border-color .2s,box-shadow .2s;
}
.report-card:hover{border-color:var(--border2);box-shadow:0 4px 24px rgba(0,0,0,.3)}

.rc-header{
  display:flex;align-items:center;justify-content:space-between;
  padding:14px 20px;border-bottom:1px solid var(--border);gap:12px;flex-wrap:wrap;
}
.rc-date{font-size:10px;letter-spacing:2px;text-transform:uppercase;color:var(--green)}
.rc-type{font-family:var(--font);font-size:13px;font-weight:600;flex:1}
.rc-nreg{font-size:10px;color:var(--muted)}
.rc-btn{padding:7px 14px;font-size:11px;border-radius:6px}

/* Financial data grid */
.fin-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:1px;background:var(--border)}
.fin-cell{background:var(--surface);padding:16px 20px;position:relative;overflow:hidden}
.fin-cell::before{
  content:'';position:absolute;top:0;left:0;right:0;height:2px;
  background:var(--cell-color,var(--accent));
}
.fin-label{font-size:10px;letter-spacing:2px;text-transform:uppercase;color:var(--muted);margin-bottom:8px}
.fin-value{font-family:var(--font);font-size:20px;font-weight:700;color:var(--cell-color,var(--text));line-height:1}
.fin-sub{font-size:10px;color:var(--muted);margin-top:5px}
.fin-nd{color:var(--muted);font-size:16px}

/* Loading state inside card */
.fin-loading{
  display:flex;align-items:center;justify-content:center;gap:12px;
  padding:24px;font-size:11px;color:var(--muted);letter-spacing:1px;
}
.fin-loading .spin{width:18px;height:18px;margin:0}

/* Toast */
.toast{
  position:fixed;bottom:20px;right:20px;z-index:200;
  background:var(--surface);border:1px solid var(--border2);border-radius:10px;
  padding:12px 18px;font-size:12px;display:flex;align-items:center;gap:9px;
  transform:translateY(60px);opacity:0;transition:all .3s cubic-bezier(.34,1.56,.64,1);
  max-width:340px;
}
.toast.show{transform:translateY(0);opacity:1}
.toast.ok{border-color:var(--green)}
.toast.err{border-color:var(--red)}

/* Fade in */
@keyframes fi{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.fi{animation:fi .25s ease forwards}
</style>
</head>
<body>
<header>
  <div class="logo">
    <div class="logo-mark">€</div>
    <div>
      <h1>CNMV · Datos Financieros</h1>
      <div class="logo-sub">Ingresos · EBIT · Beneficio Neto · XBRL</div>
    </div>
  </div>
  <div class="live"><div class="dot"></div>FUENTE: CNMV IPPS</div>
</header>

<div class="layout">
  <!-- Sidebar -->
  <aside class="sidebar">
    <div class="sidebar-top">
      <div class="sidebar-label">Entidades cotizadas</div>
      <div class="search">
        <span class="search-ic">⌕</span>
        <input type="text" id="searchInput" placeholder="Buscar empresa..." oninput="filterEntities(this.value)">
      </div>
      <div class="count" id="countLabel">Cargando...</div>
    </div>
    <div class="entity-list" id="entityList">
      <div class="sidebar-loader">
        <div class="spin"></div>
        <div class="spin-txt">CARGANDO ENTIDADES</div>
      </div>
    </div>
  </aside>

  <!-- Content -->
  <section class="content" id="content">
    <div class="empty">
      <div class="empty-ic">◈</div>
      <h2>Selecciona una entidad</h2>
      <p>Elige una empresa para ver sus datos financieros (Ingresos, EBIT y Beneficio Neto) extraídos de los informes XBRL enviados a la CNMV.</p>
    </div>
  </section>
</div>

<!-- Toast -->
<div class="toast" id="toast">
  <span id="toastIcon">✓</span>
  <span id="toastMsg"></span>
</div>

<script>
let entities = [];
let activeEntity = null;

// ── Helpers
function fmt(n){
  if(n===null||n===undefined)return'N/D';
  const a=Math.abs(n),s=n<0?'-':'';
  if(a>=1e9)return`${s}${(a/1e9).toFixed(2)} B€`;
  if(a>=1e6)return`${s}${(a/1e6).toFixed(2)} M€`;
  if(a>=1e3)return`${s}${(a/1e3).toFixed(1)} K€`;
  return`${s}${a.toLocaleString('es-ES')} €`;
}

function toast(msg, type='ok'){
  const el=document.getElementById('toast');
  el.className=`toast ${type}`;
  document.getElementById('toastIcon').textContent=type==='ok'?'✓':'⚠';
  document.getElementById('toastMsg').textContent=msg;
  el.classList.add('show');
  setTimeout(()=>el.classList.remove('show'),4000);
}

// ── Load entities
async function loadEntities(){
  try{
    const r=await fetch('/api/entities');
    const d=await r.json();
    if(d.error)throw new Error(d.error);
    entities=d.entities;
    renderList(entities);
    document.getElementById('countLabel').innerHTML=`<b>${d.total}</b> entidades con informes XBRL`;
  }catch(e){
    document.getElementById('entityList').innerHTML=`<div class="sidebar-loader"><div style="color:var(--red);font-size:11px">Error: ${e.message}</div></div>`;
    document.getElementById('countLabel').textContent='Error al cargar';
  }
}

function renderList(list){
  if(!list.length){
    document.getElementById('entityList').innerHTML='<div class="sidebar-loader"><div class="spin-txt">Sin resultados</div></div>';
    return;
  }
  document.getElementById('entityList').innerHTML=list.map(e=>`
    <div class="entity-item ${activeEntity?.name===e.name?'active':''}" onclick='selectEntity(${JSON.stringify(e).replace(/'/g,"&#39;")})'>
      <div class="entity-n">${e.name}</div>
      <div class="badge">${e.report_count}</div>
    </div>`).join('');
}

function filterEntities(q){
  const f=q?entities.filter(e=>e.name.toLowerCase().includes(q.toLowerCase())):entities;
  renderList(f);
  document.getElementById('countLabel').innerHTML=
    q?`<b>${f.length}</b> de ${entities.length} entidades`:`<b>${entities.length}</b> entidades con informes XBRL`;
}

// ── Select entity
function selectEntity(entity){
  activeEntity=entity;
  document.querySelectorAll('.entity-item').forEach(el=>{
    el.classList.toggle('active',el.querySelector('.entity-n')?.textContent===entity.name);
  });

  const content=document.getElementById('content');
  content.innerHTML=`
    <div class="det-header fi">
      <div class="det-meta">Entidad seleccionada</div>
      <div class="det-title">${entity.name}</div>
      <div class="det-actions">
        <button class="btn btn-primary" onclick="loadAllReports('${entity.name.replace(/'/g,"\\'")}')">
          ↓ Extraer todos los datos
        </button>
        <a class="btn btn-ghost" href="https://www.cnmv.es/Portal/Consultas/IFI/ListaIFI.aspx?XBRL=S" target="_blank">
          ↗ Ver en CNMV
        </a>
      </div>
    </div>
    <div class="reports-area" id="reportsArea">
      ${entity.reports.map(r=>`
        <div class="report-card fi" id="card-${r.nreg}">
          <div class="rc-header">
            <div>
              <div class="rc-date">◈ ${r.date}</div>
              <div class="rc-type">${r.type}</div>
              <div class="rc-nreg">NREG: ${r.nreg}</div>
            </div>
            <button class="btn btn-primary rc-btn" onclick="loadFinancials('${r.nreg}', this)">
              ↓ Extraer datos
            </button>
          </div>
          <div id="fin-${r.nreg}">
            <div style="height:1px;background:var(--border)"></div>
          </div>
        </div>`).join('')}
    </div>`;
}

// ── Load financials for one report
async function loadFinancials(nreg, btn){
  const orig=btn.innerHTML;
  btn.disabled=true;
  btn.innerHTML='◌ Extrayendo...';

  const container=document.getElementById(`fin-${nreg}`);
  container.innerHTML=`<div class="fin-loading"><div class="spin"></div>Descargando y parseando XBRL...</div>`;

  try{
    const r=await fetch(`/api/financials/${nreg}`);
    const d=await r.json();
    if(d.error)throw new Error(d.error);

    const data=d.data;
    const fields=['revenue','ebit','net_profit'];
    const labels={'revenue':'Ingresos','ebit':'EBIT','net_profit':'Beneficio Neto'};
    const colors={'revenue':'var(--green)','ebit':'var(--accent)','net_profit':'var(--orange)'};

    container.innerHTML=`
      <div class="fin-grid">
        ${fields.map(f=>{
          const v=data[f];
          const hasVal=v&&v.value!==null;
          return`<div class="fin-cell" style="--cell-color:${colors[f]}">
            <div class="fin-label">${v?.label||labels[f]}</div>
            <div class="fin-value ${hasVal?'':'fin-nd'}">${v?.value_formatted||'N/D'}</div>
            ${hasVal?`<div class="fin-sub">${v.tag_found}</div>`:'<div class="fin-sub">No disponible en este informe</div>'}
          </div>`;
        }).join('')}
      </div>`;

    const anyFound=fields.some(f=>data[f]&&data[f].value!==null);
    if(anyFound) toast('Datos extraídos correctamente','ok');
    else toast('XBRL sin datos financieros estándar detectados','err');

  }catch(e){
    container.innerHTML=`<div class="fin-loading" style="color:var(--red)">⚠ ${e.message}</div>`;
    toast(`Error: ${e.message}`,'err');
  }finally{
    btn.disabled=false;
    btn.innerHTML=orig;
  }
}

// ── Load all reports at once
async function loadAllReports(entityName){
  if(!activeEntity)return;
  const reports=activeEntity.reports;
  for(const r of reports){
    const btn=document.querySelector(`#card-${r.nreg} .rc-btn`);
    if(btn&&!btn.disabled){
      await loadFinancials(r.nreg, btn);
      await new Promise(res=>setTimeout(res,400));
    }
  }
  toast(`Extracción completada — ${reports.length} informes procesados`,'ok');
}

// ── Init
loadEntities();
</script>
</body>
</html>"""

@app.route("/")
def index():
    return HTML


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
