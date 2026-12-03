"""Camada de persistência e sincronização do LeadMiner CRM com o Supabase (PostgREST).

Usa apenas a biblioteca padrão do Python (urllib.request) para funcionar tanto
no servidor local (garimpo.py) quanto nas Vercel Functions (api/index.py).
"""
import csv
import io
import json
import os
import queue
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))

PIPELINE = ["novo", "contatado", "negociando", "fechado", "descartado"]
TERMS_VERSION = "1"
SUPPORT = {
    "nome": "Willian Claf",
    "chave": "c6a0d335-775a-4a2e-bb7a-2dfbf3f2cb67",
    "copia": "00020126580014br.gov.bcb.pix0136c6a0d335-775a-4a2e-bb7a-2dfbf3f2cb675204000053039865802BR5912WILLIAN CLAF6014SANTA CATARINA62070503***6304C34D",
    "every": 50,
}
PROFILE_DEFAULTS = {
    "me_name": "", "me_art": "o", "me_agency": "", "me_city": "", "me_region": "",
    "me_link": "", "me_whatsapp": "", "me_instagram": "", "me_site": "", "me_logo": "",
    "me_services": "", "me_method": "", "me_method_desc": "", "diag_base": "",
    "diag_publish": "", "msg_mode": "diagnostico",
}
WA_DEFAULTS = {
    "typing": True, "provider": "gowa", "gowa_port": 3010, "gowa_user": "garimpo",
    "gowa_pass": "", "gowa_secret": "", "evo_url": "", "evo_key": "", "evo_instance": "",
    "auto": False, "diag_auto": True, "daily": 30, "min_gap": 120, "max_gap": 300,
    "start": "09:00", "end": "18:00", "days": [0, 1, 2, 3, 4, 5],
}
SECRET_CFG_KEYS = ("gowa_pass", "gowa_secret", "evo_key", "diag_salt")


def load_dotenv(path=None):
    """Carrega variáveis de .env / .env.local sem sobrescrever o ambiente já definido."""
    paths = [path] if path else [os.path.join(ROOT, ".env"), os.path.join(ROOT, ".env.local")]
    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except OSError:
            pass


