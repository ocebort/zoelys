#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_expanded_dataset.py
=========================
Pipeline empirique (chapitre empirique) : expansion multi-canal, nettoyage,
enrichissement NLP et export d'un dataset unifié d'avis clients sur les
plateformes de services animaliers à la commission (gig economy).

Plateformes ciblées : Rover, Wag!, Care.com, PetBacker
Canaux de collecte  : App Store (iTunes RSS), Trustpilot (JSON Next.js),
                      Google Play (rendu navigateur, modale "See all reviews")

Schéma de sortie unifié :
    target_platform, source_channel, author, rating, title, review_text, date
    (+ colonnes d'enrichissement VADER / métriques de texte)

Usage :
    python3 build_expanded_dataset.py                      # run complet
    python3 build_expanded_dataset.py --source trustpilot   # un seul canal
    python3 build_expanded_dataset.py --max-per-platform 150
    python3 build_expanded_dataset.py --no-existing         # repart de zéro

Prérequis :
    pip install pandas requests nltk playwright
    python3 -m playwright install chromium
    (optionnel) pip install vaderSentiment  # repli si le lexique NLTK est absent
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable

import pandas as pd

# ---------------------------------------------------------------------------
# 1. CONFIGURATION
# ---------------------------------------------------------------------------

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

BASE_DIR = "/Users/ocebort"
EXISTING_CSV = f"{BASE_DIR}/all_gig_platforms_reviews.csv"
OUTPUT_CSV = f"{BASE_DIR}/expanded_gig_platforms_reviews.csv"

UNIFIED_COLUMNS = [
    "target_platform",
    "source_channel",
    "author",
    "rating",
    "title",
    "review_text",
    "date",
    "country",
]

# Canal -> (pays, base de l'attribution).
#   "storefront" : le pays est celui de la boutique interrogee (App Store US,
#                  Google Play gl=US) ; le pays reel de l'auteur n'est pas
#                  publie par ces canaux.
#   "reviewer"   : le pays est celui declare par l'auteur (Trustpilot).
COUNTRY_BASIS = {
    "App Store": ("US", "storefront"),
    "Google Play": ("US", "storefront"),
    "Trustpilot": ("", "reviewer"),
}


@dataclass
class PlatformConfig:
    """Identifiants de diffusion d'une plateforme sur chaque canal."""

    name: str
    appstore_id: int | None = None      # Apple App Store (iTunes trackId)
    play_package: str | None = None     # Google Play (package id)
    trustpilot_domain: str | None = None  # Trustpilot (review/<domain>)


PLATFORMS: list[PlatformConfig] = [
    PlatformConfig("Rover", 547320928, "com.rover.android", "rover.com"),
    PlatformConfig("Wag!", 940734609, "com.ionicframework.wagandroid554504", "wagwalking.com"),
    PlatformConfig("Care.com", 328453619, "com.care.android.careview", "care.com"),
    PlatformConfig("PetBacker", 1168037472, "com.petbacker.android", "petbacker.com"),
]

# Fichiers de debug Playwright (screenshots en cas d'échec)
DEBUG_DIR = f"{BASE_DIR}/scraper_debug"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 2. NETTOYAGE DU TEXTE ET DES DATES
# ---------------------------------------------------------------------------

# Emoji et pictogrammes Unicode (plages Emoji + dingbats/misc symbols)
EMOJI_RE = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"  # drapeaux
    "\U0001F300-\U0001F5FF"  # symboles & pictos
    "\U0001F600-\U0001F64F"  # emoticônes
    "\U0001F680-\U0001F6FF"  # transport
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"  # dingbats
    "\U00002B00-\U00002BFF"
    "\U0000FE0F"            # sélecteur de variation
    "\U00002190-\U000021FF"  # flèches
    "]+",
    flags=re.UNICODE,
)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t\u00a0]+")
CTRL_RE = re.compile(r"[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")


def clean_text(value: Any) -> str:
    """Nettoie un texte d'avis : HTML, entities, emojis, caractères de contrôle.

    On conserve la ponctuation (indispensable à VADER) et les accents.
    """
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value)
    text = html.unescape(text)
    text = TAG_RE.sub(" ", text)
    text = EMOJI_RE.sub(" ", text)
    text = unicodedata.normalize("NFKC", text)
    text = CTRL_RE.sub(" ", text)
    text = text.replace("\r", "\n")
    text = WS_RE.sub(" ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


# Formats de dates rencontrés : ISO, "September 18, 2026", "18 Sep 2026", relatif
_MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"],
        start=1,
    )
}
_REL_RE = re.compile(r"^(\d+)\s+(day|week|month|year)s?\s+ago$", re.I)
_TEXT_DATE_RE = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})$")
_DMY_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(\d{4})$")


