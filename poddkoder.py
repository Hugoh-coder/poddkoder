#!/usr/bin/env python3
"""Hämtar rabattkoder ur svenska poddars RSS-flöden.

Design: docs/superpowers/specs/2026-12-08-poddkoder-design.md
Kör: python poddkoder.py        hämtar nya avsnitt (kräver ANTHROPIC_API_KEY) och bygger site/
     python poddkoder.py sajt   bygger bara om site/ ur koder.json
"""
import html
import json
import re
import shutil
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import anthropic
from pydantic import BaseModel

ROT = Path(__file__).parent
DATAFIL = ROT / "koder.json"
MODELL = "claude-haiku-5-5"
MAX_ALDER = 60  # dagar: äldre avsnitt läses inte, äldre koder visas inte
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
ATOM = "{http://www.w3.org/2005/Atom}"
MEDIA = "{http://search.yahoo.com/mrss/}"

SYSTEM = """Du får beskrivningen av ett poddavsnitt. Plocka ut erbjudanden från \
sponsorer: rabattkoder och kampanjlänkar som ger lyssnaren en förmån hos en butik \
eller tjänst.

Regler:
- Ta bara med det som uttryckligen står i texten. Gissa aldrig en kod eller butik.
- kod: själva koden, exakt som den står. null om erbjudandet bara har en länk.
- butik: företagets namn.
- rabatt: vad lyssnaren får, kort, t.ex. "20 %" eller "2 månader gratis". Tom sträng om det inte står.
- giltig_till: slutdatum som ÅÅÅÅ-MM-DD om det står, annars null.
- lank: kampanjlänken om den står, annars null.
- eget: true om erbjudandet gäller poddens eller värdarnas egna saker (Patreon, \
premiumavsnitt, merch, egna kurser, böcker eller butiker), annars false.
- Ta inte med vanliga länkar utan förmån, t.ex. sociala medier eller poddens hemsida.
- Finns inga erbjudanden: returnera en tom lista."""


class Erbjudande(BaseModel):
    kod: Optional[str]
    butik: str
    rabatt: str
    giltig_till: Optional[str]
    lank: Optional[str]
    eget: bool


class Svar(BaseModel):
    erbjudanden: list[Erbjudande]


