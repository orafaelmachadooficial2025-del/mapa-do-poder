"""Mapa do Poder — Portal de Notícias em Python com Agentes de IA (Google Trends + Google Notícias + AdSense)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import unicodedata
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import DictLoader, Environment, select_autoescape

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("mapa_do_poder")

# ================= CONFIGURAÇÕES =================
SITE_NAME = os.getenv("SITE_NAME", "Mapa do Poder")
SITE_TAGLINE = os.getenv("SITE_TAGLINE", "Economia, Política, Geopolítica, Clima e Entretenimento em tempo real")
SITE_URL = os.getenv("SITE_URL", "https://mapa-do-poder.onrender.com").rstrip("/")
CONTACT_EMAIL = os.getenv("CONTACT_EMAIL", "orafaelmachadooficial2025@gmail.com")
DB_PATH = os.getenv("DB_PATH", "data/portal.db")

ADSENSE_CLIENT_ID = os.getenv("ADSENSE_CLIENT_ID", "").strip()
ADSENSE_SLOT_TOP = os.getenv("ADSENSE_SLOT_TOP", "").strip()
ADSENSE_SLOT_ARTICLE = os.getenv("ADSENSE_SLOT_IN_ARTICLE", "").strip()
ADSENSE_SLOT_SIDEBAR = os.getenv("ADSENSE_SLOT_SIDEBAR", "").strip()

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").lower()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

AUTO_PUBLISH = os.getenv("AUTO_PUBLISH", "true").lower() == "true"
ENABLE_WORKER = os.getenv("ENABLE_BACKGROUND_WORKER", "true").lower() == "true"
WORKER_INTERVAL_MIN = int(os.getenv("WORKER_INTERVAL_MINUTES", "60"))
MAX_ARTICLES_PER_RUN = int(os.getenv("MAX_ARTICLES_PER_RUN", "5"))
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")

CATEGORIES = [
    {"slug": "economia", "name": "Economia", "color": "#059669", "q": "economia Brasil dólar Selic inflação mercado"},
    {"slug": "politica", "name": "Política", "color": "#1D4ED8", "q": "política Brasil Congresso governo Brasília STF"},
    {"slug": "geopolitica", "name": "Geopolítica", "color": "#7C3AED", "q": "geopolítica internacional EUA China Europa conflitos"},
    {"slug": "clima", "name": "Clima", "color": "#0284C7", "q": "clima previsão do tempo chuva frente fria alerta Brasil"},
    {"slug": "entretenimento", "name": "Entretenimento", "color": "#EA580C", "q": "entretenimento cinema streaming música TV famosos Brasil"},
    {"slug": "em-alta", "name": "Em Alta", "color": "#C4170C", "q": "últimas notícias Brasil hoje"},
]
CAT_MAP = {c["slug"]: c for c in CATEGORIES}
KEYWORDS = {
    "economia": ["dólar", "dolar", "selic", "inflação", "bolsa", "ibovespa", "banco central", "pib", "juros", "pix", "mercado", "salário", "bitcoin"],
    "politica": ["congresso", "senado", "câmara", "stf", "presidente", "governo", "ministro", "eleição", "brasília", "pec", "fiscal"],
    "geopolitica": ["eua", "estados unidos", "china", "rússia", "ucrânia", "europa", "onu", "otan", "israel", "irã", "geopolítica", "tarifas"],
    "clima": ["chuva", "temporal", "frente fria", "calor", "temperatura", "inmet", "previsão do tempo", "ciclone", "seca", "clima"],
    "entretenimento": ["série", "filme", "cinema", "novela", "streaming", "netflix", "show", "música", "bbb", "famosos", "oscar"],
}
ADSENSE_BLOCK = [r"\bsuic[ií]dio\b", r"\bpornografia\b", r"\baposta ilegal\b", r"\bcassino clandestino\b", r"\bconte[úu]do adulto\b"]


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str) -> str:
    n = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[-\s]+", "-", re.sub(r"[^a-zA-Z0-9\s-]", "", n).strip().lower())
    return s[:90].strip("-") or "noticia"


def url_hash(url: str) -> str:
    return hashlib.sha256(url.strip().lower().encode()).hexdigest()[:24]


def fmt_br(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%d/%m/%Y %Hh%M")
    except Exception:
        return iso


# ================= BANCO SQLITE =================
def get_conn() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                summary TEXT NOT NULL,
                content_html TEXT NOT NULL,
                key_points_json TEXT DEFAULT '[]',
                category_slug TEXT NOT NULL,
                tags_csv TEXT DEFAULT '',
                source_name TEXT DEFAULT '',
                source_url TEXT DEFAULT '',
                source_hash TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                status TEXT DEFAULT 'published',
                views INTEGER DEFAULT 0,
                published_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ran_at TEXT NOT NULL,
                found INTEGER DEFAULT 0,
                created INTEGER DEFAULT 0,
                details TEXT DEFAULT ''
            );
            """
        )