def parse_date(value: Any) -> pd.Timestamp | pd.NaT:
    """Normalise n'importe quelle date en timestamp (NaT si illisible)."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return pd.NaT
    text = str(value).strip()
    if not text:
        return pd.NaT

    # ISO (avec ou sans fuseau horaire)
    try:
        ts = pd.to_datetime(text, utc=True)
        if pd.notna(ts):
            return ts.tz_convert("UTC").tz_localize(None)
    except Exception:
        pass

    # "September 18, 2026" / "Sept 18 2026"
    m = _TEXT_DATE_RE.match(text)
    if m:
        month = _MONTHS.get(m.group(1)[:3].lower()) or _MONTHS.get(m.group(1).lower())
        if month:
            try:
                return pd.Timestamp(int(m.group(3)), month, int(m.group(2)))
            except Exception:
                pass

    # "18 September 2026"
    m = _DMY_RE.match(text)
    if m:
        month = _MONTHS.get(m.group(2)[:3].lower()) or _MONTHS.get(m.group(2).lower())
        if month:
            try:
                return pd.Timestamp(int(m.group(3)), month, int(m.group(1)))
            except Exception:
                pass

    # Relatif : "5 days ago" (repère = aujourd'hui)
    m = _REL_RE.match(text)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {
            "day": timedelta(days=n),
            "week": timedelta(weeks=n),
            "month": timedelta(days=30 * n),
            "year": timedelta(days=365 * n),
        }[unit]
        return pd.Timestamp(date.today() - delta)

    # "il y a 3 mois" (dates Google Maps en français)
    m = re.match(r"^il y a (\d+)\s+(jour|jours|semaine|semaines|mois|an|ans)", text, re.I)
    if m:
        n, unit = int(m.group(1)), m.group(2).lower()
        if unit.startswith("jour"):
            return pd.Timestamp(date.today() - timedelta(days=n))
        if unit.startswith("semaine"):
            return pd.Timestamp(date.today() - timedelta(weeks=n))
        if unit.startswith("mois"):
            return pd.Timestamp(date.today() - timedelta(days=30 * n))
        return pd.Timestamp(date.today() - timedelta(days=365 * n))

    return pd.NaT


def to_iso_date(value: Any) -> str:
    """Date au format YYYY-MM-DD (chaîne vide si non interprétable)."""
    ts = parse_date(value)
    return "" if pd.isna(ts) else ts.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# 3. CANAL 1 : APP STORE (iTunes RSS, aucune authentification)
# ---------------------------------------------------------------------------


def _http_get(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _rss_label(entry: dict, *path: str) -> str:
    """Extrait un libelle du flux iTunes (certains noeuds sont des dicts imbriques)."""
    node: Any = entry
    for key in path:
        if not isinstance(node, dict):
            return ""
        node = node.get(key, "")
    if isinstance(node, dict):
        node = node.get("label", "")
    return str(node) if node is not None else ""


def fetch_appstore_reviews(app_id: int, max_reviews: int) -> list[dict]:
    """Avis App Store via le flux RSS public iTunes.

    Deux tris sont exploites : "mostrecent" (500 avis) et "mosthelpful" (500
    avis) ; ils se recouvrent partiellement mais le second apporte des avis
    absents du premier, donc l'echantillon s'enrichit.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for sort in ("mostrecent", "mosthelpful"):
        collected = 0
        for page in range(1, 11):
            if collected >= max_reviews:
                break
            url = (
                f"https://itunes.apple.com/us/rss/customerreviews/page={page}"
                f"/id={app_id}/sortby={sort}/json"
            )
            try:
                feed = json.loads(_http_get(url)).get("feed", {})
            except Exception as exc:  # flux temporairement indisponible
                log(f"    App Store page {page}/{sort} : {type(exc).__name__}")
                break
            entries = feed.get("entry", []) or []
            reviews = [e for e in entries if "im:rating" in e]
            if not reviews:
                break
            for entry in reviews:
                key = f"{_rss_label(entry, 'author', 'name')}|{_rss_label(entry, 'id')}"
                if key in seen:
                    continue
                seen.add(key)
                rows.append(
                    {
                        "author": _rss_label(entry, "author", "name"),
                        "rating": int(entry["im:rating"]["label"]),
                        "title": _rss_label(entry, "title"),
                        "review_text": _rss_label(entry, "content"),
                        "date": _rss_label(entry, "updated"),
                    }
                )
                collected += 1
                if collected >= max_reviews:
                    break
            time.sleep(0.5)
    return rows


