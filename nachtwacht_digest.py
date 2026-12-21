"""Korte run-samenvattingen voor het nachtrapport van Nachtwacht.

In plaats van een mail per run en een dagoverzicht om 20:00 schrijft elke run één
JSON-regel naar logs/nachtwacht_digest.log. Nachtwacht (stap 7 in
/opt/docker/scripts/nachtwacht-prompt.md) leest de regels van het afgelopen etmaal.
"""
import json
import re
import logging
from datetime import datetime, timezone
from pathlib import Path

from config import NACHTWACHT_DIGEST
from wordpress_client import public_preview_url

logger = logging.getLogger(__name__)


def record(kind: str, path: Path | None = None, **fields) -> None:
    """Voegt één regel toe; faalt nooit hard (een run mag hier niet op stuklopen)."""
    path = path or NACHTWACHT_DIGEST
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **fields}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        logger.info("Samenvatting voor het nachtrapport weggeschreven (%s)", kind)
    except Exception as exc:
        logger.error("Samenvatting voor het nachtrapport kon niet worden geschreven: %s", exc)


def articles_summary(articles_data: list[dict]) -> list[dict]:
    out = []
    for d in articles_data:
        art, post = d.get("article"), d.get("post") or {}
        knoppen = d.get("buttons_html") or ""
        concept = bool(d.get("concept"))
        out.append({
            "titel": getattr(art, "titel", None),
            "post_id": post.get("id"),
            # Een concept heeft nog geen publieke URL: dan een ondertekende preview die
            # zonder login werkt, en anders de WP-preview (vereist login).
            "link": ((public_preview_url(post.get("id")) or post.get("preview_url"))
                     if concept else None)
                    or post.get("link") or post.get("preview_url"),
            # Concept: gaat om `publiceert` (Amsterdam-tijd) de volgende ochtend live,
            # tenzij afgewezen via decline_url of in WordPress.
            "concept": concept,
            "publiceert": d.get("publiceert"),
            "afbeelding": post.get("image_url"),
            # Eenmalige links (36 uur geldig, alleen thuis/WireGuard) voor het nachtrapport
            "nieuwe_afbeelding_url": _href(knoppen, "/new-image/"),
            "decline_url": _href(knoppen, "/decline/"),
        })
    return out


def _href(buttons_html: str, pad: str) -> str | None:
    m = re.search(r'href="([^"]*' + re.escape(pad) + r'[^"]*)"', buttons_html)
    return m.group(1) if m else None


def scalars(d: dict | None) -> dict:
    """Alleen de enkelvoudige waarden (getallen/tekst) uit een rapport-dict."""
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, (int, float, str, bool)) or v is None}
