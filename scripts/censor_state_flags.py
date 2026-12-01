#!/usr/bin/env python3
"""
Fine-grained one-time text-censoring pipeline for jafekb/draw_flags:
1. Filters legacy/backend/data/all_flags/flags.json to National + US States + Canadian Provinces.
2. Strips literal <text> / <tspan> nodes from downloaded SVGs first (zero false positives).
3. Rasterizes to PNG and runs EasyOCR (handles curved/rotated seal text like Kentucky)
   with tight polygon masking filled using the local sampled background color.
4. Saves compact .webp images (~15-30 KB each) to frontend/public/flags_censored/
   and writes frontend/public/active_flags.json.
"""

import io
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

# import cairosvg
import resvg_py
import easyocr
import numpy as np
import requests
from PIL import Image, ImageDraw
from tqdm import tqdm

ROOT = Path(__file__).resolve().parent.parent
SRC_JSON = ROOT / "legacy" / "backend" / "data" / "all_flags" / "flags.json"
OUT_JSON = ROOT / "frontend" / "public" / "active_flags.json"
CENSOR_DIR = ROOT / "frontend" / "public" / "flags_censored"

US_STATES = {
    "Alabama",
    "Alaska",
    "Arizona",
    "Arkansas",
    "California",
    "Colorado",
    "Connecticut",
    "Delaware",
    "Florida",
    "Georgia",
    "Hawaii",
    "Idaho",
    "Illinois",
    "Indiana",
    "Iowa",
    "Kansas",
    "Kentucky",
    "Louisiana",
    "Maine",
    "Maryland",
    "Massachusetts",
    "Michigan",
    "Minnesota",
    "Mississippi",
    "Missouri",
    "Montana",
    "Nebraska",
    "Nevada",
    "New Hampshire",
    "New Jersey",
    "New Mexico",
    "New York",
    "North Carolina",
    "North Dakota",
    "Ohio",
    "Oklahoma",
    "Oregon",
    "Pennsylvania",
    "Rhode Island",
    "South Carolina",
    "South Dakota",
    "Tennessee",
    "Texas",
    "Utah",
    "Vermont",
    "Virginia",
    "Washington",
    "West Virginia",
    "Wisconsin",
    "Wyoming",
    "District of Columbia",
    "Washington, D.C.",
}

CA_PROVINCES = {
    "Alberta",
    "British Columbia",
    "Manitoba",
    "New Brunswick",
    "Newfoundland and Labrador",
    "Nova Scotia",
    "Ontario",
    "Prince Edward Island",
    "Quebec",
    "Saskatchewan",
    "Northwest Territories",
    "Nunavut",
    "Yukon",
}

HEADERS = {"User-Agent": "WhatsThatFlagQuizBot/1.0 (https://whatsthatflag.com)"}

VARIANT_RE = re.compile(
    r"\b(variant|ensign|standard|civil|naval|air\s+force|army|merchant|"
    r"government|vertical|reverse|obverse|unofficial|proposed|alternative|"
    r"construction|ratio|rotated|hapsburg|habsburg|imperial|royal|"
    r"presidential|monarchy|empire|kingdom|colonial|defaced|undefaced|"
    r"coat\s+of\s+arms|jack|banner|pennant|square|pantone|"
    r"1-2|2-3|3-2|3-5|5-8|various|official|century)\b",
    re.IGNORECASE,
)