# ---------------------------------------------------------------------------
# 4. CANAL 2 : TRUSTPILOT (JSON embarqué __NEXT_DATA__, pagination ?page=N)
# ---------------------------------------------------------------------------

TP_NEXT_DATA_JS = """
() => {
  const el = document.getElementById('__NEXT_DATA__');
  if (!el) return [];
  const d = JSON.parse(el.textContent);
  const reviews = (d.props && d.props.pageProps && d.props.pageProps.reviews) || [];
  return reviews.map(r => {
    const pub = (r.dates && (r.dates.publishedDate || r.dates.experiencedDate)) || '';
    const c = r.consumer || {};
    return {
      auteur: c.displayName || '',
      note: r.rating != null ? String(r.rating) : '',
      date: pub.slice(0, 10),
      titre: (r.title || '').trim(),
      texte: (r.text || '').trim(),
      verified: c.isVerified ? 'yes' : '',
      nb_avis_auteur: c.numberOfReviews != null ? String(c.numberOfReviews) : '',
      pays: (c.countryCode || '').toUpperCase()
    };
  });
}
"""


def fetch_trustpilot_reviews(page, domain: str, max_reviews: int) -> list[dict]:
    """Avis Trustpilot : le texte integral est lu dans __NEXT_DATA__ (pas de troncature).

    Trustpilot limite la pagination "pertinence" a ~10 pages, mais le tri
    "recency" expose un flux distinct et plus profond : les deux sont
    explores pour maximiser la couverture.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    base = f"https://www.trustpilot.com/review/{domain}"
    for sort in ("", "recency"):
        collected = 0
        page_no = 0
        while collected < max_reviews and page_no < 40:
            page_no += 1
            if page_no == 1:
                url = f"{base}?sort={sort}" if sort else base
            else:
                url = f"{base}?sort={sort}&page={page_no}" if sort else f"{base}?page={page_no}"
            try:
                page.goto(url, timeout=60000)
                page.wait_for_selector("#__NEXT_DATA__", state="attached", timeout=15000)
            except Exception as exc:
                log(f"    Trustpilot {domain} page {page_no} : {type(exc).__name__}")
                break
            time.sleep(0.8)
            batch = page.evaluate(TP_NEXT_DATA_JS) or []
            if not batch:
                break
            for rev in batch:
                key = rev.get("auteur", "") + "|" + rev.get("texte", "")[:60]
                if key in seen:
                    continue
                seen.add(key)
                rows.append(
                    {
                        "author": rev.get("auteur", ""),
                        "rating": rev.get("note", ""),
                        "title": rev.get("titre", ""),
                        "review_text": rev.get("texte", ""),
                        "date": rev.get("date", ""),
                        "country": rev.get("pays", ""),
                    }
                )
                collected += 1
                if collected >= max_reviews:
                    break
    return rows


# ---------------------------------------------------------------------------
# 5. CANAL 3 : GOOGLE PLAY (rendu navigateur, modale "See all reviews")
# ---------------------------------------------------------------------------

GP_EXTRACT_JS = r"""
() => {
  // Date absolue : "October 18, 2024" ou "Oct 20, 2026" ; ou relative : "5 days ago"
  const dateRe = /^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})$/;
  const relRe = /^(\d+\s+(day|week|month|year)s?\s+ago|Today|Yesterday)$/i;
  const noise = /found this review helpful|Did you find this helpful|more_vert/;
  // Note d'un avis : "Rated 4 stars out of five stars" (entier).
  // La note globale de l'app porte une decimale ("Rated 4.6 stars out of five
  // stars") : elle est donc exclue par construction.
  const ratingRe = /^Rated\s(\d)\s+stars?\s+out of (5|five) stars?$/;

  // Perimetre : uniquement la modale d'avis (evite les dates de l'App Store
  // hors liste, ex. "Updated on Oct 20, 2026" dans la description de l'app).
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
  const scope = dialogs.length ? dialogs[dialogs.length - 1] : document;

  const leaves = Array.from(scope.querySelectorAll('div,span')).filter(e => {
    if (e.children.length) return false;
    const t = (e.innerText || '').trim();
    return dateRe.test(t) || relRe.test(t);
  });

  const out = [];
  for (const dateEl of leaves) {
    // Carte = plus petit ancetre contenant la date ET une note d'avis
    let card = null;
    let el = dateEl;
    for (let i = 0; i < 8 && el; i++) {
      el = el.parentElement;
      if (!el) break;
      const ratingEl = Array.from(el.querySelectorAll('[aria-label*="Rated"]'))
        .find(e => ratingRe.test(e.getAttribute('aria-label') || ''));
      if (ratingEl && (el.innerText || '').length > 80) { card = el; break; }
    }
    if (!card) continue;  // reponse de l'editeur ou bloc sans note

    const ratingEl = Array.from(card.querySelectorAll('[aria-label*="Rated"]'))
      .find(e => ratingRe.test(e.getAttribute('aria-label') || ''));
    const rating = ratingRe.exec(ratingEl.getAttribute('aria-label'))[1];

    const lines = (card.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    const di = lines.findIndex(l => dateRe.test(l) || relRe.test(l));
    if (di < 0) continue;

    // Auteur : derniere ligne significative avant la date
    let author = '';
    for (let i = di - 1; i >= 0; i--) {
      const l = lines[i];
      if (!l || noise.test(l)) continue;
      author = l;
      break;
    }

    // Texte de l'avis : on s'arrete au marqueur "helpful" / "Yes-No", qui
    // precede la reponse de l'editeur (sinon le texte est pollue et le score
    // de sentiment est biaise par la reponse de la marque).
    const stopRe = /^(Yes|No)$|found this review helpful|Did you find this helpful/i;
    const bodyLines = [];
    for (let i = di + 1; i < lines.length; i++) {
      if (stopRe.test(lines[i])) break;
      bodyLines.push(lines[i]);
    }
    const text = bodyLines.join(' ').trim();
    if (!text) continue;
    out.push({author, rating, date: lines[di], text});
  }
  return out;
}
"""

GP_SCROLL_JS = """
() => {
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
  const scope = dialogs.length ? dialogs[dialogs.length - 1] : document;
  const scrollers = Array.from(scope.querySelectorAll('div'))
    .filter(d => d.scrollHeight > d.clientHeight + 50 && d.clientHeight > 250);
  const target = scrollers.length ? scrollers[scrollers.length - 1] : null;
  if (!target) return false;
  const before = target.scrollTop;
  target.scrollTop = target.scrollHeight;      // aller en bas : charge la page suivante
  return target.scrollTop > before;
}
"""

GP_OPEN_MODAL_JS = """
() => {
  const els = Array.from(document.querySelectorAll('button, a, [role="button"], span'));
  const target = els.find(e => /^see all reviews$/i.test((e.innerText || '').trim()));
  if (target) { target.click(); return true; }
  return false;
}
"""

GP_SORT_NEWEST_JS = """
() => {
  const leaves = Array.from(document.querySelectorAll('*'))
    .filter(e => e.children.length === 0 && /^(most relevant|newest)$/i.test((e.innerText || '').trim()));
  const trigger = leaves.find(e => /most relevant/i.test(e.innerText));
  if (!trigger) return 'no-sort-control';
  trigger.click();
  return 'opened';
}
"""

GP_PICK_NEWEST_JS = """
() => {
  const leaves = Array.from(document.querySelectorAll('*'))
    .filter(e => e.children.length === 0 && /^newest$/i.test((e.innerText || '').trim()));
  if (!leaves.length) return 'no-newest-option';
  leaves[leaves.length - 1].click();
  return 'newest';
}
"""


def fetch_googleplay_reviews(page, package: str, max_reviews: int) -> list[dict]:
    """Avis Google Play : ouverture de la modale puis scroll cumulé du conteneur."""
    rows: list[dict] = []
    seen: set[str] = set()
    url = (
        f"https://play.google.com/store/apps/details?id={package}"
        "&hl=en&gl=US"
    )
    try:
        page.goto(url, timeout=60000)
    except Exception as exc:
        log(f"    Google Play {package} : {type(exc).__name__} au chargement")
        return rows
    time.sleep(3)

    if not page.evaluate(GP_OPEN_MODAL_JS):
        log(f"    Google Play {package} : modale 'See all reviews' introuvable")
        return rows
    time.sleep(4)

    # Tri optionnel par "Newest" (recency bias ; ignoré si indisponible)
    try:
        state = page.evaluate(GP_SORT_NEWEST_JS)
        if state == "opened":
            time.sleep(1.5)
            page.evaluate(GP_PICK_NEWEST_JS)
            time.sleep(2.5)
    except Exception:
        pass

    stagnant = 0
    for _ in range(120):
        cards = page.evaluate(GP_EXTRACT_JS) or []
        new = 0
        for c in cards:
            key = f"{c['author']}|{c['date']}|{c['text'][:60]}"
            if key in seen:
                continue
            seen.add(key)
            new += 1
            rows.append(
                {
                    "author": c["author"],
                    "rating": c["rating"],
                    "title": "",
                    "review_text": c["text"],
                    "date": c["date"],
                }
            )
        if len(rows) >= max_reviews:
            break
        stagnant = 0 if new else stagnant + 1
        if stagnant >= 8:  # plus rien de nouveau : on a atteint le fond de liste
            break
        moved = page.evaluate(GP_SCROLL_JS)
        time.sleep(0.7 if moved else 1.2)
    return rows[:max_reviews]


# ---------------------------------------------------------------------------
# 6. ASSEMBLAGE DU DATASET
# ---------------------------------------------------------------------------


def to_unified_frame(platform: str, channel: str, records: list[dict]) -> pd.DataFrame:
    """Convertit des enregistrements bruts en DataFrame au schéma unifié."""
    if not records:
        return pd.DataFrame(columns=UNIFIED_COLUMNS)
    df = pd.DataFrame(records)
    df = df.rename(
        columns={
            "author": "author",
            "rating": "rating",
            "title": "title",
            "review_text": "review_text",
            "date": "date",
        }
    )
    df["target_platform"] = platform
    df["source_channel"] = channel
    if channel == "Trustpilot":
        # Trustpilot publie le pays declare par l'auteur.
        df["country"] = df.get("country", pd.Series(dtype=str)).fillna("").astype(str).str.upper()
    else:
        # App Store / Google Play : pays de la boutique interrogee.
        df["country"] = COUNTRY_BASIS.get(channel, ("", "unknown"))[0]
    for col in UNIFIED_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    return df[UNIFIED_COLUMNS]


def scrape_all(platforms: list[PlatformConfig], channels: set[str], max_per_platform: int):
    """Lance la collecte multi-canal et renvoie la concaténation des DataFrames."""
    frames: list[pd.DataFrame] = []

    # --- App Store (HTTP, aucun navigateur) ---------------------------------
    if "App Store" in channels:
        for cfg in platforms:
            if not cfg.appstore_id:
                continue
            log(f"  App Store  {cfg.name} (id={cfg.appstore_id})")
            try:
                recs = fetch_appstore_reviews(cfg.appstore_id, max_per_platform)
            except Exception as exc:
                log(f"    echec : {type(exc).__name__} {exc}")
                recs = []
            log(f"    -> {len(recs)} avis")
            frames.append(to_unified_frame(cfg.name, "App Store", recs))

    # --- Trustpilot + Google Play (navigateur Playwright) -------------------
    if channels & {"Trustpilot", "Google Play"}:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            log("  Playwright absent : canaux Trustpilot/Google Play ignores")
            return frames

        # Reuse du binaire Chromium deja installe (projet "Default Project")
        project_dir = f"{BASE_DIR}/Documents/Default Project"
        if project_dir not in sys.path:
            sys.path.insert(0, project_dir)
        try:
            from scrape_reviews import find_chromium
        except Exception:
            find_chromium = None  # type: ignore[assignment]

        executable = find_chromium() if find_chromium else None
        if not executable:
            log("  Chromium introuvable (python3 -m playwright install chromium)")
            return frames

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                executable_path=executable,
                args=["--disable-blink-features=AutomationControlled"],
            )
            context = browser.new_context(user_agent=USER_AGENT, locale="en-US")
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            page = context.new_page()
            page.set_default_timeout(30000)

            if "Trustpilot" in channels:
                for cfg in platforms:
                    if not cfg.trustpilot_domain:
                        continue
                    log(f"  Trustpilot {cfg.name} ({cfg.trustpilot_domain})")
                    try:
                        recs = fetch_trustpilot_reviews(page, cfg.trustpilot_domain, max_per_platform)
                    except Exception as exc:
                        log(f"    echec : {type(exc).__name__} {exc}")
                        recs = []
                    log(f"    -> {len(recs)} avis")
                    frames.append(to_unified_frame(cfg.name, "Trustpilot", recs))

            if "Google Play" in channels:
                for cfg in platforms:
                    if not cfg.play_package:
                        continue
                    log(f"  Google Play {cfg.name} ({cfg.play_package})")
                    try:
                        recs = fetch_googleplay_reviews(page, cfg.play_package, max_per_platform)
                    except Exception as exc:
                        log(f"    echec : {type(exc).__name__} {exc}")
                        recs = []
                    log(f"    -> {len(recs)} avis")
                    frames.append(to_unified_frame(cfg.name, "Google Play", recs))

            browser.close()
    return frames


# ---------------------------------------------------------------------------
# 7. NETTOYAGE DU DATASET
# ---------------------------------------------------------------------------


def clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Valeurs manquantes, HTML/emoji, dates ISO, doublons."""
    df = df.copy()

    for col in ["author", "title", "review_text", "date"]:
        df[col] = df[col].map(clean_text)
    df["target_platform"] = df["target_platform"].map(clean_text)
    df["source_channel"] = df["source_channel"].map(clean_text)

    # Auteur : certains flux (iTunes) livrent un dict imbrique serialise
    author_str = df["author"].astype("string")
    m = author_str.str.match(r"^\{.*['\"]label['\"]:\s*['\"]([^'\"]+)['\"].*\}$", na=False)
    df.loc[m, "author"] = author_str[m].str.extract(r"['\"]label['\"]:\s*['\"]([^'\"]+)['\"]")[0]

    # Note : numérique (1-5), les valeurs non conformes sont mises à NaN
    df["rating"] = pd.to_numeric(df["rating"], errors="coerce")
    df.loc[~df["rating"].between(1, 5, inclusive="both"), "rating"] = pd.NA
    df["rating"] = df["rating"].astype("Int64")

    # Dates -> YYYY-MM-DD
    df["date_iso"] = df["date"].map(to_iso_date)
    df["date"] = df["date_iso"]
    df = df.drop(columns=["date_iso"])

    # Avis sans contenu textuel : inutilisables pour l'analyse de sentiment
    df = df[df["review_text"].str.len() > 0]
    df = df[df["author"].str.len() > 0]

    # Doublons : exacts sur le texte normalisé, à l'intérieur d'une plateforme.
    # En cas de doublon, on conserve la ligne la plus informative : celle qui
    # porte un pays (re-scrape frais de Trustpilot) prime sur la ligne du
    # socle historique, qui n'a pas de pays.
    df["country"] = df.get("country", pd.Series("", index=df.index)).fillna("").astype(str)
    key = (
        df["target_platform"].str.lower()
        + "|" + df["author"].str.lower()
        + "|" + df["review_text"].str.lower()
    )
    df = df.assign(_dup=key).sort_values("_dup", kind="stable")
    df = df.sort_values("country", ascending=False, kind="stable").drop_duplicates("_dup", keep="first")
    df = df.drop(columns=["_dup"])
    return df.reset_index(drop=True)


