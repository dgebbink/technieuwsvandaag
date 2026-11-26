"""Korte run-samenvattingen voor het nachtrapport van Nachtwacht.

In plaats van een mail per run en een dagoverzicht om 20:00 schrijft elke run één
JSON-regel naar logs/nachtwacht_digest.log. Nachtwacht (stap 7 in
/opt/docker/scripts/nachtwacht-prompt.md) leest de regels van het afgelopen etmaal.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from config import NACHTWACHT_DIGEST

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
        out.append({
            "titel": getattr(art, "titel", None),
            "link": post.get("link") or post.get("preview_url"),
        })
    return out


def scalars(d: dict | None) -> dict:
    """Alleen de enkelvoudige waarden (getallen/tekst) uit een rapport-dict."""
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, (int, float, str, bool)) or v is None}