def enrich_row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if not r:
        return None
    d = dict(r)
    cat = CAT_MAP.get(d["category_slug"], CATEGORIES[-1])
    d["category_name"], d["category_color"] = cat["name"], cat["color"]
    d["key_points"] = json.loads(d.get("key_points_json") or "[]")
    d["tags"] = [t.strip() for t in (d.get("tags_csv") or "").split(",") if t.strip()]
    return d


def list_articles(status: str | None = "published", cat: str | None = None, limit: int = 20, order: str = "published_at DESC") -> list[dict[str, Any]]:
    clauses, params = [], []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if cat:
        clauses.append("category_slug = ?")
        params.append(cat)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    ord_sql = "views DESC, published_at DESC" if order == "views DESC" else "published_at DESC, id DESC"
    with get_conn() as c:
        rows = c.execute(f"SELECT * FROM articles {where} ORDER BY {ord_sql} LIMIT ?", (*params, limit)).fetchall()
    return [enrich_row(r) for r in rows if r]


# ================= AGENTES DE IA =================
def fetch_rss(url: str) -> str | None:
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; MapaDoPoderBot/1.0)"}, timeout=12)
        r.raise_for_status()
        return r.text
    except Exception as e:
        log.warning("RSS erro %s: %s", url, e)
        return None


def scout_topics() -> list[dict[str, Any]]:
    topics: list[dict[str, Any]] = []
    # 1) Google Trends Brasil RSS
    xml = fetch_rss("https://trends.google.com/trending/rss?geo=BR")
    if xml:
        try:
            root = ET.fromstring(xml)
            ns = {"ht": "https://trends.google.com/trending/rss"}
            for item in root.findall("./channel/item")[:12]:
                q_title = (item.findtext("title") or "").strip()
                ni = item.find("ht:news_item", ns)
                title = (ni.findtext("ht:news_item_title", "", ns) if ni is not None else "") or q_title
                url = (ni.findtext("ht:news_item_url", "", ns) if ni is not None else "") or (item.findtext("link") or "")
                src = (ni.findtext("ht:news_item_source", "", ns) if ni is not None else "") or "Google Trends Brasil"
                snip = BeautifulSoup((ni.findtext("ht:news_item_snippet", "", ns) if ni is not None else "") or "", "html.parser").get_text(" ", strip=True)
                img = (item.findtext("ht:picture", "", ns) or "").strip()
                if title and url:
                    topics.append({"title": title, "url": url, "source": src, "snippet": snip, "image": img, "hint": "em-alta", "score": 95})
        except Exception as e:
            log.warning("Parse Trends erro: %s", e)

    # 2) Google Notícias Brasil RSS por editoria
    for cat in CATEGORIES:
        if cat["slug"] == "em-alta":
            continue
        xml = fetch_rss(f"https://news.google.com/rss/search?q={quote_plus(cat['q'])}&hl=pt-BR&gl=BR&ceid=BR:pt-419")
        if not xml:
            continue
        try:
            root = ET.fromstring(xml)
            for item in root.findall("./channel/item")[:5]:
                raw_t = (item.findtext("title") or "").strip()
                url = (item.findtext("link") or "").strip()
                src = (item.findtext("source") or "Google Notícias").strip()
                title = raw_t.rsplit(" - ", 1)[0].strip() if " - " in raw_t else raw_t
                snip = BeautifulSoup(item.findtext("description") or "", "html.parser").get_text(" ", strip=True)
                if title and url:
                    topics.append({"title": title, "url": url, "source": src, "snippet": snip, "image": "", "hint": cat["slug"], "score": 70})
        except Exception as e:
            log.warning("Parse News erro (%s): %s", cat["slug"], e)
    return topics