def rensa(text):
    """HTML till ren text. Länkadresser behålls inom parentes."""
    text = re.sub(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r"\2 (\1)", text or "", flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>|</p>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def tolka_youtube(rot):
    """YouTube-kanalens Atom-flöde (youtube.com/feeds/videos.xml?channel_id=…): senaste 15 videorna."""
    avsnitt = [{
        "guid": e.findtext(ATOM + "id"),
        "titel": (e.findtext(ATOM + "title") or "").strip(),
        "datum": (e.findtext(ATOM + "published") or "")[:10],
        "text": rensa(e.findtext(f"{MEDIA}group/{MEDIA}description")),
    } for e in rot.iter(ATOM + "entry")]
    return (rot.findtext(ATOM + "title") or "").strip(), [a for a in avsnitt if a["datum"]]


def tolka_flode(xml_bytes):
    """Returnerar (poddnamn, [avsnitt]) ur ett RSS-flöde eller en YouTube-kanals flöde."""
    rot = ET.fromstring(xml_bytes)
    if rot.tag == ATOM + "feed":
        return tolka_youtube(rot)
    kanal = rot.find("channel")
    podd = html.unescape((kanal.findtext("title") or "").strip())  # vissa flöden dubbel-escapar titeln
    avsnitt = []
    for item in kanal.iter("item"):
        try:
            datum = parsedate_to_datetime(item.findtext("pubDate")).date()
        except (TypeError, ValueError):
            continue
        titel = (item.findtext("title") or "").strip()
        text = max(item.findtext("description") or "", item.findtext(CONTENT) or "", key=len)
        avsnitt.append({
            "guid": (item.findtext("guid") or titel).strip(),
            "titel": titel,
            "datum": datum.isoformat(),
            "text": rensa(text),
        })
    return podd, avsnitt


def hamta(url):
    req = urllib.request.Request(url, headers={"User-Agent": "poddkoder/1.0"})
    with urllib.request.urlopen(req, timeout=30) as svar:
        return svar.read()


def plocka_ut(klient, podd, avsnitt):
    svar = klient.messages.parse(
        model=MODELL,
        max_tokens=2000,
        thinking={"type": "disabled"},
        system=SYSTEM,
        messages=[{"role": "user", "content": f"Podd: {podd}\nAvsnitt: {avsnitt['titel']}\n\n{avsnitt['text']}"}],
        output_format=Svar,
    )
    if svar.parsed_output is None:
        raise ValueError(f"inget tolkbart svar ({svar.stop_reason})")
    return svar.parsed_output.erbjudanden


def spara_erbjudande(koder, podd, avsnitt, e):
    """Lägger till erbjudandet, eller uppdaterar senast_sedd om det redan finns."""
    nyckel = "|".join(s.strip().lower() for s in (podd, e["butik"], e["kod"] or e["lank"] or ""))
    post = koder.setdefault(nyckel, {**e, "podd": podd, "forst_sedd": avsnitt["datum"], "senast_sedd": ""})
    post["forst_sedd"] = min(post["forst_sedd"], avsnitt["datum"])
    if avsnitt["datum"] >= post["senast_sedd"]:
        post.update(e, senast_sedd=avsnitt["datum"], senaste_avsnitt=avsnitt["titel"])


LAND = {"svenska": "se", "engelska": "en", "tyska": "de", "franska": "fr"}
LAND_NAMN = {"en": "USA/UK m.fl.", "de": "Tyskland", "fr": "Frankrike"}


def las_poddlista():
    """[(url, land)]. Rubrikerna # Svenska/Engelska/Tyska/Franska anger landet för raderna under; före första är det svenskt."""
    land, ut = "se", []
    for r in (ROT / "poddar.txt").read_text().splitlines():
        if m := re.match(r"#\s*(svenska|engelska|tyska|franska)\b", r, re.I):
            land = LAND[m[1].lower()]
        elif r.strip() and not r.startswith("#"):
            ut.append((r.split("  #")[0].strip(), land))
    return ut


def skriv_tabell(koder):
    rader = sorted(koder.values(), key=lambda k: (k["podd"], k["butik"]))
    print(f"\n{'PODD':<32}{'BUTIK':<22}{'KOD':<18}{'RABATT':<26}SENAST SEDD")
    for k in rader:
        print(f"{k['podd'][:30]:<32}{k['butik'][:20]:<22}{(k['kod'] or '(länk)')[:16]:<18}"
              f"{k['rabatt'][:24]:<26}{k['senast_sedd']}")
    print(f"\n{len(rader)} erbjudanden från {len({k['podd'] for k in rader})} poddar")


def slug(namn):
    namn = namn.lower().translate(str.maketrans("åäöé", "aaoe"))
    return re.sub(r"[^a-z0-9]+", "-", namn).strip("-") or "podd"  # ponytail: ingen krockhantering, lägg till om två poddar får samma slug


def aktuella(koder, idag):
    """Koder som setts de senaste MAX_ALDER dagarna och inte har gått ut."""
    grans = (idag - timedelta(days=MAX_ALDER)).isoformat()
    return [k for k in koder.values()
            if k["senast_sedd"] >= grans and not (k["giltig_till"] and k["giltig_till"] < idag.isoformat())]


MANADER = "jan feb mar apr maj jun jul aug sep okt nov dec".split()

STAMP = """/* Hallmark · shape: Index-First (kept from the Almanac build) · genre: editorial · theme: Carnival (by request, from deal 3/3, seed swedish-directory-discount-codes-f04c·2ab7972a·2026-12-20·r0) · carnival: custom drop, dove blue and rust at the user's request · redesign: restyle
 * hero: Index on the dove-blue field · nav: edge-aligned, the wordmark and one link · footer: index columns of every podcast on the rust band · imagery: none · signature: every code a dove-blue ticket on a hard ink shadow that presses in and turns rust when it is copied
 * axes: light/display-heavy/chromatic-blue · posture: full-palette · contrast: pass · fold: pass · copy: verbatim · v2.0.0 */
/* Hallmark · pre-emit critique: P4 H4 E4 S4 R3 V3 · weakest: R, 465 tickets is a loud page by design, softened to a dove blue and rust; the rows stay on paper and only the code itself takes the fill */
/* Hallmark · copy: verbatim · episode and video titles are quoted as each podcast published them, dashes and straight quotes included */
/* Hallmark · dropped partiklar · the particle animation of codes was cut in the Almanac build and stays out of Carnival's still prints */
/* Hallmark · waive 78 · every h2 below the head is one of 328 company entries in the index · company names are set at title size so the list of codes scans */
/* Hallmark · waive 44c · Index posture, the list of codes starts inside the first screen under the search · the list of codes is the visual this page leads with */
/* Hallmark · waive 59 · one list parted by rust rules between companies, no section seams · a directory of codes reads as one ledger, not a run of sections */
/* Hallmark · waive 77 · the head block is the hero over the list, one line and the search · the list of codes carries the mass of the page */
/* Hallmark · waive 49b · podcast names are their own titles, two lines at most · names like Det inre skiftet med Helena Önnevik cannot shorten */
/* Hallmark · dismissed 69 · the price sits in six offers quoted from video descriptions, a ledger repeating by nature */
/* Hallmark · answered F1 · straight quotes sit only inside episode titles quoted as published */
/* Hallmark · answered F2 · three-dot ellipses sit only inside episode titles quoted as published */
"""

TOKENS = """:root {
  color-scheme: light;
  --space-3xs: 2px; --space-2xs: 4px; --space-xs: 8px; --space-sm: 12px; --space-md: 16px; --space-lg: 24px; --space-xl: 40px; --space-2xl: 64px; --space-3xl: 96px; --space-4xl: 144px;
  --text-xs: 0.8125rem; --text-sm: 0.875rem; --text-md: 1rem; --text-lg: 1.25rem; --text-xl: 1.5625rem; --text-2xl: 1.953rem; --text-3xl: 2.441rem;
  --text-poster: clamp(4rem, 10vw, 10rem); --text-title: clamp(1.75rem, 1.2vw + 1.2rem, 2.441rem); --text-lead: clamp(1.125rem, 0.35vw + 1rem, 1.375rem);
  --ease-out: cubic-bezier(0.16, 1, 0.3, 1);
  --dur-micro: 120ms; --dur-short: 220ms;
  --container: 1440px; --gutter: 64px; --gap-columns: 32px; --section-gap-s: 120px;
  --z-sticky: 200;
  --color-paper: oklch(95% 0.01 235); --color-paper-2: oklch(91% 0.015 235); --color-paper-3: oklch(85% 0.02 235);
  --color-ink: oklch(24% 0.03 245); --color-ink-2: oklch(32% 0.03 245); --color-muted: oklch(42% 0.03 245);
  --color-accent: oklch(83% 0.055 228); --color-accent-2: oklch(46% 0.11 45);
  --color-accent-ink: oklch(24% 0.03 245); --color-on-accent-2: oklch(97% 0.01 80); --color-on-accent-2-muted: oklch(90% 0.03 45);
  --color-rule: oklch(46% 0.11 45); --color-rule-soft: oklch(82% 0.04 45); --color-focus: oklch(46% 0.11 45);
  --font-display: "Big Shoulders Display", Impact, sans-serif; --font-body: "Golos Text", system-ui, sans-serif;
  --radius-pill: 2px; --rule-hair: 1px; --rule-bar: 2px; --shadow-card: 4px 4px 0 var(--color-ink); --shadow-press: 1px 1px 0 var(--color-ink);
  --tracking-display: 0.015em; --display-weight: 800;
}
*, *::before, *::after { box-sizing: border-box; }
html, body { overflow-x: clip; }
html { scrollbar-color: var(--color-accent-2) var(--color-paper); scroll-padding-top: var(--space-3xl); }
body { margin: 0; background: var(--color-paper); color: var(--color-ink); font-family: var(--font-body); font-size: var(--text-md); line-height: 1.5; -webkit-font-smoothing: antialiased; caret-color: var(--color-accent-2); }
::selection { background: var(--color-accent); color: var(--color-accent-ink); }
:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 2px; }
a { color: inherit; text-decoration-thickness: 2px; text-underline-offset: 0.2em; text-decoration-color: var(--color-accent-2); }
h1, h2, h3 { margin: 0; font-family: var(--font-display); font-weight: var(--display-weight); font-synthesis: none; text-transform: uppercase; letter-spacing: var(--tracking-display); line-height: 1; overflow-wrap: break-word; min-width: 0; text-wrap: balance; }
h1 { max-width: 18ch; } h2 { max-width: 30ch; }
.lead { font-size: var(--text-lead); line-height: 1.45; max-width: 52ch; }
p { margin: 0; text-wrap: pretty; }
[hidden] { display: none !important; }
button, input { font: inherit; }
.container { width: 100%; max-width: var(--container); margin-inline: auto; padding-inline: var(--gutter); }
@media (max-width: 60rem) { :root { --gutter: 24px; --section-gap-s: 80px; } }
@media (max-width: 40rem) { :root { --gutter: 16px; --section-gap-s: 56px; --gap-columns: 16px; } }
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration: 0.01ms !important; animation-iteration-count: 1 !important; transition-duration: 0.01ms !important; scroll-behavior: auto !important; } }
"""

CSS = STAMP + TOKENS + """
.field { background: var(--color-accent); color: var(--color-accent-ink); border-bottom: var(--rule-bar) solid var(--color-ink); }
.topp { display: flex; justify-content: space-between; align-items: center; gap: var(--space-md); min-height: 80px; }
.ordmark { font: 800 var(--text-2xl)/1 var(--font-display); text-transform: uppercase; letter-spacing: var(--tracking-display); text-decoration: none; }
.topp a:not(.ordmark) { display: inline-flex; align-items: center; min-height: 44px; font-weight: 500; white-space: nowrap; text-decoration-color: var(--color-ink); }
.topp a:not(.ordmark):hover { color: var(--color-accent-2); text-decoration-color: var(--color-accent-2); }
.huvud { display: grid; grid-template-columns: repeat(12, minmax(0, 1fr)); gap: var(--space-lg) var(--gap-columns); align-items: end; padding-block: var(--space-xl) var(--space-2xl); }
.huvud h1 { grid-column: 1 / 12; font-size: var(--text-poster); line-height: 0.92; }
.huvud .lead { grid-column: 1 / 7; font-weight: 500; }
.verktyg { position: sticky; top: 0; z-index: var(--z-sticky); display: flex; flex-wrap: wrap; gap: var(--space-sm) var(--space-lg); align-items: center; padding-block: var(--space-md); background: var(--color-paper); }
#sok { flex: 1 1 20rem; min-width: 0; height: 52px; padding: 0 var(--space-md); border: var(--rule-bar) solid var(--color-ink); border-radius: var(--radius-pill); background: var(--color-paper-2); color: var(--color-ink); font-size: var(--text-lg); }
#sok::placeholder { color: var(--color-muted); }
#sok:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 3px; }
.lander { display: inline-flex; gap: var(--space-sm); height: 52px; }
.lander button, .mer { padding: 0 var(--space-lg); border: var(--rule-bar) solid var(--color-ink); border-radius: var(--radius-pill); background: var(--color-paper); color: var(--color-ink); box-shadow: var(--shadow-card); font: 800 var(--text-xl)/1 var(--font-display); text-transform: uppercase; letter-spacing: var(--tracking-display); white-space: nowrap; cursor: pointer; transition: background-color var(--dur-short) var(--ease-out), color var(--dur-short) var(--ease-out); }
.lander button:hover, .mer:hover { background: var(--color-paper-2); }
.lander button:active, .mer:active, .kod:active { box-shadow: var(--shadow-press); transform: translate(3px, 3px); }
.lander button[aria-pressed=true] { background: var(--color-accent-2); color: var(--color-on-accent-2); }
.lander button:focus-visible, .kod:focus-visible, .mer:focus-visible { outline: 2px solid var(--color-focus); outline-offset: 4px; }
#sok:disabled, .kod:disabled, .mer:disabled, .lander button:disabled { opacity: 0.55; cursor: not-allowed; transform: none; }
.arkrad { padding-block: var(--space-lg) var(--space-md); font-size: var(--text-sm); color: var(--color-muted); }
.foretag, .arkhuvud { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 3fr); gap: var(--gap-columns); }
.arkhuvud { padding-bottom: var(--space-sm); border-bottom: var(--rule-bar) solid var(--color-ink); font: 500 var(--text-sm)/1.3 var(--font-body); color: var(--color-muted); }
.foretag { padding-block: var(--space-xl); border-bottom: var(--rule-bar) solid var(--color-rule); }
.foretag h2, .ark--podd h2 { font-size: var(--text-title); line-height: 0.95; }
.antal { display: block; margin-top: var(--space-xs); font: 500 var(--text-sm)/1.3 var(--font-body); text-transform: none; letter-spacing: 0; color: var(--color-muted); }
.kort, .tre { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--space-xs) var(--gap-columns); align-items: start; }
.kort:not([hidden]) ~ .kort:not([hidden]) { margin-top: var(--space-lg); padding-top: var(--space-lg); border-top: var(--rule-hair) solid var(--color-rule-soft); }
.ark--podd .kort { padding-block: var(--space-xl); border-bottom: var(--rule-bar) solid var(--color-rule); }
.ark--podd .kort + .kort { margin-top: 0; padding-top: var(--space-xl); border-top: 0; }
.via { font-weight: 500; }
.via a:hover, .lank:hover { color: var(--color-accent-2); }
.tagg { display: block; margin-top: var(--space-2xs); font-size: var(--text-sm); color: var(--color-muted); }
.rabatt { font: 800 var(--text-xl)/1.05 var(--font-display); text-transform: uppercase; letter-spacing: var(--tracking-display); color: var(--color-ink); }
.meta { margin-top: var(--space-xs); font-size: var(--text-sm); color: var(--color-muted); }
.atg { display: flex; flex-direction: column; gap: var(--space-sm); align-items: flex-start; }
.kod { display: inline-flex; flex-wrap: wrap; align-items: center; gap: var(--space-2xs) var(--space-md); min-height: 52px; max-width: calc(100% - 4px); padding: var(--space-xs) var(--space-md); border: var(--rule-bar) solid var(--color-ink); border-radius: var(--radius-pill); background: var(--color-accent); color: var(--color-accent-ink); box-shadow: var(--shadow-card); text-align: left; cursor: pointer; transition: background-color var(--dur-short) var(--ease-out), color var(--dur-short) var(--ease-out); }
.kod code { font: 800 var(--text-xl)/1 var(--font-display); letter-spacing: 0.02em; white-space: nowrap; }
.kod span { font: 500 var(--text-sm)/1 var(--font-body); white-space: nowrap; }
.kod:hover { background: var(--color-paper); }
.kod.tagen { background: var(--color-accent-2); color: var(--color-on-accent-2); }
.lank { display: inline-flex; align-items: center; min-height: 44px; font-size: var(--text-sm); font-weight: 500; white-space: nowrap; }
.tom { padding-block: var(--space-xl); font: 800 var(--text-2xl)/1.05 var(--font-display); text-transform: uppercase; letter-spacing: var(--tracking-display); }
.mer { min-height: 52px; margin-top: var(--space-xl); }
main { padding-bottom: var(--section-gap-s); }
.fot { padding-block: var(--section-gap-s) var(--space-2xl); background: var(--color-accent-2); color: var(--color-on-accent-2); }
.fot h2 { font-size: var(--text-title); }
.fot a { text-decoration-color: var(--color-accent); }
.fot a:hover { color: var(--color-accent); }
.fot :focus-visible { outline-color: var(--color-accent); }
.poddar { columns: 3 18rem; column-gap: var(--gap-columns); margin: var(--space-xl) 0 0; padding: var(--space-lg) 0 0; list-style: none; border-top: var(--rule-bar) solid var(--color-accent); }
.poddar li { break-inside: avoid; }
.poddar a { display: inline-block; padding-block: var(--space-2xs); }
.villkor { max-width: 65ch; margin-top: var(--space-3xl); font-size: var(--text-sm); color: var(--color-on-accent-2-muted); }
@media (max-width: 75rem) {
  .foretag, .arkhuvud { grid-template-columns: minmax(0, 1fr); gap: var(--space-md); }
  .arkhuvud > span:first-child { display: none; }
}
@media (max-width: 60rem) {
  .huvud { padding-block: var(--space-lg) var(--space-xl); }
  .huvud h1, .huvud .lead { grid-column: 1 / -1; }
  .arkhuvud { display: none; }
  .foretag, .kort { grid-template-columns: minmax(0, 1fr); gap: var(--space-xs); }
  .foretag { gap: var(--space-md); }
}
@media (max-width: 40rem) {
  .lander button { padding: 0 var(--space-md); }
  .poddar { columns: 2; font-size: var(--text-sm); line-height: 1.3; }
  .poddar a { min-height: 24px; padding-block: var(--space-3xs); }
}"""

JS = """function kopiera(b){navigator.clipboard.writeText(b.dataset.kod).then(function(){var s=b.querySelector('span'),t=s.textContent;s.textContent='Kopierad';b.classList.add('tagen');setTimeout(function(){s.textContent=t;b.classList.remove('tagen')},1500)})}
var sok=document.getElementById('sok'),VISA=24,land='se',alla=false,mer=document.getElementById('visa-alla');
function filtrera(){var q=sok.value.trim().toLowerCase(),n=0,dolda=0,utl=0;document.querySelectorAll('section[data-sok]').forEach(function(s){var traff=s.dataset.sok.indexOf(q)>-1,ok=0;s.querySelectorAll('.kort').forEach(function(k){var v=land=='alla'||k.dataset.land==land;k.hidden=!v;ok+=v});var a=s.querySelector('.antal');if(a)a.textContent=ok>1?ok+' erbjudanden':'';if(traff&&!ok)utl++;var syns=!!(traff&&ok>0&&(q||alla||n<VISA));if(traff&&ok&&!syns)dolda++;s.hidden=!syns;n+=syns});mer.hidden=!dolda;mer.textContent='Visa alla '+(n+dolda)+' företag';var i=document.getElementById('inget');i.hidden=n>0;i.textContent='Ingen rabattkod hittad för ”'+sok.value.trim()+'”.'+(utl?' Det finns träffar bland utländska koder. Välj Alla länder.':'')}
if(sok){sok.addEventListener('input',filtrera);mer.addEventListener('click',function(){alla=true;filtrera()});document.querySelectorAll('.lander button').forEach(function(b){b.addEventListener('click',function(){land=b.dataset.land;document.querySelectorAll('.lander button').forEach(function(x){x.setAttribute('aria-pressed',x===b)});filtrera()})});filtrera()}"""

FONTER = (ROT / "fonter" / "fonter.css").read_text()  # Big Shoulders Display och Golos Text (OFL), latin och latin-ext, ur Google Fonts


def datum(iso):
    ar, manad, dag = iso.split("-")
    return f"{int(dag)} {MANADER[int(manad) - 1]} {ar}"


def kod_html(k, forsta=None, land="se"):
    """En rad i arket: första cellen (podden på startsidan, annars butiken), erbjudandet, koden och länken."""
    e = html.escape
    tagg = '<span class="tagg">Poddens eget</span>' if k.get("eget") else ""
    if land in LAND_NAMN:
        tagg += f'<span class="tagg land">{LAND_NAMN[land]}</span>'
    forsta = forsta or f'<h2>{e(k["butik"])}</h2>'
    rabatt = f'<p class="rabatt">{e(k["rabatt"])}</p>' if k["rabatt"] else ""
    meta = f"Sedd {datum(k['senast_sedd'])}"
    titel = k["senaste_avsnitt"] or ""
    if titel:
        meta += f" i ”{e(titel if len(titel) <= 60 else titel[:57].rstrip() + '…')}”"
    if k["giltig_till"]:
        meta = f"Gäller till {datum(k['giltig_till'])}. {meta}"
    atg = ""
    if k["kod"]:
        atg += (f'<button class="kod" type="button" data-kod="{e(k["kod"])}" onclick="kopiera(this)">'
                f'<code>{e(k["kod"])}</code><span>Kopiera</span></button>')
    lank = k["lank"] or ""
    if re.match(r"https?://", lank):  # aldrig javascript: eller liknande från flödet
        atg += f'<a class="lank" href="{e(lank)}" rel="nofollow noopener">Till erbjudandet</a>'
    return (f'<article class="kort" data-land="{land}"><div>{forsta}{tagg}</div>'
            f'<div>{rabatt}<p class="meta">{meta}</p></div><div class="atg">{atg}</div></article>')


def sida_html(titel, ingress, innehall, rot, alla, lank=("#poddar", "Alla poddar och kanaler")):
    e = html.escape
    fonter = "\n" + FONTER.replace("{rot}", rot)
    return (f'<!doctype html><html lang="sv"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(titel)}</title><meta name="description" content="{e(ingress)}"><style>{CSS}{fonter}</style></head>'
            f'<body><div class="field"><header class="topp container"><a class="ordmark" href="{rot}"><span>podd</span><span>koder</span></a>'
            f'<a href="{lank[0]}">{lank[1]}</a></header><div class="huvud container"><h1>{e(titel)}</h1><p class="lead">{e(ingress)}</p></div></div>'
            f'<main class="container">{innehall}</main>'
            f'<footer class="fot" id="poddar"><div class="container"><h2>Alla poddar och kanaler</h2>{alla}'
            f'<p class="villkor">Koderna hämtas automatiskt ur avsnitts- och videobeskrivningar och är inte testade. Utländska koder gäller ofta bara i sitt land. '
            f"Sajten har inget samarbete med poddarna, kanalerna eller butikerna.</p></div></footer><script>{JS}</script></body></html>")


def startsida_html(akt, alla, land=None, idag=None):
    """Startsidan: sök på företag, erbjudandena grupperade per företag. Svenska koder visas först, utländska via filtret."""
    e = html.escape
    land = land or {}
    lnd = lambda k: land.get(k["podd"], "se")
    per_butik = {}
    for k in sorted(akt, key=lambda k: k["senast_sedd"], reverse=True):
        per_butik.setdefault(k["butik"].strip().lower(), []).append(k)
    # flest svenska poddar först, sedan flest poddar, nyast, bokstavsordning; företag med bara poddens egna erbjudanden sist
    butiker = sorted(per_butik.items(), key=lambda b: b[0])
    butiker.sort(key=lambda b: b[1][0]["senast_sedd"], reverse=True)
    butiker.sort(key=lambda b: (all(k.get("eget") for k in b[1]), -len({k["podd"] for k in b[1] if lnd(k) == "se"}),
                                -len({k["podd"] for k in b[1]})))

    uppd = f" Uppdaterad {datum(idag.isoformat())}." if idag else ""
    ut = ('<div class="verktyg"><input id="sok" type="search" placeholder="Sök företag, podd eller kod" aria-label="Sök företag, podd eller kod">'
          '<div class="lander" role="group" aria-label="Visa koder från">'
          '<button type="button" data-land="se" aria-pressed="true">Sverige</button>'
          '<button type="button" data-land="alla" aria-pressed="false">Alla länder</button></div></div>'
          f'<div class="ark"><p class="arkrad">{len(akt)} erbjudanden hos {len(butiker)} företag, hämtade ur '
          f'{len({k["podd"] for k in akt})} poddar och YouTube-kanaler.{uppd}</p>'
          '<div class="arkhuvud" aria-hidden="true"><span>Företag</span><div class="tre"><span>Podd eller kanal</span>'
          '<span>Erbjudande</span><span>Kod och länk</span></div></div>'
          '<p id="inget" class="tom" hidden></p>')
    for nyckel, lista in butiker:
        kort = "".join(
            kod_html(k, f'<p class="via"><a href="podd/{slug(k["podd"])}/">{e(k["podd"])}</a></p>', lnd(k))
            for k in lista)
        sokord = e(" ".join([nyckel] + [f'{k["podd"]} {k["kod"] or ""} {k["rabatt"]}'.lower() for k in lista]))
        antal = f'<small class="antal">{f"{len(lista)} erbjudanden" if len(lista) > 1 else ""}</small>'
        ut += (f'<section class="foretag" data-sok="{sokord}"><h2>{e(lista[0]["butik"])}{antal}</h2>'
               f'<div>{kort}</div></section>')
    if not butiker:
        ut += '<p class="tom">Inga aktuella koder.</p>'
    ut += "</div>"
    if butiker:
        ut += '<button id="visa-alla" class="mer" type="button" hidden></button>'
    ingress = "Sök på ett företag och se om någon podd har en rabattkod."
    return sida_html("Rabattkoder från poddar och YouTube", ingress, ut, "./", alla.replace("{rot}", ""))


def generera(data, idag, mapp=None):
    mapp = mapp or ROT / "site"
    mapp.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROT / "fonter", mapp / "fonter", dirs_exist_ok=True, ignore=shutil.ignore_patterns("*.css"))
    e = html.escape
    akt = aktuella(data["koder"], idag)
    per_podd = {namn: [] for namn in data["poddar"]}
    for k in akt:
        per_podd.setdefault(k["podd"], []).append(k)
    for lista in per_podd.values():
        lista.sort(key=lambda k: k["senast_sedd"], reverse=True)
        lista.sort(key=lambda k: bool(k.get("eget")))  # sponsorer före poddens egna, nyast först inom varje

    alla = "".join(f'<li><a href="{{rot}}podd/{slug(n)}/">{e(n)}</a></li>' for n in sorted(per_podd, key=str.lower))
    alla = f'<ul class="poddar">{alla}</ul>'

    for namn, lista in per_podd.items():
        kort = "".join(kod_html(k, land=data.get("land", {}).get(namn, "se")) for k in lista)
        innehall = ('<div class="ark ark--podd"><div class="arkhuvud tre" aria-hidden="true"><span>Företag</span>'
                    f'<span>Erbjudande</span><span>Kod och länk</span></div>{kort}</div>' if kort
                    else '<div class="ark"><p class="tom">Inga aktuella koder.</p></div>')
        ingress = (f"{len(lista)} aktuella rabattkoder och erbjudanden från {namn}." if lista
                   else f"Just nu finns inga aktuella rabattkoder från {namn}.")
        fil = mapp / "podd" / slug(namn) / "index.html"
        fil.parent.mkdir(parents=True, exist_ok=True)
        fil.write_text(sida_html(f"Rabattkoder från {namn}", ingress, innehall, "../../", alla.replace("{rot}", "../../"),
                                 ("../../", "Alla rabattkoder")))

    (mapp / "index.html").write_text(startsida_html(akt, alla, data.get("land"), idag))


