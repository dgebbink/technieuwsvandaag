"""Zet de concepten van gisteravond live (cron, elke ochtend om PUBLISH_TIME).

Sinds 2026-12-20 maakt `main.py --concept` elke avond één artikel als
WordPress-concept. Het staat 's nachts met previewlink en Decline-knop in het
Nachtwacht-rapport; zonder tegenbericht gaat het hier live, en pas dán volgen
Bluesky en de Instagram-dagwachtrij.

"Tegenbericht" is alles waardoor het concept geen concept meer is:
- Decline-link uit het rapport → approval_server verwijdert de post (404 hier);
- in WordPress verwijderd of naar de prullenbak (status 'trash');
- de status is iets anders dan draft/pending/publish (bv. 'private') → met rust laten.
Staat het artikel al op 'publish' (handmatig eerder live gezet), dan volgt alleen social.

    venv/bin/python3 publish_pending.py            # normaal, via cron
    venv/bin/python3 publish_pending.py --dry-run  # alleen tonen wat er zou gebeuren
"""
import argparse
import json
import logging
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import (
    ENABLE_INSTAGRAM_POSTING,
    ENABLE_SOCIAL_POSTING,
    LOGS_DIR,
    PAUSED,
    PENDING_IMAGE_DIR,
    PENDING_MAX_AGE_DAYS,
    PENDING_PUBLISH_FILE,
)

logger = logging.getLogger("publish_pending")


# ── Wachtrij ───────────────────────────────────────────────────────────────────

def _load() -> list[dict]:
    try:
        return json.loads(PENDING_PUBLISH_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("pending_publish.json onleesbaar: %s", exc)
        return []


def _save(entries: list[dict]) -> None:
    tmp = PENDING_PUBLISH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PENDING_PUBLISH_FILE)


def add_pending(article, post: dict, decline_token: str) -> None:
    """Zet een net aangemaakt concept klaar voor de ochtend (aangeroepen door main.py).

    Het beeld wordt gekopieerd: main.py overschrijft tmp/tnv_image_N.jpg bij de
    volgende run, en de Instagram-wachtrij heeft het pas bij publicatie nodig.
    """
    from ai_processor import ensure_ig_fields  # noqa: PLC0415

    ensure_ig_fields(article)
    image = ""
    if getattr(article, "image_path", ""):
        PENDING_IMAGE_DIR.mkdir(exist_ok=True)
        dest = PENDING_IMAGE_DIR / f"{post['id']}.jpg"
        try:
            shutil.copyfile(article.image_path, dest)
            image = str(dest)
        except OSError as exc:
            logger.warning("Beeld voor concept %s niet bewaard: %s", post["id"], exc)
    entries = _load()
    entries.append({
        "post_id": post["id"],
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "titel": article.titel,
        "samenvatting": article.samenvatting,
        "trefwoorden": article.trefwoorden,
        "categorieen": list(article.categorieen),
        "ig_kop": article.ig_kop,
        "ig_tekst": article.ig_tekst,
        "image_path": image,
        "decline_token": decline_token,
    })
    _save(entries)
    logger.info("Concept %s klaargezet voor publicatie: %s", post["id"], article.titel)


# ── Publiceren ─────────────────────────────────────────────────────────────────

def _social(entry: dict, link: str) -> None:
    """Bluesky direct, Instagram in de dagwachtrij — zoals main.py bij een directe run."""
    if not ENABLE_SOCIAL_POSTING:
        return
    from approval_store import update_bluesky_uri  # noqa: PLC0415
    from social_poster import post_to_bluesky, queue_instagram_post  # noqa: PLC0415

    uri = post_to_bluesky(
        title=entry["titel"],
        summary=entry["samenvatting"],
        keywords=entry["trefwoorden"],
        post_url=link,
        dry_run=False,
    )
    logger.info("Bluesky: %s", uri or "MISLUKT")
    if uri and entry.get("decline_token"):
        update_bluesky_uri(entry["decline_token"], uri)

    if ENABLE_INSTAGRAM_POSTING:
        queued = queue_instagram_post(
            ig_kop=entry["ig_kop"],
            ig_tekst=entry["ig_tekst"],
            trefwoorden=entry["trefwoorden"],
            kicker=" · ".join(entry.get("categorieen", [])[:2]),
            src_image_path=entry.get("image_path") or "",
            post_id=entry["post_id"],
            decline_token=entry.get("decline_token", ""),
            dry_run=False,
        )
        logger.info("Instagram: %s", "in dagwachtrij gezet" if queued else "MISLUKT/OVERGESLAGEN")