def classify(title: str, snippet: str, hint: str) -> str:
    txt = f"{title} {snippet}".lower()
    best, hits = hint, 0
    for slug, kws in KEYWORDS.items():
        h = sum(1 for k in kws if k in txt)
        if h > hits:
            best, hits = slug, h
    return best


def write_article_ai(topic: dict[str, Any], cat_slug: str) -> dict[str, Any]:
    cat_name = CAT_MAP[cat_slug]["name"]
    sys_p = (
        f"Você é editor-chefe do portal brasileiro {SITE_NAME}. Redija uma matéria jornalística ORIGINAL em português "
        "do Brasil (320-480 palavras), sem inventar aspas ou números não informados, com HTML limpo (<p>, <h2>, <ul>, <li>, <strong>). "
        'Responda APENAS JSON válido com chaves: "title", "subtitle", "summary", "key_points" (3 itens), "content_html", "tags" (4 itens).'
    )
    usr_p = f"Editoria: {cat_name}\nPauta: {topic['title']}\nContexto ({topic['source']}): {topic['snippet']}"
    draft = None
    try:
        if GEMINI_API_KEY and LLM_PROVIDER != "openai":
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}",
                json={
                    "system_instruction": {"parts": [{"text": sys_p}]},
                    "contents": [{"role": "user", "parts": [{"text": usr_p}]}],
                    "generationConfig": {"temperature": 0.45, "responseMimeType": "application/json"},
                },
                timeout=40,
            )
            r.raise_for_status()
            txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            draft = json.loads(re.search(r"\{.*\}", txt, re.DOTALL).group(0))
        elif OPENAI_API_KEY:
            r = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
                json={"model": OPENAI_MODEL, "response_format": {"type": "json_object"}, "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}]},
                timeout=40,
            )
            r.raise_for_status()
            draft = json.loads(r.json()["choices"][0]["message"]["content"])
    except Exception as e:
        log.warning("LLM fallback local: %s", e)

    if not draft:
        snip = topic["snippet"] or f"O assunto entrou entre os temas mais buscados em {cat_name} no Brasil."
        draft = {
            "title": topic["title"][:95],
            "subtitle": snip[:155],
            "summary": snip[:150],
            "key_points": [f"Tema em destaque em {cat_name} monitorado via {topic['source']}.", snip[:120], f"Cobertura contínua pela redação do {SITE_NAME}."],
            "content_html": (
                f"<p><strong>{topic['title']}</strong> passou a concentrar forte volume de buscas e repercussão na editoria de {cat_name}. "
                f"Segundo monitoramento a partir de {topic['source']}, o assunto movimenta o debate público nesta atualização.</p>"
                f"<p>{snip}</p>"
                f"<h2>Por que o tema está em alta</h2>"
                f"<p>Eventos recentes em {cat_name.lower()} costumam repercutir rapidamente nas redes e nos mecanismos de busca, atraindo atenção de leitores e especialistas que acompanham os desdobramentos em tempo real.</p>"
                f"<h2>O que acompanhar nas próximas horas</h2>"
                f"<ul><li><strong>Novos dados oficiais:</strong> confirmações e comunicados sobre o caso.</li>"
                f"<li><strong>Impacto no Brasil:</strong> reflexos diretos para o público e o mercado.</li></ul>"
                f"<p>A redação do {SITE_NAME} segue monitorando as atualizações sobre {cat_name.lower()} de hora em hora.</p>"
            ),
            "tags": [cat_name, "Brasil", "Em Alta", "Notícias"],
        }
    return draft