def uppdatera(data):
    klient = anthropic.Anthropic()
    idag = date.today()
    grans = (idag - timedelta(days=MAX_ALDER)).isoformat()
    hamtade = 0

    for url, land in las_poddlista():
        try:
            podd, avsnitt = tolka_flode(hamta(url))
        except Exception as fel:  # ett trasigt flöde får inte stoppa resten
            print(f"FEL flöde {url}: {fel}", file=sys.stderr)
            continue
        hamtade += 1
        data["land"][podd] = land
        if podd not in data["poddar"]:
            data["poddar"].append(podd)
        nya = [a for a in avsnitt if a["datum"] >= grans and a["guid"] not in data["avsnitt"]]

        def kor(a):
            try:
                return a, plocka_ut(klient, podd, a)
            except anthropic.AuthenticationError:
                raise
            except Exception as fel:  # avsnittet markeras inte, provas igen nästa körning
                print(f"FEL avsnitt {podd} / {a['titel']}: {fel}", file=sys.stderr)
                return a, None

        with ThreadPoolExecutor(8) as pool:
            resultat = list(pool.map(kor, nya))
        for a, erbjudanden in resultat:
            if erbjudanden is None:
                continue
            data["avsnitt"][a["guid"]] = a["datum"]
            for e in erbjudanden:
                spara_erbjudande(data["koder"], podd, a, e.model_dump())
        print(f"{podd}: {len(nya)} nya avsnitt")
        DATAFIL.write_text(json.dumps(data, ensure_ascii=False, indent=1))

    if not hamtade:
        sys.exit("Inget flöde gick att hämta.")
    rensgrans = (idag - timedelta(days=90)).isoformat()
    data["avsnitt"] = {g: d for g, d in data["avsnitt"].items() if d >= rensgrans}
    DATAFIL.write_text(json.dumps(data, ensure_ascii=False, indent=1))