def classify_group(flag: dict):
    name = (flag.get("name") or "").strip()
    cat = (flag.get("category") or "").lower()
    et = (flag.get("entity_type") or "").lower()

    if re.search(r"\(\d{3,4}|1[0-9]{3}|20[0-2][0-9]", name) or cat == "historical":
        return None
    if (
        re.search(r"\(state\)", name, re.IGNORECASE)
        or VARIANT_RE.search(name)
        or VARIANT_RE.search(et)
        or VARIANT_RE.search(cat)
    ):
        return None
    if name in US_STATES and (cat == "subdivision" or et == "state"):
        if name == "Georgia" and cat == "national":
            return "national"
        return "us_state"
    if name in CA_PROVINCES:
        return "ca_province"
    if cat == "national":
        return "national"
    return None


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def strip_svg_text_nodes(svg_bytes: bytes) -> tuple[bytes, bool]:
    """Remove literal <text> and <tspan> elements from SVG XML before rasterizing."""
    stripped = False
    try:
        root = ET.fromstring(svg_bytes)
        for parent in root.iter():
            for child in list(parent):
                tag = child.tag.split("}")[-1].lower()
                if tag in ("text", "tspan", "textpath"):
                    parent.remove(child)
                    stripped = True
        return ET.tostring(root, encoding="utf-8"), stripped
    except Exception:
        return svg_bytes, False


def sample_border_color(arr: np.ndarray, pts: list[tuple[int, int]]) -> tuple[int, int, int, int]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0 = max(0, min(xs) - 3)
    y0 = max(0, min(ys) - 3)
    x1 = min(arr.shape[1] - 1, max(xs) + 3)
    y1 = min(arr.shape[0] - 1, max(ys) + 3)
    patch = arr[y0 : y1 + 1, x0 : x1 + 1, :3]
    if patch.size == 0:
        return (24, 24, 27, 255)
    med = np.median(patch.reshape(-1, 3), axis=0).astype(int)
    return (int(med[0]), int(med[1]), int(med[2]), 255)


def censor_flag_image(url: str, out_path: Path, reader: easyocr.Reader) -> bool:
    resp = requests.get(url, headers=HEADERS, timeout=20)
    resp.raise_for_status()

    is_svg = url.lower().endswith(".svg") or b"<svg" in resp.content[:512].lower()
    stripped_xml = False
    if is_svg:
        cleaned_svg, stripped_xml = strip_svg_text_nodes(resp.content)
        png_bytes = resvg_py.svg_to_bytes(
            svg_string=cleaned_svg.decode("utf-8"),
            width=640,
        )
        img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    else:
        img = Image.open(io.BytesIO(resp.content)).convert("RGBA")
        if img.width > 640:
            new_h = int(round(img.height * (640 / img.width)))
            img = img.resize((640, new_h), Image.Resampling.LANCZOS)
    arr = np.array(img)

    # EasyOCR detects angled & curved text polygons cleanly
    results = reader.readtext(arr[:, :, :3], detail=1, paragraph=False)
    draw = ImageDraw.Draw(img)
    masked_ocr = False

    for bbox, text, conf in results:
        letters = re.sub(r"[^A-Za-z]", "", text or "")
        if len(letters) >= 2 and conf >= 0.25:
            pts = [(int(round(p[0])), int(round(p[1]))) for p in bbox]
            fill = sample_border_color(arr, pts)
            draw.polygon(pts, fill=fill)
            masked_ocr = True

    if stripped_xml or masked_ocr:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, format="WEBP", quality=82, method=6)
        return True
    return False