def run_pipeline(max_items: int | None = None) -> dict[str, int]:
    init_db()
    limit = max_items or MAX_ARTICLES_PER_RUN
    topics = sorted(scout_topics(), key=lambda x: x["score"], reverse=True)
    created = 0
    with get_conn() as c:
        for t in topics:
            if created >= limit:
                break
            h = url_hash(t["url"])
            base_slug = slugify(t["title"])
            if c.execute("SELECT 1 FROM articles WHERE source_hash = ? OR slug = ?", (h, base_slug)).fetchone():
                continue
            cat_slug = classify(t["title"], t["snippet"], t["hint"])
            art = write_article_ai(t, cat_slug)
            # Sanitiza HTML e checa filtro AdSense
            soup = BeautifulSoup(art["content_html"], "html.parser")
            for tag in soup.find_all(["script", "iframe", "style"]):
                tag.decompose()
            clean_html = str(soup)
            full_txt = f"{art['title']} {soup.get_text(' ')}".lower()
            safe = not any(re.search(p, full_txt) for p in ADSENSE_BLOCK)
            status = "published" if (AUTO_PUBLISH and safe) else "draft"
            slug = base_slug
            i = 2
            while c.execute("SELECT 1 FROM articles WHERE slug = ?", (slug,)).fetchone():
                slug, i = f"{base_slug}-{i}", i + 1
            c.execute(
                """INSERT INTO articles (slug, title, subtitle, summary, content_html, key_points_json,
                   category_slug, tags_csv, source_name, source_url, source_hash, image_url, status, published_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    slug, art["title"], art.get("subtitle", ""), art.get("summary", ""), clean_html,
                    json.dumps(art.get("key_points", []), ensure_ascii=False), cat_slug,
                    ", ".join(art.get("tags", [])), t["source"], t["url"], h, t.get("image", ""), status, utcnow(),
                ),
            )
            created += 1
        c.execute("INSERT INTO agent_runs (ran_at, found, created, details) VALUES (?, ?, ?, ?)", (utcnow(), len(topics), created, "Execução concluída"))
    return {"found": len(topics), "created": created}


# ================= TEMPLATES HTML =================
CSS = """
:root{--red:#c4170c;--dark:#111827;--bg:#f4f5f7;--border:#e5e7eb}
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:#1f2937;line-height:1.6}
a{color:inherit;text-decoration:none}a:hover{color:var(--red)}img{max-width:100%;display:block}
.wrap{max-width:1200px;margin:0 auto;padding:0 16px}
.top{background:var(--dark);color:#e5e7eb;font-size:.8rem;padding:6px 0}.top .wrap{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px}
header{background:var(--red);color:#fff;position:sticky;top:0;z-index:20;box-shadow:0 2px 10px rgba(0,0,0,.15)}
.hdr{display:flex;justify-content:space-between;align-items:center;padding:14px 0;gap:12px;flex-wrap:wrap}
.logo{font-size:1.5rem;font-weight:900;color:#fff;display:flex;align-items:center;gap:8px}.logo:hover{color:#fff}
.badge{background:#fff;color:var(--red);font-size:.7rem;padding:2px 6px;border-radius:4px;font-weight:800}
.search{display:flex;background:rgba(255,255,255,.18);border-radius:99px;padding:4px 12px}
.search input{background:0;border:0;color:#fff;outline:0}.search input::placeholder{color:#f3f4f6}.search button{background:0;border:0;color:#fff;font-weight:700;cursor:pointer}
nav{background:#fff;border-bottom:1px solid var(--border)}.nav{display:flex;gap:8px;overflow-x:auto;padding:10px 0}
.pill{padding:5px 12px;border-radius:99px;font-weight:700;font-size:.88rem;white-space:nowrap}.pill:hover{background:#f3f4f6}
.ad{margin:16px auto;min-height:90px;background:#f9fafb;border:1px dashed #d1d5db;border-radius:8px;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:8px;color:#9ca3af;font-size:.75rem}
.grid{display:grid;grid-template-columns:2fr 1fr;gap:22px;padding:20px 0 40px}
.card{background:#fff;border:1px solid var(--border);border-radius:10px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.04);margin-bottom:16px}
.pad{padding:18px}.cat{display:inline-block;color:#fff;font-size:.72rem;font-weight:800;text-transform:uppercase;padding:3px 8px;border-radius:4px;margin-bottom:8px}
.hero h1{margin:0 0 8px;font-size:1.85rem;line-height:1.2}.meta{font-size:.8rem;color:#6b7280}
.feed-item{display:flex;flex-direction:column;padding:16px;border-bottom:1px solid var(--border)}.feed-item:last-child{border:0}
.sec{border-bottom:3px solid var(--red);margin:20px 0 12px;padding-bottom:4px;display:flex;justify-content:space-between;align-items:center}
.btn{padding:8px 14px;border:0;border-radius:6px;font-weight:700;cursor:pointer;background:var(--red);color:#fff}
footer{background:var(--dark);color:#d1d5db;padding:30px 0;margin-top:30px;font-size:.88rem}
.fgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:20px}
.cookie{position:fixed;bottom:14px;left:14px;right:14px;max-width:900px;margin:0 auto;background:var(--dark);color:#fff;padding:14px 18px;border-radius:10px;display:none;justify-content:space-between;align-items:center;gap:12px;z-index:50;font-size:.85rem}
@media(max-width:860px){.grid{grid-template-columns:1fr}}
"""

BASE_HTML = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }}</title><meta name="description" content="{{ desc }}">
<style>""" + CSS + """</style>
{% if ads_id %}<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client={{ ads_id }}" crossorigin="anonymous"></script>{% endif %}
{% block head %}{% endblock %}</head><body>
<div class="top"><div class="wrap"><span>Atualização horária • Brasil e Mundo</span>
<div><a href="/sobre">Sobre</a> • <a href="/politica-editorial">Editorial</a> • <a href="/contato">Contato</a> • <a href="/admin">Painel</a></div></div></div>
<header><div class="wrap hdr"><a class="logo" href="/">{{ site_name }} <span class="badge">AO VIVO</span></a>
<form class="search" action="/buscar"><input name="q" placeholder="Buscar notícias..." value="{{ q or '' }}"><button>Ir</button></form></div></header>
<nav><div class="wrap nav"><a class="pill" href="/">Capa</a>{% for c in cats %}<a class="pill" style="color:{{ c.color }}" href="/categoria/{{ c.slug }}">{{ c.name }}</a>{% endfor %}</div></nav>
<div class="wrap"><div class="ad">{% if ads_id and ads_top %}<ins class="adsbygoogle" style="display:block;width:100%" data-ad-client="{{ ads_id }}" data-ad-slot="{{ ads_top }}" data-ad-format="auto" data-full-width-responsive="true"></ins><script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>{% else %}Espaço Publicitário AdSense (Topo){% endif %}</div></div>
<main class="wrap">{% block body %}{% endblock %}</main>
<footer><div class="wrap fgrid">
<div><strong>{{ site_name }}</strong><p>{{ tagline }}</p></div>
<div><strong>Editorias</strong><br>{% for c in cats %}<a href="/categoria/{{ c.slug }}">{{ c.name }}</a><br>{% endfor %}</div>
<div><strong>Institucional</strong><br><a href="/sobre">Sobre Nós</a><br><a href="/politica-de-privacidade">Política de Privacidade (LGPD)</a><br><a href="/termos-de-uso">Termos de Uso</a><br><a href="/politica-editorial">Política Editorial</a><br><a href="/contato">Contato</a><br><a href="/sitemap.xml">Sitemap</a> • <a href="/rss.xml">RSS</a></div>
</div></footer>
<div id="ck" class="cookie"><span>Usamos cookies essenciais e de publicidade (Google AdSense). Veja nossa <a href="/politica-de-privacidade" style="text-decoration:underline;color:#93c5fd">Política de Privacidade</a>.</span><button class="btn" onclick="localStorage.setItem('lgpd','1');document.getElementById('ck').style.display='none'">Aceitar</button></div>
<script>if(!localStorage.getItem('lgpd'))document.getElementById('ck').style.display='flex';</script></body></html>"""

HOME_HTML = """{% extends "base" %}{% block body %}
<div class="grid"><div>
{% if hero %}<article class="card hero">{% if hero.image_url %}<img src="{{ hero.image_url }}" style="width:100%;max-height:360px;object-fit:cover">{% endif %}
<div class="pad"><a class="cat" style="background:{{ hero.category_color }}" href="/categoria/{{ hero.category_slug }}">{{ hero.category_name }}</a>
<h1><a href="/noticia/{{ hero.slug }}">{{ hero.title }}</a></h1><p>{{ hero.subtitle }}</p><div class="meta">{{ hero.published_at|dt }}</div></div></article>{% endif %}
<div class="sec"><h2 style="margin:0">Últimas Notícias</h2></div>
<div class="card">{% for a in latest %}<div class="feed-item"><a class="cat" style="background:{{ a.category_color }};width:fit-content" href="/categoria/{{ a.category_slug }}">{{ a.category_name }}</a>
<h3 style="margin:0 0 6px"><a href="/noticia/{{ a.slug }}">{{ a.title }}</a></h3><p style="margin:0 0 6px;color:#4b5563">{{ a.summary }}</p><div class="meta">{{ a.published_at|dt }} • {{ a.source_name }}</div></div>{% else %}<div class="pad">Aguardando primeira coleta automática dos agentes...</div>{% endfor %}</div>
</div><aside>
<div class="card pad"><h3 style="margin-top:0">Mais Lidas</h3><ol style="padding-left:18px;margin:0">{% for m in most_read %}<li style="margin-bottom:10px"><a href="/noticia/{{ m.slug }}" style="font-weight:600">{{ m.title }}</a></li>{% endfor %}</ol></div>
<div class="ad" style="min-height:250px">{% if ads_id and ads_side %}<ins class="adsbygoogle" style="display:block;width:100%" data-ad-client="{{ ads_id }}" data-ad-slot="{{ ads_side }}" data-ad-format="auto"></ins><script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>{% else %}Espaço AdSense Lateral{% endif %}</div>
</aside></div>{% endblock %}"""

ART_HTML = """{% extends "base" %}{% block head %}
<script type="application/ld+json">{"@context":"https://schema.org","@type":"NewsArticle","headline":{{ a.title|tojson }},"datePublished":{{ a.published_at|tojson }},"publisher":{"@type":"Organization","name":{{ site_name|tojson }}}}</script>
{% endblock %}{% block body %}
<div class="grid"><article class="card pad">
<a class="cat" style="background:{{ a.category_color }}" href="/categoria/{{ a.category_slug }}">{{ a.category_name }}</a>
<h1 style="margin:4px 0 8px;font-size:2rem;line-height:1.2">{{ a.title }}</h1>
<p style="font-size:1.1rem;color:#4b5563;margin-top:0">{{ a.subtitle }}</p>
<div class="meta" style="padding:10px 0;border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;margin-bottom:16px">Redação {{ site_name }} • {{ a.published_at|dt }}</div>
{% if a.key_points %}<div style="background:#f8fafc;border-left:4px solid #c4170c;padding:12px 16px;margin-bottom:16px"><strong>Resumo rápido</strong><ul style="margin:6px 0 0;padding-left:18px">{% for p in a.key_points %}<li>{{ p }}</li>{% endfor %}</ul></div>{% endif %}
<div style="font-size:1.06rem">{{ a.content_html|safe }}</div>
<div style="margin-top:20px;padding:12px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;font-size:.85rem"><strong>Transparência Editorial:</strong> Pauta monitorada a partir de {{ a.source_name }} {% if a.source_url %}(<a href="{{ a.source_url }}" target="_blank" rel="noopener noreferrer" style="text-decoration:underline">fonte</a>){% endif %}.</div>
</article><aside><div class="card pad"><h3 style="margin-top:0">Mais Lidas</h3><ol style="padding-left:18px;margin:0">{% for m in most_read %}<li style="margin-bottom:10px"><a href="/noticia/{{ m.slug }}">{{ m.title }}</a></li>{% endfor %}</ol></div></aside></div>{% endblock %}"""

STATIC_HTML = """{% extends "base" %}{% block body %}<article class="card pad" style="max-width:820px;margin:20px auto"><h1 style="margin-top:0">{{ h1 }}</h1>{{ body|safe }}</article>{% endblock %}"""

ADMIN_HTML = """{% extends "base" %}{% block body %}<div class="card pad" style="margin:20px 0">
{% if not ok %}<h2>Painel Editorial — {{ site_name }}</h2>{% if msg %}<p style="color:#c4170c">{{ msg }}</p>{% endif %}
<form method="post" action="/admin/login"><input type="password" name="password" placeholder="Senha ADMIN_PASSWORD" required style="padding:8px;width:260px"> <button class="btn">Entrar</button></form>
{% else %}<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;align-items:center">
<h2 style="margin:0">Painel Editorial ({{ articles|length }} matérias)</h2>
<form method="post" action="/admin/run"><button class="btn">Rodar Agentes Agora (Trends + News)</button></form></div>
{% if msg %}<p style="color:#059669;font-weight:700">{{ msg }}</p>{% endif %}
<table style="width:100%;border-collapse:collapse;margin-top:14px;font-size:.9rem">
<tr><th align="left">Título</th><th align="left">Editoria</th><th align="left">Status</th><th align="left">Ações</th></tr>
{% for a in articles %}<tr style="border-top:1px solid #e5e7eb"><td style="padding:8px 4px"><a href="/noticia/{{ a.slug }}" target="_blank"><strong>{{ a.title }}</strong></a></td>
<td>{{ a.category_name }}</td><td>{{ a.status }}</td><td style="white-space:nowrap">
<form method="post" action="/admin/status/{{ a.id }}" style="display:inline"><input type="hidden" name="status" value="{{ 'draft' if a.status=='published' else 'published' }}"><button class="btn" style="background:#1f2937">{{ 'Pausar' if a.status=='published' else 'Aprovar' }}</button></form>
<form method="post" action="/admin/del/{{ a.id }}" style="display:inline"><button class="btn">Excluir</button></form></td></tr>{% endfor %}
</table>{% endif %}</div>{% endblock %}"""

jinja_env = Environment(loader=DictLoader({"base": BASE_HTML, "home": HOME_HTML, "art": ART_HTML, "static": STATIC_HTML, "admin": ADMIN_HTML}), autoescape=select_autoescape(["html"]))
jinja_env.filters["dt"] = fmt_br


def render(tpl: str, **ctx: Any) -> HTMLResponse:
    base = {"site_name": SITE_NAME, "tagline": SITE_TAGLINE, "cats": CATEGORIES, "ads_id": ADSENSE_CLIENT_ID, "ads_top": ADSENSE_SLOT_TOP, "ads_side": ADSENSE_SLOT_SIDEBAR}
    base.update(ctx)
    return HTMLResponse(jinja_env.get_template(tpl).render(**base))


async def worker_loop() -> None:
    await asyncio.sleep(5)
    # Popula automaticamente na primeira inicialização se o banco estiver vazio
    if not list_articles(status=None, limit=1):
        await asyncio.to_thread(run_pipeline, 6)
    while True:
        await asyncio.sleep(max(60, WORKER_INTERVAL_MIN * 60))
        await asyncio.to_thread(run_pipeline, MAX_ARTICLES_PER_RUN)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    task = asyncio.create_task(worker_loop()) if ENABLE_WORKER else None
    yield
    if task:
        task.cancel()


app = FastAPI(title=SITE_NAME, lifespan=lifespan)

PAGES = {
    "sobre": ("Sobre Nós", f"<p>O <strong>{SITE_NAME}</strong> cobre em tempo real Economia, Política, Geopolítica, Clima e Entretenimento no Brasil e no mundo.</p>"),
    "politica-de-privacidade": ("Política de Privacidade (LGPD)", f"<p>Em conformidade com a LGPD (Lei nº 13.709/2018), informamos que utilizamos cookies essenciais e de publicidade do Google AdSense. Contato: {CONTACT_EMAIL}.</p>"),
    "termos-de-uso": ("Termos de Uso", f"<p>O conteúdo do <strong>{SITE_NAME}</strong> tem caráter exclusivamente informativo.</p>"),
    "politica-editorial": ("Política Editorial", f"<p>Utilizamos monitoramento de tendências públicas com redação editorial original e atribuição de fontes. Correções: {CONTACT_EMAIL}.</p>"),
    "contato": ("Fale Conosco", f"<p>Redação e comercial: <a href='mailto:{CONTACT_EMAIL}'>{CONTACT_EMAIL}</a></p>"),
}


@app.get("/", response_class=HTMLResponse)
async def home():
    arts = list_articles(limit=20)
    return render("home", title=f"{SITE_NAME} — Notícias em Tempo Real", desc=SITE_TAGLINE, hero=arts[0] if arts else None, latest=arts[1:], most_read=list_articles(limit=6, order="views DESC"))


@app.get("/categoria/{slug}", response_class=HTMLResponse)
async def cat_page(slug: str):
    if slug not in CAT_MAP:
        raise HTTPException(404)
    arts = list_articles(cat=slug, limit=25)
    return render("home", title=f"{CAT_MAP[slug]['name']} | {SITE_NAME}", desc=SITE_TAGLINE, hero=arts[0] if arts else None, latest=arts[1:], most_read=list_articles(limit=6, order="views DESC"))


@app.get("/noticia/{slug}", response_class=HTMLResponse)
async def art_page(slug: str):
    with get_conn() as c:
        c.execute("UPDATE articles SET views = views + 1 WHERE slug = ?", (slug,))
        row = c.execute("SELECT * FROM articles WHERE slug = ? AND status = 'published'", (slug,)).fetchone()
    a = enrich_row(row)
    if not a:
        raise HTTPException(404)
    return render("art", title=f"{a['title']} | {SITE_NAME}", desc=a["summary"], a=a, most_read=list_articles(limit=6, order="views DESC"))


@app.get("/buscar", response_class=HTMLResponse)
async def search(q: str = Query("")):
    like = f"%{q.strip()}%"
    with get_conn() as c:
        rows = c.execute("SELECT * FROM articles WHERE status='published' AND (title LIKE ? OR summary LIKE ?) ORDER BY published_at DESC LIMIT 25", (like, like)).fetchall()
    arts = [enrich_row(r) for r in rows if r]
    return render("home", title=f"Busca: {q} | {SITE_NAME}", desc=SITE_TAGLINE, hero=None, latest=arts, most_read=list_articles(limit=6, order="views DESC"), q=q)


@app.get("/ads.txt", response_class=PlainTextResponse)
async def ads_txt():
    pub = ADSENSE_CLIENT_ID.replace("ca-", "")
    return f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n" if pub else "# Configure ADSENSE_CLIENT_ID\n"


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return f"User-agent: *\nAllow: /\nDisallow: /admin\nSitemap: {SITE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
async def sitemap():
    urls = [f"<url><loc>{SITE_URL}/</loc></url>"] + [f"<url><loc>{SITE_URL}/noticia/{a['slug']}</loc></url>" for a in list_articles(limit=300)]
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(urls) + "</urlset>", media_type="application/xml")


@app.get("/rss.xml")
async def rss():
    items = [f"<item><title><![CDATA[{a['title']}]]></title><link>{SITE_URL}/noticia/{a['slug']}</link></item>" for a in list_articles(limit=30)]
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>{SITE_NAME}</title><link>{SITE_URL}</link>{"".join(items)}</channel></rss>', media_type="application/rss+xml")


@app.get("/api/health")
async def health():
    return {"status": "ok", "site": SITE_NAME}


@app.get("/admin", response_class=HTMLResponse)
async def admin(request: Request, msg: str = ""):
    ok = request.cookies.get("adm") == ADMIN_PASSWORD
    return render("admin", title=f"Admin | {SITE_NAME}", desc="Painel", ok=ok, msg=msg, articles=list_articles(status=None, limit=40) if ok else [])


@app.post("/admin/login")
async def admin_login(password: str = Form(...)):
    if password != ADMIN_PASSWORD:
        return RedirectResponse("/admin?msg=Senha+incorreta", 303)
    resp = RedirectResponse("/admin", 303)
    resp.set_cookie("adm", ADMIN_PASSWORD, httponly=True, samesite="lax")
    return resp


@app.post("/admin/run")
async def admin_run(request: Request):
    if request.cookies.get("adm") != ADMIN_PASSWORD:
        raise HTTPException(403)
    res = await asyncio.to_thread(run_pipeline, MAX_ARTICLES_PER_RUN)
    return RedirectResponse(f"/admin?msg=Coleta+concluída:+{res['created']}+novas+matérias", 303)


@app.post("/admin/status/{aid}")
async def admin_status(request: Request, aid: int, status: str = Form(...)):
    if request.cookies.get("adm") != ADMIN_PASSWORD:
        raise HTTPException(403)
    with get_conn() as c:
        c.execute("UPDATE articles SET status = ? WHERE id = ?", (status, aid))
    return RedirectResponse("/admin?msg=Atualizado", 303)


@app.post("/admin/del/{aid}")
async def admin_del(request: Request, aid: int):
    if request.cookies.get("adm") != ADMIN_PASSWORD:
        raise HTTPException(403)
    with get_conn() as c:
        c.execute("DELETE FROM articles WHERE id = ?", (aid,))
    return RedirectResponse("/admin?msg=Excluído", 303)


@app.get("/{slug}", response_class=HTMLResponse)
async def static_p(slug: str):
    if slug not in PAGES:
        raise HTTPException(404)
    h1, body = PAGES[slug]
    return render("static", title=f"{h1} | {SITE_NAME}", desc=h1, h1=h1, body=body)