def _creds():
    load_dotenv()
    url = (os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL") or "").strip().rstrip("/")
    key = (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_SECRET_KEY")
        or os.environ.get("SUPABASE_KEY")
        or ""
    ).strip()
    return url, key


def is_configured():
    url, key = _creds()
    return bool(url and key)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_msg(t):
    t = re.sub(r"\s*[—–]\s*", ", ", t or "")
    t = re.sub(r"\s+·\s+", ", ", t)
    t = re.sub(r"\s-\s", ", ", t)
    t = re.sub(r",\s*,", ",", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def fold(s):
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def city_of(d):
    a = d.get("complete_address")
    if isinstance(a, dict) and a.get("city"):
        return a["city"]
    m = re.search(r",\s*([^,]+?)\s*-\s*[A-Z]{2}\b", d.get("address") or "")
    return m.group(1).strip() if m else ""


OVERPASS_MIRRORS = (
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
SKIP_BAIRRO = re.compile(r"^(condom|cooperativa|loteamento|residencial|conjunto habitacional)", re.I)


def fetch_cities(query_str):
    """Busca municípios brasileiros no Nominatim (OpenStreetMap), sem duplicados."""
    q_txt = (query_str or "").strip()
    if len(q_txt) < 2:
        return []
    for extra in ({"featureType": "city"}, {}):
        params = {
            "format": "json", "countrycodes": "br", "addressdetails": "1",
            "limit": "10", "q": q_txt, **extra,
        }
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "LeadMinerCRM/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            items = json.loads(r.read() or b"[]")
        out, seen = [], set()
        for it in items:
            addr = it.get("address") or {}
            city = addr.get("city") or addr.get("town") or addr.get("municipality") or (it.get("display_name") or "").split(",")[0]
            st = addr.get("state") or ""
            lbl = ", ".join(x for x in (city, st, "BR") if x)
            if not lbl or lbl in seen:
                continue
            seen.add(lbl)
            out.append({"label": lbl, "lat": str(it.get("lat") or ""), "lon": str(it.get("lon") or ""), "country": "BR"})
            if len(out) >= 7:
                break
        if out:
            return out
    return []


def fetch_bairros(city, lat, lon, wait=25.0):
    """Busca bairros da cidade no Overpass API (OpenStreetMap) com cache opcional no Supabase."""
    if not lat or not lon:
        raise ValueError("latitude e longitude obrigatórias")
    lat_f, lon_f = float(lat), float(lon)
    cache_key = "bairros:" + (re.sub(r"[^a-z0-9]+", "-", fold(city or f"{lat_f},{lon_f}")).strip("-")[:80] or "city")
    if is_configured():
        try:
            cached = rest("GET", "garimpo_settings", params={"id": f"eq.{cache_key}", "select": "value"})
            if cached and isinstance(cached[0].get("value"), list) and cached[0]["value"]:
                return cached[0]["value"]
        except Exception:
            pass
    query = (
        f'[out:json][timeout:20];is_in({lat_f},{lon_f})->.x;'
        'area.x["admin_level"="8"]["boundary"="administrative"]->.a;'
        'node["place"~"^(suburb|neighbourhood|quarter)$"](area.a);out;'
    )
    box = queue.Queue()

    def go(url):
        try:
            body = urllib.parse.urlencode({"data": query}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": "LeadMinerCRM/1.0",
                },
            )
            with urllib.request.urlopen(req, timeout=max(3.0, wait - 1.0)) as r:
                raw = r.read()
                if not raw or not raw.lstrip().startswith(b"{"):
                    box.put((url, None))
                    return
                els = json.loads(raw).get("elements")
            box.put((url, els if isinstance(els, list) else None))
        except Exception:
            box.put((url, None))

    for u in OVERPASS_MIRRORS:
        threading.Thread(target=go, args=(u,), daemon=True).start()

    deadline = time.time() + wait
    els = None
    for _ in OVERPASS_MIRRORS:
        rem = deadline - time.time()
        if rem <= 0:
            break
        try:
            _, cand = box.get(timeout=max(0.2, rem))
        except queue.Empty:
            break
        if cand is not None:
            els = cand
            break

    if els is None:
        raise RuntimeError("OpenStreetMap não respondeu a tempo")

    city0 = fold((city or "").split(",")[0])
    rank = {"suburb": 0, "quarter": 1, "neighbourhood": 2}
    best = {}
    for el in els:
        t = el.get("tags") or {}
        name = (t.get("name") or "").strip()
        if not name or SKIP_BAIRRO.match(name) or fold(name) == city0:
            continue
        c = el if "lat" in el else (el.get("center") or {})
        if "lat" not in c or "lon" not in c:
            continue
        kind = t.get("place") or t.get("admin_level")
        k = fold(name)
        if k not in best or rank.get(kind, 9) < best[k][0]:
            best[k] = (rank.get(kind, 9), {"name": name, "lat": round(float(c["lat"]), 6), "lon": round(float(c["lon"]), 6), "kind": kind})
    out = [v[1] for v in best.values()]
    main = [b for b in out if b["kind"] == "suburb"]
    result = sorted(main if len(main) >= 5 else out, key=lambda b: fold(b["name"]))
    if result and is_configured():
        try:
            upsert("garimpo_settings", [{"id": cache_key, "value": result, "updated_at": now()}], on_conflict="id")
        except Exception:
            pass
    return result


def rest(method, table_or_path, params=None, body=None, prefer=None, timeout=25, extra_headers=None):
    url, key = _creds()
    if not url or not key:
        raise RuntimeError("SUPABASE_URL e SUPABASE_SERVICE_ROLE_KEY não configurados")
    qs = ""
    if params:
        qs = "?" + urllib.parse.urlencode(params, doseq=True)
    full = f"{url}/rest/v1/{table_or_path.lstrip('/')}{qs}"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    if extra_headers:
        headers.update(extra_headers)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(full, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else []
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"Supabase HTTP {e.code}: {msg}") from e


def select_all(table, params=None, page_size=1000):
    rows, offset = [], 0
    while True:
        hdrs = {"Range-Unit": "items", "Range": f"{offset}-{offset + page_size - 1}"}
        batch = rest("GET", table, params=params, extra_headers=hdrs)
        if not isinstance(batch, list):
            break
        rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return rows


def upsert(table, rows, on_conflict=None, chunk_size=40):
    if not rows:
        return []
    params = {"on_conflict": on_conflict} if on_conflict else None
    prefer = "resolution=merge-duplicates,return=minimal"
    for i in range(0, len(rows), chunk_size):
        rest("POST", table, params=params, body=rows[i:i + chunk_size], prefer=prefer)
    return True


def _json_load(s, default):
    if isinstance(s, (dict, list)):
        return s
    try:
        return json.loads(s or "") if s else default
    except (ValueError, TypeError):
        return default


def _ack_of(row, provider):
    if not row:
        return None
    if row.get("read_at"):
        st = "lida"
    elif row.get("delivered_at"):
        st = "entregue"
    elif provider == "gowa" and row.get("sent_at"):
        ts = _iso_ts(row["sent_at"])
        st = "sem_entrega" if (ts and (time.time() - ts) > 900) else "enviada"
    else:
        st = "enviada"
    return {"state": st, "sent": row.get("sent_at"), "delivered": row.get("delivered_at"), "read": row.get("read_at")}


def _diag_url(slug, cfg=None):
    if not slug:
        return ""
    base = ((cfg or {}).get("diag_base") or "").rstrip("/")
    return f"{base}/{slug}/" if base else f"/diagnostico/{slug}/"


def get_settings():
    rows = rest("GET", "garimpo_settings", params={"id": "eq.default", "select": "value"})
    raw = (rows[0].get("value") if rows else None) or {}
    return dict(WA_DEFAULTS, **raw)


def save_settings(cfg):
    clean = {k: v for k, v in cfg.items() if k not in ("gowa_pass", "gowa_secret", "diag_salt")}
    upsert("garimpo_settings", [{"id": "default", "value": clean, "updated_at": now()}], on_conflict="id")
    return dict(WA_DEFAULTS, **clean)


def lead_out(r, hunts=None, hist=None, ack=None, cfg=None, provider="gowa"):
    client = bool(r.get("client"))
    return {
        "key": r["key"],
        "hunt_id": r.get("hunt_id"),
        "hunts": hunts if hunts is not None else ([r["hunt_id"]] if r.get("hunt_id") is not None else []),
        "data": _json_load(r.get("data"), {}),
        "intel": _json_load(r.get("intel"), {}),
        "pipeline": r.get("pipeline") or "novo",
        "notes": r.get("notes") or "",
        "ai": r.get("ai") or "",
        "first_seen": r.get("first_seen"),
        "updated": r.get("updated"),
        "client": client,
        "history": hist if (client and hist is not None) else [],
        "wa": {"link": r.get("wa_link"), "out": r.get("wa_out"), "in": r.get("wa_in"), "text": r.get("wa_in_text")},
        "ack": ack,
        "diag": {
            "url": _diag_url(r.get("diag_slug"), cfg),
            "ai": bool(r.get("diag_ai")),
            "pdf": bool(r.get("diag_pdf")),
            "sent": r.get("diag_sent"),
            "state": r.get("diag_state") or "",
        },
    }


def hunt_out(r):
    d = dict(r)
    d["keywords"] = _json_load(d.get("keywords"), [])
    d["opts"] = _json_load(d.get("opts"), {})
    return d


def get_state():
    cfg = get_settings()
    prov = cfg.get("provider", "gowa")
    hunts = [hunt_out(r) for r in select_all("garimpo_hunts", {"order": "id.desc"})]
    sweeps = select_all("garimpo_sweeps", {"order": "hunt_id.asc,idx.asc"})
    leads_raw = select_all("garimpo_leads", {"order": "first_seen.asc"})
    lh_rows = select_all("garimpo_lead_hunts", {"order": "hunt_id.asc"})
    hist_rows = select_all("garimpo_lead_history", {"order": "ts.asc"})
    msg_rows = select_all("garimpo_wa_msgs", {"order": "sent_at.asc"})

    hm = {}
    for x in lh_rows:
        hm.setdefault(x["key"], []).append(x["hunt_id"])
    hist = {}
    for x in hist_rows:
        hist.setdefault(x["key"], []).append({k: x.get(k) for k in ("ts", "score", "rating", "reviews", "site", "insta")})
    last_msg = {}
    for x in msg_rows:
        if x.get("key"):
            last_msg[x["key"]] = x

    leads = [
        lead_out(
            r,
            hm.get(r["key"], [r["hunt_id"]] if r.get("hunt_id") is not None else []),
            hist.get(r["key"], []),
            _ack_of(last_msg.get(r["key"]), prov),
            cfg=cfg,
            provider=prov,
        )
        for r in leads_raw
    ]
    return {
        "hunts": hunts,
        "leads": leads,
        "sweeps": sweeps,
        "engine": False,
        "claude": False,
        "cloud": True,
        "supabase": True,
        "pipeline": PIPELINE,
    }


def _in_window(cfg):
    n = datetime.now()
    hm = n.strftime("%H:%M")
    return n.weekday() in (cfg.get("days") or []) and (cfg.get("start") or "00:00") <= hm < (cfg.get("end") or "23:59")


def evo_req(method, path, body=None, cfg=None, timeout=20):
    cfg = cfg or get_settings()
    url = (cfg.get("evo_url") or "").rstrip("/") + path
    if not url.startswith("http"):
        return 0, {"error": "Evolution URL inválida"}
    headers = {"apikey": cfg.get("evo_key") or "", "Content-Type": "application/json"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"raw": raw[:300]}
    except Exception as e:
        return 0, {"error": str(e)[:200]}


def wa_status_check(cfg):
    prov = cfg.get("provider", "gowa")
    if prov == "evolution":
        if not (cfg.get("evo_url") and cfg.get("evo_key") and cfg.get("evo_instance")):
            return "desconfigurado", "", ""
        inst = urllib.parse.quote(cfg["evo_instance"], safe="")
        code, st = evo_req("GET", f"/instance/connectionState/{inst}", cfg=cfg, timeout=12)
        state = ""
        if isinstance(st, dict):
            state = (st.get("instance") or {}).get("state") or st.get("state") or ""
        if code in (401, 403):
            return "erro", "", "API key recusada"
        if code == 404:
            return "erro", "", f"instância '{cfg['evo_instance']}' não existe"
        if code == 0:
            return "erro", "", st.get("error") or "servidor não respondeu"
        if state == "open":
            return "conectado", "", ""
        if state == "connecting":
            return "conectando", "", ""
        return "desconectado", "", f"estado: {state or 'fechada'}"
    return "desconectado", "", "Go WhatsApp roda no LeadMiner local (python garimpo.py)"


def wa_public(check_conn=False):
    cfg = get_settings()
    prov = cfg.get("provider", "gowa")
    today = datetime.now().strftime("%Y-%m-%d")
    since = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")

    out_rows = select_all("garimpo_outreach", {"order": "id.desc"})
    sent_today = sum(1 for r in out_rows if r.get("status") == "enviado" and (r.get("sent_at") or "").startswith(today))
    queued = sum(1 for r in out_rows if r.get("status") == "fila")

    ev_rows = rest("GET", "garimpo_wa_events", params={"provider": f"eq.{prov}", "order": "id.desc", "limit": "50"})
    msg_rows = rest("GET", "garimpo_wa_msgs", params={"sent_at": f"gte.{since}"})
    ev_24 = [e for e in ev_rows if (e.get("ts") or "") >= since]
    last_ev = ev_rows[0] if ev_rows else None

    if check_conn or prov == "evolution":
        state, ver, err = wa_status_check(cfg)
    elif last_ev and last_ev.get("kind") == "conectado":
        state, ver, err = "conectado", "Go (local)", ""
    elif last_ev and last_ev.get("kind") in ("desconectado", "device.logged_out", "device.temporary_ban"):
        state, ver, err = "desconectado", "Go (local)", last_ev.get("detail") or ""
    else:
        state, ver, err = "desconectado", "Go (local)", "gateway local sincronizado via Supabase"

    connected_since = last_ev["ts"] if (state == "conectado" and last_ev and last_ev.get("kind") == "conectado") else None
    k = cfg.get("evo_key") or ""
    cfg_full = dict(cfg, **{pk: cfg.get(pk) or pv for pk, pv in PROFILE_DEFAULTS.items()})
    pub = {x: v for x, v in cfg_full.items() if x not in ("gowa_pass", "gowa_secret", "diag_salt")}
    pub["evo_key"] = (k[:4] + "•" * 8 + k[-4:]) if len(k) > 10 else ("•" * len(k))

    stats = {
        "sent_24h": len(msg_rows),
        "delivered_24h": sum(1 for m in msg_rows if m.get("delivered_at")),
        "read_24h": sum(1 for m in msg_rows if m.get("read_at")),
        "provider": prov,
        "drops_24h": sum(1 for e in ev_24 if e.get("kind") == "desconectado"),
        "msgs_in_24h": sum(1 for e in ev_24 if e.get("kind") == "msg_in"),
        "msgs_out_24h": sum(1 for e in ev_24 if e.get("kind") == "msg_out"),
        "monitoring_since": ev_rows[-1]["ts"] if ev_rows else None,
        "connected_since": connected_since,
        "events": [{"ts": e.get("ts"), "kind": e.get("kind"), "detail": e.get("detail")} for e in ev_rows[:14]],
    }
    return {
        "cfg": pub,
        "provider": prov,
        "alert": None,
        "stats": stats,
        "last_hooks": [],
        "gowa": {"installed": False, "device": "garimpo", "port": cfg.get("gowa_port", 3010)},
        "terms_ok": cfg.get("terms_version") == TERMS_VERSION,
        "terms_version": TERMS_VERSION,
        "has_key": bool(k),
        "state": state,
        "version": ver,
        "error": err,
        "sent_today": sent_today,
        "next_at": 0.0,
        "last_sync": "",
        "queued": queued,
        "in_window": _in_window(cfg),
    }


def get_wa_full(check_conn=False):
    pub = wa_public(check_conn=check_conn)
    out_rows = rest("GET", "garimpo_outreach", params={"order": "id.desc", "limit": "400"})
    keys = list({r["key"] for r in out_rows if r.get("key")})
    lmap = {}
    if keys:
        for r in select_all("garimpo_leads", {"select": "key,data,pipeline"}):
            lmap[r["key"]] = r
    queue_out = []
    for r in out_rows:
        d = dict(r)
        lr = lmap.get(r["key"])
        d["title"] = _json_load(lr.get("data"), {}).get("title", "") if lr else ""
        d["pipeline"] = lr.get("pipeline", "") if lr else ""
        queue_out.append(d)
    return dict(pub, queue=queue_out)


def patch_lead(key, b):
    rows = rest("GET", "garimpo_leads", params={"key": f"eq.{key}"})
    if not rows:
        return None
    fields = {"updated": now()}
    if "pipeline" in b and b["pipeline"] in PIPELINE:
        fields["pipeline"] = b["pipeline"]
    if "notes" in b:
        fields["notes"] = str(b["notes"])[:5000]
    if b.get("wa_link"):
        fields["wa_link"] = now()
    if b.get("wa_out"):
        fields["wa_out"] = now() if b["wa_out"] is True else str(b["wa_out"])
    if "client" in b:
        fields["client"] = 1 if b["client"] else 0
        if b["client"] and not rows[0].get("client"):
            intel = _json_load(rows[0].get("intel"), {})
            rest("POST", "garimpo_lead_history", body=[{
                "key": key, "ts": now(), "score": intel.get("score"), "rating": intel.get("rating"),
                "reviews": intel.get("reviews"), "site": intel.get("site_kind"),
                "insta": 1 if intel.get("instagram") else 0,
            }], prefer="return=minimal")
    rest("PATCH", "garimpo_leads", params={"key": f"eq.{key}"}, body=fields, prefer="return=minimal")
    updated = rest("GET", "garimpo_leads", params={"key": f"eq.{key}"})[0]
    hunts = [x["hunt_id"] for x in rest("GET", "garimpo_lead_hunts", params={"key": f"eq.{key}", "order": "hunt_id.asc"})]
    hist = rest("GET", "garimpo_lead_history", params={"key": f"eq.{key}", "order": "ts.asc"}) if updated.get("client") else []
    msgs = rest("GET", "garimpo_wa_msgs", params={"key": f"eq.{key}", "order": "sent_at.desc", "limit": "1"})
    cfg = get_settings()
    return lead_out(updated, hunts, hist, _ack_of(msgs[0] if msgs else None, cfg.get("provider", "gowa")), cfg=cfg)


def queue_add(keys, text=None):
    added, skipped = 0, 0
    existing = {r["key"] for r in select_all("garimpo_outreach", {"status": "in.(fila,enviado)", "select": "key"})}
    all_l = {r["key"]: r for r in select_all("garimpo_leads", {"select": "key,intel,client,pipeline"})}
    to_insert = []
    for k in (keys or [])[:2000]:
        lr = all_l.get(k)
        if not lr:
            continue
        i = _json_load(lr.get("intel"), {})
        if not i.get("wa") or lr.get("client") or lr.get("pipeline") != "novo" or k in existing or i.get("closed"):
            skipped += 1
            continue
        to_insert.append({
            "key": k, "phone": i["wa"], "text": clean_msg(text or i.get("pitch", "")),
            "status": "fila", "created": now(), "error": "",
        })
        existing.add(k)
        added += 1
    if to_insert:
        for idx in range(0, len(to_insert), 50):
            rest("POST", "garimpo_outreach", body=to_insert[idx:idx + 50], prefer="return=minimal")
    return {"added": added, "skipped": skipped}


def queue_clear():
    rest("PATCH", "garimpo_outreach", params={"status": "eq.fila"}, body={"status": "cancelado"}, prefer="return=minimal")


def queue_delete(qid):
    rest("PATCH", "garimpo_outreach", params={"id": f"eq.{int(qid)}", "status": "eq.fila"}, body={"status": "cancelado"}, prefer="return=minimal")


def export_csv(hunt=""):
    cfg = get_settings()
    hunt = (hunt or "").strip()
    if hunt == "all":
        hunt = ""
    if hunt and not hunt.isdigit():
        rows = []
    elif hunt:
        keys = [x["key"] for x in select_all("garimpo_lead_hunts", {"hunt_id": f"eq.{int(hunt)}", "select": "key"})]
        rows = [r for r in select_all("garimpo_leads") if r["key"] in set(keys)]
    else:
        rows = select_all("garimpo_leads")
    rows.sort(key=lambda r: _json_load(r.get("intel"), {}).get("score", 0), reverse=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["score", "temperatura", "nome", "categoria", "telefone", "whatsapp", "emails", "site", "tipo_site",
                "instagram", "facebook", "nota", "avaliacoes", "bairro", "endereco", "lacunas", "funil", "notas", "maps"])
    safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in "=@+-" and not re.fullmatch(r"[+\d\s().-]+", v) else v
    for r in rows:
        d = _json_load(r.get("data"), {})
        i = _json_load(r.get("intel"), {})
        w.writerow([safe(x) for x in [
            i.get("score", 0), i.get("temp", ""), d.get("title", ""), d.get("category", ""), d.get("phone", ""),
            ("https://wa.me/" + i["wa"]) if i.get("wa") else "", ", ".join(i.get("emails") or []), d.get("website", ""),
            i.get("site_kind", ""), i.get("instagram", ""), i.get("facebook", ""), i.get("rating", ""), i.get("reviews", ""),
            d.get("_bairro", ""), d.get("address", ""), " | ".join(i.get("gaps") or []), r.get("pipeline", ""),
            r.get("notes", ""), d.get("link", ""),
        ]])
    return ("\ufeff" + buf.getvalue()).encode("utf-8"), f'attachment; filename="leadminer-{hunt or "todos"}.csv"', cfg


def render_diag(slug):
    import diag
    s = slug.strip("/").split("/")[0]
    if not s:
        return None
    rows = rest("GET", "garimpo_leads", params={"diag_slug": f"eq.{s}", "limit": "1"})
    if not rows:
        return None
    r = rows[0]
    d = _json_load(r.get("data"), {})
    i = _json_load(r.get("intel"), {})
    cat = (d.get("category") or "").lower()
    city = fold(city_of(d))
    peers = []
    if cat and city:
        for pr in select_all("garimpo_leads", {"key": f"neq.{r['key']}", "select": "data,intel"}):
            xd = _json_load(pr.get("data"), {})
            if (xd.get("category") or "").lower() == cat and fold(city_of(xd)) == city:
                xi = _json_load(pr.get("intel"), {})
                if not xi.get("closed"):
                    peers.append({"title": xd.get("title"), "rating": xi.get("rating") or 0, "reviews": xi.get("reviews") or 0})
    pf = get_settings()
    ai = _json_load(r.get("diag_ai"), None) if r.get("diag_ai") else None
    return diag.render(d, i, peers, pf, ai=ai, logo=pf.get("me_logo", ""), city=city_of(d))


def _iso_ts(s):
    if not s:
        return 0.0
    try:
        t = re.sub(r"(\.\d{1,9})", lambda m: (m.group(1) + "000000")[:7], str(s).strip().replace("Z", "+00:00"))
        dt = datetime.fromisoformat(t)
        return dt.timestamp()
    except (ValueError, TypeError):
        return 0.0


def pull_newer_from_supabase(db_path, settings_path=None):
    """Puxa alterações mais novas feitas pela nuvem (Vercel -> Supabase) para o SQLite local."""
    if not is_configured() or not os.path.isfile(db_path):
        return {"leads": [], "settings": False}
    remote_leads = select_all(
        "garimpo_leads",
        {"select": "key,pipeline,notes,client,wa_link,wa_out,diag_slug,diag_state,diag_sent,updated"},
    )
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    updated_keys = []
    try:
        local_map = {
            r["key"]: dict(r)
            for r in conn.execute("SELECT key,pipeline,notes,client,wa_link,wa_out,diag_slug,diag_state,diag_sent,updated FROM leads")
        }
        for rl in remote_leads:
            ll = local_map.get(rl["key"])
            if not ll:
                continue
            r_ts = _iso_ts(rl.get("updated"))
            l_ts = _iso_ts(ll.get("updated"))
            if r_ts <= l_ts:
                continue
            changed = any(
                (rl.get(c) or "") != (ll.get(c) or "")
                for c in ("pipeline", "notes", "wa_link", "wa_out", "diag_slug", "diag_state", "diag_sent")
            ) or bool(rl.get("client")) != bool(ll.get("client"))
            if not changed:
                continue
            conn.execute(
                """UPDATE leads SET pipeline=?, notes=?, client=?, wa_link=?, wa_out=?,
                   diag_slug=?, diag_state=?, diag_sent=?, updated=? WHERE key=?""",
                (
                    rl.get("pipeline") or ll.get("pipeline") or "novo",
                    rl.get("notes") if rl.get("notes") is not None else (ll.get("notes") or ""),
                    1 if rl.get("client") else 0,
                    rl.get("wa_link") or ll.get("wa_link"),
                    rl.get("wa_out") or ll.get("wa_out"),
                    rl.get("diag_slug") or ll.get("diag_slug"),
                    rl.get("diag_state") or ll.get("diag_state"),
                    rl.get("diag_sent") or ll.get("diag_sent"),
                    rl.get("updated") or ll.get("updated") or now(),
                    rl["key"],
                ),
            )
            updated_keys.append(rl["key"])

        remote_hist = select_all("garimpo_lead_history", {"select": "key,ts,score,rating,reviews,site,insta"})
        local_hist = {(r["key"], r["ts"]) for r in conn.execute("SELECT key, ts FROM lead_history")}
        for rh in remote_hist:
            if rh["key"] in local_map and (rh["key"], rh["ts"]) not in local_hist:
                conn.execute(
                    "INSERT INTO lead_history(key,ts,score,rating,reviews,site,insta) VALUES(?,?,?,?,?,?,?)",
                    (rh["key"], rh["ts"], rh.get("score"), rh.get("rating"), rh.get("reviews"), rh.get("site"), rh.get("insta")),
                )
        conn.commit()
    finally:
        conn.close()

    pulled_settings = False
    if settings_path:
        try:
            rows = rest("GET", "garimpo_settings", params={"id": "eq.default", "select": "value,updated_at"})
            if rows and isinstance(rows[0].get("value"), dict):
                r_ts = _iso_ts(rows[0].get("updated_at"))
                l_ts = os.path.getmtime(settings_path) if os.path.isfile(settings_path) else 0.0
                if r_ts > l_ts + 2.0:
                    local_cfg = {}
                    if os.path.isfile(settings_path):
                        with open(settings_path, encoding="utf-8") as f:
                            local_cfg = json.load(f)
                    merged = dict(local_cfg)
                    for k, v in rows[0]["value"].items():
                        if k not in ("gowa_pass", "gowa_secret", "diag_salt"):
                            merged[k] = v
                    if merged != local_cfg:
                        os.makedirs(os.path.dirname(settings_path), exist_ok=True)
                        with open(settings_path, "w", encoding="utf-8") as f:
                            json.dump(merged, f, ensure_ascii=False, indent=1)
                        pulled_settings = True
        except Exception:
            pass

    return {"leads": updated_keys, "settings": pulled_settings}


_bairros_pushed = set()


def sync_from_sqlite(db_path, settings_path=None, push_settings=True):
    """Envia os registros locais do SQLite (e settings.json sem segredos) para o Supabase."""
    if not is_configured() or not os.path.isfile(db_path):
        return {"ok": False, "reason": "não configurado ou banco local ausente"}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        hunts = [dict(r) for r in conn.execute("SELECT * FROM hunts ORDER BY id")]
        sweeps = [dict(r) for r in conn.execute("SELECT * FROM sweeps ORDER BY id")]
        leads = [dict(r) for r in conn.execute("SELECT * FROM leads")]
        lh = [dict(r) for r in conn.execute("SELECT * FROM lead_hunts")]
        lhist = [dict(r) for r in conn.execute("SELECT key, ts, score, rating, reviews, site, insta FROM lead_history")]
        outreach = [dict(r) for r in conn.execute("SELECT * FROM outreach ORDER BY id")]
        wa_seen = [dict(r) for r in conn.execute("SELECT * FROM wa_seen")]
        wa_msgs = [dict(r) for r in conn.execute("SELECT * FROM wa_msgs")]
        wa_events = [dict(r) for r in conn.execute("SELECT * FROM wa_events ORDER BY id")]
    finally:
        conn.close()

    upsert("garimpo_hunts", hunts, on_conflict="id")
    upsert("garimpo_sweeps", sweeps, on_conflict="id")
    upsert("garimpo_leads", leads, on_conflict="key", chunk_size=15)
    upsert("garimpo_lead_hunts", lh, on_conflict="key,hunt_id")
    upsert("garimpo_outreach", outreach, on_conflict="id")
    upsert("garimpo_wa_seen", wa_seen, on_conflict="id")
    upsert("garimpo_wa_msgs", wa_msgs, on_conflict="id")
    upsert("garimpo_wa_events", wa_events, on_conflict="id")

    if lhist:
        remote_hist = select_all("garimpo_lead_history", {"select": "key,ts"})
        seen_hist = {(x["key"], x["ts"]) for x in remote_hist}
        new_hist = [x for x in lhist if (x["key"], x["ts"]) not in seen_hist]
        if new_hist:
            for i in range(0, len(new_hist), 50):
                rest("POST", "garimpo_lead_history", body=new_hist[i:i + 50], prefer="return=minimal")

    if push_settings and settings_path and os.path.isfile(settings_path):
        try:
            with open(settings_path, encoding="utf-8") as f:
                cfg = json.load(f)
            save_settings(cfg)
        except (OSError, ValueError):
            pass

    bdir = os.path.join(os.path.dirname(db_path), "bairros")
    if os.path.isdir(bdir):
        for fn in os.listdir(bdir):
            if fn.endswith(".json") and fn not in _bairros_pushed:
                try:
                    with open(os.path.join(bdir, fn), encoding="utf-8") as f:
                        val = json.load(f)
                    if isinstance(val, list) and val:
                        ck = "bairros:" + fn[:-5][:80]
                        upsert("garimpo_settings", [{"id": ck, "value": val, "updated_at": now()}], on_conflict="id")
                    _bairros_pushed.add(fn)
                except Exception:
                    pass

    return {
        "ok": True,
        "hunts": len(hunts),
        "leads": len(leads),
        "sweeps": len(sweeps),
        "lead_history": len(lhist),
        "outreach": len(outreach),
        "wa_events": len(wa_events),
    }


def sync_bidirectional(db_path, settings_path=None):
    """Sincroniza nos dois sentidos: puxa novidades da nuvem e envia alterações locais."""
    if not is_configured() or not os.path.isfile(db_path):
        return {"ok": False, "reason": "não configurado ou banco local ausente"}
    pulled = pull_newer_from_supabase(db_path, settings_path=settings_path)
    res = sync_from_sqlite(db_path, settings_path=settings_path, push_settings=not pulled["settings"])
    res["pulled_leads"] = pulled["leads"]
    res["pulled_settings"] = pulled["settings"]
    return res


if __name__ == "__main__":
    res = sync_bidirectional(os.path.join(ROOT, "data", "garimpo.db"), os.path.join(ROOT, "data", "settings.json"))
    print(json.dumps(res, ensure_ascii=False))
