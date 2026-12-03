"""Entrypoint Serverless da Vercel para o LeadMiner CRM conectado ao Supabase."""
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import sys
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import supabase_store as sb  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _route(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        p = (qs.pop("__path", [None])[0] or u.path or "/")
        if not p.startswith("/"):
            p = "/" + p
        return p, qs

    def _guard(self, mutating=True):
        host = (self.headers.get("Host") or "").lower()
        origin = (self.headers.get("Origin") or "").lower()
        if origin and host:
            ohost = urllib.parse.urlparse(origin).netloc.lower()
            if ohost != host:
                self._send(403, {"error": "origem não permitida"})
                return False
        if mutating and self.headers.get("X-Garimpo") != "1":
            self._send(403, {"error": "cabeçalho X-Garimpo ausente"})
            return False
        return True

    def do_GET(self):
        if not self._guard(mutating=False):
            return
        p, qs = self._route()
        try:
            if p == "/api/health":
                return self._send(200, {"ok": True, "supabase": sb.is_configured(), "cloud": True})
            if p == "/api/state":
                if not sb.is_configured():
                    return self._send(200, {
                        "hunts": [], "leads": [], "sweeps": [], "engine": False, "claude": False,
                        "cloud": True, "supabase": False, "pipeline": sb.PIPELINE,
                    })
                return self._send(200, sb.get_state())
            if p == "/api/update":
                return self._send(200, {
                    "git": False, "behind": 0, "changes": [], "local": "vercel",
                    "date": "", "dirty": False, "error": "", "busy": False, "step": "",
                })
            if p == "/api/support":
                return self._send(200, {k: sb.SUPPORT[k] for k in ("nome", "chave", "copia")})
            if p == "/api/wa":
                if not sb.is_configured():
                    return self._send(503, {"error": "Supabase não configurado na Vercel (defina SUPABASE_URL e SUPABASE_SERVICE_ROLE_KEY)."})
                return self._send(200, sb.get_wa_full())
            if p == "/api/export.csv":
                data, disp, _ = sb.export_csv(qs.get("hunt", [""])[0])
                return self._send(200, data, "text/csv; charset=utf-8", {"Content-Disposition": disp})
            if p.startswith("/diagnostico/"):
                slug = p[len("/diagnostico/"):]
                page = sb.render_diag(slug)
                if not page:
                    return self._send(404, {"error": "diagnóstico não encontrado"})
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if p == "/api/cities":
                return self._send(200, sb.fetch_cities(qs.get("q", [""])[0]))
            if p == "/api/bairros":
                g = lambda k: qs.get(k, [""])[0]
                try:
                    return self._send(200, sb.fetch_bairros(g("city"), g("lat"), g("lon")))
                except ValueError as e:
                    return self._send(422, {"error": str(e)})
                except Exception as e:
                    return self._send(502, {"error": str(e)[:300]})
            if p == "/api/gowa/qr":
                return self._send(503, {"error": "O Go WhatsApp roda localmente no seu computador (python garimpo.py). Para disparos na nuvem, use a aba Evolution (VPS)."})
            return self._send(404, {"error": "rota desconhecida"})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})

    def do_POST(self):
        if not self._guard():
            return
        p, _ = self._route()
        try:
            b = self._body()
        except ValueError:
            return self._send(400, {"error": "JSON inválido"})
        try:
            if not sb.is_configured():
                return self._send(503, {"error": "Supabase não configurado na Vercel."})
            if p in ("/api/hunts", "/api/clients/find", "/api/clients/recheck", "/api/engine/start"):
                return self._send(503, {"error": "O motor de busca do Google Maps roda localmente (python garimpo.py) e sincroniza os leads aqui no Supabase."})
            if p == "/api/gowa/pair":
                return self._send(503, {"error": "O Go WhatsApp roda localmente (python garimpo.py)."})
            if re.match(r"^/api/leads/(.+)/ai$", p):
                return self._send(503, {"error": "A análise com Claude CLI roda no LeadMiner local (python garimpo.py)."})
            m = re.match(r"^/api/leads/(.+)/diag$", p)
            if m:
                key = urllib.parse.unquote(m.group(1))
                rows = sb.rest("GET", "garimpo_leads", params={"key": f"eq.{key}", "limit": "1"})
                if not rows:
                    return self._send(404, {"error": "lead não existe"})
                r = rows[0]
                d = sb._json_load(r.get("data"), {})
                i = sb._json_load(r.get("intel"), {})
                slug = r.get("diag_slug")
                if not slug:
                    import hashlib
                    base = re.sub(r"[^a-z0-9]+", "-", sb.fold(d.get("title") or "diag")).strip("-")[:40] or "diag"
                    slug = f"{base}-{hashlib.sha256(key.encode()).hexdigest()[:7]}"
                if b.get("send"):
                    cfg = sb.get_settings()
                    if cfg.get("terms_version") != sb.TERMS_VERSION:
                        return self._send(403, {"error": "Leia e aceite o aviso importante antes de usar o WhatsApp."})
                    if cfg.get("provider") != "evolution":
                        return self._send(409, {"error": "No painel da nuvem, configure Evolution (VPS) ou envie pelo LeadMiner local."})
                    number = i.get("wa") or i.get("tel")
                    if not number:
                        return self._send(409, {"error": "lead sem número"})
                    host = self.headers.get("Host") or ""
                    base_url = (cfg.get("diag_base") or (f"https://{host}/diagnostico" if host else "")).rstrip("/")
                    url = f"{base_url}/{slug}/" if base_url else f"/diagnostico/{slug}/"
                    txt = (f"Prontinho! Aqui está o diagnóstico gratuito de {d.get('title') or 'seu negócio'}, "
                           f"com os gráficos e tudo que dá pra melhorar no Google e no ChatGPT:\n\n{url}\n\n"
                           "Abre no celular mesmo. Qualquer dúvida é só me chamar aqui.")
                    inst = urllib.parse.quote(cfg.get("evo_instance") or "", safe="")
                    code, data = sb.evo_req("POST", f"/message/sendText/{inst}", {"number": re.sub(r"\D", "", number), "text": txt}, cfg=cfg, timeout=30)
                    if code >= 400 or code == 0:
                        return self._send(502, {"error": f"Evolution {code}: {json.dumps(data, ensure_ascii=False)[:200]}"})
                    mid = (data.get("key") or {}).get("id", "") if isinstance(data, dict) else ""
                    if mid:
                        sb.upsert("garimpo_wa_msgs", [{"id": mid, "key": key, "sent_at": sb.now()}], on_conflict="id")
                    sb.rest("POST", "garimpo_outreach", body=[{
                        "key": key, "phone": number, "text": txt, "status": "enviado", "created": sb.now(), "sent_at": sb.now(), "error": "",
                    }], prefer="return=minimal")
                    pipe = "negociando" if r.get("pipeline") in ("novo", "contatado") else r.get("pipeline")
                    sb.rest("PATCH", "garimpo_leads", params={"key": f"eq.{key}"}, body={
                        "diag_slug": slug, "diag_sent": sb.now(), "diag_state": "enviado", "wa_out": sb.now(), "pipeline": pipe, "updated": sb.now(),
                    }, prefer="return=minimal")
                    lead = sb.patch_lead(key, {"wa_out": True})
                    return self._send(200, {"ok": True, "url": url, "lead": lead})
                sb.rest("PATCH", "garimpo_leads", params={"key": f"eq.{key}"}, body={"diag_slug": slug, "diag_state": "pronto", "updated": sb.now()}, prefer="return=minimal")
                lead = sb.patch_lead(key, {})
                return self._send(200, {"ok": True, "url": (lead or {}).get("diag", {}).get("url") or f"/diagnostico/{slug}/", "lead": lead})
            if p == "/api/wa/settings":
                cfg = sb.get_settings()
                for k in ("evo_url", "evo_instance", "start", "end", "me_name", "me_agency", "me_city", "me_link",
                          "me_whatsapp", "me_instagram", "me_site", "msg_mode", "me_art", "me_region", "me_services", "me_logo",
                          "me_method", "me_method_desc", "diag_base", "diag_publish"):
                    if k in b:
                        cfg[k] = str(b[k]).strip()[:200]
                if cfg.get("diag_publish") and not re.fullmatch(r"(?!-)[A-Za-z0-9._@~/:\-]+", cfg["diag_publish"]):
                    cfg["diag_publish"] = ""
                if cfg.get("diag_base") and not re.match(r"https?://[^\s]+$", cfg["diag_base"]):
                    cfg["diag_base"] = ""
                if cfg.get("me_logo") and not re.match(r"https://[^\s]+$", cfg["me_logo"]):
                    cfg["me_logo"] = ""
                if cfg.get("me_art") not in ("o", "a"):
                    cfg["me_art"] = "o"
                if b.get("evo_key") and "•" not in b["evo_key"]:
                    cfg["evo_key"] = str(b["evo_key"]).strip()
                for k, lo, hi in (("daily", 1, 300), ("min_gap", 30, 3600), ("max_gap", 30, 7200)):
                    if k in b:
                        try:
                            cfg[k] = max(lo, min(hi, int(b[k] or lo)))
                        except (ValueError, TypeError):
                            pass
                if cfg.get("max_gap", 300) < cfg.get("min_gap", 120):
                    cfg["max_gap"] = cfg["min_gap"]
                if "days" in b and isinstance(b["days"], list):
                    cfg["days"] = [int(x) for x in b["days"] if str(x).isdigit() and 0 <= int(x) <= 6]
                if b.get("provider") in ("evolution", "gowa") and b["provider"] != cfg.get("provider"):
                    cfg["provider"] = b["provider"]
                    cfg["auto"] = False
                if "diag_auto" in b:
                    cfg["diag_auto"] = bool(b["diag_auto"])
                if "auto" in b:
                    cfg["auto"] = bool(b["auto"]) and cfg.get("terms_version") == sb.TERMS_VERSION
                cfg["evo_url"] = (cfg.get("evo_url") or "").rstrip("/")
                sb.save_settings(cfg)
                return self._send(200, sb.wa_public(check_conn=True))
            if p == "/api/terms":
                if b.get("accept") is True:
                    cfg = sb.get_settings()
                    cfg["terms_version"] = sb.TERMS_VERSION
                    cfg["terms_at"] = sb.now()
                    sb.save_settings(cfg)
                cfg = sb.get_settings()
                return self._send(200, {"terms_ok": cfg.get("terms_version") == sb.TERMS_VERSION})
            if p == "/api/wa/test":
                return self._send(200, sb.wa_public(check_conn=True))
            if p == "/api/wa/queue":
                cfg = sb.get_settings()
                if cfg.get("terms_version") != sb.TERMS_VERSION:
                    return self._send(403, {"error": "Leia e aceite o aviso importante antes de usar o WhatsApp."})
                return self._send(200, sb.queue_add(b.get("keys") or [], b.get("text")))
            if p == "/api/wa/send":
                cfg = sb.get_settings()
                if cfg.get("terms_version") != sb.TERMS_VERSION:
                    return self._send(403, {"error": "Leia e aceite o aviso importante antes de usar o WhatsApp."})
                if cfg.get("provider") != "evolution":
                    return self._send(409, {"error": "No painel da nuvem, configure Evolution (VPS) ou envie pelo LeadMiner local."})
                rows = sb.rest("GET", "garimpo_leads", params={"key": f"eq.{b.get('key', '')}", "limit": "1"})
                if not rows:
                    return self._send(404, {"error": "lead não existe"})
                lr = rows[0]
                i = sb._json_load(lr.get("intel"), {})
                number = i.get("wa") or i.get("tel")
                if not number:
                    return self._send(409, {"error": "lead sem número"})
                txt = sb.clean_msg(b.get("text") or i.get("pitch") or "")
                inst = urllib.parse.quote(cfg.get("evo_instance") or "", safe="")
                code, data = sb.evo_req("POST", f"/message/sendText/{inst}", {"number": re.sub(r"\D", "", number), "text": txt}, cfg=cfg, timeout=30)
                if code >= 400 or code == 0:
                    return self._send(502, {"error": f"Evolution {code}: {json.dumps(data, ensure_ascii=False)[:200]}"})
                mid = (data.get("key") or {}).get("id", "") if isinstance(data, dict) else ""
                if mid:
                    sb.upsert("garimpo_wa_msgs", [{"id": mid, "key": lr["key"], "sent_at": sb.now()}], on_conflict="id")
                sb.rest("POST", "garimpo_outreach", body=[{
                    "key": lr["key"], "phone": number, "text": txt, "status": "enviado", "created": sb.now(), "sent_at": sb.now(), "error": "",
                }], prefer="return=minimal")
                pipe = "contatado" if lr.get("pipeline") == "novo" else lr.get("pipeline")
                out = sb.patch_lead(lr["key"], {"pipeline": pipe, "wa_out": True})
                return self._send(200, out)
            return self._send(404, {"error": "rota desconhecida"})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})

    def do_PATCH(self):
        if not self._guard():
            return
        p, _ = self._route()
        m = re.match(r"^/api/leads/(.+)$", p)
        if not m:
            return self._send(404, {})
        key = urllib.parse.unquote(m.group(1))
        try:
            b = self._body()
            out = sb.patch_lead(key, b)
            if not out:
                return self._send(404, {})
            return self._send(200, out)
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})

    def do_DELETE(self):
        if not self._guard():
            return
        p, _ = self._route()
        try:
            if p == "/api/wa/queue":
                sb.queue_clear()
                return self._send(200, {"ok": True})
            m = re.match(r"^/api/wa/queue/(\d+)$", p)
            if m:
                sb.queue_delete(int(m.group(1)))
                return self._send(200, {"ok": True})
            return self._send(404, {})
        except Exception as e:
            return self._send(500, {"error": str(e)[:300]})
