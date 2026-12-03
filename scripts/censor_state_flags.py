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
    {
        "name": "Catalonia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Catalonia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Catalonia.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"yellow": 0.56, "red": 0.44},
        "group": "region",
    },
    {
        "name": "Basque Country",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Ikurri%C3%B1a",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Basque_Country.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"red": 0.5, "green": 0.25, "white": 0.25},
        "group": "region",
    },
    {
        "name": "Andalusia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Andalusia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Andaluc%C3%ADa.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"green": 0.65, "white": 0.35},
        "group": "region",
    },
    {
        "name": "Galicia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Galicia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Galician_flag.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.75, "light_blue": 0.25},
        "group": "region",
    },
    {
        "name": "Brittany",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Brittany",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Brittany_(Gwenn_ha_du).svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.5, "black": 0.5},
        "group": "region",
    },
    {
        "name": "Cornwall",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Saint_Piran%27s_Flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Cornwall.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"black": 0.75, "white": 0.25},
        "group": "region",
    },
    {
        "name": "Corsica",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Corsica",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Corsica.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.8, "black": 0.2},
        "group": "region",
    },
    {
        "name": "Sardinia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Sardinia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Sardinia.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.55, "red": 0.25, "black": 0.2},
        "group": "region",
    },
    {
        "name": "Sicily",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Sicily",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Sicily.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"red": 0.48, "yellow": 0.48, "brown": 0.04},
        "group": "region",
    },
    {
        "name": "Bavaria",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Bavaria",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Bavaria_(striped).svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.5, "light_blue": 0.5},
        "group": "region",
    },
    {
        "name": "Flanders",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Flanders",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Flanders.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"yellow": 0.7, "black": 0.25, "red": 0.05},
        "group": "region",
    },
    {
        "name": "Wallonia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Wallonia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Wallonia.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"yellow": 0.75, "red": 0.25},
        "group": "region",
    },
    {
        "name": "Isle of Man",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Isle_of_Man",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Isle_of_Man.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"red": 0.85, "white": 0.1, "yellow": 0.05},
        "group": "region",
    },
    {
        "name": "Jersey",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Jersey",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Jersey.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.65, "red": 0.3, "yellow": 0.05},
        "group": "region",
    },
    {
        "name": "Guernsey",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Guernsey",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Guernsey.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.65, "red": 0.25, "yellow": 0.1},
        "group": "region",
    },
    {
        "name": "Gibraltar",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Gibraltar",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Gibraltar.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.6, "red": 0.35, "yellow": 0.05},
        "group": "region",
    },
    {
        "name": "Åland Islands",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_%C3%85land",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_%C3%85land.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"blue": 0.6, "yellow": 0.25, "red": 0.15},
        "group": "region",
    },
    {
        "name": "Northern Ireland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Ulster_Banner",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Northern_Ireland_(1953%E2%80%931972).svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Europe",
        "color_coverage": {"white": 0.65, "red": 0.3, "yellow": 0.05},
        "group": "region",
    },
    {
        "name": "Guam",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Guam",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Guam.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.75, "red": 0.15, "white": 0.1},
        "group": "region",
    },
    {
        "name": "American Samoa",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_American_Samoa",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_American_Samoa.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.4, "white": 0.35, "red": 0.25},
        "group": "region",
    },
    {
        "name": "U.S. Virgin Islands",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/Flag_of_the_United_States_Virgin_Islands"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_United_States_Virgin_Islands.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "North America",
        "color_coverage": {"white": 0.7, "yellow": 0.15, "blue": 0.1, "red": 0.05},
        "group": "region",
    },
    {
        "name": "New South Wales",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_New_South_Wales",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_New_South_Wales.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.7, "red": 0.15, "white": 0.15},
        "group": "region",
    },
    {
        "name": "Victoria",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Victoria",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Victoria_(Australia).svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.72, "white": 0.16, "red": 0.12},
        "group": "region",
    },
    {
        "name": "Queensland",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Queensland",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Queensland.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.72, "white": 0.16, "light_blue": 0.12},
        "group": "region",
    },
    {
        "name": "Western Australia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Western_Australia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Western_Australia.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.72, "yellow": 0.14, "white": 0.14},
        "group": "region",
    },
    {
        "name": "South Australia",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_South_Australia",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_South_Australia.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.72, "yellow": 0.14, "white": 0.14},
        "group": "region",
    },
    {
        "name": "Tasmania",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Tasmania",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Tasmania.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"blue": 0.72, "white": 0.14, "red": 0.14},
        "group": "region",
    },
    {
        "name": "Northern Territory",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Northern_Territory",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Northern_Territory.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"orange": 0.55, "black": 0.3, "white": 0.15},
        "group": "region",
    },
    {
        "name": "Australian Capital Territory",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/Flag_of_the_Australian_Capital_Territory"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Australian_Capital_Territory.svg"
        ),
        "category": "region",
        "entity_type": "region",
        "continent": "Oceania",
        "color_coverage": {"yellow": 0.55, "blue": 0.35, "white": 0.1},
        "group": "region",
    },
    {
        "name": "Rainbow Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Rainbow_flag_(LGBT)",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Gay_Pride_Flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {
            "red": 0.17,
            "orange": 0.17,
            "yellow": 0.17,
            "green": 0.17,
            "blue": 0.16,
            "purple": 0.16,
        },
        "group": "pride_cultural",
    },
    {
        "name": "Progress Pride",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/Rainbow_flag_(LGBT)#Progress_Pride_Flag"
        ),
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/f/fd/LGBTQ%2B_rainbow_flag_Quasar_%22Progress%22_variant.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {
            "red": 0.15,
            "orange": 0.15,
            "yellow": 0.15,
            "green": 0.15,
            "blue": 0.15,
            "purple": 0.15,
            "black": 0.1,
        },
        "group": "pride_cultural",
    },
    {
        "name": "Transgender Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Transgender_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Transgender_Pride_flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {"light_blue": 0.4, "pink": 0.4, "white": 0.2},
        "group": "pride_cultural",
    },
    {
        "name": "Bisexual Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Bisexual_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Bisexual_Pride_Flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {"pink": 0.4, "blue": 0.4, "purple": 0.2},
        "group": "pride_cultural",
    },
    {
        "name": "Lesbian Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Lesbian_flags",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Lesbian_Pride_Flag_2019.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {"orange": 0.4, "pink": 0.4, "white": 0.2},
        "group": "pride_cultural",
    },
    {
        "name": "Pansexual Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Pansexual_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Pansexuality_Pride_Flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {"pink": 0.34, "yellow": 0.33, "light_blue": 0.33},
        "group": "pride_cultural",
    },
    {
        "name": "Non-Binary Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Non-binary_gender#Flags",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Nonbinary_flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {
            "yellow": 0.25,
            "white": 0.25,
            "purple": 0.25,
            "black": 0.25,
        },
        "group": "pride_cultural",
    },
    {
        "name": "Asexual Pride",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Asexual_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Asexual_Pride_Flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": null,
        "color_coverage": {"black": 0.25, "gray": 0.25, "white": 0.25, "purple": 0.25},
        "group": "pride_cultural",
    },
    {
        "name": "Sámi",
        "wikipedia_url": "https://en.wikipedia.org/wiki/S%C3%A1mi_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Sami_flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": "Europe",
        "color_coverage": {"red": 0.35, "blue": 0.35, "green": 0.15, "yellow": 0.15},
        "group": "pride_cultural",
    },
    {
        "name": "Romani",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_Romani_people",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Romani_people.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": "Europe",
        "color_coverage": {"blue": 0.45, "green": 0.45, "red": 0.1},
        "group": "pride_cultural",
    },
    {
        "name": "Pan-African",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Pan-African_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_UNIA.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": "Africa",
        "color_coverage": {"red": 0.33, "black": 0.34, "green": 0.33},
        "group": "pride_cultural",
    },
    {
        "name": "Juneteenth",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Juneteenth_flag",
        "wikipedia_image_url": (
            "https://en.wikipedia.org/wiki/Special:FilePath/Juneteenth_flag.svg"
        ),
        "category": "pride_cultural",
        "entity_type": "cultural",
        "continent": "North America",
        "color_coverage": {"blue": 0.45, "red": 0.45, "white": 0.1},
        "group": "pride_cultural",
    },
    {
        "name": "United Nations",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_United_Nations",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_United_Nations.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {"light_blue": 0.8, "white": 0.2},
        "group": "org",
    },
    {
        "name": "European Union",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Europe",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_Europe.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": "Europe",
        "color_coverage": {"blue": 0.88, "yellow": 0.12},
        "group": "org",
    },
    {
        "name": "African Union",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_the_African_Union",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_African_Union.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": "Africa",
        "color_coverage": {"green": 0.75, "white": 0.15, "gold": 0.1},
        "group": "org",
    },
    {
        "name": "NATO",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_NATO",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_NATO.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {"blue": 0.85, "white": 0.15},
        "group": "org",
    },
    {
        "name": "ASEAN",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_ASEAN",
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/en/c/c1/ASEAN_Flag.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": "Asia",
        "color_coverage": {"blue": 0.75, "red": 0.12, "yellow": 0.08, "white": 0.05},
        "group": "org",
    },
    {
        "name": "Olympic Flag",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Olympic_symbols#Flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Olympic_flag.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {
            "white": 0.8,
            "blue": 0.04,
            "yellow": 0.04,
            "black": 0.04,
            "green": 0.04,
            "red": 0.04,
        },
        "group": "org",
    },
    {
        "name": "Red Cross",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/Emblems_of_the_International_Red_Cross_and_Red_Crescent_Movement"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Flag_of_the_Red_Cross.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {"white": 0.8, "red": 0.2},
        "group": "org",
    },
    {
        "name": "Red Crescent",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/Emblems_of_the_International_Red_Cross_and_Red_Crescent_Movement#Red_Crescent"
        ),
        "wikipedia_image_url": (
            "https://upload.wikimedia.org/wikipedia/commons/0/0f/Flag_of_the_Red_Crescent.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {"white": 0.8, "red": 0.2},
        "group": "org",
    },
    {
        "name": "Antarctica",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flags_of_Antarctica",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/True_South_Antarctic_Flag.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": "Antarctica",
        "color_coverage": {"blue": 0.5, "white": 0.5},
        "group": "org",
    },
    {
        "name": "Planet Earth",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Flag_of_Earth",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/International_Flag_of_Planet_Earth.svg"
        ),
        "category": "org",
        "entity_type": "organization",
        "continent": null,
        "color_coverage": {"blue": 0.78, "white": 0.22},
        "group": "org",
    },
    {
        "name": "Alpha",
        "subtitle": "Diver down, keep clear",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Alfa.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"white": 0.5, "blue": 0.5},
        "group": "maritime",
    },
    {
        "name": "Bravo",
        "subtitle": "Carrying dangerous cargo",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Bravo.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"red": 1.0},
        "group": "maritime",
    },
    {
        "name": "Charlie",
        "subtitle": "Affirmative (Yes)",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Charlie.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.4, "white": 0.4, "red": 0.2},
        "group": "maritime",
    },
    {
        "name": "Delta",
        "subtitle": "Keep clear, maneuvering difficulty",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Delta.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.5, "yellow": 0.5},
        "group": "maritime",
    },
    {
        "name": "Golf",
        "subtitle": "I require a pilot",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Golf.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 0.5, "blue": 0.5},
        "group": "maritime",
    },
    {
        "name": "Hotel",
        "subtitle": "Pilot on board",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Hotel.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"white": 0.5, "red": 0.5},
        "group": "maritime",
    },
    {
        "name": "India",
        "subtitle": "Altering course to port",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_India.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 0.8, "black": 0.2},
        "group": "maritime",
    },
    {
        "name": "Juliett",
        "subtitle": "On fire, keep clear",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Juliett.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.67, "white": 0.33},
        "group": "maritime",
    },
    {
        "name": "Kilo",
        "subtitle": "Wish to communicate",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Kilo.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 0.5, "blue": 0.5},
        "group": "maritime",
    },
    {
        "name": "Lima",
        "subtitle": "Stop your vessel",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Lima.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 0.5, "black": 0.5},
        "group": "maritime",
    },
    {
        "name": "November",
        "subtitle": "Negative (No)",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_November.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.5, "white": 0.5},
        "group": "maritime",
    },
    {
        "name": "Oscar",
        "subtitle": "Man overboard",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Oscar.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"red": 0.5, "yellow": 0.5},
        "group": "maritime",
    },
    {
        "name": "Papa",
        "subtitle": "About to sail",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Papa.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.64, "white": 0.36},
        "group": "maritime",
    },
    {
        "name": "Quebec",
        "subtitle": "Healthy, request clearance",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Quebec.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 1.0},
        "group": "maritime",
    },
    {
        "name": "Sierra",
        "subtitle": "Engines going astern",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Sierra.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"white": 0.64, "blue": 0.36},
        "group": "maritime",
    },
    {
        "name": "Uniform",
        "subtitle": "Heading into danger",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Uniform.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"red": 0.5, "white": 0.5},
        "group": "maritime",
    },
    {
        "name": "Victor",
        "subtitle": "Require assistance",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Victor.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"white": 0.6, "red": 0.4},
        "group": "maritime",
    },
    {
        "name": "Whiskey",
        "subtitle": "Require medical help",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Whiskey.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"blue": 0.45, "white": 0.35, "red": 0.2},
        "group": "maritime",
    },
    {
        "name": "Zulu",
        "subtitle": "Require a tugboat",
        "wikipedia_url": (
            "https://en.wikipedia.org/wiki/International_maritime_signal_flags"
        ),
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/ICS_Zulu.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"yellow": 0.25, "black": 0.25, "red": 0.25, "blue": 0.25},
        "group": "maritime",
    },
    {
        "name": "Diver Down",
        "subtitle": "Scuba diver below",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Diver_down_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Diver_Down_flag.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"red": 0.75, "white": 0.25},
        "group": "maritime",
    },
    {
        "name": "Jolly Roger",
        "subtitle": "Historic pirate ensign",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Jolly_Roger",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Pirate_Flag_of_Jack_Rackham.svg"
        ),
        "category": "maritime",
        "entity_type": "maritime",
        "continent": null,
        "color_coverage": {"black": 0.8, "white": 0.2},
        "group": "maritime",
    },
    {
        "name": "Checkered Flag",
        "subtitle": "Race finished",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Racing_flags",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/F1_chequered_flag.svg"
        ),
        "category": "maritime",
        "entity_type": "racing",
        "continent": null,
        "color_coverage": {"black": 0.5, "white": 0.5},
        "group": "maritime",
    },
    {
        "name": "Yellow Flag",
        "subtitle": "Caution, no overtaking",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Racing_flags#Yellow_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Auto_Racing_Yellow.svg"
        ),
        "category": "maritime",
        "entity_type": "racing",
        "continent": null,
        "color_coverage": {"yellow": 1.0},
        "group": "maritime",
    },
    {
        "name": "Red Flag",
        "subtitle": "Session stopped",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Racing_flags#Red_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/F1_red_flag.svg"
        ),
        "category": "maritime",
        "entity_type": "racing",
        "continent": null,
        "color_coverage": {"red": 1.0},
        "group": "maritime",
    },
    {
        "name": "Green Flag",
        "subtitle": "Track clear, go",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Racing_flags#Green_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Auto_Racing_Green.svg"
        ),
        "category": "maritime",
        "entity_type": "racing",
        "continent": null,
        "color_coverage": {"green": 1.0},
        "group": "maritime",
    },
    {
        "name": "Black Flag",
        "subtitle": "Driver disqualified",
        "wikipedia_url": "https://en.wikipedia.org/wiki/Racing_flags#Black_flag",
        "wikipedia_image_url": (
            "https://commons.wikimedia.org/wiki/Special:FilePath/Auto_racing_disqualification_flag.svg"
        ),
        "category": "maritime",
        "entity_type": "racing",
        "continent": null,
        "color_coverage": {"black": 1.0},
        "group": "maritime",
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
            is_pal_alias = (
                entry["name"] == "Palestine" and x["name"] == "State of Palestine"
            )
            if (
                (x["group"], x["name"]) == key
                or (cf_wiki and x_wiki == cf_wiki)
                or is_pal_alias
            ):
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
