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

    Post: dict met keys people, gender, scene_population, ethnicity, age,
          mention_ethnicity, setting, shot en light. gender en scene_population
          zijn afgeleid van people (voor de sekse-check en describe_variant).
          De teller in IMAGE_DISTRIBUTION_FILE is bijgewerkt.
    """
    state = _load_distribution_state()
    targets = IMAGE_DISTRIBUTION_TARGETS

    people = _pick_balanced("people", targets["people"], state)
    ethnicity = _pick_balanced("ethnicity", targets["ethnicity"], state)
    age_bucket = _pick_balanced("age_bucket", targets["age_bucket"], state)
    low, high = (int(part) for part in age_bucket.split("-"))
    age = random.randint(low, high)
    setting = _pick_balanced("setting", targets["setting"], state)
    shot = _pick_balanced("shot", targets["shot"], state)
    light = _pick_balanced("light", targets["light"], state)

    _save_distribution_state(state)

    gender, scene_population = _PEOPLE_DERIVED[people]
    variant = {
        "people": people,
        "gender": gender,
        "scene_population": scene_population,
        "ethnicity": ethnicity,
        "age": age,
        # Losse toggle, niet in de teller: noem de afkomst alleen bij een solo-persoon.
        "mention_ethnicity": random.random() < IMAGE_MENTION_ETHNICITY_PROBABILITY,
        "setting": setting,
        "shot": shot,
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

# Omgeving, camerastandpunt en licht: kort gehouden, zodat Claude zelf invult hóé
# het eruitziet. Lange vaste beschrijvingen leverden steeds hetzelfde beeld op.
_SETTINGS = {
    "home": "at home, in a lived-in kitchen or living room",
    "street": "outdoors on a city street or square",
    "transit": "on a train or tram, or in a station",
    "cafe": "in a café or coffee bar",
    "outdoors": "outside in nature: a park, a beach or a waterfront",
    "workshop": "in a workshop or makerspace with tools and hardware",
    "event": "at a stage, conference or live event",
    "lab": "in a research lab or server room",
    "office": "in an office or co-working space",
}
_SHOTS = {
    "closeup": "a close-up detail shot (hands, a device or an object)",
    "portrait": "a portrait-style shot centred on the main subject",
    "medium": "a medium shot",
    "wide": "a wide shot where the surroundings tell the story",
    "overhead": "seen from directly above",
    "low": "from a low angle",
}
_LIGHTS = {
    "daylight": "soft natural daylight",
    "golden": "warm golden-hour sunlight",
    "evening": "warm indoor evening light",
    "dusk": "dusk, with the last daylight and colourful lights coming on",
    "overcast": "bright overcast daylight",
}
_SETTING_LABELS = {
    "home": "thuis", "street": "straat", "transit": "trein/station", "cafe": "café",
    "outdoors": "buiten", "workshop": "werkplaats", "event": "evenement",
    "lab": "lab", "office": "kantoor",
}
_SHOT_LABELS = {
    "closeup": "close-up", "portrait": "portret", "medium": "halftotaal",
    "wide": "wijd", "overhead": "van boven", "low": "van laag",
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
        if variant.get("age"):
            parts.append(f"~{variant['age']} jr")
    for key, labels in (("setting", _SETTING_LABELS), ("shot", _SHOT_LABELS),
                        ("light", _LIGHT_LABELS)):
        if variant.get(key):
            parts.append(labels.get(variant[key], variant[key]))
    return " · ".join(p for p in parts if p)


def _age_words(age: int) -> str:
    """Leesbare leeftijdsaanduiding ('mid-twenties')."""
    decade = {1: "teens", 2: "twenties", 3: "thirties", 4: "forties"}.get(age // 10, "twenties")
    if age % 10 <= 3:
        return f"early {decade}"
    if age % 10 <= 6:
        return f"mid-{decade}"
    return f"late {decade}"


def build_person_instruction(variant: dict) -> str:
    """Eén korte zin over wie er in beeld is.

    Bewust kort: een opsomming van huid, make-up, figuur en kleding gaf elke vrouw
    hetzelfde gezicht en dezelfde outfit. De sekse moet er wél letterlijk in
    blijven staan: een genderloze "colleague" wordt bij het beeldmodel een man
    (zie _enforce_person_in_prompt()).
    """
    people = variant.get("people", "none")
    ages = _age_words(variant.get("age", 27))
    ethnicity = variant.get("ethnicity", "")
    if people == "man_solo" and ethnicity == "Latina":
        ethnicity = "Latino"
    eth = f", {ethnicity}" if variant.get("mention_ethnicity") and ethnicity else ""
    if people == "woman_solo":
        return (f"People: one attractive Gen Z woman in her {ages}{eth}, dressed "
                "for the setting. Call her literally \"a woman\".")
    if people == "man_solo":
        return (f"People: one man in his {ages}{eth}, dressed for the setting. "
                "Call him literally \"a man\".")
    if people == "women_group":
        return (f"People: two or three attractive Gen Z women in their {ages}, of "
                "varied backgrounds, dressed for the setting. Call them literally "
                "\"women\"; no men in the frame.")
    if people == "mixed_group":
        return (f"People: a small mixed group of two to four women and men in their "
                f"{ages}, of varied backgrounds, dressed for the setting. Name both "
                "the women and the men explicitly.")
    return ("People: none. Show the product, device, object or place itself, "
            "without any people.")


def build_scene_instruction(variant: dict) -> str:
    """Omgeving, camerastandpunt en licht als één regel."""
    return (
        f"Setting: {_SETTINGS.get(variant.get('setting'), _SETTINGS['office'])}. "
        f"Shot: {_SHOTS.get(variant.get('shot'), _SHOTS['medium'])}. "
        f"Light: {_LIGHTS.get(variant.get('light'), _LIGHTS['daylight'])}."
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
    age = variant.get("age")
    has_women = re.search(_WOMEN_RE, prompt, re.IGNORECASE)
    has_men = re.search(_MEN_RE, prompt, re.IGNORECASE)
    addition = ""

    if people == "woman_solo" and not has_women:
        addition = f" The person in the scene is an attractive woman around {age}."
    elif people == "man_solo" and not has_men:
        addition = f" The person in the scene is a man around {age}."
    elif people == "women_group":
        if not has_women:
            addition = f" All the people in the scene are women around {age}."
        # Altijd afbakenen: anders zet het model er "a colleague" (= een man) bij.
        addition += " No men appear anywhere in the frame."
    elif people == "mixed_group" and not (has_women and has_men):
        addition = f" The group includes both women and men around {age}."
    elif people == "none" and (has_women or has_men):
        logger.warning("Variant zonder mensen, maar de prompt noemt toch iemand")

    if addition.strip() and not addition.strip().startswith("No men"):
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


def is_sensitive_topic(title: str, article_text: str) -> bool:
    """Beoordeelt of de standaard beeldstijl ongepast is voor dit artikel.

    De nieuwsprompt dwingt "bright lighting and an optimistic mood" af en
    zet standaard een persoon centraal. Bij een artikel over bijvoorbeeld
    beeldmisbruik levert dat een opgewekte foto met een vrouw als middelpunt op
    — tone-deaf en mogelijk hervictimiserend. Deze check zet die twee dingen uit.

    Bewust een aparte, korte Claude-aanroep vóór de promptgeneratie: alleen zo
    weten we vóór generate_person_variant() of er een persoonsvariant nodig is,
    en blijft de teller in image_distribution.json eerlijk voor de artikelen die
    er wél een gebruiken.

    Pre:  claude CLI is beschikbaar
    Post: True alleen bij menselijk leed; gewoon negatief zakelijk nieuws
          (ontslagen, rechtszaken, boetes, storingen) telt niet mee. Bij twijfel
          of een fout: False — de guard mag de normale flow niet blokkeren.
    """
    instruction = (
        "Return a single JSON field:\n"
        "\"sensitive\": true or false. Answer true only if a bright, optimistic "
        "stock-style photo with a cheerful person as the focal subject would be "
        "tone-deaf, disrespectful or harmful for this news article — for example "
        "sexual abuse or image-based abuse, violence, death, war, terrorism, "
        "serious crime, exploitation, harassment, discrimination, child safety, "
        "or addiction. "
        "Answer false for ordinary technology, product, research, business or "
        "policy news, including negative business news such as layoffs, "
        "lawsuits, fines, outages or data breaches without personal harm.\n\n"
        f"Article title: {title}\n"
        f"Article text:\n{article_text[:1000]}\n\n"
        "Respond with only valid JSON, no markdown fences."
    )
    try:
        data = _extract_json(_call_claude(instruction, timeout=45))
        if isinstance(data, dict):
            return bool(data.get("sensitive", False))
    except Exception as exc:
        logger.warning("Gevoeligheidscheck mislukt (val terug op normale stijl): %s", exc)
    return False


# Wat vroeger in _SENSITIVE_NEGATIVE_PROMPT stond. fal-ai/flux/dev kent geen
# negative_prompt (staat niet in hun schema), dus daar deed het niets; flux volgt
# wél expliciete uitsluitingen in de prompt zelf — zo werkt "no text or
# lettering" in de andere varianten ook. Deterministisch aangehangen in plaats van via de
# Claude-instructie: die laat instructies vallen (zie _enforce_person_in_prompt).
_SENSITIVE_PROMPT_SUFFIX = (
    " Sober and restrained throughout: nobody in the frame is smiling, laughing, "
    "cheering or celebrating, there are no thumbs-up or triumphant gestures, no "
    "festive or party atmosphere, and no vibrant, saturated or upbeat colour "
    "palette."
)


def _build_sensitive_image_prompt(title: str, article_text: str) -> str:
    """Beeldprompt voor een gevoelig onderwerp: ingetogen en zonder slachtoffer.

    Post: de prompt eindigt altijd op _SENSITIVE_PROMPT_SUFFIX, ook wanneer
          Claude ongeldige JSON teruggaf en de ruwe tekst wordt gebruikt
    """
    instruction = (
        "Return a single JSON field:\n"
        "\"prompt\": A 2-sentence English prompt for a photorealistic image to "
        "accompany a news article about a sensitive or distressing subject. "
        "Be restrained and respectful. Do NOT make any person the cheerful focal "
        "subject, do not depict victims, distress, or anyone who could be read as "
        "a victim, and do not use bright or celebratory styling. "
        "Prefer a conceptual, understated scene — architecture, empty spaces, "
        "objects, institutional or infrastructural context — with neutral, even "
        "lighting and a calm, serious mood. "
        "Do NOT add any clause about text, lettering or watermarks; text in the "
        "image is acceptable and must not be excluded. "
        "Note: if the article refers to AI or language 'models', this means LLM/AI "
        "models, not fashion or photo models.\n\n"
        f"Article title: {title}\n"
        f"Article text:\n{article_text[:1000]}\n\n"
        "Respond with only valid JSON, no markdown fences."
    )
    raw = _call_claude(instruction, timeout=60)
    try:
        data = _extract_json(raw)
        if isinstance(data, dict) and data.get("prompt"):
            return _strip_no_text_clause(data["prompt"]).rstrip() + _SENSITIVE_PROMPT_SUFFIX
        raise ValueError("geen 'prompt'-veld")
    except Exception:
        logger.warning("Claude returned non-JSON for sensitive image prompt, using raw text")
        return _strip_no_text_clause(raw).rstrip() + _SENSITIVE_PROMPT_SUFFIX


def generate_image_prompt(title: str, article_text: str) -> tuple[str, dict, bool]:
    """Ask Claude for an image prompt.

    Pre:  claude CLI is available; title is non-empty
    Post: returns (prompt_text, persoonsvariant, is_sensitive). Bij een gevoelig
          onderwerp is de variant een lege dict: er wordt dan geen persoon
          voorgeschreven, en de teller in image_distribution.json blijft
          ongemoeid. mailer laat de 'Beeld-variant'-regel dan weg (falsy dict).
    """
    if is_sensitive_topic(title, article_text):
        logger.info("Gevoelig onderwerp gedetecteerd — ingetogen beeldstijl voor: %s", title)
        return _build_sensitive_image_prompt(title, article_text), {}, True

    variant = generate_person_variant()
    recent = _recent_images(_load_distribution_state())
    recent_block = (
        "Make it clearly different in subject and composition from these recent "
        "images:\n" + "\n".join(f"- {r}" for r in recent) + "\n\n"
    ) if recent else ""

    instruction = (
        "Return a single JSON field:\n"
        "\"prompt\": one or two English sentences (max 60 words) for a "
        "photorealistic editorial photo for this tech news article. Pick ONE "
        "concrete idea from the article and show it simply. Do not show people "
        "looking at a dashboard or screen unless the story is really about "
        "software or an app.\n"
        f"{build_scene_instruction(variant)} Mood: optimistic, never dark or gloomy. "
        "If these ingredients clash with each other or the story, choose the most "
        "natural combination.\n"
        f"{build_person_instruction(variant)}\n"
        "Where it fits, hint at the brand through colour or product design. "
        "Do NOT add any clause about text, lettering or watermarks; text in the "
        "image is acceptable and must not be excluded. "
        "Note: if the article refers to AI or language 'models', "
        "this means LLM/AI models, not fashion or photo models — do not let this "
        "influence how any people in the image are styled.\n\n"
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
    provider = get_image_provider()
    result = _generate_with(provider, prompt, dest_path)
    if result:
        if used_out is not None:
            used_out["provider"] = provider.name
        return result

    chain = get_fallback_providers(provider.name)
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

    logger.error(
        "Geen enkele provider leverde een beeld (%s)",
        " → ".join([get_image_provider().name] + [p.name for p in chain]),
    )
    return None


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
        # De sensitive-vlag stuurt hier niets meer aan: de ingetogen beeldtaal
        # zit sinds _SENSITIVE_PROMPT_SUFFIX in de prompt zelf, waar flux hem
        # ook echt leest.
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
