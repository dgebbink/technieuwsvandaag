#!/usr/bin/env python3
"""
Flask approval server for TechNieuwsVandaag article review.
Runs on LAN, handles Decline and New Image button clicks.
Decline deletes the Bluesky post and WordPress post.
New Image regenerates the featured image without consuming the token.
"""

import html as _html_mod
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, request, jsonify
from dotenv import load_dotenv

from approval_store import get_token, mark_used, cleanup_expired, update_bluesky_uri
from wordpress_client import delete_post, publish_post, update_featured_image
from social_poster import delete_bluesky_post, remove_from_instagram_queue
from mailer import send_reimage_email

load_dotenv()
os.makedirs("logs", exist_ok=True)

logging.basicConfig(
    filename="logs/approval_server.log",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

app = Flask(__name__)

# In-memory job store for dashboard submit requests
_jobs: dict = {}  # job_id -> {"status": "pending"/"done"/"error", "result": dict}

# Achtergrondwerk (submit, nieuw beeld, herschrijven) draait in threads met deze
# naamprefix. /busy telt ze, zodat service_watchdog.sh de server niet herstart
# terwijl er een job loopt — die zou dan stil afbreken.
_WORK_PREFIX = "work-"


@app.route("/decline/<token>")
def decline(token: str):
    """Handles Decline button click.
    Pre:  token is a URL-safe string from the email button
    Post: Bluesky post deleted (if URI present), WordPress post deleted,
          token marked used — or error page if invalid/expired
    """
    entry = get_token(token)
    if not entry or entry["action"] != "decline":
        logging.warning(f"Invalid/expired decline token: {token[:8]}…")
        return _html_response(
            "Link ongeldig of verlopen",
            "Deze Decline-link is niet meer geldig (max 4 uur na publicatie).",
            error=True,
        )

    post_id      = entry["post_id"]
    post_title   = entry["post_title"]
    bluesky_uri  = entry.get("bluesky_uri", "")
    ig_permalink = entry.get("instagram_permalink", "")

    logging.info(f"Declining post {post_id}: {post_title}")
    mark_used(token)

    bsky_msg = ""
    if bluesky_uri:
        try:
            ok = delete_bluesky_post(bluesky_uri)
            bsky_msg = (
                "Bluesky post verwijderd.<br>"
                if ok else
                "Bluesky post verwijderen mislukt (handmatig verwijderen).<br>"
            )
            logging.info(f"Bluesky delete {'OK' if ok else 'FAILED'} for {bluesky_uri}")
        except Exception as e:
            bsky_msg = f"Bluesky fout: {e}<br>"
            logging.error(f"Bluesky delete failed for {post_id}: {e}")
    else:
        bsky_msg = "Geen Bluesky post gevonden (overgeslagen).<br>"
        logging.info(f"No bluesky_uri for post {post_id} — skipping Bluesky delete")

    # Instagram: zolang de dagdigest nog niet geweest is, gewoon uit de
    # wachtrij halen — dan wordt dit artikel nooit gepost. Staat het al in
    # een gepubliceerde (carousel-)post, dan kan dat niet via de API terug;
    # dan alleen herinneren aan handmatig verwijderen.
    if remove_from_instagram_queue(post_id):
        bsky_msg += "Artikel uit de Instagram-wachtrij gehaald (nog niet gepost).<br>"
        logging.info(f"Removed post {post_id} from Instagram queue on decline")
    elif ig_permalink:
        bsky_msg += (
            f'⚠️ De <a href="{ig_permalink}" target="_blank">Instagram-post</a> '
            f"bevat mogelijk dit artikel en kan niet automatisch verwijderd worden "
            f"— verwijder die handmatig in de Instagram-app.<br>"
        )
        logging.info(f"Instagram post for {post_id} requires manual deletion: {ig_permalink}")

    try:
        delete_post(post_id)
        logging.info(f"Deleted WordPress post {post_id}")
        return _html_response(
            "Artikel verwijderd",
            f"<b>{post_title}</b> is verwijderd.<br><br>"
            f"{bsky_msg}",
        )

    except Exception as e:
        logging.error(f"WordPress delete failed for {post_id}: {e}")
        return _html_response(
            "Verwijderen mislukt",
            f"{bsky_msg}"
            f"WordPress-fout: {str(e)}<br>Verwijder handmatig via WordPress admin.",
            error=True,
        )


@app.route("/publish/<token>")
def publish(token: str):
    """Handles Publiceer button click for an editorial draft.

    Pre:  token is a URL-safe string from the editorial email
    Post: WordPress draft set to 'publish', token marked used — or error page
          if invalid/expired. Geen social posting: een editorial is een
          redactiestuk, geen nieuwsartikel, en gaat niet automatisch de
          tijdlijnen op.
    """
    entry = get_token(token)
    if not entry or entry["action"] != "publish":
        logging.warning(f"Invalid/expired publish token: {token[:8]}…")
        return _html_response(
            "Link ongeldig of verlopen",
            "Deze Publiceer-link is niet meer geldig, of de editorial is al "
            "gepubliceerd.",
            error=True,
        )

    post_id    = entry["post_id"]
    post_title = entry["post_title"]

    logging.info(f"Publishing editorial {post_id}: {post_title}")
    mark_used(token)

    try:
        post = publish_post(post_id)
        link = post.get("link", entry.get("wp_url", ""))
        logging.info(f"Published editorial {post_id} → {link}")
        return _html_response(
            "Editorial gepubliceerd",
            f"<b>{post_title}</b> staat nu live.<br><br>"
            f'<a href="{link}" target="_blank">{link}</a>',
        )

    except Exception as e:
        logging.error(f"WordPress publish failed for {post_id}: {e}")
        return _html_response(
            "Publiceren mislukt",
            f"WordPress-fout: {str(e)}<br>"
            f"Publiceer handmatig via WordPress admin (post {post_id}).",
            error=True,
        )


@app.route("/revise/<token>", methods=["GET", "POST"])
def revise(token: str):
    """Herschrijf-formulier voor een editorial-draft, en de verwerking ervan.

    GET  toont een tekstveld met de huidige editorial erboven.
    POST stuurt het commentaar naar Claude, werkt de draft bij en mailt de
         nieuwe versie met verse knoppen.

    Pre:  token is een 'revise'-token uit de editorial-mail
    Post: token wordt NIET als gebruikt gemarkeerd — herschrijven mag zo vaak
          als nodig binnen de TTL. Het herschrijven zelf draait in een
          achtergrondthread (Claude doet er ~40s over) zodat de browser niet
          in een timeout loopt.
    """
    entry = get_token(token)
    if not entry or entry["action"] != "revise":
        logging.warning(f"Invalid/expired revise token: {token[:8]}…")
        return _html_response(
            "Link ongeldig of verlopen",
            "Deze Herschrijf-link is niet meer geldig.",
            error=True,
        )

    post_id = entry["post_id"]
    meta    = entry.get("meta", {})
    titel   = meta.get("titel", entry["post_title"])
    inhoud  = meta.get("inhoud", "")
    ronde   = int(meta.get("revisie_ronde", 0))

    if request.method == "GET":
        return _revise_form(token, titel, inhoud, ronde)

    commentaar = (request.form.get("commentaar") or "").strip()
    if not commentaar:
        return _revise_form(
            token, titel, inhoud, ronde,
            foutmelding="Geef commentaar op — zonder input valt er niets te herschrijven.",
        )

    logging.info(f"Revise request for editorial {post_id} (ronde {ronde + 1})")

    def _do_revise():
        try:
            # Lazy import: editorial.py configureert logging bij import en zou
            # de logging-config van deze server overschrijven.
            from editorial import revise_editorial
            from approval_store import create_editorial_tokens
            from config import EDITORIAL_TOKEN_TTL_HOURS
            from mailer import send_editorial_email
            from wordpress_client import update_editorial_draft

            nieuw = revise_editorial(titel, inhoud, commentaar)
            if not nieuw:
                logging.error(f"Revise failed for editorial {post_id}: geen bruikbaar antwoord")
                return

            nieuwe_titel  = nieuw["titel"].strip()
            nieuwe_inhoud = nieuw["inhoud"].strip()
            tags = ", ".join(nieuw.get("onderwerp_tags", []) or [])

            if not update_editorial_draft(post_id, nieuwe_titel, nieuwe_inhoud, tags):
                logging.error(f"Revise: WordPress update failed for {post_id}")
                return

            nieuwe_ronde = ronde + 1
            publish_token, decline_token, revise_token = create_editorial_tokens(
                post_id, nieuwe_titel, entry.get("wp_url", ""),
                ttl_hours=EDITORIAL_TOKEN_TTL_HOURS,
                meta={
                    "titel": nieuwe_titel,
                    "inhoud": nieuwe_inhoud,
                    "revisie_ronde": nieuwe_ronde,
                },
            )
            send_editorial_email(
                titel=nieuwe_titel,
                inhoud=nieuwe_inhoud,
                standpunt=str(nieuw.get("standpunt_samenvatting", "")).strip(),
                preview_url=entry.get("wp_url", ""),
                publish_token=publish_token,
                decline_token=decline_token,
                revise_token=revise_token,
                revisie_ronde=nieuwe_ronde,
            )
            logging.info(f"Editorial {post_id} herschreven (ronde {nieuwe_ronde}), mail verstuurd")

        except Exception as e:
            logging.error(f"Revise failed for {post_id}: {e}")

    threading.Thread(target=_do_revise, daemon=True, name=f"{_WORK_PREFIX}revise").start()

    return _html_response(
        "Editorial wordt herschreven",
        "Je commentaar is verwerkt en de editorial wordt opnieuw geschreven.<br><br>"
        "Je krijgt binnen een paar minuten een mail met de nieuwe versie en "
        "verse knoppen. De draft in WordPress wordt bijgewerkt — er komt geen "
        "tweede concept bij.",
    )


def _revise_form(
    token: str, titel: str, inhoud: str, ronde: int, foutmelding: str = "",
) -> str:
    """Bouwt het herschrijf-formulier (huidige tekst + commentaarveld)."""
    esc = _html_mod.escape
    alineas = "\n".join(
        f'<p style="margin:0 0 12px;line-height:1.6">{esc(p.strip())}</p>'
        for p in inhoud.split("\n\n") if p.strip()
    )
    fout = (
        f'<p style="margin:0 0 16px;padding:10px 14px;background:#f8d7da;'
        f'color:#842029;border-radius:4px;font-size:14px">{esc(foutmelding)}</p>'
        if foutmelding else ""
    )
    ronde_label = f" · ronde {ronde}" if ronde else ""

    return f"""<!doctype html>
<html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Editorial herschrijven</title></head>
<body style="margin:0;padding:24px;background:#f4f4f4;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif">
  <div style="max-width:680px;margin:0 auto;background:#fff;padding:32px;border-radius:6px">
    <p style="margin:0 0 4px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;
              color:#dc3545;font-weight:700">Editorial · concept{ronde_label}</p>
    <h1 style="margin:0 0 20px;font-size:23px;line-height:1.25;color:#111">{esc(titel)}</h1>

    <div style="padding:18px 20px;background:#fafafa;border:1px solid #eee;border-radius:4px;
                margin:0 0 28px;font-size:15px;color:#333">{alineas}</div>

    {fout}

    <form method="post" style="margin:0">
      <label for="commentaar" style="display:block;margin:0 0 8px;font-size:15px;
             font-weight:700;color:#111">Wat moet er anders?</label>
      <p style="margin:0 0 10px;font-size:13px;color:#666">
        Bijvoorbeeld: "te voorzichtig, scherper op de rol van de toezichthouder",
        "tweede alinea klopt feitelijk niet" of "maak de opening korter".
      </p>
      <textarea id="commentaar" name="commentaar" rows="6" autofocus
        style="width:100%;box-sizing:border-box;padding:12px;font-size:15px;
               font-family:inherit;border:1px solid #ccc;border-radius:4px;
               resize:vertical"></textarea>
      <div style="margin:20px 0 0;text-align:center">
        <button type="submit"
          style="background:#1a73e8;color:#fff;padding:12px 28px;border:0;
                 border-radius:4px;font-size:15px;font-weight:700;cursor:pointer">
          Herschrijf
        </button>
      </div>
    </form>

    <p style="margin:24px 0 0;font-size:12px;color:#999;text-align:center">
      Je krijgt de nieuwe versie per mail. Herschrijven mag zo vaak als nodig.
    </p>
  </div>
</body></html>"""


@app.route("/new-image/<token>")
def new_image(token: str):
    """Handles New Image button click.
    Pre:  token is a URL-safe string from the email button
    Post: new image generated via the configured provider and set as featured image;
          token is NOT marked used so it can be clicked multiple times within 4 hours
    """
    entry = get_token(token)
    if not entry or entry["action"] != "new_image":
        logging.warning(f"Invalid/expired new_image token: {token[:8]}…")
        return _html_response(
            "Link ongeldig of verlopen",
            "Deze Nieuwe-afbeelding-link is niet meer geldig (max 4 uur na publicatie).",
            error=True,
        )

    post_id      = entry["post_id"]
    post_title   = entry["post_title"]
    meta         = entry.get("meta", {})
    article_text = meta.get("article_text", post_title)

    logging.info(f"New image request for post {post_id}: {post_title}")
    # Token intentionally NOT marked used — stays clickable until expiry

    def _do_new_image():
        try:
            from image_generator import generate_image_for_article
            dest = str(_TMP_DIR / f"tnv_reimage_{post_id}.jpg")
            new_image_path = generate_image_for_article(
                title=post_title,
                article_text=article_text,
                dest_path=dest,
                dry_run=False,
            )

            if not new_image_path:
                logging.error(f"Image generation failed for post {post_id}")
                return

            new_image_url = update_featured_image(
                post_id, new_image_path, alt_text=post_title
            )
            logging.info(f"New image set for post {post_id}: {new_image_url}")

        except Exception as e:
            logging.error(f"New image failed for {post_id}: {e}")

    threading.Thread(target=_do_new_image, daemon=True, name=f"{_WORK_PREFIX}new-image").start()

    return _html_response(
        "Nieuwe afbeelding wordt gegenereerd",
        f"Een nieuwe afbeelding wordt op de achtergrond aangemaakt voor <b>{post_title}</b>.<br><br>"
        f"De afbeelding verschijnt binnen enkele minuten op de website.",
    )


@app.route("/submit", methods=["POST"])
def submit():
    """Dashboard endpoint: submit a URL for article generation.
    Pre:  JSON body with {"url": "https://..."}
    Post: returns {"job_id": "..."} immediately; processing runs in background
    """
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        return jsonify({"error": "Ongeldige URL"}), 400

    job_id = str(uuid.uuid4())
    _jobs[job_id] = {"status": "pending"}
    logging.info(f"Dashboard submit job {job_id}: {url}")

    def _run():
        try:
            from adhoc_processor import process_single_url
            result = process_single_url(url)
            if result and result.get("wp_url"):
                _jobs[job_id] = {"status": "done", "result": result}
                logging.info(f"Job {job_id} done: {result['wp_url']}")
            else:
                _jobs[job_id] = {"status": "error", "result": {"error": "Verwerking mislukt — controleer de logs."}}
                logging.error(f"Job {job_id} failed for {url}")
        except Exception as e:
            _jobs[job_id] = {"status": "error", "result": {"error": str(e)}}
            logging.error(f"Job {job_id} exception: {e}")

    threading.Thread(target=_run, daemon=True, name=f"{_WORK_PREFIX}submit").start()
    return jsonify({"job_id": job_id})


@app.route("/status/<job_id>")
def job_status(job_id: str):
    """Returns current status of a submit job.
    Pre:  job_id from a prior /submit call
    Post: {"status": "pending"/"done"/"error", "result": {...}}
    """
    if job_id not in _jobs:
        return jsonify({"error": "Onbekend job ID"}), 404
    return jsonify(_jobs[job_id])


@app.route("/health")
def health():
    """Health check endpoint; also cleans up expired tokens."""
    cleanup_expired()
    return "OK", 200


@app.route("/busy")
def busy():
    """Aantal lopende achtergrondjobs; gebruikt door service_watchdog.sh."""
    n = sum(1 for t in threading.enumerate()
            if t.name.startswith(_WORK_PREFIX) and t.is_alive())
    return jsonify({"busy": n})


def _html_response(title: str, body: str, error: bool = False) -> str:
    """Renders a minimal HTML response page."""
    color = "#dc3545" if error else "#28a745"
    return f"""<!DOCTYPE html>
<html lang="nl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width">
  <title>{title} — TechNieuwsVandaag</title>
  <style>
    body {{font-family:sans-serif;max-width:480px;
           margin:60px auto;padding:0 16px;text-align:center}}
    h1   {{color:{color};font-size:24px}}
    p    {{color:#444;line-height:1.6}}
    a    {{color:#CC0000}}
  </style>
</head>
<body>
  <h1>{title}</h1>
  <p>{body}</p>
  <hr style="margin:32px 0;border-color:#eee">
  <small style="color:#aaa">TechNieuwsVandaag.nl</small>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Visitor stats via SSH — pre-fetched twice daily in background
# ---------------------------------------------------------------------------

_SSH_KEY      = "/home/dgebbink/.ssh/ssh-key-oracle-web.key"
_SSH_TARGET   = "ubuntu@141.144.195.65"
_STATS_SCRIPT = "/home/ubuntu/nginx_stats.py"
_REFRESH_INTERVAL = 12 * 3600  # seconds between scheduled refreshes

_visitor_cache: dict = {"data": None, "ts": 0.0}
_visitor_lock = threading.Lock()


def _do_fetch_visitor_stats():
    """Read pre-computed nginx_stats_cache.json from Oracle server via SSH."""
    try:
        result = subprocess.run(
            ["ssh", "-i", _SSH_KEY, "-o", "StrictHostKeyChecking=no",
             "-o", "ConnectTimeout=10", _SSH_TARGET,
             "cat /home/ubuntu/nginx_stats_cache.json"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode != 0:
            logging.error("nginx_stats_cache SSH error: %s", result.stderr[:200])
            return
        data = json.loads(result.stdout)
        with _visitor_lock:
            _visitor_cache["data"] = data
            _visitor_cache["ts"]   = time.monotonic()
        logging.info("Bezoekersstatistieken bijgewerkt vanuit cache")
    except Exception as exc:
        logging.error("nginx_stats fetch failed: %s", exc)


def _visitor_stats_scheduler():
    """Background thread: fetch at startup, then every 12 hours."""
    _do_fetch_visitor_stats()
    while True:
        time.sleep(_REFRESH_INTERVAL)
        _do_fetch_visitor_stats()


threading.Thread(target=_visitor_stats_scheduler, daemon=True, name="visitor-stats").start()


def _fetch_visitor_stats():
    """Return cached visitor stats; never blocks (returns None if not yet available)."""
    with _visitor_lock:
        return _visitor_cache["data"]


@app.route("/api/visitor-stats")
def api_visitor_stats():
    """JSON endpoint for visitor stats (pre-fetched, served from cache)."""
    data = _fetch_visitor_stats()
    if data is None:
        return jsonify({"error": "Stats niet beschikbaar"}), 503
    return jsonify(data)


# ---------------------------------------------------------------------------
# Analytics helpers
# ---------------------------------------------------------------------------

_BASE = Path(__file__).parent
_TMP_DIR = _BASE / "tmp"
_TMP_DIR.mkdir(exist_ok=True)


def _analytics_posts() -> dict:
    """Parse posted_titles.txt and return stats dict."""
    entries = []
    path = _BASE / "posted_titles.txt"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split("|", 2)
            if len(parts) == 3:
                entries.append(parts)  # [date_str, url, title]

    today = date.today()
    day_counts = Counter(d for d, _, _ in entries)

    labels = [(today - timedelta(days=i)).isoformat() for i in range(89, -1, -1)]
    counts = [day_counts.get(d, 0) for d in labels]

    src: Counter = Counter()
    for _, url, _ in entries:
        domain = urlparse(url).netloc.removeprefix("www.")
        if domain:
            src[domain] += 1

    week_ago    = (today - timedelta(days=6)).isoformat()
    month_start = today.replace(day=1).isoformat()
    total       = len(entries)
    active_days = len(set(d for d, _, _ in entries)) or 1

    return {
        "total":       total,
        "this_week":   sum(1 for d, _, _ in entries if d >= week_ago),
        "this_month":  sum(1 for d, _, _ in entries if d >= month_start),
        "avg":         round(total / active_days, 1),
        "labels":      labels,
        "counts":      counts,
        "src_labels":  [s for s, _ in src.most_common(10)],
        "src_counts":  [c for _, c in src.most_common(10)],
        "recent":      list(reversed(entries))[:20],
    }


_SHARE_LOG_PATH = "/var/www/technieuwsvandaag/wordpress/share_log.jsonl"


def _read_share_stats() -> dict:
    """Fetch share_log.jsonl from Oracle via SSH and return aggregated stats."""
    try:
        result = subprocess.run(
            ["ssh", "-i", _SSH_KEY, "-o", "StrictHostKeyChecking=no",
             "-o", "ConnectTimeout=10", _SSH_TARGET,
             f"cat {_SHARE_LOG_PATH} 2>/dev/null || true"],
            capture_output=True, text=True, timeout=15,
        )
        lines = [l.strip() for l in result.stdout.splitlines() if l.strip()]
    except Exception as exc:
        logging.error("share_stats fetch failed: %s", exc)
        return {}

    total = 0
    by_platform: Counter = Counter()
    by_article: dict = {}  # url -> {"title": str, "total": int, "by_platform": Counter}

    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        platform = entry.get("platform", "")
        url      = entry.get("url", "")
        title    = entry.get("title", url)
        if not platform or not url:
            continue
        total += 1
        by_platform[platform] += 1
        if url not in by_article:
            by_article[url] = {"title": title, "total": 0, "by_platform": Counter()}
        by_article[url]["total"] += 1
        by_article[url]["by_platform"][platform] += 1

    top_articles = sorted(by_article.items(), key=lambda kv: kv[1]["total"], reverse=True)[:10]

    return {
        "total":        total,
        "by_platform":  dict(by_platform.most_common()),
        "top_articles": [
            {"url": url, "title": art["title"], "total": art["total"],
             "by_platform": dict(art["by_platform"].most_common())}
            for url, art in top_articles
        ],
    }


def _analytics_runs() -> list[tuple[str, int, int, str]]:
    """Parse run logs; return list of (date, ok, total, last_title) per day, newest first."""
    per_day: dict[str, dict] = {}
    for log_path in sorted((_BASE / "logs").glob("run_*.log")):
        parts = log_path.stem.split("_", 2)
        if len(parts) < 2:
            continue
        day = parts[1]
        try:
            content = log_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        ok = "Gepubliceerd: 1" in content
        m  = re.search(r"Artikel verwerken \[(?:NL|EN)\]: (.+)", content)
        title = m.group(1)[:55] if (m and ok) else ""
        rec = per_day.setdefault(day, {"ok": 0, "total": 0, "title": ""})
        rec["total"] += 1
        if ok:
            rec["ok"] += 1
            rec["title"] = title
    return [
        (d, v["ok"], v["total"], v["title"])
        for d, v in sorted(per_day.items(), reverse=True)
    ][:14]


@app.route("/analytics")
def analytics():
    """Analytics dashboard — post history, top sources, run status."""
    data   = _analytics_posts()
    runs   = _analytics_runs()
    shares = _read_share_stats()

    js = json.dumps({
        "labels":     data["labels"],
        "counts":     data["counts"],
        "src_labels": data["src_labels"],
        "src_counts": data["src_counts"],
    })

    def _card(value, label):
        return (
            f'<div class="bg-white rounded-xl p-5 border border-gray-100 shadow-sm">'
            f'<div class="text-3xl font-bold text-gray-800">{value}</div>'
            f'<div class="text-sm text-gray-400 mt-1">{label}</div>'
            f'</div>'
        )

    def _recent_row(d, url, title):
        domain = urlparse(url).netloc.removeprefix("www.")
        t = _html_mod.escape(title)
        u = _html_mod.escape(url, quote=True)
        return (
            f'<tr class="border-b border-gray-100 hover:bg-gray-50">'
            f'<td class="py-2 pr-4 text-sm text-gray-400 whitespace-nowrap">{d}</td>'
            f'<td class="py-2 pr-4 text-sm">'
            f'<a href="{u}" target="_blank" class="text-gray-800 hover:text-red-600">{t}</a>'
            f'</td>'
            f'<td class="py-2 text-sm text-gray-400 whitespace-nowrap">{_html_mod.escape(domain)}</td>'
            f'</tr>'
        )

    def _run_row(d, ok, total, title):
        ratio = f"{ok}/{total}"
        if ok == total:
            badge = f'<span class="text-xs px-2 py-0.5 rounded bg-green-100 text-green-700">{ratio}</span>'
        elif ok > 0:
            badge = f'<span class="text-xs px-2 py-0.5 rounded bg-yellow-100 text-yellow-700">{ratio}</span>'
        else:
            badge = f'<span class="text-xs px-2 py-0.5 rounded bg-red-100 text-red-700">{ratio}</span>'
        return (
            f'<tr class="border-b border-gray-100">'
            f'<td class="py-2 pr-3 text-sm text-gray-400 whitespace-nowrap">{d}</td>'
            f'<td class="py-2 pr-3">{badge}</td>'
            f'<td class="py-2 text-sm text-gray-500 truncate max-w-xs">{_html_mod.escape(title)}</td>'
            f'</tr>'
        )

    stats_html  = "".join([
        _card(data["total"],      "Totaal gepubliceerd"),
        _card(data["this_week"],  "Deze week"),
        _card(data["this_month"], "Deze maand"),
        _card(data["avg"],        "Gem. per actieve dag"),
    ])
    recent_html = "".join(_recent_row(d, u, t) for d, u, t in data["recent"])
    runs_html   = "".join(_run_row(d, ok, tot, title) for d, ok, tot, title in runs)
    if not runs_html:
        runs_html = '<tr><td colspan="3" class="py-4 text-sm text-gray-400">Geen run-logs gevonden</td></tr>'

    # Share stats
    _PLATFORM_LABELS = {
        "whatsapp": "WhatsApp", "facebook": "Facebook",
        "x": "X", "bluesky": "Bluesky", "linkedin": "LinkedIn",
    }
    share_total      = shares.get("total", 0)
    share_platforms  = shares.get("by_platform", {})
    share_articles   = shares.get("top_articles", [])

    def _share_platform_row(platform, count):
        label  = _PLATFORM_LABELS.get(platform, platform)
        pct    = round(count / share_total * 100) if share_total else 0
        return (
            f'<tr class="border-b border-gray-100">'
            f'<td class="py-2 pr-4 text-sm text-gray-700">{_html_mod.escape(label)}</td>'
            f'<td class="py-2 pr-4">'
            f'  <div class="flex items-center gap-2">'
            f'    <div class="h-2 rounded bg-red-500" style="width:{pct * 1.5:.0f}px;min-width:2px"></div>'
            f'    <span class="text-sm text-gray-500">{count}</span>'
            f'  </div>'
            f'</td>'
            f'<td class="py-2 text-sm text-gray-400">{pct}%</td>'
            f'</tr>'
        )

    def _share_article_row(art):
        t   = _html_mod.escape(art["title"] or art["url"])
        u   = _html_mod.escape(art["url"], quote=True)
        cnt = art["total"]
        breakdown = " · ".join(
            f'{_PLATFORM_LABELS.get(p, p)}&nbsp;{c}'
            for p, c in art["by_platform"].items()
        )
        return (
            f'<tr class="border-b border-gray-100 hover:bg-gray-50">'
            f'<td class="py-2 pr-4 text-sm">'
            f'  <a href="{u}" target="_blank" class="text-gray-800 hover:text-red-600 line-clamp-1">{t}</a>'
            f'  <div class="text-xs text-gray-400 mt-0.5">{breakdown}</div>'
            f'</td>'
            f'<td class="py-2 text-sm font-semibold text-gray-700 text-right whitespace-nowrap">{cnt}×</td>'
            f'</tr>'
        )

    share_platform_rows = "".join(_share_platform_row(p, c) for p, c in share_platforms.items())
    if not share_platform_rows:
        share_platform_rows = '<tr><td colspan="3" class="py-4 text-sm text-gray-400">Nog geen deelacties</td></tr>'

    share_article_rows = "".join(_share_article_row(a) for a in share_articles)
    if not share_article_rows:
        share_article_rows = '<tr><td colspan="2" class="py-4 text-sm text-gray-400">Nog geen deelacties</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="nl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Analyse — TechNieuwsVandaag</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"></script>
  <script>const D={js};</script>
</head>
<body class="bg-gray-50 min-h-screen">

  <header class="bg-red-700 text-white px-6 py-4 shadow">
    <div class="max-w-6xl mx-auto flex items-center gap-3">
      <a href="https://technieuwsvandaag.nl" target="_blank"
         class="text-lg font-bold tracking-tight hover:opacity-80">TechNieuwsVandaag</a>
      <span class="text-red-400">›</span>
      <span class="text-red-200 text-sm">Analyse</span>
    </div>
  </header>

  <main class="max-w-6xl mx-auto px-6 py-8 space-y-6">

    <!-- Publicatie stats -->
    <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
      {stats_html}
    </div>

    <!-- Bezoekers (async via SSH) -->
    <div id="visitors-section" class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
      <div class="flex items-center justify-between mb-4">
        <h2 class="text-base font-semibold text-gray-700">Bezoekers</h2>
        <div id="visitor-period" class="flex gap-1 hidden">
          <button id="vbtn-7"  onclick="setVisitorPeriod(7)"
            class="px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100">7d</button>
          <button id="vbtn-30" onclick="setVisitorPeriod(30)"
            class="px-3 py-1 text-sm rounded-lg bg-red-700 text-white">30d</button>
          <button id="vbtn-90" onclick="setVisitorPeriod(90)"
            class="px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100">90d</button>
        </div>
      </div>
      <div id="visitor-loading" class="text-sm text-gray-400 flex items-center gap-2 py-4">
        <svg class="animate-spin h-4 w-4 text-red-500" viewBox="0 0 24 24" fill="none">
          <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"/>
          <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"/>
        </svg>
        Bezoekersdata laden via SSH…
      </div>
      <div id="visitor-error" class="hidden text-sm text-red-500 py-4"></div>
      <div id="visitor-cards" class="hidden grid grid-cols-2 md:grid-cols-3 gap-4 mb-6"></div>
      <p id="visitor-note" class="hidden text-xs text-gray-400 -mt-4 mb-6 leading-relaxed"></p>
      <canvas id="visitorsChart" class="hidden" height="70"></canvas>
    </div>

    <!-- Deel-statistieken -->
    <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
      <div class="flex items-center justify-between mb-5">
        <h2 class="text-base font-semibold text-gray-700">Deel-statistieken</h2>
        <span class="text-2xl font-bold text-gray-800">{share_total}</span>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 gap-6">
        <!-- Platform breakdown -->
        <div>
          <h3 class="text-xs font-medium text-gray-400 uppercase tracking-wide mb-3">Per platform</h3>
          <table class="w-full">
            <tbody>{share_platform_rows}</tbody>
          </table>
        </div>
        <!-- Top gedeelde artikelen -->
        <div>
          <h3 class="text-xs font-medium text-gray-400 uppercase tracking-wide mb-3">Meest gedeeld</h3>
          <table class="w-full">
            <tbody>{share_article_rows}</tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Posts per dag -->
    <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
      <div class="flex items-center justify-between mb-4">
        <h2 class="text-base font-semibold text-gray-700">Posts per dag</h2>
        <div class="flex gap-1">
          <button id="btn-7"  onclick="setPeriod(7)"
            class="px-3 py-1 text-sm rounded-lg bg-red-700 text-white">7d</button>
          <button id="btn-30" onclick="setPeriod(30)"
            class="px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100">30d</button>
          <button id="btn-90" onclick="setPeriod(90)"
            class="px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100">90d</button>
        </div>
      </div>
      <canvas id="postsChart" height="70"></canvas>
    </div>

    <div class="grid grid-cols-1 md:grid-cols-2 gap-6">

      <!-- Piekuren -->
      <div id="peak-section" class="bg-white rounded-xl shadow-sm p-6 border border-gray-100 hidden md:col-span-2">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Piekuren (werkdagen vs weekend)</h2>
        <canvas id="peakChart" height="60"></canvas>
      </div>

      <!-- Apparaat / OS / Herkomst -->
      <div id="device-section" class="hidden bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Apparaat</h2>
        <div class="mx-auto" style="max-width:50%"><canvas id="deviceChart"></canvas></div>
      </div>

      <div id="os-section" class="hidden bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Besturingssysteem</h2>
        <div class="mx-auto" style="max-width:50%"><canvas id="osChart"></canvas></div>
      </div>

      <div id="country-section" class="hidden bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Herkomst (top 10)</h2>
        <canvas id="countryChart"></canvas>
      </div>

      <div id="referer-section" class="hidden bg-white rounded-xl shadow-sm p-6 border border-gray-100 md:col-span-2">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Verkeersbronnen</h2>
        <canvas id="refererChart" height="40"></canvas>
      </div>

      <!-- Top bronnen + top pagina's -->
      <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Top bronnen (all-time)</h2>
        <canvas id="sourcesChart"></canvas>
      </div>

      <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-1">Top pagina's</h2>
        <p id="top-pages-period" class="text-xs text-gray-400 mb-4">laden…</p>
        <div id="top-pages-loading" class="text-sm text-gray-400">Laden…</div>
        <table id="top-pages-table" class="hidden w-full">
          <thead>
            <tr class="border-b border-gray-200">
              <th class="text-left text-xs text-gray-400 font-medium pb-2 pr-3">Pagina</th>
              <th class="text-right text-xs text-gray-400 font-medium pb-2">Pageviews</th>
            </tr>
          </thead>
          <tbody id="top-pages-body"></tbody>
        </table>
      </div>

    </div>

    <!-- Dagelijkse runs + recente posts -->
    <div class="grid grid-cols-1 md:grid-cols-2 gap-6">

      <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Dagelijkse runs (laatste 14 dagen)</h2>
        <div class="overflow-x-auto">
          <table class="w-full">
            <thead>
              <tr class="border-b border-gray-200">
                <th class="text-left text-xs text-gray-400 font-medium pb-2 pr-3">Datum</th>
                <th class="text-left text-xs text-gray-400 font-medium pb-2 pr-3">OK / runs</th>
                <th class="text-left text-xs text-gray-400 font-medium pb-2">Laatste artikel</th>
              </tr>
            </thead>
            <tbody>{runs_html}</tbody>
          </table>
        </div>
      </div>

      <div class="bg-white rounded-xl shadow-sm p-6 border border-gray-100">
        <h2 class="text-base font-semibold text-gray-700 mb-4">Recente posts</h2>
        <div class="overflow-x-auto">
          <table class="w-full">
            <thead>
              <tr class="border-b border-gray-200">
                <th class="text-left text-xs text-gray-400 font-medium pb-2 pr-4 w-28">Datum</th>
                <th class="text-left text-xs text-gray-400 font-medium pb-2 pr-4">Titel</th>
                <th class="text-left text-xs text-gray-400 font-medium pb-2">Bron</th>
              </tr>
            </thead>
            <tbody>{recent_html}</tbody>
          </table>
        </div>
      </div>

    </div>

  </main>

  <script>
    // ── Posts per dag chart ──
    const postsChart = new Chart(document.getElementById('postsChart'), {{
      type: 'line',
      data: {{
        labels: D.labels.slice(-7),
        datasets: [{{
          data: D.counts.slice(-7),
          borderColor: '#dc2626',
          backgroundColor: 'rgba(220,38,38,0.07)',
          borderWidth: 2, fill: true, tension: 0.35,
          pointRadius: 2, pointHoverRadius: 5,
        }}]
      }},
      options: {{
        plugins: {{ legend: {{ display: false }} }},
        scales: {{
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }}, maxTicksLimit: 14 }},
               title: {{ display: true, text: 'Datum', font: {{ size: 11 }}, color: '#9ca3af' }} }},
          y: {{ beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }}, grid: {{ color: '#f3f4f6' }},
               title: {{ display: true, text: 'Artikelen', font: {{ size: 11 }}, color: '#9ca3af' }} }},
        }}
      }}
    }});

    function setPeriod(days) {{
      postsChart.data.labels = D.labels.slice(-days);
      postsChart.data.datasets[0].data = D.counts.slice(-days);
      postsChart.update();
      [7, 30, 90].forEach(d => {{
        document.getElementById('btn-' + d).className = d === days
          ? 'px-3 py-1 text-sm rounded-lg bg-red-700 text-white'
          : 'px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100';
      }});
    }}

    // ── Top bronnen chart ──
    new Chart(document.getElementById('sourcesChart'), {{
      type: 'bar',
      data: {{
        labels: D.src_labels,
        datasets: [{{ data: D.src_counts, backgroundColor: 'rgba(220,38,38,0.75)', borderRadius: 4 }}]
      }},
      options: {{
        indexAxis: 'y',
        plugins: {{ legend: {{ display: false }} }},
        scales: {{
          x: {{ beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }}, grid: {{ color: '#f3f4f6' }},
               title: {{ display: true, text: 'Artikelen', font: {{ size: 11 }}, color: '#9ca3af' }} }},
          y: {{ ticks: {{ font: {{ size: 11 }} }}, grid: {{ display: false }},
               title: {{ display: true, text: 'Bron', font: {{ size: 11 }}, color: '#9ca3af' }} }},
        }}
      }}
    }});

    // ── Bezoekers via async SSH ──
    let V = null;
    let visitorsChart = null;

    function _vcard(value, label) {{
      return `<div class="bg-gray-50 rounded-lg p-4 border border-gray-100">
        <div class="text-2xl font-bold text-gray-800">${{value.toLocaleString('nl-NL')}}</div>
        <div class="text-xs text-gray-400 mt-1">${{label}}</div>
      </div>`;
    }}

    function setVisitorPeriod(days) {{
      if (!V) return;
      const sl = V.labels.slice(-days - 1, -1);
      const sv = V.views_series.slice(-days - 1, -1);
      const su = V.unique_series.slice(-days - 1, -1);
      visitorsChart.data.labels = sl;
      visitorsChart.data.datasets[0].data = sv;
      visitorsChart.data.datasets[1].data = su;
      visitorsChart.update();
      [7, 30, 90].forEach(d => {{
        document.getElementById('vbtn-' + d).className = d === days
          ? 'px-3 py-1 text-sm rounded-lg bg-red-700 text-white'
          : 'px-3 py-1 text-sm rounded-lg text-gray-500 hover:bg-gray-100';
      }});
    }}

    function renderTopPages(pages, days) {{
      document.getElementById('top-pages-period').textContent = `afgelopen ${{days}} dagen`;
      const tbody = document.getElementById('top-pages-body');
      tbody.innerHTML = pages.map(p => `
        <tr class="border-b border-gray-100 hover:bg-gray-50">
          <td class="py-1.5 pr-3 text-sm text-gray-700 font-mono truncate max-w-xs">${{p.path || '/'}}</td>
          <td class="py-1.5 text-sm text-gray-500 text-right">${{p.views.toLocaleString('nl-NL')}}</td>
        </tr>`).join('');
      document.getElementById('top-pages-loading').classList.add('hidden');
      document.getElementById('top-pages-table').classList.remove('hidden');
    }}

    fetch('/api/visitor-stats')
      .then(r => r.ok ? r.json() : Promise.reject(r.statusText))
      .then(data => {{
        V = data;
        document.getElementById('visitor-loading').classList.add('hidden');
        document.getElementById('visitor-period').classList.remove('hidden');

        // Stat cards
        const cards = document.getElementById('visitor-cards');
        cards.innerHTML =
          _vcard(data.views_today,  'Pageviews vandaag') +
          _vcard(data.unique_today, 'Uniek vandaag') +
          _vcard(data.views_7d,     'Pageviews 7 dagen') +
          _vcard(data.unique_7d,    'Uniek 7 dagen') +
          _vcard(data.views_30d,    'Pageviews 30 dagen') +
          _vcard(data.unique_30d,   'Uniek 30 dagen');
        cards.classList.remove('hidden');

        // Zonder deze regel lijkt de pagina stuk: de cijfers zijn sinds
        // 2026-09-01 ~50x lager omdat een IP zich nu eerst als browser moet
        // bewijzen (css + afbeelding opgehaald). Zie de docstring van
        // nginx_stats.py. De ongefilterde telling staat erbij als referentie.
        const note = document.getElementById('visitor-note');
        if (note && data.unique_30d_raw != null) {{
          note.textContent =
            'Alleen bezoekers die zich als browser bewezen (stylesheet + afbeelding opgehaald), '
            + 'buiten bekende datacenter-ranges. Ongefilterd zouden dit er '
            + data.unique_30d_raw.toLocaleString('nl-NL')
            + ' zijn over 30 dagen — vrijwel allemaal crawlers en scrapers.';
          note.classList.remove('hidden');
        }}

        // Chart
        const canvas = document.getElementById('visitorsChart');
        canvas.classList.remove('hidden');
        visitorsChart = new Chart(canvas, {{
          type: 'line',
          data: {{
            labels: data.labels.slice(-31, -1),
            datasets: [
              {{
                label: 'Pageviews',
                data: data.views_series.slice(-31, -1),
                borderColor: '#dc2626',
                backgroundColor: 'rgba(220,38,38,0.06)',
                borderWidth: 2, fill: true, tension: 0.35,
                pointRadius: 2, pointHoverRadius: 5,
              }},
              {{
                label: 'Unieke bezoekers',
                data: data.unique_series.slice(-31, -1),
                borderColor: '#3b82f6',
                backgroundColor: 'rgba(59,130,246,0.06)',
                borderWidth: 2, fill: true, tension: 0.35,
                pointRadius: 2, pointHoverRadius: 5,
              }},
            ]
          }},
          options: {{
            plugins: {{ legend: {{ labels: {{ font: {{ size: 11 }} }} }} }},
            scales: {{
              x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }}, maxTicksLimit: 14 }},
                   title: {{ display: true, text: 'Datum', font: {{ size: 11 }}, color: '#9ca3af' }} }},
              y: {{ beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }}, grid: {{ color: '#f3f4f6' }},
                   title: {{ display: true, text: 'Bezoeken', font: {{ size: 11 }}, color: '#9ca3af' }} }},
            }}
          }}
        }});

        renderTopPages(data.top_pages, 90);

        // Pie chart helper
        function _pie(canvasId, sectionId, items) {{
          if (!items || !items.length) return;
          document.getElementById(sectionId).classList.remove('hidden');
          const COLORS = ['#dc2626','#3b82f6','#22c55e','#f59e0b','#8b5cf6','#ec4899','#14b8a6','#f97316'];
          new Chart(document.getElementById(canvasId), {{
            type: 'doughnut',
            data: {{
              labels: items.map(i => i.label),
              datasets: [{{ data: items.map(i => i.count),
                backgroundColor: items.map((_, idx) => COLORS[idx % COLORS.length]),
                borderWidth: 2, borderColor: '#fff' }}]
            }},
            options: {{
              plugins: {{ legend: {{ position: 'bottom', labels: {{ font: {{ size: 11 }}, padding: 10 }} }} }},
            }}
          }});
        }}

        _pie('deviceChart',  'device-section',  data.devices);
        _pie('osChart',      'os-section',      data.os);

        // Country horizontal bar
        if (data.countries && data.countries.length) {{
          document.getElementById('country-section').classList.remove('hidden');
          new Chart(document.getElementById('countryChart'), {{
            type: 'bar',
            data: {{
              labels: data.countries.map(c => c.label),
              datasets: [{{ data: data.countries.map(c => c.count),
                backgroundColor: 'rgba(139,92,246,0.75)', borderRadius: 4 }}]
            }},
            options: {{
              indexAxis: 'y',
              plugins: {{ legend: {{ display: false }} }},
              scales: {{
                x: {{ beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }}, grid: {{ color: '#f3f4f6' }},
                     title: {{ display: true, text: 'Bezoeken', font: {{ size: 11 }}, color: '#9ca3af' }} }},
                y: {{ ticks: {{ font: {{ size: 11 }} }}, grid: {{ display: false }},
                     title: {{ display: true, text: 'Land', font: {{ size: 11 }}, color: '#9ca3af' }} }},
              }}
            }}
          }});
        }}

        // Referrer chart
        if (data.referrers && data.referrers.length) {{
          document.getElementById('referer-section').classList.remove('hidden');
          new Chart(document.getElementById('refererChart'), {{
            type: 'bar',
            data: {{
              labels: data.referrers.map(r => r.label),
              datasets: [{{ data: data.referrers.map(r => r.count),
                backgroundColor: 'rgba(234,179,8,0.75)', borderRadius: 4 }}]
            }},
            options: {{
              indexAxis: 'y',
              plugins: {{ legend: {{ display: false }} }},
              scales: {{
                x: {{ beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }}, grid: {{ color: '#f3f4f6' }},
                     title: {{ display: true, text: 'Pageviews', font: {{ size: 11 }}, color: '#9ca3af' }} }},
                y: {{ ticks: {{ font: {{ size: 11 }} }}, grid: {{ display: false }},
                     title: {{ display: true, text: 'Bron', font: {{ size: 11 }}, color: '#9ca3af' }} }},
              }}
            }}
          }});
        }}

        // Peak hours chart
        if (data.peak_weekday && data.peak_weekend) {{
          document.getElementById('peak-section').classList.remove('hidden');
          const hours = Array.from({{length: 24}}, (_, i) => i + 'u');
          new Chart(document.getElementById('peakChart'), {{
            type: 'bar',
            data: {{
              labels: hours,
              datasets: [
                {{
                  label: 'Werkdag',
                  data: data.peak_weekday,
                  backgroundColor: 'rgba(59,130,246,0.7)',
                  borderRadius: 3,
                }},
                {{
                  label: 'Weekend',
                  data: data.peak_weekend,
                  backgroundColor: 'rgba(34,197,94,0.7)',
                  borderRadius: 3,
                }},
              ]
            }},
            options: {{
              plugins: {{ legend: {{ labels: {{ font: {{ size: 11 }} }} }} }},
              scales: {{
                x: {{ stacked: true, grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }},
                     title: {{ display: true, text: 'Uur van de dag', font: {{ size: 11 }}, color: '#9ca3af' }} }},
                y: {{ stacked: true, beginAtZero: true, ticks: {{ precision: 0, font: {{ size: 11 }} }},
                     grid: {{ color: '#f3f4f6' }},
                     title: {{ display: true, text: 'Bezoeken', font: {{ size: 11 }}, color: '#9ca3af' }} }},
              }}
            }}
          }});
        }}
      }})
      .catch(err => {{
        document.getElementById('visitor-loading').classList.add('hidden');
        document.getElementById('visitor-error').textContent = 'Bezoekersdata niet beschikbaar: ' + err;
        document.getElementById('visitor-error').classList.remove('hidden');
        document.getElementById('top-pages-loading').textContent = 'Niet beschikbaar';
        document.getElementById('top-pages-period').textContent = '';
      }});
  </script>
</body>
</html>"""


if __name__ == "__main__":
    host = os.getenv("APPROVAL_HOST", "0.0.0.0")
    port = int(os.getenv("APPROVAL_PORT", "5055"))
    logging.info(f"Approval server starting on {host}:{port}")
    print(f"Approval server running on http://{host}:{port}")
    app.run(host=host, port=port, debug=False)