NYAFIL = ROT / "nya.json"
UTFIL = ROT / "utplock.json"
REKLAM = re.compile(r"kod|code|rabatt|discount|promo|erbjudande|gratis|free trial|sponsor|\d ?%", re.I)


def reklamrader(text):
    """Bara raderna med ett reklamord och raden före och efter: en fjärdedel av texten, för Claude att läsa."""
    rader = text.splitlines()
    behall = {j for i, r in enumerate(rader) if REKLAM.search(r) for j in (i - 1, i, i + 1)}
    return "\n".join(r for i, r in enumerate(rader) if i in behall)


def hamta_nya(data):
    """Utan API-nyckel, steg 1: nya avsnitt som kan ha erbjudanden skrivs till nya.json, där Claude läser dem."""
    grans = (date.today() - timedelta(days=MAX_ALDER)).isoformat()
    ut = []
    for url, land in las_poddlista():
        try:
            podd, avsnitt = tolka_flode(hamta(url))
        except Exception as fel:  # ett trasigt flöde får inte stoppa resten
            print(f"FEL flöde {url}: {fel}", file=sys.stderr)
            continue
        data["land"][podd] = land
        if podd not in data["poddar"]:
            data["poddar"].append(podd)
        for a in avsnitt:
            if a["datum"] < grans or a["guid"] in data["avsnitt"]:
                continue
            if REKLAM.search(a["text"]):
                ut.append({"podd": podd, **a, "text": reklamrader(a["text"])})
            else:  # ponytail: inget reklamord, alltså inget erbjudande; Claude slipper läsa det
                data["avsnitt"][a["guid"]] = a["datum"]
    NYAFIL.write_text(json.dumps(ut, ensure_ascii=False, indent=1))
    DATAFIL.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    print(f"{len(ut)} nya avsnitt i {NYAFIL.name}")