CUSTOM_FLAGS = [
    {
        "name": "Honduras",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Honduras",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/7/79/Flag_of_Honduras_%281949%E2%80%932022%2C_2026%E2%80%93present%29.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "North America",
        "color_coverage": {"light_blue": 0.5, "white": 0.5},
        "group": "national",
    },
    {
        "name": "Syria",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Syria",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Syria_(2025-).svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"green": 0.25, "white": 0.25, "black": 0.25, "red": 0.25},
        "group": "national",
    },
    {
        "name": "Afghanistan",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Afghanistan",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/5/5c/Flag_of_the_Taliban.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"white": 0.5, "black": 0.5},
        "group": "national",
    },
    {
        "name": "Palestine",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Palestine",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/0/00/Flag_of_Palestine.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"black": 0.25, "white": 0.25, "green": 0.25, "red": 0.25},
        "group": "national",
    },
    {
        "name": "Kosovo",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Kosovo",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Kosovo.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"blue": 0.33, "gold": 0.33, "white": 0.33},
        "group": "national",
    },
    {
        "name": "Taiwan",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Republic_of_China",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Republic_of_China.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"red": 0.33, "blue": 0.33, "white": 0.33},
        "group": "national",
    },
    {
        "name": "Hong Kong",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Hong_Kong",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Hong_Kong.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"red": 0.5, "white": 0.5},
        "group": "national",
    },
    {
        "name": "Macau",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Macau",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Macau.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Asia",
        "color_coverage": {"green": 0.33, "white": 0.33, "yellow": 0.33},
        "group": "national",
    },
    {
        "name": "Puerto Rico",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Puerto_Rico",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Puerto_Rico.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "North America",
        "color_coverage": {"red": 0.33, "white": 0.33, "blue": 0.33},
        "group": "national",
    },
    {
        "name": "Greenland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Greenland",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Greenland.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "North America",
        "color_coverage": {"white": 0.5, "red": 0.5},
        "group": "national",
    },
    {
        "name": "Faroe Islands",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Faroe_Islands",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/3/3c/Flag_of_the_Faroe_Islands.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"white": 0.33, "red": 0.33, "blue": 0.33},
        "group": "national",
    },
    {
        "name": "Scotland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Scotland",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/1/10/Flag_of_Scotland.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"blue": 0.5, "white": 0.5},
        "group": "national",
    },
    {
        "name": "Wales",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Wales",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Wales.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"white": 0.33, "green": 0.33, "red": 0.33},
        "group": "national",
    },
    {
        "name": "England",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_England",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_England.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"white": 0.5, "red": 0.5},
        "group": "national",
    },
    {
        "name": "Vatican City",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Vatican_City",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/b/b3/"
            "Flag_of_Vatican_City_%282023%E2%80%93present%29.svg"
        ),
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"yellow": 0.5, "white": 0.45, "gold": 0.05},
        "group": "national",
    },
    {
        "name": "Portugal",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Portugal",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Portugal.svg",
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"green": 0.38, "red": 0.56, "yellow": 0.06},
        "group": "national",
    },
    {
        "name": "United Kingdom",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_United_Kingdom",
        "wikipedia_image_url": "https://upload.wikimedia.org/wikipedia/commons/a/a5/Flag_of_the_United_Kingdom_%281-2%29.svg",
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"blue": 0.4, "red": 0.35, "white": 0.25},
        "group": "national",
    },
    {
        "name": "Ireland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Ireland",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Ireland.svg",
        "category": "national",
        "entity_type": "country",
        "continent": "Europe",
        "color_coverage": {"green": 0.33, "white": 0.34, "orange": 0.33},
        "group": "national",
    },
    {
        "name": "Réunion (Lö Mahavéli)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_R%C3%A9union",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Proposed_flag_of_R%C3%A9union_(VAR).svg",
        "category": "national",
        "entity_type": "country",
        "continent": "Africa",
        "color_coverage": {"blue": 0.45, "red": 0.30, "yellow": 0.25},
        "group": "national",
    },
    {
        "name": "Réunion (APDR)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_R%C3%A9union",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Proposed_flag_of_R%C3%A9union_(ARF).svg",
        "category": "national",
        "entity_type": "country",
        "continent": "Africa",
        "color_coverage": {
            "blue": 0.3,
            "white": 0.25,
            "red": 0.25,
            "yellow": 0.15,
            "green": 0.05,
        },
        "group": "national",
    },
    {
        "name": "San Francisco",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_San_Francisco",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_San_Francisco%2C_California.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.25, "gold": 0.25, "black": 0.25, "red": 0.25},
        "group": "city",
    },
    {
        "name": "San Francisco (Fog & Gold)",
        "wikipedia_url": "https://sffoggoldflag.com/",
        "wikipedia_image_url": "https://sffoggoldflag.com/cdn/shop/files/SFFogGoldFlag_2023Nov_3x5_f9d07567-b1d9-44c0-a7fc-cd4b38ba45ad.png?v=1706401528&width=1946",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"gold": 0.33, "gray": 0.33, "white": 0.33},
        "group": "city",
    },
    {
        "name": "Chicago",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Chicago",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Chicago,_Illinois.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.33, "light_blue": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "San Diego",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_San_Diego",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_San_Diego,_California.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"red": 0.33, "white": 0.33, "gold": 0.33},
        "group": "city",
    },
    {
        "name": "New York City",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_New_York_City",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_New_York_City.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.33, "white": 0.33, "orange": 0.33},
        "group": "city",
    },
    {
        "name": "Los Angeles",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Los_Angeles",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Los_Angeles,_California.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"green": 0.33, "yellow": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "Seattle",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Seattle",
        "wikipedia_image_url": "https://en.wikipedia.org/wiki/Special:FilePath/Flag_of_Seattle.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"light_blue": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Portland (OR)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Portland,_Oregon",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Portland,_Oregon.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"green": 0.25, "white": 0.25, "blue": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Denver",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Denver",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Denver,_Colorado.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.25, "red": 0.25, "white": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Austin",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Austin,_Texas",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Austin,_Texas.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.33, "blue": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "St. Louis",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_St._Louis",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_St._Louis,_Missouri.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"red": 0.25, "blue": 0.25, "white": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Philadelphia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Philadelphia",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Philadelphia,_Pennsylvania.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.5, "yellow": 0.5},
        "group": "city",
    },
    {
        "name": "Boston",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Boston",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Boston.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"light_blue": 0.5, "gold": 0.5},
        "group": "city",
    },
    {
        "name": "Indianapolis",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Indianapolis",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Indianapolis.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.33, "white": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "Phoenix",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Phoenix",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Phoenix,_Arizona.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"purple": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Amsterdam",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Amsterdam",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Amsterdam.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.33, "black": 0.33, "white": 0.33},
        "group": "city",
    },
    {
        "name": "Paris",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Paris",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Paris.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"blue": 0.5, "red": 0.5},
        "group": "city",
    },
    {
        "name": "City of London",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_City_of_London",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_City_of_London.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"white": 0.5, "red": 0.5},
        "group": "city",
    },
    {
        "name": "Berlin",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Berlin",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Berlin.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.33, "white": 0.33, "black": 0.33},
        "group": "city",
    },
    {
        "name": "Rome",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Rome",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Rome_(with_Lesser_Arms).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.5, "yellow": 0.5},
        "group": "city",
    },
    {
        "name": "Madrid",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Madrid",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Madrid_(city)_Spain.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"purple": 0.33, "white": 0.33, "gold": 0.33},
        "group": "city",
    },
    {
        "name": "Barcelona",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Barcelona",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Barcelona.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"white": 0.33, "red": 0.33, "yellow": 0.33},
        "group": "city",
    },
    {
        "name": "Vienna",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Vienna",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Vienna_(state).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Prague",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Prague",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Prague.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"yellow": 0.5, "red": 0.5},
        "group": "city",
    },
    {
        "name": "Budapest",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Budapest",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Budapest_(2011-).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.33, "white": 0.33, "green": 0.33},
        "group": "city",
    },
    {
        "name": "Lisbon",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Lisbon",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Lisbon.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"black": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Stockholm",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Stockholm",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Stockholm.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"blue": 0.5, "yellow": 0.5},
        "group": "city",
    },
    {
        "name": "Munich",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Munich",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Munich_(striped).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"black": 0.5, "yellow": 0.5},
        "group": "city",
    },
    {
        "name": "Antwerp",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Antwerp",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Antwerp_(City).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"red": 0.25, "white": 0.25, "blue": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Brussels",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Brussels-Capital_Region",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Brussels-Capital_Region.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Europe",
        "color_coverage": {"blue": 0.33, "yellow": 0.33, "white": 0.33},
        "group": "city",
    },
    {
        "name": "Tokyo",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Symbols_of_Tokyo",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Tokyo_Metropolis_(symbol).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"purple": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Kyoto",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Kyoto",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Kyoto_City.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"purple": 0.33, "white": 0.33, "gold": 0.33},
        "group": "city",
    },
    {
        "name": "Osaka",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Osaka",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Osaka,_Osaka.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"blue": 0.5, "white": 0.5},
        "group": "city",
    },
    {
        "name": "Seoul",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Seoul",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Seoul.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"white": 0.25, "blue": 0.25, "red": 0.25, "green": 0.25},
        "group": "city",
    },
    {
        "name": "Toronto",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Toronto",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Toronto,_Canada.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.33, "white": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "Montreal",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Montreal",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Montreal.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.25, "red": 0.25, "green": 0.25, "blue": 0.25},
        "group": "city",
    },
    {
        "name": "Vancouver",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Vancouver",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Vancouver.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.25, "blue": 0.25, "green": 0.25, "gold": 0.25},
        "group": "city",
    },
    {
        "name": "Mexico City",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Mexico_City",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Mexico_City%2C_Mexico.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.33, "white": 0.33, "gold": 0.33},
        "group": "city",
    },
    {
        "name": "Buenos Aires",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Buenos_Aires",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Bandera_de_la_Ciudad_de_Buenos_Aires.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "South America",
        "color_coverage": {"white": 0.33, "black": 0.33, "gold": 0.33},
        "group": "city",
    },
    {
        "name": "Rio de Janeiro",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Rio_de_Janeiro",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Bandeira_da_cidade_do_Rio_de_Janeiro.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "South America",
        "color_coverage": {"white": 0.33, "light_blue": 0.33, "red": 0.33},
        "group": "city",
    },
    {
        "name": "S\u00e3o Paulo",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_S%C3%A3o_Paulo",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Bandeira_da_cidade_de_S%C3%A3o_Paulo.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "South America",
        "color_coverage": {"white": 0.33, "red": 0.33, "black": 0.33},
        "group": "city",
    },
    {
        "name": "Sydney",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Sydney",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/City_of_Sydney_Flag.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Oceania",
        "color_coverage": {"white": 0.25, "blue": 0.25, "red": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Auckland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Auckland",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Auckland.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.25, "white": 0.25, "yellow": 0.25, "red": 0.25},
        "group": "city",
    },
    {
        "name": "Jerusalem",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Jerusalem",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Jerusalem.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"white": 0.33, "blue": 0.33, "yellow": 0.33},
        "group": "city",
    },
    {
        "name": "Zheleznogorsk",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Zheleznogorsk,_Krasnoyarsk_Krai",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Zheleznogorsk.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "Asia",
        "color_coverage": {"red": 0.33, "yellow": 0.33, "white": 0.33},
        "group": "city",
    },
    {
        "name": "Pocatello (1992\u20132017)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Pocatello,_Idaho",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Proud_To_Be_Pocatello_bandera.gif",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"purple": 0.25, "yellow": 0.25, "red": 0.25, "white": 0.25},
        "group": "city",
    },
    {
        "name": "Pocatello (2017\u2013present)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Pocatello,_Idaho",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Pocatello,_Idaho.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.25, "red": 0.25, "yellow": 0.25, "white": 0.25},
        "group": "city",
    },
    {
        "name": "Provo (1989\u20132015)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Provo,_Utah",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Provo,_Utah_(1989%E2%80%932015).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {
            "white": 0.17,
            "red": 0.17,
            "orange": 0.17,
            "yellow": 0.17,
            "green": 0.17,
            "blue": 0.17,
        },
        "group": "city",
    },
    {
        "name": "Provo (2015\u2013present)",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Provo,_Utah",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Provo,_Utah_(2015%E2%80%93).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"white": 0.25, "blue": 0.25, "green": 0.25, "yellow": 0.25},
        "group": "city",
    },
    {
        "name": "Wichita",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Wichita,_Kansas",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Wichita,_Kansas.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"red": 0.33, "white": 0.33, "blue": 0.33},
        "group": "city",
    },
    {
        "name": "Madison",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Madison,_Wisconsin",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Madison%2C_Wisconsin_(2018%E2%80%93present).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"light_blue": 0.33, "white": 0.33, "yellow": 0.33},
        "group": "city",
    },
    {
        "name": "Tulsa",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Tulsa,_Oklahoma",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Tulsa%2C_Oklahoma_(2018).svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.25, "yellow": 0.25, "red": 0.25, "white": 0.25},
        "group": "city",
    },
    {
        "name": "Reno",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Reno,_Nevada",
        "wikipedia_image_url": "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Reno,_Nevada.svg",
        "category": "city",
        "entity_type": "city",
        "continent": "North America",
        "color_coverage": {"blue": 0.33, "yellow": 0.33, "white": 0.33},
        "group": "city",
    },
]