# ---------------------------------------------------------------------------
# 8. ENRICHISSEMENT NLP (VADER + métadonnées de texte)
# ---------------------------------------------------------------------------


def build_vader():
    """Construit l'analyseur VADER (lexique NLTK, repli sur vaderSentiment)."""
    try:
        import nltk

        try:
            nltk.data.find("sentiment/vader_lexicon.zip")
        except LookupError:
            nltk.download("vader_lexicon", quiet=True)
        from nltk.sentiment import SentimentIntensityAnalyzer

        return SentimentIntensityAnalyzer(), "nltk"
    except Exception as exc:
        log(f"  NLTK VADER indisponible ({exc}) -> repli vaderSentiment")
        try:
            from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

            return SentimentIntensityAnalyzer(), "vaderSentiment"
        except Exception as exc2:
            log(f"  Impossible de charger VADER : {exc2}")
            return None, None


def enrich_sentiment(df: pd.DataFrame) -> pd.DataFrame:
    """Ajoute les scores VADER, le nombre de mots et la longueur des textes."""
    df = df.copy()
    analyzer, backend = build_vader()
    if analyzer is None:
        for col in ["vader_compound", "vader_pos", "vader_neg", "vader_neu",
                    "word_count", "char_count", "sentiment_label", "rating_vader_agreement"]:
            df[col] = pd.NA
        return df

    log(f"  VADER backend : {backend}")
    # NLTK n'accepte pas de liste : on score chaque avis individuellement
    scores = [analyzer.polarity_scores(text) for text in df["review_text"].fillna("").tolist()]
    df["vader_compound"] = [s["compound"] for s in scores]
    df["vader_pos"] = [s["pos"] for s in scores]
    df["vader_neg"] = [s["neg"] for s in scores]
    df["vader_neu"] = [s["neu"] for s in scores]

    # Métadonnées de texte (variables de contrôle)
    df["word_count"] = df["review_text"].str.split().str.len().astype("Int64")
    df["char_count"] = df["review_text"].str.len().astype("Int64")

    # Étiquette sentiment (seuils VADER standard)
    df["sentiment_label"] = pd.cut(
        df["vader_compound"],
        bins=[-1.0001, -0.05, 0.05, 1.0001],
        labels=["negative", "neutral", "positive"],
    ).astype("string")

    # Concordance entre note étoile et polarité VADER (validation croisée)
    df["rating_vader_agreement"] = (
        ((df["rating"] >= 4) & (df["vader_compound"] >= 0.05))
        | ((df["rating"] <= 2) & (df["vader_compound"] <= -0.05))
    ).map({True: 1, False: 0}).astype("Int64")
    return df