def importera(data):
    """Steg 2: utplock.json är [{"guid": …, "erbjudanden": [Erbjudande, …]}] för avsnitten i nya.json.
    Avsnitt som saknas i utplock.json förblir olästa och kommer med nästa gång."""
    nya = {a["guid"]: a for a in json.loads(NYAFIL.read_text())}
    for r in json.loads(UTFIL.read_text()):
        a = nya[r["guid"]]
        erbjudanden = [Erbjudande(**e).model_dump() for e in r["erbjudanden"]]  # kontrollerar fälten
        data["avsnitt"][a["guid"]] = a["datum"]
        for e in erbjudanden:
            spara_erbjudande(data["koder"], a["podd"], a, e)
    rensgrans = (date.today() - timedelta(days=90)).isoformat()
    data["avsnitt"] = {g: d for g, d in data["avsnitt"].items() if d >= rensgrans}
    DATAFIL.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    NYAFIL.unlink()
    UTFIL.unlink()


def main():
    data = json.loads(DATAFIL.read_text()) if DATAFIL.exists() else {}
    data = {"avsnitt": {}, "koder": {}, "poddar": [], "land": {}, **data}
    kommando = sys.argv[1:]
    if kommando == ["hamta"]:
        return hamta_nya(data)
    if kommando == ["importera"]:
        importera(data)
    elif kommando != ["sajt"]:  # "sajt" bygger bara om sidorna ur koder.json; inget kommando kör allt via API:t
        uppdatera(data)
    generera(data, date.today())
    skriv_tabell({str(i): k for i, k in enumerate(aktuella(data["koder"], date.today()))})


if __name__ == "__main__":
    main()