def main():
    if not SRC_JSON.exists():
        raise FileNotFoundError(
            f"Could not find {SRC_JSON}. Move backend/ into legacy/backend/ first."
        )

    reader = easyocr.Reader(["en"], gpu=False, verbose=False)
    raw = json.loads(SRC_JSON.read_text(encoding="utf-8"))
    flags = raw.get("flags", [])

    seen = set()
    active = []
    for f in tqdm(flags):
        group = classify_group(f)
        if not group or not f.get("wikipedia_image_url"):
            continue
        key = (group, f["name"])
        if key in seen:
            continue
        seen.add(key)

        entry = dict(f)
        entry["group"] = group

        if group in ("us_state", "ca_province"):
            filename = f"{slugify(f['name'])}.webp"
            out_path = CENSOR_DIR / filename
            if out_path.exists():
                entry["censored_image_url"] = f"/flags_censored/{filename}"
                active.append(entry)
                continue
            try:
                if censor_flag_image(f["wikipedia_image_url"], out_path, reader):
                    entry["censored_image_url"] = f"/flags_censored/{filename}"
                    print(f"Censored: {f['name']}")
                else:
                    print(f"Clean (no text): {f['name']}")
            except Exception as exc:
                print(f"Skipped {f['name']} ({exc})")

        active.append(entry)

    for cf in tqdm(CUSTOM_FLAGS):
        entry = dict(cf)
        if entry.get("group") == "city":
            filename = f"{slugify(entry['name'])}.webp"
            out_path = CENSOR_DIR / filename
            if out_path.exists():
                entry["censored_image_url"] = f"/flags_censored/{filename}"
            else:
                try:
                    url = entry["wikipedia_image_url"]
                    if censor_flag_image(url, out_path, reader):
                        entry["censored_image_url"] = f"/flags_censored/{filename}"
                        print(f"Censored: {entry['name']}")
                except Exception as exc:
                    print(f"Skipped {entry['name']} ({exc})")
        key = (entry["group"], entry["name"])
        cf_wiki = (entry.get("wikipedia_url") or "").lower()
        idx = None
        for i, x in enumerate(active):
            x_wiki = (x.get("wikipedia_url") or "").lower()
            is_pal_alias = entry["name"] == "Palestine" and x["name"] == "State of Palestine"
            if (x["group"], x["name"]) == key or (cf_wiki and x_wiki == cf_wiki) or is_pal_alias:
                idx = i
                break
        if idx is not None:
            active[idx] = entry
        else:
            seen.add(key)
            active.append(entry)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(
        json.dumps({"flags": active}, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"Wrote {len(active)} active flags to {OUT_JSON}")


if __name__ == "__main__":
    main()