def _refresh_image(entry: dict, pid: int) -> None:
    """Haal het huidige uitgelichte beeld uit WordPress.

    's Nachts kan via "Nieuwe afbeelding" een ander beeld op het concept zijn
    gezet; Instagram moet dat krijgen, niet de kopie van gisteravond.
    Faalt stil: dan blijft de kopie in gebruik.
    """
    try:
        import requests  # noqa: PLC0415
        from wordpress_client import WordPressClient  # noqa: PLC0415

        client = WordPressClient()
        media_id = client.session.get(f"{client.base_url}/posts/{pid}",
                                      params={"context": "edit", "_fields": "featured_media"},
                                      timeout=30).json().get("featured_media")
        if not media_id:
            return
        url = client.session.get(f"{client.base_url}/media/{media_id}",
                                 params={"_fields": "source_url"}, timeout=30).json()["source_url"]
        resp = requests.get(url, timeout=60)
        resp.raise_for_status()
        PENDING_IMAGE_DIR.mkdir(exist_ok=True)
        dest = PENDING_IMAGE_DIR / f"{pid}.jpg"
        dest.write_bytes(resp.content)
        entry["image_path"] = str(dest)
    except Exception as exc:
        logger.warning("Actueel beeld van %s niet opgehaald, kopie gebruikt: %s", pid, exc)


def _process(entry: dict, dry_run: bool) -> Optional[bool]:
    """Eén concept afhandelen.

    Post: True = live gezet (of was al live) → uit de wachtrij;
          False = afgewezen/vervallen → uit de wachtrij;
          None = tijdelijk mislukt → blijft staan voor een volgende poging.
    """
    from wordpress_client import get_post_status, publish_post  # noqa: PLC0415

    pid, titel = entry["post_id"], entry["titel"]
    try:
        status = get_post_status(pid)
    except Exception as exc:
        logger.error("Status van concept %s niet op te halen (blijft staan): %s", pid, exc)
        return None

    if status is None or status == "trash":
        logger.info("Afgewezen (%s): %s", "verwijderd" if status is None else "prullenbak", titel)
        return False
    if status not in ("draft", "pending", "publish"):
        logger.info("Status %r — niet aangeraakt: %s", status, titel)
        return False
    if dry_run:
        logger.info("[DRY RUN] Zou publiceren (nu %s): %s", status, titel)
        return None

    try:
        # Ook bij 'publish' (handmatig al live): idempotent, en levert de permalink.
        post = publish_post(pid)
    except Exception as exc:
        logger.error("Publiceren van %s mislukt (blijft staan): %s", pid, exc)
        return None
    link = (post or {}).get("link") or ""
    if not link:
        from config import WP_URL  # noqa: PLC0415
        link = f"{WP_URL.rstrip('/')}/?p={pid}"
    logger.info("Live: %s → %s", titel, link)

    import nachtwacht_digest  # noqa: PLC0415
    nachtwacht_digest.record("run", count=1, artikelen=[{
        "titel": titel, "post_id": pid, "link": link, "concept": False,
        "decline_url": None, "nieuwe_afbeelding_url": None,
    }], waarschuwing=None)

    _refresh_image(entry, pid)
    try:
        _social(entry, link)
    except Exception as exc:
        logger.error("Social na publicatie mislukt voor %s: %s", pid, exc)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)-8s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(LOGS_DIR / "publish_pending.log", encoding="utf-8")],
    )
    if PAUSED and not args.dry_run:
        logger.info("TNV_PAUSED=true — niets gepubliceerd (concepten blijven staan)")
        return 0

    entries = _load()
    if not entries:
        logger.info("Geen concepten klaar voor publicatie")
        return 0

    keep: list[dict] = []
    grens = datetime.now(timezone.utc) - timedelta(days=PENDING_MAX_AGE_DAYS)
    for entry in entries:
        result = _process(entry, args.dry_run)
        if result is None:
            if datetime.fromisoformat(entry["created"]) < grens and not args.dry_run:
                logger.error("Concept %s vervallen na %d dagen zonder publicatie: %s",
                             entry["post_id"], PENDING_MAX_AGE_DAYS, entry["titel"])
            else:
                keep.append(entry)
        elif entry.get("image_path") and not args.dry_run:
            # Klaar (live of afgewezen): queue_instagram_post() heeft het beeld
            # al gecomponeerd, dus de kopie kan weg.
            try:
                os.remove(entry["image_path"])
            except OSError:
                pass
    if not args.dry_run:
        _save(keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