# ---------------------------------------------------------------------------
# 9. EXPORT ET STATISTIQUES DESCRIPTIVES
# ---------------------------------------------------------------------------


def describe(df: pd.DataFrame) -> None:
    print("\n" + "=" * 78)
    print("STATISTIQUES DESCRIPTIVES")
    print("=" * 78)
    print(f"\nTaille totale de l'echantillon : {len(df):,} avis".replace(",", " "))

    print("\n-- Effectifs par plateforme x canal --")
    cross = pd.crosstab(df["target_platform"], df["source_channel"], margins=True, margins_name="Total")
    print(cross.to_string())

    print("\n-- Effectifs par plateforme --")
    print(df["target_platform"].value_counts().to_string())

    if "country" in df.columns:
        print("\n-- Repartition geographique --")
        geo = df.assign(country=df["country"].replace("", "(inconnu)")).value_counts("country")
        geo = pd.DataFrame({"n": geo, "%": (geo / len(df) * 100).round(1)})
        print(geo.head(15).to_string())
        print("  (App Store / Google Play : boutique US ; Trustpilot : pays declare par l'auteur)")
        print("\n-- Repartition geographique par canal --")
        print(pd.crosstab(df["source_channel"], df["country"].replace("", "(inconnu)")).to_string())

    print("\n-- Distribution des notes (globale) --")
    rating_dist = df["rating"].value_counts().sort_index()
    dist = pd.DataFrame(
        {
            "n": rating_dist,
            "%": (rating_dist / len(df) * 100).round(1),
        }
    )
    print(dist.to_string())

    print("\n-- Distribution des notes par plateforme --")
    rating_tab = pd.crosstab(df["target_platform"], df["rating"], margins=True, margins_name="Total")
    print(rating_tab.to_string())

    if "vader_compound" in df.columns and df["vader_compound"].notna().any():
        print("\n-- Polarite VADER moyenne par plateforme --")
        v = df.groupby("target_platform")["vader_compound"].agg(["mean", "std", "count"]).round(3)
        print(v.to_string())

        print("\n-- Polarite VADER moyenne par canal --")
        print(df.groupby("source_channel")["vader_compound"].agg(["mean", "count"]).round(3).to_string())

        print("\n-- Repartition des etiquettes de sentiment --")
        print(df["sentiment_label"].value_counts().to_string())

        if "rating_vader_agreement" in df.columns:
            agree = df["rating_vader_agreement"].dropna()
            if len(agree):
                print(f"\n-- Concordance note / VADER : {agree.mean() * 100:.1f}% "
                      f"({int(agree.sum())}/{len(agree)}) --")

    print("\n-- Metadonnees de texte --")
    if "word_count" in df.columns:
        wc = df["word_count"].dropna()
        if len(wc):
            print(f"   mots par avis : moyenne {wc.mean():.1f} | mediane {wc.median():.0f} "
                  f"| min {wc.min():.0f} | max {wc.max():.0f}")
    print("\n-- Periode couverte --")
    if df["date"].astype(str).ne("").any():
        dates = pd.to_datetime(df["date"], errors="coerce").dropna()
        if len(dates):
            print(f"   de {dates.min():%Y-%m-%d} a {dates.max():%Y-%m-%d}")
    print("=" * 78 + "\n")


