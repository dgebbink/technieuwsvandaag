"""
Afbeeldingen genereren via Claude (prompt) + een beeldprovider (beeld).
Wordt gebruikt wanneer IMAGE_STRATEGY=generate is ingesteld.

Welke dienst het beeld maakt bepaalt IMAGE_PROVIDER (fal of nanobanana); dit
bestand gaat alleen over de prompt en de nabewerking, niet over het endpoint —
dat zit in het pakket image_providers.
"""
import json
import logging
import random
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageFont

from config import (
    FAL_CREDIT_THRESHOLD,
    REEL_ANIMATE,
    UNLABELED_IMAGE_DIR,
    UNLABELED_RETENTION_DAYS,
    IMAGE_DISTRIBUTION_FILE,
    IMAGE_DISTRIBUTION_TARGETS,
    IMAGE_MENTION_ETHNICITY_PROBABILITY,
    IMAGE_RECENT_MEMORY,
    IMAGE_FALLBACK_PROVIDER,
    IMAGE_PAID_RESERVE,
    IMAGE_RANDOM_PAID,
)
from ai_processor import _call_claude, _extract_json
from image_providers import ImageProviderError, get_fallback_providers, get_image_provider

logger = logging.getLogger(__name__)



def stash_unlabeled(image_path: str) -> Optional[str]:
    """Bewaar een kopie van het beeld zoals het is, vóór add_ai_label().

    Het label wordt in-place ingebrand, dus dit is de enige kans om het
    origineel te houden. De bewegende Reel heeft dat nodig: Veo animeert een
    ingebrand label mee en dan wiebelt het onder de stilstaande overlay.

    **Alleen de animatie gebruikt deze kopieën**, dus met REEL_ANIMATE uit
    wordt er niets meer bewaard — anders groeit `unlabeled/` vol met beelden
    die niemand opvraagt. Opruimen gebeurt wél nog: de al bestaande kopieën
    moeten hun UNLABELED_RETENTION_DAYS nog kunnen uitzitten, anders blijven
    ze eeuwig staan zodra deze functie er meteen uit stapt.

    Post: pad naar de kopie, of None als het niet lukte óf niet gevraagd was
          (nooit raisen — een mislukte kopie mag geen beeld kosten). Kopieën
          ouder dan UNLABELED_RETENTION_DAYS worden meteen opgeruimd.
    """
    try:
        UNLABELED_IMAGE_DIR.mkdir(parents=True, exist_ok=True)

        cutoff = time.time() - UNLABELED_RETENTION_DAYS * 86400
        for old in UNLABELED_IMAGE_DIR.glob("*.jpg"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass

        if not REEL_ANIMATE:
            return None

        dest = UNLABELED_IMAGE_DIR / f"pending_{uuid.uuid4().hex}.jpg"
        shutil.copyfile(image_path, dest)
        return str(dest)
    except Exception as exc:
        logger.warning("Origineel zonder AI-label niet bewaard: %s", exc)
        return None


def name_unlabeled_after(stash_path: str, image_url: str) -> Optional[str]:
    """Hernoem de bewaarde kopie naar de bestandsnaam van de WordPress-afbeelding.

    Pas ná publicatie is die naam bekend; weekly_reel zoekt het origineel later
    op via de basisnaam van post["image_url"].
    """
    try:
        if not stash_path or not image_url:
            return None
        target = UNLABELED_IMAGE_DIR / Path(urlparse(image_url).path).name
        Path(stash_path).replace(target)
        return str(target)
    except Exception as exc:
        logger.warning("Origineel niet hernoemd naar de WP-naam: %s", exc)
        return None


def check_fal_balance() -> Optional[float]:
    # FAL.ai billing API is not publicly available; balance checking disabled
    return None


def is_fal_balance_low() -> bool:
    return False


def _load_distribution_state() -> dict:
    """Lees de persistente tellerstand; bij ontbreken/corruptie een lege dict."""
    try:
        with open(IMAGE_DISTRIBUTION_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_distribution_state(state: dict) -> None:
    """Schrijf de tellerstand weg; faalt stil met een waarschuwing."""
    try:
        with open(IMAGE_DISTRIBUTION_FILE, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
    except OSError as exc:
        logger.warning("Kon beeldverdeling-state niet opslaan: %s", exc)


def _pick_balanced(dimension: str, weights: dict, state: dict) -> str:
    """Kies de optie die het meest achterloopt op zijn doelaandeel.

    Pre:  weights is een niet-lege dict {optie: relatief_gewicht}
    Post: de teller voor `dimension` in `state` is in-place opgehoogd voor de
          gekozen optie; retourneert die optie. Bij gelijke achterstand wordt
          willekeurig getrokken om systematische volgorde-bias te voorkomen.
    """
    counts = state.setdefault(dimension, {})
    total = sum(counts.get(opt, 0) for opt in weights)
    total_weight = sum(weights.values()) or 1

    deficits = {}
    for opt, weight in weights.items():
        target_share = weight / total_weight
        current_share = (counts.get(opt, 0) / total) if total else 0.0
        deficits[opt] = target_share - current_share

    best = max(deficits.values())
    candidates = [opt for opt, d in deficits.items() if abs(d - best) < 1e-9]
    chosen = random.choice(candidates)

    counts[chosen] = counts.get(chosen, 0) + 1
    return chosen


def generate_person_variant() -> dict:
    """Kies de ingrediënten van het beeld via een persistente teller, zodat de
    werkelijke verdeling per dimensie naar config.IMAGE_DISTRIBUTION_TARGETS
    convergeert in plaats van puur toeval.

    Sinds 2026-11-21 gaat het niet meer alleen om de persoon maar ook om omgeving,
    camerastandpunt en licht. Daarvoor schreef de prompt één vast decor voor (licht
    kantoor met schermen) en een lange, vaste beschrijving van uiterlijk en
    kleding; het beeldmodel maakte daar steeds hetzelfde beeld van.

    Post: dict met keys people, gender, scene_population, ethnicity,
          mention_ethnicity, style en light. gender en scene_population
          zijn afgeleid van people (voor de sekse-check en describe_variant).
          De teller in IMAGE_DISTRIBUTION_FILE is bijgewerkt.
    """
    state = _load_distribution_state()
    targets = IMAGE_DISTRIBUTION_TARGETS

    people = _pick_balanced("people", targets["people"], state)
    ethnicity = _pick_balanced("ethnicity", targets["ethnicity"], state)
    style = _pick_balanced("style", targets["style"], state)
    # De omgeving wordt sinds 2026-12-24 niet meer geloot: Claude kiest een plek
    # die bij het artikel hoort (zie build_scene_instruction()).
    light = _pick_balanced("light", targets["light"], state)

    _save_distribution_state(state)

    gender, scene_population = _PEOPLE_DERIVED[people]
    variant = {
        "people": people,
        "gender": gender,
        "scene_population": scene_population,
        "ethnicity": ethnicity,
        # Losse toggle, niet in de teller: noem de afkomst alleen bij een solo-persoon.
        "mention_ethnicity": random.random() < IMAGE_MENTION_ETHNICITY_PROBABILITY,
        "style": style,
        "light": light,
    }
    logger.info("Beeldvariant gekozen: %s", describe_variant(variant))
    return variant


# people → (gender, scene_population). gender is wat de sekse-check toetst.
_PEOPLE_DERIVED = {
    "woman_solo": ("a woman", "solo"),
    "women_group": ("a woman", "group"),
    "mixed_group": ("mixed", "group"),
    "man_solo": ("a man", "solo"),
    "none": ("", "none"),
}

_PEOPLE_LABELS = {
    "woman_solo": "vrouw",
    "women_group": "vrouwen",
    "mixed_group": "gemengde groep",
    "man_solo": "man",
    "none": "geen mensen",
}

# Openingszinnen van de prompt (2026-12-20, op verzoek): elk nieuwsbeeld begint als
# portret van één jonge vrouw; het artikel komt pas daarna, als één detail. Claude
# mag haar, kleding en details aanpassen aan omgeving en artikel, maar houdt deze
# opbouw en toon aan. "adult" blijft er bewust in staan (zie CLAUDE.md).
_PORTRAIT_STYLES = {
    "candid": (
        "Candid natural light portrait of a breathtaking young adult woman in her "
        "mid-20s, captivating eyes looking into the lens, effortless messy hair, "
        "minimal no-makeup look, natural freckles, glowing skin, wearing a simple "
        "white linen tank top"
    ),
    "outdoor": (
        "Natural outdoor photo of a gorgeous fit young adult woman in her early 20s, "
        "sun-kissed skin, wet tousled hair after swimming, warm genuine smile, "
        "natural beauty without makeup, wearing a casual"
    ),
    "intimate": (
        "Intimate candid portrait of a stunning young adult woman in her 20s, soft "
        "alluring smile, warm brown eyes, natural wavy hair falling over her "
        "shoulders, wearing a casual off-shoulder knit sweater"
    ),
}
# Groepsvariant van dezelfde openingen (2026-12-24, op verzoek): zelfde toon en
# opbouw, maar twee of drie vrouwen. Sleutels gelijk aan _PORTRAIT_STYLES, zodat de
# stijlteller voor beide geldt.
_GROUP_PORTRAIT_STYLES = {
    "candid": (
        "Candid natural light group portrait of three breathtaking young adult women "
        "in their mid-20s, captivating eyes looking into the lens, effortless messy "
        "hair, minimal no-makeup looks, natural freckles, glowing skin, wearing "
        "simple white and neutral linen tops"
    ),
    "outdoor": (
        "Natural outdoor photo of three gorgeous fit young adult women in their early "
        "20s, sun-kissed skin, wet tousled hair after swimming, warm genuine smiles, "
        "natural beauty without makeup, wearing casual"
    ),
    "intimate": (
        "Intimate candid portrait of two stunning young adult women in their 20s, soft "
        "alluring smiles, warm eyes, natural wavy hair falling over their shoulders, "
        "wearing casual off-shoulder knit sweaters"
    ),
}
# Gemengde groep (2026-12-24, op verzoek): zelfde openingen, maar met precies één
# man, die bewust in de minderheid en niet in het middelpunt staat.
_MIXED_PORTRAIT_STYLES = {
    "candid": (
        "Candid natural light group portrait of three breathtaking young adult women "
        "in their mid-20s and one young adult man, captivating eyes looking into the "
        "lens, effortless messy hair, minimal no-makeup looks, natural freckles, "
        "glowing skin, wearing simple white and neutral linen tops"
    ),
    "outdoor": (
        "Natural outdoor photo of three gorgeous fit young adult women in their early "
        "20s and one young adult man, sun-kissed skin, wet tousled hair after "
        "swimming, warm genuine smiles, natural beauty without makeup, wearing casual"
    ),
    "intimate": (
        "Intimate candid portrait of three stunning young adult women in their 20s and "
        "one young adult man, soft alluring smiles, warm eyes, natural wavy hair "
        "falling over their shoulders, wearing casual knit sweaters"
    ),
}
_LIGHTS = {
    "daylight": "soft natural daylight",
    "golden": "warm golden-hour sunlight",
    "evening": "warm indoor evening light",
    "dusk": "dusk, with the last daylight and colourful lights coming on",
    "overcast": "bright overcast daylight",
}
_STYLE_LABELS = {
    "candid": "candid portret", "outdoor": "buitenportret", "intimate": "intiem portret",
}
_LIGHT_LABELS = {
    "daylight": "daglicht", "golden": "gouden uur", "evening": "avondlicht",
    "dusk": "schemering", "overcast": "bewolkt",
}


def describe_variant(variant: dict) -> str:
    """Vat de gekozen variant samen als leesbare regel (log + mail)."""
    people = variant.get("people")
    parts = [_PEOPLE_LABELS.get(people, variant.get("gender", "?"))]
    if people != "none":
        if variant.get("scene_population") == "solo" and variant.get("mention_ethnicity"):
            parts.append(variant.get("ethnicity", ""))
    for key, labels in (("style", _STYLE_LABELS), ("light", _LIGHT_LABELS)):
        if variant.get(key):
            parts.append(labels.get(variant[key], variant[key]))
    return " · ".join(p for p in parts if p)


def build_person_instruction(variant: dict) -> str:
    """Eén korte zin over wie er in beeld is.

    Bewust kort: een opsomming van huid, make-up, figuur en kleding gaf elke vrouw
    hetzelfde gezicht en dezelfde outfit. De sekse moet er wél letterlijk in
    blijven staan: een genderloze "colleague" wordt bij het beeldmodel een man
    (zie _enforce_person_in_prompt()).
    """
    people = variant.get("people", "none")
    ethnicity = variant.get("ethnicity", "")
    if people == "man_solo" and ethnicity == "Latina":
        ethnicity = "Latino"
    eth = f", {ethnicity}" if variant.get("mention_ethnicity") and ethnicity else ""
    if people == "woman_solo":
        return (f"People: one attractive adult Gen Z woman{eth}, dressed for the "
                "setting. Call her literally \"a woman\".")
    if people == "man_solo":
        return (f"People: one adult Gen Z man{eth}, dressed for the setting. "
                "Call him literally \"a man\".")
    if people == "women_group":
        return ("People: two or three attractive adult Gen Z women, of "
                "varied backgrounds, dressed for the setting. Call them literally "
                "\"women\"; no men in the frame.")
    if people == "mixed_group":
        return ("People: a small mixed group of two to four adult Gen Z women and "
                "men, of varied backgrounds, dressed for the setting. Name both "
                "the women and the men explicitly.")
    return ("People: none. Show the product, device, object or place itself, "
            "without any people.")


def build_scene_instruction(variant: dict) -> str:
    """Omgeving en licht.

    De omgeving komt sinds 2026-12-24 uit het artikel (op verzoek): een plek waar
    het nieuws zich afspeelt of waar het over gaat, in plaats van een geloot decor
    dat er los van stond. Een buitenportret blijft buiten, anders krijg je de
    natte haren van de opening in een serverruimte.
    """
    outdoor = variant.get("style") == "outdoor"
    return (
        "Setting: place the scene in a real, specific location that belongs to this news "
        "story: where it happens, or where the product, service or development it "
        "is about is made, used or felt. Describe that place in a few concrete "
        "words. Avoid a generic office unless the story is truly about office work. "
        + ("The setting must be outdoors. " if outdoor else "")
        + f"Light: {_LIGHTS.get(variant.get('light'), _LIGHTS['daylight'])}."
    )


def _recent_images(state: dict) -> list[str]:
    return [r for r in state.get("recent", []) if isinstance(r, str)][-IMAGE_RECENT_MEMORY:]


def _remember_image(prompt: str, variant: dict) -> None:
    """Zet een korte samenvatting van dit beeld in het geheugen, zodat de volgende
    prompt er bewust van afwijkt (de teller alleen zorgt niet dat het onderwerp en
    de compositie verschillen)."""
    state = _load_distribution_state()
    words = prompt.split()
    gist = " ".join(words[:25]) + ("…" if len(words) > 25 else "")
    recent = _recent_images(state) + [f"[{describe_variant(variant)}] {gist}"]
    state["recent"] = recent[-IMAGE_RECENT_MEMORY:]
    _save_distribution_state(state)


# Woordpatronen om te toetsen of de gekozen sekse écht in de prompt staat.
# \b voorkomt dat "man" matcht binnen "woman"/"human" en "men" binnen "women".
_WOMEN_RE = r"\bwom[ae]n\b"
_MEN_RE = r"\b(?:man|men|male|males)\b"


def _enforce_person_in_prompt(prompt: str, variant: dict) -> str:
    """Garandeer dat de gekozen sekse daadwerkelijk in de prompt staat.

    Claude liet de sekse eerder in bijna de helft van de group-prompts weg, waarna
    het beeldmodel er mannen van maakte. Dit is het deterministische vangnet.
    Styling en kleding worden hier sinds 2026-11-21 níét meer bijgeplakt: dat
    maakte de prompts lang en eenvormig.

    Pre:  variant is niet leeg (bij een gevoelig onderwerp niet aanroepen)
    Post: prompt met, indien ontbrekend, een korte persoonszin erachter
    """
    if not variant:
        return prompt
    people = variant.get("people")
    has_women = re.search(_WOMEN_RE, prompt, re.IGNORECASE)
    has_men = re.search(_MEN_RE, prompt, re.IGNORECASE)
    addition = ""

    if people == "woman_solo" and not has_women:
        addition = " The person in the scene is an attractive adult Gen Z woman."
    elif people == "man_solo" and not has_men:
        addition = " The person in the scene is an adult Gen Z man."
    elif people == "women_group":
        if not has_women:
            addition = " All the people in the scene are adult Gen Z women."
        # Altijd afbakenen: anders zet het model er "a colleague" (= een man) bij.
        addition += " No men appear anywhere in the frame."
    elif people == "mixed_group":
        if not (has_women and has_men):
            addition = " The group is three adult Gen Z women and one adult Gen Z man."
        # Altijd afbakenen: de man blijft in de minderheid en aan de rand.
        addition += " Only one man appears, at the side; the women are the focus."
    elif people == "none" and (has_women or has_men):
        logger.warning("Variant zonder mensen, maar de prompt noemt toch iemand")

    if people != "none" and not re.search(r"\badult\b", prompt + addition, re.IGNORECASE):
        addition += " Everyone in the frame is an adult in their twenties."
        logger.warning("'adult' ontbrak in de prompt, aangevuld")

    if addition.strip() and not addition.strip().startswith(("No men", "Only one man", "Everyone")):
        logger.warning("Sekse ontbrak in de prompt (%s), aangevuld", describe_variant(variant))

    # Zelfde vangnet voor de afkomst: in de proef van 2026-11-21 liet Claude
    # "Black" weg en werd het een witte vrouw.
    ethnicity = variant.get("ethnicity", "")
    if people == "man_solo" and ethnicity == "Latina":
        ethnicity = "Latino"
    if (variant.get("mention_ethnicity") and people in ("woman_solo", "man_solo")
            and ethnicity and ethnicity.lower() not in prompt.lower()):
        addition += f" The {'woman' if people == 'woman_solo' else 'man'} is {ethnicity}."
        logger.info("Afkomst ontbrak in de prompt, aangevuld: %s", ethnicity)
    return prompt.rstrip() + addition if addition else prompt


# Clausules over tekst in beeld horen er niet meer in (2026-08-11, op verzoek).
# De instructie alleen is niet genoeg: "no text or lettering" is zo'n
# standaardzin in beeldprompts dat Claude hem uit zichzelf terugzet — hij dook
# meteen weer op in de eerste prompt ná het schrappen. Vandaar deze
# deterministische nabewerking, in de lijn van _enforce_person_in_prompt().
_NO_TEXT_CLAUSE = re.compile(
    r"\b(?:no|without any|without|avoid(?:ing)?|free of|excluding)\b"
    r"[^,.;]{0,40}?\b(?:text|lettering|typography|wording|writing|captions|"
    r"letters|words)\b[^,.;]{0,40}",
    re.IGNORECASE,
)


def _strip_no_text_clause(prompt: str) -> str:
    """Haal 'geen tekst in beeld'-clausules uit een gegenereerde prompt.

    Pre:  prompt is de door Claude geschreven beeldprompt
    Post: dezelfde prompt zonder die clausules, met opgeruimde leestekens.
          Raakt niets anders aan; wat er niet in staat wordt niet gemist.
    """
    cleaned = _NO_TEXT_CLAUSE.sub("", prompt)
    # Opruimen wat het knippen achterlaat: dubbele scheidingstekens en een
    # voegwoord dat ineens nergens meer naar verwijst ("..., and.").
    cleaned = re.sub(r"([;:])\s*,", r"\1", cleaned)
    cleaned = re.sub(r",\s*(?=[,;.])", "", cleaned)
    cleaned = re.sub(r"\b(?:and|with|plus|as well as)\s*(?=[.;,]|$)", "", cleaned,
                     flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+([,.;])", r"\1", cleaned)
    cleaned = re.sub(r"([;,])\s*\.", ".", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.strip(" ,;")
    if cleaned and not cleaned.endswith("."):
        cleaned += "."
    if cleaned != prompt.strip(" ,;"):
        logger.info("Tekst-uitsluiting uit de prompt gehaald")
    return cleaned


def generate_image_prompt(title: str, article_text: str) -> tuple[str, dict, bool]:
    """Ask Claude for an image prompt.

    Sinds 2026-12-20 (op verzoek) is elk nieuwsbeeld een portret van één jonge
    vrouw dat begint met een van de openingen uit _PORTRAIT_STYLES; het artikel
    komt erin als één concreet detail. Er is geen aparte stijl meer voor gevoelige
    onderwerpen — ook een artikel over geweld of misbruik krijgt dit beeld.

    Pre:  claude CLI is available; title is non-empty
    Post: returns (prompt_text, variant, False). Het derde element bestaat nog
          voor de aanroepers; het was de vlag van de verwijderde gevoeligheidscheck.
    """
    variant = generate_person_variant()
    recent = _recent_images(_load_distribution_state())
    recent_block = (
        "Make it clearly different in pose, clothing and article detail from these "
        "recent images (the setting follows the article, so it may repeat only if "
        "the story calls for it):\n" + "\n".join(f"- {r}" for r in recent) + "\n\n"
    ) if recent else ""

    if variant.get("people") == "woman_solo":
        opener = _PORTRAIT_STYLES.get(variant.get("style"), _PORTRAIT_STYLES["candid"])
        eth = variant.get("ethnicity", "") if variant.get("mention_ethnicity") else ""
        subject = (
            "Start the prompt with this opening and keep its wording, structure "
            "and tone; you may only adapt the clothing and small details so they "
            f"suit the setting:\n\"{opener} ...\"\n"
            + (f"She is {eth}; say so in the prompt.\n" if eth else "")
            + "She stays the clear focal point. Call her literally \"a woman\".\n"
        )
    elif variant.get("people") == "women_group":
        opener = _GROUP_PORTRAIT_STYLES.get(variant.get("style"), _GROUP_PORTRAIT_STYLES["candid"])
        subject = (
            "Start the prompt with this opening and keep its wording, structure "
            "and tone; you may only adapt the clothing and small details so they "
            f"suit the setting:\n\"{opener} ...\"\n"
            "The women are of varied backgrounds. They stay the clear focal point, "
            "together in one natural moment. Call them literally \"women\"; no men "
            "in the frame.\n"
        )
    elif variant.get("people") == "mixed_group":
        opener = _MIXED_PORTRAIT_STYLES.get(variant.get("style"), _MIXED_PORTRAIT_STYLES["candid"])
        subject = (
            "Start the prompt with this opening and keep its wording, structure "
            "and tone; you may only adapt the clothing and small details so they "
            f"suit the setting:\n\"{opener} ...\"\n"
            "They are of varied backgrounds. There is exactly ONE man: he stands at "
            "the side, slightly behind the women, never in the centre. The women are "
            "the clear focal point. Name the women and the man explicitly.\n"
        )
    else:
        subject = build_person_instruction(variant) + "\n"

    instruction = (
        "Return a single JSON field:\n"
        "\"prompt\": two or three English sentences (max 90 words) for a "
        "photorealistic photo to accompany this tech news article.\n"
        f"{subject}"
        f"{build_scene_instruction(variant)}\n"
        "After the portrait, tie the photo to the article with ONE concrete, "
        "natural detail: something she (or one of them) holds or uses, or "
        "something in the surroundings. Do not show her staring at a dashboard or screen unless the "
        "story is really about software or an app.\n"
        "Where it fits, hint at the brand through colour or product design. "
        "Do NOT add any clause about text, lettering or watermarks; text in the "
        "image is acceptable and must not be excluded. "
        "Note: if the article refers to AI or language 'models', "
        "this means LLM/AI models, not fashion or photo models.\n\n"
        f"{recent_block}"
        f"Article title: {title}\n"
        f"Article text:\n{article_text[:1000]}\n\n"
        "Respond with only valid JSON, no markdown fences."
    )
    raw = _call_claude(instruction, timeout=60)
    try:
        # Zie generate_editorial_image_prompt: json.loads() struikelt over
        # ```json-fences en stuurde dan de ruwe tekst als prompt naar FAL.ai.
        data = _extract_json(raw)
        if isinstance(data, dict) and data.get("prompt"):
            prompt = data["prompt"]
        else:
            raise ValueError("geen 'prompt'-veld")
    except Exception:
        logger.warning("Claude returned non-JSON for image prompt, using raw text")
        prompt = raw
    prompt = _strip_no_text_clause(_enforce_person_in_prompt(prompt, variant))
    _remember_image(prompt, variant)
    return prompt, variant, False


# Vaste beeldtaal voor editorials, door de redactie vastgesteld. Alleen het
# thema wisselt per stuk; de rest van de vorm staat bewust vast zodat editorials
# als serie herkenbaar zijn en niet per stuk een andere stijl krijgen.
# De uitsluitingen achteraan stonden vroeger in _EDITORIAL_NEGATIVE_PROMPT en
# deden dus niets — flux/dev kent het veld niet. Nu onderdeel van de template.
_EDITORIAL_IMAGE_TEMPLATE = (
    "Editorial photograph, conceptual composition representing {thema}, "
    "dramatic side lighting, high contrast, moody atmosphere, shallow depth of field, "
    "shot on 35mm film, photojournalistic style, muted color palette with one bold accent color, "
    "subtle tension in composition, no watermarks, "
    "professional editorial photography, 4k detail, realistic textures. "
    "Not a cartoon, not an illustration, not a 3d render; no oversaturated "
    "colours, no distorted hands or extra limbs, nothing low-quality or blurry."
)


def generate_editorial_image_prompt(title: str, editorial_text: str) -> str:
    """Vult het vaste editorial-beeldsjabloon met het thema van dít stuk.

    Bewust anders dan generate_image_prompt(): daar schrijft Claude de hele
    prompt, hier alleen het onderwerp. De beeldtaal (zijlicht, hoog contrast,
    35mm, gedempt palet met één accentkleur) ligt vast, zodat editorials als
    serie herkenbaar blijven — en zodat de "bright, optimistic" toon van
    de nieuwsprompt, die een kritisch stuk ondermijnt, hier niet kan terugkomen.

    Pre:  claude CLI is beschikbaar; title is niet-leeg
    Post: ingevulde prompt; bij een onbruikbaar antwoord valt het thema terug op
          de titel, zodat er altijd een werkbare prompt uitkomt
    """
    instruction = (
        "Return a single JSON field:\n"
        "\"thema\": a short English noun phrase (maximum 12 words) naming the "
        "CONCEPT this Dutch opinion piece argues about — not a description of a "
        "photograph, not a sentence, and not the news event itself. It will be "
        "inserted into a fixed image prompt after the words 'conceptual "
        "composition representing'. "
        "Name what is at stake: the people, workplaces, institutions or "
        "infrastructure the argument is about. Avoid brand names, product names "
        "and stock-photo clichés (handshakes, glowing holograms, robot hands, "
        "people pointing at charts). "
        "Note: if the piece refers to AI or language 'models', this means LLM/AI "
        "models, not fashion or photo models.\n\n"
        f"Editorial title: {title}\n"
        f"Editorial text:\n{editorial_text[:1500]}\n\n"
        "Respond with only valid JSON, no markdown fences."
    )
    thema = ""
    try:
        # _extract_json i.p.v. json.loads: Claude verpakt het antwoord regelmatig
        # in ```json-fences, en dan zou de ruwe tekst mét fences in de prompt
        # belanden.
        data = _extract_json(_call_claude(instruction, timeout=60))
        if isinstance(data, dict):
            thema = str(data.get("thema", "")).strip()
    except Exception as exc:
        logger.warning("Thema voor editorial-beeld bepalen mislukt: %s", exc)

    if not thema:
        logger.warning("Geen bruikbaar thema — terugval op de titel")
        thema = title

    return _EDITORIAL_IMAGE_TEMPLATE.format(thema=thema)


def generate_image_for_editorial(
    title: str,
    editorial_text: str,
    dest_path: str,
    dry_run: bool = False,
) -> Optional[str]:
    """Genereer het beeld bij een editorial: prompt via Claude, beeld via de provider.

    Pre:  title is niet-leeg; dest_path is schrijfbaar
    Post: dest_path bij succes, None bij elke fout of in dry-run. Krijgt hetzelfde
          AI-label als nieuwsbeelden — een editorial is niet minder AI-gegenereerd.
    """
    if dry_run:
        logger.info("[DRY RUN] Zou editorial-afbeelding genereren voor: %s", title)
        return None
    try:
        logger.info("Editorial-beeldprompt genereren via Claude voor: %s", title)
        image_prompt = generate_editorial_image_prompt(title, editorial_text)
        logger.info("Gegenereerde editorial-prompt: %s", image_prompt)

        result = generate_provider_image(image_prompt, dest_path)
        if result:
            add_ai_label(dest_path)
        return result
    except ImageProviderError:
        # Configuratiefout, geen mislukt beeld — niet wegmoffelen als "geen beeld".
        raise
    except Exception as exc:
        logger.error("Editorial-afbeelding genereren mislukt voor '%s': %s", title, exc)
        return None


def fetch_brand_logo(brand_domain: str, dest_path: str) -> str | None:
    """Fetch a brand logo and save it to dest_path.

    Tries DuckDuckGo icons, then Google favicon service as fallback.
    Pre:  brand_domain is a valid domain string (e.g. 'apple.com')
    Post: returns dest_path on success, None if logo not found or fetch fails
    """
    sources = [
        f"https://www.google.com/s2/favicons?domain={brand_domain}&sz=128",
        f"https://icons.duckduckgo.com/ip3/{brand_domain}.ico",
    ]
    for url in sources:
        try:
            resp = requests.get(url, timeout=10, allow_redirects=True)
            content_type = resp.headers.get("content-type", "")
            if resp.status_code == 200 and content_type.startswith("image"):
                with open(dest_path, "wb") as f:
                    f.write(resp.content)
                logger.info("Brand logo fetched for %s from %s", brand_domain, url)
                return dest_path
        except Exception as exc:
            logger.warning("Logo fetch failed for %s (%s): %s", brand_domain, url, exc)
    logger.warning("No logo found for %s", brand_domain)
    return None


def composite_logo(image_path: str, logo_path: str) -> None:
    """Overlay a brand logo in the bottom-right corner of an image, in-place.

    Pre:  image_path and logo_path are valid image files
    Post: image_path overwritten with logo composited at bottom-right;
          logo is 80px tall with a white rounded background; silent on failure
    """
    try:
        base = Image.open(image_path).convert("RGBA")
        logo = Image.open(logo_path).convert("RGBA")

        # Resize logo to 80px tall, preserve aspect ratio
        logo_h = 80
        logo_w = int(logo.width * logo_h / logo.height)
        logo = logo.resize((logo_w, logo_h), Image.LANCZOS)

        # White pill background with padding
        pad = 12
        bg_w, bg_h = logo_w + pad * 2, logo_h + pad * 2
        bg = Image.new("RGBA", (bg_w, bg_h), (255, 255, 255, 0))
        mask = Image.new("L", (bg_w, bg_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, bg_w - 1, bg_h - 1], radius=12, fill=220
        )
        bg.putalpha(mask)
        bg.paste(logo, (pad, pad), logo)

        # Bottom-right with 16px margin
        margin = 16
        x = base.width - bg_w - margin
        y = base.height - bg_h - margin
        base.paste(bg, (x, y), bg)

        base.convert("RGB").save(image_path, "JPEG", quality=92)
        logger.info("Brand logo composited onto image")
    except Exception as exc:
        logger.warning("Logo compositing failed: %s", exc)


def add_ai_label(image_path: str) -> None:
    """Overlay a small 'AI gegenereerd' label in the bottom-left corner, in-place.

    Pre:  image_path is a valid image file
    Post: image_path overwritten with label at bottom-left; silent on failure
    """
    try:
        base = Image.open(image_path).convert("RGBA")

        label = "AI gegenereerd"
        font_size = 16
        try:
            font = ImageFont.truetype(
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", font_size
            )
        except Exception:
            font = ImageFont.load_default()

        draw_tmp = ImageDraw.Draw(base)
        bbox = draw_tmp.textbbox((0, 0), label, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]

        pad_x, pad_y = 10, 6
        bg_w = text_w + pad_x * 2
        bg_h = text_h + pad_y * 2
        margin = 16
        x = margin
        y = base.height - bg_h - margin

        # Light grey semi-transparent pill background
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        ImageDraw.Draw(overlay).rounded_rectangle(
            [x, y, x + bg_w, y + bg_h],
            radius=6,
            fill=(220, 220, 220, 210),
        )
        base = Image.alpha_composite(base, overlay)

        ImageDraw.Draw(base).text(
            (x + pad_x, y + pad_y - bbox[1]),
            label,
            font=font,
            fill=(80, 80, 80, 255),
        )

        base.convert("RGB").save(image_path, "JPEG", quality=92)
        logger.info("AI-label toegevoegd aan afbeelding")
    except Exception as exc:
        logger.warning("AI-label toevoegen mislukt: %s", exc)


def generate_provider_image(
    prompt: str, dest_path: str, used_out: Optional[dict] = None
) -> Optional[str]:
    """Genereer het beeld via de ingestelde provider (IMAGE_PROVIDER).

    Elke provider krijgt zijn eigen `prompt_suffix` achter de prompt geplakt,
    voor eigenaardigheden van zijn model (Nano Banana verwerkt merklogo's
    subtiel in het beeld). Dat gebeurt hier, op het laatste moment, zodat het
    voor álle promptvarianten geldt — nieuws, editorial en gevoelig onderwerp.

    Levert de primaire provider niets op, dan neemt `IMAGE_FALLBACK_PROVIDER`
    het over. **De suffix wordt dan opnieuw bepaald**, vanaf de kale prompt: de
    logo-instructie van Nano Banana mag niet meeliften naar flux/dev, want juist
    dáár komen er vervormde merktekens uit.

    Pre:  prompt is niet-leeg; dest_path is schrijfbaar
    Post: dest_path bij succes, None als álle providers falen. Is `used_out`
          meegegeven, dan staat daar onder key 'provider' de naam van de
          provider die het beeld écht maakte — de mail noemt die, en bij een
          keten is dat lang niet altijd de primaire. Raises ImageProviderError
          als IMAGE_PROVIDER onbekend is of de API-key van de primaire provider
          ontbreekt — dat is een configuratiefout die zichtbaar moet zijn, geen
          beeld dat toevallig niet lukte.
    """
    provider = _pick_primary_provider()
    result = _generate_with(provider, prompt, dest_path)
    if result:
        if used_out is not None:
            used_out["provider"] = provider.name
        return result

    # Keten: de gewone volgorde (IMAGE_PROVIDER + IMAGE_FALLBACK_PROVIDER),
    # zonder de provider die net al geprobeerd is.
    chain = tuple(p for p in (get_image_provider(),) + get_fallback_providers(get_image_provider().name)
                  if p.name != provider.name and not _budget_exhausted(p.name))
    if not chain:
        logger.error("Beeld mislukt bij %s en er is geen terugval ingesteld", provider.name)
        return None

    for fallback in chain:
        logger.warning("Beeld mislukt bij %s — terugval op %s", provider.name, fallback.name)
        result = _generate_with(fallback, prompt, dest_path)
        if result:
            logger.warning("Beeld alsnog gemaakt door terugvalprovider %s", fallback.name)
            if used_out is not None:
                used_out["provider"] = fallback.name
            return result
        provider = fallback  # volgende melding noemt de juiste voorganger

    logger.error("Geen enkele provider leverde een beeld (%s)",
                 " → ".join(p.name for p in chain))
    return None


def _paid_budget_left(name: str) -> Optional[float]:
    """Resterend budget (USD of de tegoedmunt) van een betaalde provider.

    Post: bedrag, of None als er geen budget bekend is (dan niet loten).
    """
    import budget_monitor as bm  # noqa: PLC0415 — alleen nodig bij loting
    try:
        if name == "fal":
            bal = bm.get_fal_balance()
            return bal["available"] if bal.get("success") else None
        if name == "nanobanana":
            from config import (GEMINI_CREDIT_CURRENCY, GEMINI_MONTHLY_BUDGET,  # noqa: PLC0415
                                GEMINI_PREPAID_CREDIT, GEMINI_USD_TO_EUR)
            if GEMINI_PREPAID_CREDIT:
                rate = GEMINI_USD_TO_EUR if GEMINI_CREDIT_CURRENCY == "EUR" else 1.0
                return GEMINI_PREPAID_CREDIT - bm.get_gemini_lifetime()["cost"] * rate
            if GEMINI_MONTHLY_BUDGET:
                from datetime import datetime  # noqa: PLC0415
                start = datetime.now(bm.CET).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                return GEMINI_MONTHLY_BUDGET - (bm.get_gemini_cost(start).get("cost") or 0)
    except Exception as exc:
        logger.warning("Budget van %s niet te bepalen: %s", name, exc)
    return None


def _budget_exhausted(name: str) -> bool:
    """True als een betaalde provider aantoonbaar door zijn budget heen is.

    Dan valt hij ook als terugval af (2026-12-20, op verzoek): liever een artikel
    zonder beeld dan over het budget heen. Een onbekend budget (FAL-API onbereikbaar,
    geen Gemini-tegoed ingesteld) blokkeert níét — dat is geen "op".
    """
    if name == "webgemini":
        return False
    left = _paid_budget_left(name)
    if left is not None and left < IMAGE_PAID_RESERVE:
        logger.warning("Terugval op %s dicht: budget op (nog %.2f over)", name, left)
        return True
    return False


def _pick_primary_provider():
    """Kies de provider voor de eerste poging.

    Zonder IMAGE_RANDOM_PAID: gewoon IMAGE_PROVIDER. Mét: willekeurig uit
    IMAGE_PROVIDER plus elke betaalde schakel uit IMAGE_FALLBACK_PROVIDER die nog
    meer dan IMAGE_PAID_RESERVE budget heeft. Een configuratiefout van
    IMAGE_PROVIDER blijft luid (get_image_provider() raist vóór de loting).
    """
    default = get_image_provider()
    if not IMAGE_RANDOM_PAID:
        return default
    candidates = [default]
    for raw in IMAGE_FALLBACK_PROVIDER.split(","):
        name = raw.strip().lower()
        if not name or name == default.name or name == "webgemini":
            continue
        left = _paid_budget_left(name)
        if left is None or left < IMAGE_PAID_RESERVE:
            logger.info("Loting: %s doet niet mee (budget over: %s)", name, left)
            continue
        try:
            candidates.append(get_image_provider(name))
        except ImageProviderError as exc:
            logger.warning("Loting: %s overgeslagen: %s", name, exc)
    choice = random.choice(candidates)
    logger.info("Beeldprovider geloot: %s (uit %s)", choice.name,
                ", ".join(c.name for c in candidates))
    return choice


def _generate_with(provider, prompt: str, dest_path: str) -> Optional[str]:
    """Eén poging bij één provider, met diens eigen promptaanvulling."""
    if provider.prompt_suffix:
        prompt = prompt.rstrip() + provider.prompt_suffix
        logger.info("Prompt aangevuld voor %s: %s", provider.name, prompt)
    return provider.generate_image(prompt, dest_path)


def generate_image_for_article(
    title: str,
    article_text: str,
    dest_path: str,
    dry_run: bool = False,
    variant_out: Optional[dict] = None,
    prompt_out: Optional[dict] = None,
) -> Optional[str]:
    """Generate an AI image for one article: prompt via Claude, image via the provider.

    Pre:  title is non-empty; dest_path is writable
    Post: returns dest_path on success, None on any failure or in dry-run.
          Als variant_out is meegegeven, wordt die gevuld met de gekozen
          persoonsvariant (gender/ethnicity/age). Als prompt_out is meegegeven,
          wordt die gevuld met de gegenereerde beeldprompt onder key 'prompt'.
    """
    if dry_run:
        logger.info("[DRY RUN] Zou afbeelding genereren voor: %s", title)
        return None
    try:
        logger.info("Afbeeldingsprompt genereren via Claude voor: %s", title)
        image_prompt, variant, _sensitive = generate_image_prompt(title, article_text)
        if variant_out is not None:
            variant_out.update(variant)
        if prompt_out is not None:
            prompt_out["prompt"] = image_prompt
        logger.info("Gegenereerde prompt: %s", image_prompt)

        used: dict = {}
        result = generate_provider_image(image_prompt, dest_path, used_out=used)
        if result:
            # Eerst het kale beeld wegzetten: add_ai_label() brandt het label
            # in-place in en daarna is het origineel onherstelbaar.
            stashed = stash_unlabeled(dest_path)
            add_ai_label(dest_path)
            # De mail noemt de provider die het beeld écht maakte; met een keten
            # is dat regelmatig niet de primaire.
            if prompt_out is not None:
                prompt_out["provider"] = used.get("provider", "")
                prompt_out["unlabeled"] = stashed or ""
        return result
    except ImageProviderError:
        # Configuratiefout, geen mislukt beeld — niet wegmoffelen als "geen beeld".
        raise
    except Exception as exc:
        logger.error("Afbeelding genereren mislukt voor '%s': %s", title, exc)
        return None