# ---------------------------------------------------------------------------
# 10. PIPELINE PRINCIPAL
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Expansion, nettoyage et enrichissement d'un dataset d'avis (pet care gig platforms)"
    )
    parser.add_argument("--existing-csv", default=EXISTING_CSV, help="CSV existant à enrichir")
    parser.add_argument("--output", default=OUTPUT_CSV, help="CSV de sortie")
    parser.add_argument(
        "--source",
        default="all",
        choices=["all", "appstore", "trustpilot", "play"],
        help="canal(s) à scraper ; 'all' = les trois + l'existant",
    )
    parser.add_argument("--max-per-platform", type=int, default=200,
                        help="nombre max d'avis par plateforme et par canal")
    parser.add_argument("--no-existing", action="store_true",
                        help="ne pas reprendre le CSV existant (reconstruction totale)")
    parser.add_argument("--country", default=None,
                        help="ne garder que les avis de ce pays (ex. US) ; "
                             "par defaut tous les pays sont conserves")
    parser.add_argument("--output-all", default=None,
                        help="ecrit aussi la version multi-pays (avant filtre geographique)")
    args = parser.parse_args()

    channel_map = {
        "all": {"App Store", "Trustpilot", "Google Play"},
        "appstore": {"App Store"},
        "trustpilot": {"Trustpilot"},
        "play": {"Google Play"},
    }
    channels = channel_map[args.source]

    # --- 1. Chargement du socle existant -----------------------------------
    frames: list[pd.DataFrame] = []
    if not args.no_existing and args.existing_csv:
        try:
            existing = pd.read_csv(args.existing_csv)
            missing = [c for c in UNIFIED_COLUMNS if c not in existing.columns]
            for col in missing:
                existing[col] = ""
            existing = existing[UNIFIED_COLUMNS]
            # Le socle historique n'a pas de colonne pays : on rattache chaque
            # ligne a son canal. App Store / Google Play sont des boutiques US ;
            # les lignes Trustpilot restent "pays inconnu" tant qu'elles n'ont
            # pas ete re-scrapees (le dedoublonnage privilegie alors la ligne
            # fraiche, qui porte le vrai pays de l'auteur).
            if "country" not in pd.read_csv(args.existing_csv, nrows=0).columns:
                existing["country"] = existing["source_channel"].map(
                    lambda ch: COUNTRY_BASIS.get(str(ch), ("", "unknown"))[0]
                )
            log(f"  Socle existant : {len(existing):,} avis".replace(",", " "))
            frames.append(existing)
        except FileNotFoundError:
            log(f"  Socle existant introuvable ({args.existing_csv}) : ignore")

    # --- 2. Expansion multi-canal -------------------------------------------
    log(f"  Collecte : {sorted(channels)} | max {args.max_per_platform}/plateforme/canal")
    frames.extend(scrape_all(PLATFORMS, channels, args.max_per_platform))

    if not frames:
        log("Aucune donnee collectee.")
        return 1

    raw = pd.concat(frames, ignore_index=True)
    log(f"  Donnees brutes concatenees : {len(raw):,} avis".replace(",", " "))

    # --- 3. Nettoyage -------------------------------------------------------
    df = clean_dataframe(raw)
    log(f"  Apres nettoyage (doublons, HTML/emoji, dates) : {len(df):,} avis".replace(",", " "))

    # --- 4. Enrichissement NLP ----------------------------------------------
    df = enrich_sentiment(df)

    # --- 5. Filtre geographique ----------------------------------------------
    # Trustpilot publie le pays de l'auteur ; App Store et Google Play sont
    # interroges sur la boutique US (pays de la boutique, pas de l'auteur).
    output_cols = UNIFIED_COLUMNS + [
        "vader_compound", "vader_pos", "vader_neg", "vader_neu",
        "sentiment_label", "rating_vader_agreement", "word_count", "char_count",
    ]
    output_cols = [c for c in output_cols if c in df.columns]
    df = df[output_cols]

    if args.output_all:
        df.to_csv(args.output_all, index=False, encoding="utf-8-sig")
        log(f"  Export multi-pays : {args.output_all}")

    if args.country:
        cible = args.country.strip().upper()
        avant = len(df)
        df = df[df["country"].str.upper() == cible]
        log(f"  Filtre pays '{cible}' : {avant:,} -> {len(df):,} avis".replace(",", " "))

    # --- 6. Export -----------------------------------------------------------
    df.to_csv(args.output, index=False, encoding="utf-8-sig")
    log(f"  Export : {args.output}")

    # --- 7. Statistiques -----------------------------------------------------
    describe(df)
    return 0


if __name__ == "__main__":
    sys.exit(main())
