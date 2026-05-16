"""Weekly Cookbook — single-source-of-truth Streamlit webapp.

Database-backed (recipes.db). Sidebar nav with four pages:
  - This week    — read the cookbook, mark cooked, rate as you eat.
  - Shopping     — pick recipes for any week, build grocery list, search Ocado.
  - Recipe book  — every week you've cooked, sort/filter, retroactive ratings.
  - Generate new — call Claude with your history + ratings to write a new week,
                   replace any recipe you don't fancy, then save.

Run:
    streamlit run app.py
"""

from __future__ import annotations

import datetime as dt
import hmac
import io
import json
import os
import re
import sys
import time
from fractions import Fraction
from html import escape

import streamlit as st
from curl_cffi import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from streamlit.components.v1 import html as components_html

from core import db, generator

# Ocado search pacing + behaviour
OCADO_DELAY_SECONDS = 2.0
PANTRY_AUTO_SKIP = True

# Bayesian prior for the value-score tiebreaker on Ocado results
VALUE_SCORE_PRIOR_RATING = 3.5
VALUE_SCORE_PRIOR_COUNT = 5

# If set, the Generate page asks for this password before allowing access.
# Leave unset (or empty) to disable the gate entirely.
GENERATE_PASSWORD = os.environ.get("GENERATE_PASSWORD", "").strip()

# Per-IP exponential backoff: delay = min(2 ** (failures - 1), 300) seconds.
# Bucket is the client IP from X-Forwarded-For (Caddy sets this); falls back
# to a shared "unknown" bucket if no proxy header is present.
GEN_BACKOFF_CAP_SECONDS = 300
GEN_UNLOCK_TTL_SECONDS = 12 * 3600


def _client_ip() -> str:
    try:
        headers = st.context.headers
    except Exception:
        return "unknown"
    fwd = headers.get("X-Forwarded-For") or headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip() or "unknown"
    real = headers.get("X-Real-Ip") or headers.get("x-real-ip")
    if real:
        return real.strip() or "unknown"
    return "unknown"


def _gen_backoff_seconds(failures: int) -> int:
    if failures <= 0:
        return 0
    return min(2 ** (failures - 1), GEN_BACKOFF_CAP_SECONDS)

# ---------------------------------------------------------------------------
# Cookbook HTML rendering (visual template, locked)
# ---------------------------------------------------------------------------

COOKBOOK_CSS = """
<style>
.cookbook, .cookbook-page { font-family: 'Lexend', -apple-system, BlinkMacSystemFont, sans-serif; color: #2b2b2b; }
.cookbook *, .cookbook-page * { box-sizing: border-box; }

.cookbook-page {
    width: 100%;
    max-width: 760px;
    margin: 0 auto 18px auto;
    border-radius: 14px;
    box-shadow: 0 4px 18px rgba(60, 40, 20, 0.08);
    overflow: hidden;
}

.cb-recipe { background: #fbf5ec; border-top: 18px solid var(--accent, #e57b56); padding: 28px 36px 24px 36px; }
.cb-recipe-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 8px; }
.cb-recipe-eyebrow { color: var(--accent, #e57b56); font-size: 12px; letter-spacing: 0.3em; text-transform: uppercase; font-weight: 600; padding-top: 4px; }
.cb-recipe-title { display: block; font-size: 30px; font-weight: 800; line-height: 1.05; color: #1a1a1a; margin: 0 0 8px 0; letter-spacing: -0.02em; }
.cb-recipe-tagline { font-family: 'Lora', 'Georgia', serif; font-style: italic; color: #6e6e6e; font-size: 14px; line-height: 1.5; margin: 0 0 14px 0; }
.cb-recipe-meta { display: flex; gap: 6px; align-items: center; flex-shrink: 0; }
.cb-time-badge { background: var(--accent, #e57b56); color: #ffffff; font-size: 13px; font-weight: 700; padding: 5px 12px; border-radius: 999px; line-height: 1.2; white-space: nowrap; letter-spacing: -0.005em; }
.cb-diet-badge { background: rgba(0,0,0,0.04); color: #6e6e6e; font-size: 11px; font-weight: 700; padding: 5px 10px; border-radius: 999px; line-height: 1.2; white-space: nowrap; letter-spacing: 0.06em; }
.cb-recipe-section { display: grid; grid-template-columns: 1fr 1.4fr; gap: 24px; }
.cb-section-header { font-size: 15px; font-weight: 700; color: #1a1a1a; margin: 0 0 10px 0; display: flex; align-items: center; gap: 8px; }
.cb-section-num { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; background: var(--accent, #e57b56); color: #ffffff; border-radius: 50%; font-size: 12px; font-weight: 700; }
.cb-ingredients-list { list-style: none; padding: 0; margin: 0; }
.cb-ingredients-list li { display: flex; align-items: flex-start; padding: 6px 0; border-bottom: 1px dashed #e6dccc; font-size: 13px; line-height: 18px; gap: 10px; }
.cb-ingredients-list li:last-child { border-bottom: none; }
.cb-ing-amount { flex: 0 0 70px; color: #2b2b2b; line-height: 18px; }
.cb-ing-name { flex: 1; color: #4a4a4a; line-height: 18px; }
.cb-steps-list { list-style: none; padding: 0; margin: 0; }
.cb-step-item { display: flex; gap: 10px; margin-bottom: 12px; align-items: flex-start; }
.cb-step-num { flex: 0 0 22px; width: 22px; height: 22px; line-height: 19px; text-align: center; background: #ffffff; color: var(--accent, #e57b56); border: 1.5px solid var(--accent, #e57b56); border-radius: 50%; font-size: 12px; font-weight: 700; }
.cb-step-body { flex: 1; font-size: 13px; line-height: 1.5; color: #2b2b2b; }
.cb-step-title { font-weight: 700; color: #1a1a1a; display: block; margin-bottom: 2px; font-size: 13.5px; }
.cb-step-body strong { background: var(--accent-tint, #fdf3da); padding: 1px 6px; border-radius: 3px; color: #1a1a1a; font-weight: 700; white-space: nowrap; }
.cb-recipe-footer { margin-top: 16px; padding-top: 12px; border-top: 1px solid #e6dccc; text-align: center; color: #b07a5a; font-family: 'Lora', 'Georgia', serif; font-style: italic; font-size: 12px; }
.cookbook-page.cb-cooked { opacity: 0.5; filter: grayscale(0.5); transition: opacity 200ms ease, filter 200ms ease; }
.cookbook-page.cb-cooked .cb-recipe { background: #f3eee5; }
.cb-added-badge { display: inline-block; background: #c8e6c9; color: #2e7d32; padding: 2px 10px; border-radius: 999px; font-size: 10px; font-weight: 700; letter-spacing: 0.08em; margin-left: 10px; vertical-align: middle; }
.cb-rating-row { margin-top: 10px; padding: 8px 12px; background: #ffffff; border: 1px solid #e6dccc; border-radius: 8px; font-size: 12px; color: #6e6e6e; display: flex; align-items: center; gap: 10px; }
.cb-stars-display { color: #d4a541; font-size: 14px; letter-spacing: 1px; }
</style>
"""


def hex_to_tint(hex_color: str, mix: float = 0.82) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    r = int(r + (255 - r) * mix)
    g = int(g + (255 - g) * mix)
    b = int(b + (255 - b) * mix)
    return f"#{r:02x}{g:02x}{b:02x}"


def _clean(html: str) -> str:
    """Strip per-line leading whitespace so st.markdown(unsafe_allow_html=True)
    doesn't treat 4+-space-indented lines as code blocks (which leaks raw HTML)."""
    return "\n".join(line.lstrip() for line in html.splitlines()).strip()


def render_recipe_html(
    recipe: dict,
    is_added: bool,
    is_cooked: bool = False,
    show_rating_in_card: bool = True,
) -> str:
    color = recipe["color"]
    tint = hex_to_tint(color)
    cuisine_label = recipe["cuisine"].upper()
    page_class = "cookbook-page cb-cooked" if is_cooked else "cookbook-page"

    ing_items = "\n".join(
        f'<li>'
        f'<span class="cb-ing-amount">{escape(i.get("amount", ""))}</span>'
        f'<span class="cb-ing-name">{escape(i.get("name", ""))}</span>'
        f'</li>'
        for i in recipe.get("ingredients", [])
    )

    step_items = "\n".join(
        f'<li class="cb-step-item">'
        f'<div class="cb-step-num">{idx + 1}</div>'
        f'<div class="cb-step-body">'
        f'<span class="cb-step-title">{escape(s.get("title", ""))}</span>'
        f'{s.get("content", "")}'
        f"</div></li>"
        for idx, s in enumerate(recipe.get("steps", []))
    )

    diet_label = "GF · LF" if recipe.get("gluten_free") else "LF"
    badge = '<span class="cb-added-badge">✓ IN LIST</span>' if is_added else ""

    stars = recipe.get("stars")
    if stars and show_rating_in_card:
        stars_block = (
            f'<div class="cb-rating-row">'
            f'<span class="cb-stars-display">{"★" * int(stars)}{"☆" * (5 - int(stars))}</span>'
            f'<span>{escape(recipe.get("notes") or "")}</span>'
            f'</div>'
        )
    else:
        stars_block = ""

    return _clean(f"""
        <div class="{page_class}">
          <section class="cb-recipe" style="--accent: {color}; --accent-tint: {tint};">
            <div class="cb-recipe-header">
              <div class="cb-recipe-eyebrow">
                {escape(cuisine_label)}{badge}
              </div>
              <div class="cb-recipe-meta">
                <span class="cb-time-badge">{recipe["time_min"]} min</span>
                <span class="cb-diet-badge">{diet_label}</span>
              </div>
            </div>
            <div class="cb-recipe-title">{escape(recipe["name"])}</div>
            <p class="cb-recipe-tagline">{escape(recipe.get("tagline", ""))}</p>
            <div class="cb-recipe-section">
              <div>
                <ul class="cb-ingredients-list">{ing_items}</ul>
              </div>
              <div>
                <ol class="cb-steps-list">{step_items}</ol>
              </div>
            </div>
            {stars_block}
          </section>
        </div>
    """)


# ---------------------------------------------------------------------------
# Cook mode (single-recipe full-screen view, large fonts, tappable timers)
# ---------------------------------------------------------------------------

def render_cook_mode(recipe: dict) -> None:
    color = recipe.get("color", "#a07d56")
    tint = hex_to_tint(color)
    name = recipe.get("name", "")
    cuisine = (recipe.get("cuisine") or "").upper()
    time_min = recipe.get("time_min", 0)
    tagline = recipe.get("tagline", "")
    diet_label = "GF · LF" if recipe.get("gluten_free") else "LF"

    ing_items = "".join(
        f'<li class="ck-ing">'
        f'<label>'
        f'<input type="checkbox">'
        f'<span class="ck-ing-amount">{escape(i.get("amount", ""))}</span>'
        f'<span class="ck-ing-name">{escape(i.get("name", ""))}</span>'
        f'</label>'
        f'</li>'
        for i in recipe.get("ingredients", [])
    )

    step_items = "".join(
        f'<li class="ck-step">'
        f'<div class="ck-step-num">{idx + 1}</div>'
        f'<div class="ck-step-body">'
        f'<div class="ck-step-title">{escape(s.get("title", ""))}</div>'
        f'<div class="ck-step-content">{s.get("content", "")}</div>'
        f'</div>'
        f'</li>'
        for idx, s in enumerate(recipe.get("steps", []))
    )

    html = f"""
<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<link href="https://fonts.googleapis.com/css2?family=Lexend:wght@400;600;700;800&family=Lora:ital@1&display=swap" rel="stylesheet">
<style>
:root {{ --accent: {color}; --accent-tint: {tint}; }}
* {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
html, body {{ margin: 0; padding: 0; font-family: 'Lexend', -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif; color: #2b2b2b; background: #f3eee5; }}
body {{ padding: 18px 14px 110px 14px; }}
.ck-card {{
  max-width: 760px; margin: 0 auto;
  background: #fbf5ec;
  border-top: 18px solid var(--accent);
  border-radius: 14px;
  padding: 28px 28px 24px 28px;
  box-shadow: 0 4px 18px rgba(60, 40, 20, 0.08);
}}
.ck-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 14px; margin-bottom: 8px; }}
.ck-eyebrow {{ color: var(--accent); font-size: 13px; letter-spacing: 0.3em; text-transform: uppercase; font-weight: 600; padding-top: 4px; }}
.ck-meta {{ display: flex; gap: 6px; align-items: center; flex-shrink: 0; }}
.ck-time-badge {{ background: var(--accent); color: #fff; font-size: 14px; font-weight: 700; padding: 6px 14px; border-radius: 999px; line-height: 1.2; white-space: nowrap; }}
.ck-diet-badge {{ background: rgba(0,0,0,0.04); color: #6e6e6e; font-size: 12px; font-weight: 700; padding: 6px 12px; border-radius: 999px; line-height: 1.2; white-space: nowrap; letter-spacing: 0.06em; }}
.ck-title {{ font-size: 38px; font-weight: 800; line-height: 1.05; color: #1a1a1a; margin: 4px 0 8px 0; letter-spacing: -0.02em; }}
.ck-tagline {{ font-family: 'Lora', 'Georgia', serif; font-style: italic; color: #6e6e6e; font-size: 16px; line-height: 1.5; margin: 0 0 22px 0; }}
.ck-section-header {{ font-size: 17px; font-weight: 700; color: #1a1a1a; margin: 22px 0 12px 0; display: flex; align-items: center; gap: 10px; }}
.ck-section-num {{ display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 26px; background: var(--accent); color: #fff; border-radius: 50%; font-size: 13px; font-weight: 700; }}
.ck-ing-list {{ list-style: none; padding: 0; margin: 0 0 8px 0; }}
.ck-ing {{ padding: 12px 0; border-bottom: 1px dashed #e6dccc; font-size: 17px; line-height: 1.4; }}
.ck-ing:last-child {{ border-bottom: none; }}
.ck-ing label {{ display: flex; align-items: center; gap: 14px; cursor: pointer; user-select: none; }}
.ck-ing input[type=checkbox] {{ width: 24px; height: 24px; accent-color: var(--accent); flex-shrink: 0; cursor: pointer; margin: 0; }}
.ck-ing input[type=checkbox]:checked ~ .ck-ing-amount,
.ck-ing input[type=checkbox]:checked ~ .ck-ing-name {{ text-decoration: line-through; color: #b8b0a3; }}
.ck-ing-amount {{ min-width: 90px; color: #2b2b2b; }}
.ck-ing-name {{ flex: 1; color: #4a4a4a; }}
.ck-step-list {{ list-style: none; padding: 0; margin: 0; }}
.ck-step {{ display: flex; gap: 14px; padding: 18px 0; border-bottom: 1px dashed #e6dccc; }}
.ck-step:last-child {{ border-bottom: none; }}
.ck-step-num {{ flex-shrink: 0; width: 32px; height: 32px; line-height: 1; text-align: center; background: #fff; color: var(--accent); border: 2px solid var(--accent); border-radius: 50%; font-size: 15px; font-weight: 700; display: flex; align-items: center; justify-content: center; margin-top: 2px; }}
.ck-step-body {{ flex: 1; min-width: 0; }}
.ck-step-title {{ font-size: 18px; font-weight: 700; color: #1a1a1a; margin-bottom: 6px; line-height: 1.3; }}
.ck-step-content {{ font-size: 17px; line-height: 1.55; color: #2b2b2b; }}
.ck-step-content strong {{ color: #1a1a1a; font-weight: 700; }}
.ck-timer-chip {{ background: var(--accent-tint); padding: 1px 6px; border-radius: 3px; color: #1a1a1a; font-weight: 700; white-space: nowrap; border: none; cursor: pointer; font-family: inherit; font-size: inherit; line-height: inherit; vertical-align: baseline; }}
.ck-timer-chip:active {{ transform: scale(0.96); }}
@keyframes ck-flash {{ from {{ opacity: 1; }} to {{ opacity: 0.4; }} }}
.ck-bar {{ position: fixed; bottom: 0; left: 0; right: 0; background: rgba(251, 245, 236, 0.97); border-top: 1px solid #e6dccc; backdrop-filter: blur(10px); padding: 12px 16px; display: flex; gap: 8px; flex-wrap: wrap; min-height: 60px; box-shadow: 0 -4px 12px rgba(60,40,20,0.06); align-items: center; }}
.ck-bar:empty::before {{ content: "Tap any duration in a step (e.g. 10 min) to start a timer."; color: #b07a5a; font-style: italic; font-family: 'Lora', 'Georgia', serif; font-size: 13px; }}
.ck-active {{ display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 999px; background: var(--accent-tint); color: var(--accent); font-weight: 700; font-size: 16px; cursor: pointer; border: 1px solid var(--accent); }}
.ck-active.done {{ background: #fecaca; color: #991b1b; border-color: #b91c1c; animation: ck-flash 0.4s 5 alternate; }}
</style>
</head><body>
<div class="ck-card">
  <div class="ck-header">
    <div class="ck-eyebrow">{escape(cuisine)}</div>
    <div class="ck-meta">
      <span class="ck-time-badge">{time_min} min</span>
      <span class="ck-diet-badge">{diet_label}</span>
    </div>
  </div>
  <h1 class="ck-title">{escape(name)}</h1>
  {f'<p class="ck-tagline">{escape(tagline)}</p>' if tagline else ''}

  <div class="ck-section-header"><span class="ck-section-num">i</span>Ingredients</div>
  <ul class="ck-ing-list">{ing_items}</ul>

  <div class="ck-section-header"><span class="ck-section-num">★</span>Steps</div>
  <ol class="ck-step-list">{step_items}</ol>
</div>
<div class="ck-bar" id="ck-bar"></div>
<script>
let wakeLock = null;
async function ckAcquireWakeLock() {{
  try {{ if ('wakeLock' in navigator) wakeLock = await navigator.wakeLock.request('screen'); }} catch (e) {{}}
}}
document.body.addEventListener('click', () => {{
  ckAcquireWakeLock();
  if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission();
}}, {{ once: true }});
document.addEventListener('visibilitychange', () => {{
  if (document.visibilityState === 'visible') ckAcquireWakeLock();
}});

const TIMER_RX = /\\b(\\d+(?:\\.\\d+)?)(?:\\s*[-–—]\\s*(\\d+(?:\\.\\d+)?))?\\s*(min(?:ute)?s?|h(?:ou)?rs?)\\b/gi;
function ckSeconds(num, unit) {{ const n = parseFloat(num); return /^h/i.test(unit) ? Math.round(n*3600) : Math.round(n*60); }}
function ckFmt(s) {{ const m = Math.floor(s/60), r = s%60; return m + ':' + String(r).padStart(2,'0'); }}
function ckWalk(node) {{
  if (node.nodeType === 3) {{
    const text = node.nodeValue;
    TIMER_RX.lastIndex = 0;
    if (!TIMER_RX.test(text)) return;
    TIMER_RX.lastIndex = 0;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = TIMER_RX.exec(text)) !== null) {{
      if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
      const btn = document.createElement('button');
      btn.className = 'ck-timer-chip';
      const lo = parseFloat(m[1]);
      const hi = m[2] !== undefined ? parseFloat(m[2]) : lo;
      btn.dataset.seconds = ckSeconds((lo + hi) / 2, m[3]);
      btn.dataset.label = m[0];
      btn.textContent = m[0] + ' ⏱';
      btn.addEventListener('click', ckStart);
      frag.appendChild(btn);
      last = m.index + m[0].length;
    }}
    if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
    node.parentNode.replaceChild(frag, node);
  }} else if (node.nodeType === 1 && node.tagName !== 'BUTTON') {{
    Array.from(node.childNodes).forEach(ckWalk);
  }}
}}
document.querySelectorAll('.ck-step-content').forEach(ckWalk);

let ckCtx = null;
function ckBeep() {{
  try {{
    if (!ckCtx) ckCtx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ckCtx.createOscillator(), g = ckCtx.createGain();
    o.frequency.value = 880; g.gain.value = 0.25;
    o.connect(g); g.connect(ckCtx.destination);
    o.start(); o.stop(ckCtx.currentTime + 0.18);
  }} catch (e) {{}}
}}
const ckBar = document.getElementById('ck-bar');
function ckStart(ev) {{
  const btn = ev.currentTarget;
  if (btn.dataset.running === '1') return;
  btn.dataset.running = '1'; btn.classList.add('running');
  let remaining = parseInt(btn.dataset.seconds, 10);
  const label = btn.dataset.label;
  const chip = document.createElement('span');
  chip.className = 'ck-active';
  chip.textContent = label + ' · ' + ckFmt(remaining);
  chip.title = 'Tap to cancel';
  ckBar.appendChild(chip);
  const iv = setInterval(() => {{
    remaining -= 1;
    if (remaining <= 0) {{
      clearInterval(iv);
      chip.classList.add('done');
      chip.textContent = label + ' · DONE';
      btn.dataset.running = ''; btn.classList.remove('running'); btn.classList.add('done');
      for (let i = 0; i < 5; i++) setTimeout(ckBeep, i * 280);
      if ('Notification' in window && Notification.permission === 'granted') {{
        try {{ new Notification('Timer done', {{ body: label }}); }} catch (e) {{}}
      }}
      if ('vibrate' in navigator) navigator.vibrate([200, 100, 200, 100, 200]);
      return;
    }}
    chip.textContent = label + ' · ' + ckFmt(remaining);
  }}, 1000);
  chip.addEventListener('click', () => {{
    clearInterval(iv); chip.remove();
    btn.dataset.running = ''; btn.classList.remove('running');
  }});
}}
</script>
</body></html>
"""
    components_html(html, height=820, scrolling=True)


# ---------------------------------------------------------------------------
# Ingredient consolidation + Ocado search
# ---------------------------------------------------------------------------

PANTRY_DEFAULTS = {
    "olive oil", "sesame oil", "rice vinegar", "honey", "salt", "pepper",
    "black pepper", "white pepper",
    "smoked paprika", "paprika", "ground cumin", "cumin", "ground coriander",
    "ground turmeric", "turmeric", "cayenne pepper", "cayenne",
    "star anise", "cinnamon stick", "cinnamon",
    "sesame seeds", "soy sauce", "fish sauce", "tamari", "mirin",
    "sugar", "flour", "water", "vinegar",
}

_ADJECTIVES = (
    "ripe|large|medium|small|organic|flaky|kosher|sea|cracked|"
    "freshly|coarse|coarsely|finely|fine"
)


def _search_key(name: str) -> str:
    key = re.sub(r"\s*\(.*?\)", "", name)
    key = key.split(",")[0].strip().lower()
    key = re.split(r"\s+or\s+", key)[0].strip()
    key = re.sub(rf"\b(?:{_ADJECTIVES})\b", "", key).strip()
    key = re.sub(r"\s+", " ", key)
    return key


def _is_pantry(search_key: str) -> bool:
    return any(
        re.search(rf"\b{re.escape(p)}\b", search_key) for p in PANTRY_DEFAULTS
    )


_UNIT_ALIASES = {
    "grams": "g", "gram": "g", "gr": "g",
    "kilograms": "kg", "kilogram": "kg", "kgs": "kg",
    "ounces": "oz", "ounce": "oz",
    "pounds": "lb", "pound": "lb", "lbs": "lb",
    "milliliters": "ml", "milliliter": "ml", "millilitres": "ml", "millilitre": "ml",
    "liters": "l", "liter": "l", "litres": "l", "litre": "l",
    "teaspoons": "tsp", "teaspoon": "tsp",
    "tablespoons": "tbsp", "tablespoon": "tbsp", "tbs": "tbsp",
    "cups": "cup",
}

_SIZE_WORDS = {"large", "medium", "small", "big", "tiny", "huge", "xl", "extra-large"}
_UNIT_NEVER_PLURAL = {"g", "kg", "mg", "oz", "lb", "ml", "l", "tsp", "tbsp", "fl"}

_UNICODE_FRACTIONS = {
    "½": " 1/2", "⅓": " 1/3", "⅔": " 2/3", "¼": " 1/4", "¾": " 3/4",
    "⅕": " 1/5", "⅖": " 2/5", "⅗": " 3/5", "⅘": " 4/5",
    "⅙": " 1/6", "⅚": " 5/6", "⅛": " 1/8", "⅜": " 3/8", "⅝": " 5/8", "⅞": " 7/8",
}

_AMOUNT_RE = re.compile(
    r"^\s*"
    r"(?P<num>\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?)"
    r"\s*"
    r"(?P<unit>[a-zA-Z]+(?:\s+[a-zA-Z]+)*)?"
    r"\s*$"
)


def _depluralize(token: str) -> str:
    if token in _UNIT_NEVER_PLURAL or len(token) < 4:
        return token
    if token.endswith("ies"):
        return token[:-3] + "y"
    if token.endswith(("ches", "shes", "xes", "sses")):
        return token[:-2]
    if token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _pluralize(unit: str, value: float) -> str:
    if not unit or unit in _UNIT_NEVER_PLURAL or abs(value - 1) < 1e-6:
        return unit
    parts = unit.split()
    last = parts[-1]
    if last.endswith("y") and (len(last) < 2 or last[-2] not in "aeiouy"):
        parts[-1] = last[:-1] + "ies"
    elif last.endswith(("s", "x", "z")) or last.endswith(("ch", "sh")):
        parts[-1] = last + "es"
    else:
        parts[-1] = last + "s"
    return " ".join(parts)


def _parse_amount(amount: str) -> tuple[float, str] | None:
    """Parse '200 g' / '1 1/2 cup' / '0.5 kg' into (value, normalized_unit).

    Drops size qualifiers (large/medium/small) and depluralizes unit tokens
    so '6 large' merges with bare counts and '18 cloves' merges with '1 clove'.
    """
    if not amount:
        return None
    s = amount.strip().replace(",", ".")
    for ch, ascii_frac in _UNICODE_FRACTIONS.items():
        s = s.replace(ch, ascii_frac)
    m = _AMOUNT_RE.match(s.strip())
    if not m:
        return None
    num_str = m.group("num").strip()
    try:
        if "/" in num_str:
            value = float(sum(Fraction(p) for p in num_str.split()))
        else:
            value = float(num_str)
    except (ValueError, ZeroDivisionError):
        return None
    raw = (m.group("unit") or "").strip().lower()
    tokens = [_depluralize(w) for w in raw.split() if w not in _SIZE_WORDS]
    unit = " ".join(tokens)
    return value, _UNIT_ALIASES.get(unit, unit)


def _format_value(v: float) -> str:
    return str(int(round(v))) if abs(v - round(v)) < 1e-6 else f"{v:g}"


def _sum_amounts(amounts: list[str]) -> str:
    """Sum compatible-unit amounts; dedup-concat the rest with ' + '."""
    by_unit: dict[str, float] = {}
    leftovers: list[str] = []
    for a in amounts:
        a = (a or "").strip()
        if not a:
            continue
        parsed = _parse_amount(a)
        if parsed is None:
            if a not in leftovers:
                leftovers.append(a)
            continue
        value, unit = parsed
        by_unit[unit] = by_unit.get(unit, 0.0) + value
    parts = [
        f"{_format_value(v)} {_pluralize(u, v)}".strip() if u else _format_value(v)
        for u, v in by_unit.items()
    ]
    parts.extend(leftovers)
    return " + ".join(parts)


def consolidate_ingredients(recipes: list[dict], auto_skip: bool) -> list[dict]:
    merged: dict[str, dict] = {}
    for recipe in recipes:
        label = recipe.get("name", "")
        for ing in recipe.get("ingredients", []):
            name = (ing.get("name") or "").strip()
            if not name:
                continue
            key = _search_key(name)
            if not key:
                continue
            clean = name.split(",")[0].strip()
            amount = (ing.get("amount") or "").strip()
            if key in merged:
                merged[key]["recipes"].add(label)
                merged[key]["amounts"].append(amount)
            else:
                merged[key] = {
                    "ingredient": clean,
                    "search_term": key,
                    "recipes": {label},
                    "amounts": [amount],
                }
    return [
        {
            "include": not (auto_skip and _is_pantry(v["search_term"])),
            "ingredient": v["ingredient"],
            "amount": _sum_amounts(v["amounts"]),
            "search": v["search_term"],
            "recipes": ", ".join(sorted(v["recipes"])),
        }
        for v in merged.values()
    ]


def rebuild_items(data: dict, added_ids: set[int], auto_skip: bool,
                  prior_items: list[dict]) -> list[dict]:
    selected = [r for r in data["recipes"] if r["id"] in added_ids]
    fresh = consolidate_ingredients(selected, auto_skip)
    prior_by_search = {it["search"]: it for it in prior_items}
    for it in fresh:
        if it["search"] in prior_by_search:
            old = prior_by_search[it["search"]]
            it["include"] = old.get("include", it["include"])
            it["ingredient"] = old.get("ingredient", it["ingredient"])
    return fresh


OCADO_SEARCH = "https://www.ocado.com/api/webproductpagews/v6/product-pages/search"


def _parse_product(p: dict) -> dict | None:
    price_raw = p.get("price") or {}
    if not price_raw.get("amount"):
        return None
    promo = p.get("promoPrice") or {}
    effective_price = float(promo["amount"]) if promo.get("amount") else float(price_raw["amount"])
    rating_info = p.get("ratingSummary") or {}
    rating = float(rating_info["overallRating"]) if rating_info.get("overallRating") else 0.0
    review_count = int(rating_info.get("count", 0))
    return {
        "name": p.get("name"),
        "price": effective_price,
        "rating": rating,
        "reviews": review_count,
        "on_sale": bool(promo.get("amount")),
        "id": p.get("retailerProductId"),
        "url": f"https://www.ocado.com/products/{p.get('retailerProductId')}",
    }


def _value_score(product: dict) -> float:
    r, n = product["rating"], product["reviews"]
    adj_rating = (
        (n * r + VALUE_SCORE_PRIOR_COUNT * VALUE_SCORE_PRIOR_RATING)
        / (n + VALUE_SCORE_PRIOR_COUNT)
    )
    return adj_rating / product["price"]


def ocado_search(query: str) -> dict | None:
    try:
        r = requests.get(
            OCADO_SEARCH,
            params={"q": query, "maxPageSize": 10, "maxProductsToDecorate": 10, "tag": "web"},
            impersonate="chrome",
            headers={"Accept-Language": "en-GB,en;q=0.9"},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        groups = data.get("productGroups", []) or []
        cluster_candidates: list[dict] = []
        other_candidates: list[dict] = []
        for group in groups:
            target = cluster_candidates if group.get("type") == "cluster" else other_candidates
            for p in (group.get("decoratedProducts") or []):
                parsed = _parse_product(p)
                if parsed:
                    target.append(parsed)
        candidates = cluster_candidates or other_candidates
        if not candidates:
            return None
        return max(candidates, key=_value_score)
    except Exception:
        return None


def build_excel(rows: list[dict]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Shopping List"

    header_font = Font(name="Calibri", bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill(start_color="2E7D32", end_color="2E7D32", fill_type="solid")
    total_font = Font(name="Calibri", bold=True, size=11)
    total_fill = PatternFill(start_color="C8E6C9", end_color="C8E6C9", fill_type="solid")
    link_font = Font(name="Calibri", color="1565C0", underline="single")
    border = Border(bottom=Side(style="thin", color="E0E0E0"))

    headers = ["#", "Ingredient", "Amount", "Ocado Product", "Price (£)", "Rating", "Link"]
    widths = [5, 32, 16, 42, 12, 14, 50]

    for col, (title, w) in enumerate(zip(headers, widths), 1):
        cell = ws.cell(row=1, column=col, value=title)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(col)].width = w

    ws.row_dimensions[1].height = 26
    total_price = 0.0
    n_cols = len(headers)

    for i, row_data in enumerate(rows, 1):
        r = i + 1
        ws.cell(row=r, column=1, value=i).alignment = Alignment(horizontal="center")
        ws.cell(row=r, column=2, value=row_data["ingredient"])
        ac = ws.cell(row=r, column=3, value=row_data.get("amount", ""))
        ac.alignment = Alignment(horizontal="center")
        ws.cell(row=r, column=4, value=row_data.get("product_name", "(not found)"))
        price = row_data.get("price")
        if price is not None:
            pc = ws.cell(row=r, column=5, value=price)
            pc.number_format = "£#,##0.00"
            pc.alignment = Alignment(horizontal="center")
            total_price += price
        rating = row_data.get("rating")
        if rating is not None:
            reviews = row_data.get("reviews", 0)
            rc = ws.cell(row=r, column=6, value=f"{rating:.1f} ({reviews})")
            rc.alignment = Alignment(horizontal="center")
        url = row_data.get("url")
        if url:
            lc = ws.cell(row=r, column=7, value=url)
            lc.font = link_font
            lc.hyperlink = url
        for col in range(1, n_cols + 1):
            ws.cell(row=r, column=col).border = border

    tr = len(rows) + 3
    ws.cell(row=tr, column=4, value="TOTAL").font = total_font
    ws.cell(row=tr, column=4).fill = total_fill
    ws.cell(row=tr, column=4).alignment = Alignment(horizontal="right")
    tc = ws.cell(row=tr, column=5, value=total_price)
    tc.font = total_font
    tc.fill = total_fill
    tc.number_format = "£#,##0.00"
    tc.alignment = Alignment(horizontal="center")

    ws.auto_filter.ref = f"A1:F{len(rows) + 1}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Weekly Cookbook",
    page_icon="🍳",
    layout="wide",
    initial_sidebar_state="expanded",
)
st.markdown("""
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Lexend:wght@400;500;600;700;800&family=Lora:ital,wght@0,500;0,600;1,500;1,600&family=Fraunces:opsz,wght,SOFT,WONK@9..144,300..900,0..100,0..1&display=swap" rel="stylesheet">
<style>
    /* Friendly readable font on text elements only — leaves Material Icons alone */
    html, body, .stApp, .stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp h5, .stApp h6,
    .stApp p, .stApp li, .stApp label, .stApp button, .stApp input, .stApp textarea, .stApp select,
    .stMarkdown, [data-testid="stMetricLabel"], [data-testid="stMetricValue"],
    [data-testid="stCaption"], .stTabs button, .stExpander summary {
        font-family: 'Lexend', -apple-system, BlinkMacSystemFont, sans-serif;
        letter-spacing: -0.005em;
    }

    /* Warm cream page background */
    .stApp { background: linear-gradient(180deg, #fdfaf3 0%, #faf5ec 100%); }
    .stAppHeader { background: transparent; }

    /* Sidebar logo / wordmark — Fraunces with SOFT + WONK character variants */
    .app-logo {
        padding: 4px 16px 22px 16px;
        margin-top: -28px;
        border-bottom: 1px solid #ece2d0;
        margin-bottom: 16px;
    }
    .app-logo .logo-mark {
        font-family: 'Fraunces', 'Lora', Georgia, serif;
        font-weight: 900;
        font-variation-settings: "SOFT" 100, "WONK" 1, "opsz" 144;
        font-size: 56px;
        line-height: 0.92;
        color: #1a1a1a;
        letter-spacing: -0.05em;
    }
    .app-logo .logo-mark .dot { color: #e57b56; }
    .app-logo .logo-sub {
        font-family: 'Lexend', sans-serif;
        font-size: 11px;
        text-transform: uppercase;
        letter-spacing: 0.24em;
        color: #b8a98c;
        margin-top: 8px;
        font-weight: 500;
    }

    /* Sidebar — editorial, slim, with an arrow on the active item */
    section[data-testid="stSidebar"] {
        background-color: #fbf7ee;
        border-right: 1px solid #ece2d0;
    }
    section[data-testid="stSidebar"] .stButton { margin-bottom: 0; }
    section[data-testid="stSidebar"] .stButton button {
        height: 36px;
        font-size: 14.5px;
        font-weight: 500;
        border: none;
        border-radius: 0;
        text-align: left;
        padding: 0 12px 0 30px;
        box-shadow: none;
        background: transparent;
        position: relative;
        letter-spacing: -0.005em;
        transition: color 140ms ease;
    }
    section[data-testid="stSidebar"] .stButton button[kind="secondary"] {
        color: #a89e8c;
    }
    section[data-testid="stSidebar"] .stButton button[kind="secondary"]:hover {
        color: #1a1a1a;
        background: transparent;
    }
    section[data-testid="stSidebar"] .stButton button[kind="primary"] {
        color: #1a1a1a;
        font-weight: 700;
        background: transparent;
        box-shadow: none;
    }
    section[data-testid="stSidebar"] .stButton button[kind="primary"]:hover {
        color: #1a1a1a;
        background: transparent;
    }
    section[data-testid="stSidebar"] .stButton button[kind="primary"]::before {
        content: "→";
        position: absolute;
        left: 12px;
        top: 50%;
        transform: translateY(-50%);
        color: #e57b56;
        font-weight: 700;
        font-size: 15px;
    }

    /* Metrics: soft cards */
    div[data-testid="stMetric"] {
        background-color: #ffffff;
        border-radius: 12px;
        padding: 14px 18px;
        box-shadow: 0 1px 3px rgba(60,40,20,0.05);
    }

    /* Section headers warmer */
    h1, h2, h3, h4 { color: #1a1a1a; letter-spacing: -0.01em; }
    h2 { font-size: 26px !important; }
    h3 { font-size: 20px !important; }

    /* Buttons rounded a touch more */
    .stButton button { border-radius: 10px; }

    /* Hide Streamlit's Deploy button + footer for the local home app */
    [data-testid="stAppDeployButton"],
    [data-testid="stDeployButton"],
    .stDeployButton,
    footer { display: none !important; }

    /* Hide Streamlit's auto-generated anchor link chain next to headings */
    [data-testid="stHeaderActionElements"],
    .stMarkdown h1 a[href^="#"], .stMarkdown h2 a[href^="#"],
    .stMarkdown h3 a[href^="#"], .stMarkdown h4 a[href^="#"],
    .stMarkdown h5 a[href^="#"], .stMarkdown h6 a[href^="#"] {
        display: none !important;
    }

    /* Recipe actions row — pulled close to the card above */
    .recipe-actions-anchor { display: none; }
    div[data-testid="stHorizontalBlock"]:has(.recipe-actions-anchor) {
        max-width: 760px;
        margin: -16px auto 32px auto !important;
        padding: 10px 32px;
        background: #ffffff;
        border-radius: 0 0 14px 14px;
        box-shadow: 0 4px 18px rgba(60, 40, 20, 0.06);
        gap: 8px !important;
        align-items: center !important;
    }
    div[data-testid="stHorizontalBlock"]:has(.recipe-actions-anchor)
        div[data-testid="stColumn"] {
        display: flex !important;
        align-items: center !important;
        min-height: 36px;
    }
    div[data-testid="stHorizontalBlock"]:has(.recipe-actions-anchor)
        div[data-testid="stColumn"] > div[data-testid="stVerticalBlock"] {
        width: 100%;
        gap: 0 !important;
    }
    div[data-testid="stHorizontalBlock"]:has(.recipe-actions-anchor)
        div[data-testid="stToggle"] label p {
        font-size: 13px;
        color: #6e6e6e;
    }

    /* Pills selected state: green = "added to list" */
    button[kind="pillsActive"],
    [data-testid="stBaseButton-pillsActive"] {
        background-color: rgba(46, 125, 50, 0.12) !important;
        border-color: #2e7d32 !important;
        color: #2e7d32 !important;
    }
    button[kind="pillsActive"]:hover,
    button[kind="pillsActive"]:focus-visible,
    [data-testid="stBaseButton-pillsActive"]:hover,
    [data-testid="stBaseButton-pillsActive"]:focus-visible {
        background-color: rgba(46, 125, 50, 0.2) !important;
        border-color: #2e7d32 !important;
        color: #2e7d32 !important;
    }
</style>
""", unsafe_allow_html=True)
st.markdown(COOKBOOK_CSS, unsafe_allow_html=True)

db.init_db()


def _rating_widget(recipe: dict, scope: str) -> None:
    """Stars + notes for a recipe. `scope` keeps widget keys unique across pages."""
    current = int(recipe["stars"]) if recipe.get("stars") else 0
    cols = st.columns([1, 3, 1])
    with cols[0]:
        new_stars = st.feedback("stars", key=f"stars_{scope}_{recipe['id']}")
        new_stars_val = (new_stars + 1) if new_stars is not None else None
    with cols[1]:
        new_notes = st.text_input(
            "Notes (what worked / what to tweak)",
            value=recipe.get("notes") or "",
            key=f"notes_{scope}_{recipe['id']}",
            label_visibility="collapsed",
            placeholder="Notes — what worked, what to tweak…",
        )
    with cols[2]:
        if st.button("💾 Save rating", key=f"save_{scope}_{recipe['id']}", width="stretch"):
            stars_to_save = new_stars_val if new_stars_val is not None else (current or None)
            db.set_rating(recipe["id"], stars_to_save, new_notes)
            st.success("Saved", icon="✅")
            st.rerun()
    if current and new_stars_val is None:
        st.caption(f"Currently rated: {'★' * current}{'☆' * (5 - current)}")


def render_week_with_ratings(week: dict, scope: str) -> None:
    """Cookbook view + per-recipe rating widgets."""
    for recipe in week["recipes"]:
        st.markdown(
            render_recipe_html(recipe, is_added=False),
            unsafe_allow_html=True,
        )
        with st.expander("Rate this recipe", expanded=False):
            _rating_widget(recipe, scope)


# ---------------------------------------------------------------------------
# Sidebar — primary navigation
# ---------------------------------------------------------------------------

NAV_ITEMS = [
    ("this_week", "This week"),
    ("shopping", "Shopping list"),
    ("recipe_book", "Recipe book"),
    ("generate", "Next week"),
]

if "nav" not in st.session_state:
    st.session_state["nav"] = "this_week"

with st.sidebar:
    st.markdown(
        """
        <div class="app-logo">
          <div class="logo-mark">Recipies<span class="dot">.</span></div>
          <div class="logo-sub">our weekly cookbook</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    for key, label in NAV_ITEMS:
        is_active = st.session_state["nav"] == key
        if st.button(
            label,
            key=f"nav_{key}",
            width="stretch",
            type="primary" if is_active else "secondary",
        ):
            st.session_state["nav"] = key
            st.rerun()

    if not generator.has_api_key():
        st.divider()
        st.caption("ANTHROPIC_API_KEY not set")


# ---------------------------------------------------------------------------
# Main page header
# ---------------------------------------------------------------------------


active_nav = st.session_state["nav"]

# ---------------------------------------------------------------------------
# Tab 1 — This week
# ---------------------------------------------------------------------------

if active_nav == "this_week":
    cook_id = st.session_state.get("cook_recipe_id")
    if cook_id:
        recipe = db.get_recipe(cook_id)
        if recipe:
            st.markdown("""
                <style>
                    section[data-testid="stSidebar"],
                    [data-testid="stSidebarCollapsedControl"],
                    header[data-testid="stHeader"] { display: none !important; }
                    [data-testid="stMainBlockContainer"],
                    section[data-testid="stMain"] .block-container {
                        padding: 0 !important;
                        max-width: 100% !important;
                    }
                    body, .stApp { background: #f3eee5 !important; }
                    .exit-cook-anchor { display: none !important; }
                    [data-testid="stElementContainer"]:has(.exit-cook-anchor) + [data-testid="stElementContainer"],
                    .element-container:has(.exit-cook-anchor) + .element-container {
                        position: fixed !important;
                        top: 14px !important;
                        right: 18px !important;
                        z-index: 9999 !important;
                        width: auto !important;
                        margin: 0 !important;
                    }
                    [data-testid="stElementContainer"]:has(.exit-cook-anchor) + [data-testid="stElementContainer"] button,
                    .element-container:has(.exit-cook-anchor) + .element-container button {
                        width: 44px; height: 44px; min-width: 44px;
                        border-radius: 50%;
                        background: rgba(40, 30, 20, 0.85);
                        color: white !important;
                        border: 1px solid rgba(255,255,255,0.25);
                        font-size: 18px; font-weight: 700;
                        padding: 0; line-height: 1;
                        box-shadow: 0 2px 12px rgba(0,0,0,0.25);
                        transition: transform 0.08s, background 0.15s;
                    }
                    [data-testid="stElementContainer"]:has(.exit-cook-anchor) + [data-testid="stElementContainer"] button:hover,
                    .element-container:has(.exit-cook-anchor) + .element-container button:hover {
                        background: rgba(40, 30, 20, 1);
                        transform: scale(1.06);
                    }
                </style>
                <span class="exit-cook-anchor"></span>
            """, unsafe_allow_html=True)
            if st.button("✕", key="exit_cook", help="Exit cook mode"):
                st.session_state.pop("cook_recipe_id", None)
                st.rerun()
            render_cook_mode(recipe)
            st.stop()
        else:
            st.session_state.pop("cook_recipe_id", None)

    week = db.current_week()
    if not week:
        upcoming = db.next_upcoming_week()
        if upcoming:
            st.info(
                f"No week is active yet. Your next week starts "
                f"**Mon {upcoming['week_date']}** — view it in **Recipe book** "
                f"until then."
            )
        else:
            st.info("No weeks yet. Use **Generate new** to create one.")
    else:
        full = db.get_week(week["id"])

        def _save_stars(recipe_id, key):
            val = st.session_state[key]
            if val is None:
                return
            existing = db.get_rating(recipe_id) or {}
            db.set_rating(recipe_id, val + 1, existing.get("notes", "") or "")

        def _clear_stars(recipe_id, key):
            db.set_rating(recipe_id, None, "")
            st.session_state[key] = None

        for recipe in full["recipes"]:
            stars_key = f"stars_tw_{recipe['id']}"
            if stars_key not in st.session_state:
                cur = int(recipe["stars"]) if recipe.get("stars") else None
                st.session_state[stars_key] = (cur - 1) if cur else None

            is_rated = st.session_state.get(stars_key) is not None
            st.markdown(
                render_recipe_html(
                    recipe,
                    is_added=False,
                    is_cooked=is_rated,
                    show_rating_in_card=False,
                ),
                unsafe_allow_html=True,
            )

            ck, _, sc, clr = st.columns([1.6, 5.1, 2.5, 0.8])
            with ck:
                st.markdown(
                    '<span class="recipe-actions-anchor"></span>',
                    unsafe_allow_html=True,
                )
                if not is_rated and st.button(
                    "🍳 Cook",
                    key=f"cook_{recipe['id']}",
                    type="tertiary",
                    help="Open in cook mode — large fonts, tappable timers, screen stays awake.",
                ):
                    st.session_state["cook_recipe_id"] = recipe["id"]
                    st.rerun()
            with sc:
                st.feedback(
                    "stars",
                    key=stars_key,
                    on_change=_save_stars,
                    args=(recipe["id"], stars_key),
                )
            with clr:
                st.button(
                    "✕",
                    key=f"clear_{recipe['id']}",
                    disabled=not is_rated,
                    on_click=_clear_stars,
                    args=(recipe["id"], stars_key),
                    help="Clear rating",
                )


# ---------------------------------------------------------------------------
# Shopping list
# ---------------------------------------------------------------------------

if active_nav == "shopping":
    weeks = db.list_weeks()
    if not weeks:
        st.info("No weeks yet. Use **Generate new** to create one.")
    else:
        labels = {w["id"]: f"{w['week_date']}  ·  {w['recipe_count']} recipes" for w in weeks}
        default_id = st.session_state.get("shopping_week_id") or weeks[0]["id"]
        if default_id not in labels:
            default_id = weeks[0]["id"]
        active_id = st.selectbox(
            "Week",
            options=list(labels.keys()),
            format_func=lambda i: labels[i],
            index=list(labels.keys()).index(default_id),
            key="shopping_week_select",
        )
        st.session_state["shopping_week_id"] = active_id

        week = db.get_week(active_id)
        shopping = db.get_shopping(active_id)
        added_ids: set[int] = set(shopping["selected_recipes"])

        recipe_by_id = {r["id"]: r for r in week["recipes"]}
        all_ids = [r["id"] for r in week["recipes"]]

        pills_key = f"recipe_pills_{active_id}"
        if pills_key not in st.session_state:
            st.session_state[pills_key] = [i for i in all_ids if i in added_ids]

        st.markdown("##### Recipes in this list")
        selected_ids = st.pills(
            "Recipes",
            options=all_ids,
            selection_mode="multi",
            format_func=lambda i: recipe_by_id[i]["name"],
            label_visibility="collapsed",
            key=pills_key,
        )

        if set(selected_ids) != added_ids:
            added_ids = set(selected_ids)
            items = rebuild_items(week, added_ids, PANTRY_AUTO_SKIP, shopping["items"])
            db.save_shopping(active_id, list(added_ids), items, shopping["ocado_results"])
            st.rerun()

        def _select_all(week=week, active_id=active_id, shopping=shopping,
                        pills_key=pills_key):
            ids = [r["id"] for r in week["recipes"]]
            items = rebuild_items(week, set(ids), PANTRY_AUTO_SKIP, shopping["items"])
            db.save_shopping(active_id, ids, items, shopping["ocado_results"])
            st.session_state[pills_key] = ids

        def _reset(active_id=active_id, pills_key=pills_key):
            db.save_shopping(active_id, [], [], None)
            st.session_state[pills_key] = []

        ac1, ac2, ac3 = st.columns([1, 1, 3])
        with ac1:
            st.button("➕ All recipes", width="stretch", on_click=_select_all)
        with ac2:
            st.button("🧹 Reset", width="stretch", on_click=_reset)
        with ac3:
            st.caption(
                f"**{len(added_ids)}/{len(week['recipes'])}** recipes  ·  "
                f"**{len(shopping['items'])}** ingredients"
            )

        if shopping["items"]:
            st.markdown("##### Ingredients")
            st.caption("Uncheck items you already have. Edit search terms if needed.")

            edited = st.data_editor(
                shopping["items"],
                column_config={
                    "include": st.column_config.CheckboxColumn("Buy?", default=True, width="small"),
                    "ingredient": st.column_config.TextColumn("Ingredient", width="medium"),
                    "amount": st.column_config.TextColumn(
                        "Amount", width="small", disabled=True,
                        help="Summed across selected recipes. Read-only.",
                    ),
                    "search": st.column_config.TextColumn("Ocado search term", width="medium"),
                    "recipes": st.column_config.TextColumn("Used in", width="large"),
                },
                column_order=["include", "ingredient", "amount", "search", "recipes"],
                width="stretch",
                hide_index=True,
                num_rows="dynamic",
                key=f"items_editor_{active_id}",
            )
            if edited != shopping["items"]:
                db.save_shopping(active_id, list(added_ids), edited, shopping["ocado_results"])
                shopping["items"] = edited

            items_to_search = [it for it in edited if it.get("include", True)]

            sc1, sc2 = st.columns([1, 4])
            with sc1:
                search_clicked = st.button(
                    f"🔎 Search Ocado ({len(items_to_search)})",
                    type="primary",
                    width="stretch",
                    disabled=not items_to_search,
                )
            with sc2:
                st.caption(
                    f"~{len(items_to_search) * OCADO_DELAY_SECONDS:.0f}s estimated · "
                    f"{OCADO_DELAY_SECONDS}s delay"
                )

            if search_clicked:
                results = []
                progress = st.progress(0, text="Starting…")
                for i, item in enumerate(items_to_search):
                    progress.progress(
                        i / max(1, len(items_to_search)),
                        text=f"[{i + 1}/{len(items_to_search)}] {item['ingredient']}",
                    )
                    product = ocado_search(item["search"])
                    row_d = {
                        "ingredient": item["ingredient"],
                        "amount": item.get("amount", ""),
                        "recipes": item.get("recipes", ""),
                    }
                    if product:
                        row_d.update({
                            "product_name": product["name"], "price": product["price"],
                            "rating": product["rating"], "reviews": product["reviews"],
                            "on_sale": product["on_sale"], "url": product["url"],
                        })
                    else:
                        row_d.update({
                            "product_name": "(not found)", "price": None, "rating": None,
                            "reviews": None, "on_sale": False, "url": None,
                        })
                    results.append(row_d)
                    if i < len(items_to_search) - 1:
                        time.sleep(OCADO_DELAY_SECONDS)
                progress.progress(1.0, text="Done!")
                db.save_shopping(active_id, list(added_ids), edited, results)
                shopping["ocado_results"] = results

            if shopping["ocado_results"]:
                results = shopping["ocado_results"]
                st.markdown("##### Results")
                found = sum(1 for r in results if r["price"] is not None)
                total = sum(r["price"] for r in results if r["price"] is not None)
                m1, m2 = st.columns(2)
                m1.metric("Items found", f"{found}/{len(results)}")
                m2.metric("Estimated total", f"£{total:.2f}")

                st.dataframe(
                    [
                        {
                            "Ingredient": r["ingredient"],
                            "Amount": r.get("amount", ""),
                            "Ocado Product": r.get("product_name", ""),
                            "Price": f"£{r['price']:.2f}" if r.get("price") else "-",
                            "Rating": (
                                f"{'⭐' if r.get('on_sale') else ''}"
                                f"{r['rating']:.1f} ({r['reviews']})"
                                if r.get("rating") else "-"
                            ),
                            "Link": r.get("url", ""),
                        }
                        for r in results
                    ],
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Link": st.column_config.LinkColumn("Link", display_text="Open"),
                    },
                )

                st.download_button(
                    label="📥 Download Excel",
                    data=build_excel(results),
                    file_name=f"shopping_list_{week['week']}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    type="primary",
                )
        else:
            st.info("Pick recipes above to start a shopping list.")


# ---------------------------------------------------------------------------
# Tab 2 — History
# ---------------------------------------------------------------------------

if active_nav == "recipe_book":
    weeks = db.list_weeks()
    if not weeks:
        st.info("No weeks in the database yet.")
    else:
        f1, f2, f3 = st.columns(3)
        with f1:
            min_stars = st.selectbox(
                "Filter recipes by min stars",
                options=[0, 1, 2, 3, 4, 5],
                index=0,
                format_func=lambda v: "All" if v == 0 else f"{v}★ and up",
            )
        with f2:
            cuisine_filter = st.text_input("Filter by cuisine (substring)", "")
        with f3:
            category_filter = st.selectbox(
                "Category", options=["all", "veggie", "meat", "fish"], index=0
            )

        rated = db.all_rated_recipes(min_stars=min_stars if min_stars > 0 else None)
        if cuisine_filter.strip():
            rated = [r for r in rated if cuisine_filter.lower() in (r.get("cuisine") or "").lower()]
        if category_filter != "all":
            rated = [r for r in rated if r["category"] == category_filter]

        if min_stars > 0 or cuisine_filter.strip() or category_filter != "all":
            st.markdown(f"#### {len(rated)} matching rated recipe(s)")
            if rated:
                st.dataframe(
                    [
                        {
                            "Week": r["week_date"],
                            "Recipe": r["name"],
                            "Cuisine": r["cuisine"],
                            "Cat": r["category"],
                            "Time": f"{r['time_min']} min",
                            "Stars": "★" * (r["stars"] or 0),
                            "Notes": r["notes"] or "",
                        }
                        for r in rated
                    ],
                    hide_index=True,
                    width="stretch",
                )
            st.divider()

        @st.dialog("Delete this week?")
        def _confirm_delete_week(week_id: int, week_date: str, recipe_count: int) -> None:
            st.warning(
                f"This will permanently delete the week of **{week_date}** "
                f"and all {recipe_count} recipes, their ratings, and the "
                f"shopping list. This cannot be undone."
            )
            c1, c2 = st.columns(2)
            with c1:
                if st.button(
                    "🗑 Yes, delete",
                    type="primary",
                    width="stretch",
                    key=f"confirm_del_{week_id}",
                ):
                    db.delete_week(week_id)
                    st.rerun()
            with c2:
                if st.button("Cancel", width="stretch", key=f"cancel_del_{week_id}"):
                    st.rerun()

        st.markdown("#### Weeks")
        for w in weeks:
            avg = w["avg_rating"]
            avg_label = f"{avg}★ avg" if avg else "unrated"
            header = f"**{w['week_date']}** — {w['recipe_count']} recipes · {avg_label}"
            with st.expander(header, expanded=False):
                full = db.get_week(w["id"])
                if full:
                    render_week_with_ratings(full, scope=f"hist_{w['id']}")
                st.divider()
                if st.button(
                    "🗑 Delete this week",
                    key=f"delete_week_{w['id']}",
                    help=(
                        "Permanently delete this week and its recipes, "
                        "ratings, and shopping list."
                    ),
                ):
                    _confirm_delete_week(w["id"], w["week_date"], w["recipe_count"])


# ---------------------------------------------------------------------------
# Tab 3 — Generate
# ---------------------------------------------------------------------------

if active_nav == "generate":
    if GENERATE_PASSWORD:
        unlocked_at = st.session_state.get("gen_unlocked_at", 0)
        now = int(time.time())
        if not unlocked_at or (now - unlocked_at) >= GEN_UNLOCK_TTL_SECONDS:
            ip = _client_ip()
            failures, last_failed_at = db.gen_attempt_state(ip)
            wait_remaining = 0
            if last_failed_at is not None:
                wait_remaining = max(
                    0,
                    last_failed_at + _gen_backoff_seconds(failures) - now,
                )

            st.markdown("### 🔒 Generation is locked")
            st.caption("Enter the household password to unlock recipe generation.")
            with st.form("gen_unlock_form", clear_on_submit=False):
                entered = st.text_input(
                    "Password", type="password", label_visibility="collapsed"
                )
                submitted = st.form_submit_button(
                    "Unlock",
                    type="primary",
                    disabled=wait_remaining > 0,
                )

            if wait_remaining > 0:
                st.warning(
                    f"Too many failed attempts. Try again in {wait_remaining}s."
                )
                st.stop()

            if submitted:
                if hmac.compare_digest(entered, GENERATE_PASSWORD):
                    db.gen_attempt_clear(ip)
                    st.session_state["gen_unlocked_at"] = now
                    print(
                        f"[recipies] gen-auth ok ip={ip}",
                        file=sys.stderr,
                        flush=True,
                    )
                    st.rerun()
                else:
                    new_failures = db.gen_attempt_record_failure(ip, now)
                    next_wait = _gen_backoff_seconds(new_failures)
                    print(
                        f"[recipies] gen-auth fail ip={ip} "
                        f"failures={new_failures} next_wait={next_wait}s",
                        file=sys.stderr,
                        flush=True,
                    )
                    st.error(
                        f"Incorrect password. Next attempt in {next_wait}s."
                    )
            st.stop()

    st.caption(
        "Calls Claude with your cookbook brief + the last few weeks of history "
        "+ your rated dishes. Add a weekly note to steer this week — say "
        "anything from \"feeling Italian\" to \"comfort food, fewer dishes, "
        "two fish\"."
    )

    if not generator.has_api_key():
        st.error(
            "ANTHROPIC_API_KEY is not set. Add it to your environment, then restart the app."
        )

    today = dt.date.today()
    days_until_monday = (7 - today.weekday()) % 7 or 7
    default_week = today + dt.timedelta(days=days_until_monday)

    g1, g2, g3 = st.columns([1, 1, 2])
    with g1:
        target_date = st.date_input("Week of (Monday)", value=default_week)
    with g2:
        recipe_count = st.number_input(
            "How many recipes?",
            min_value=1,
            max_value=generator.RECIPES_PER_WEEK,
            value=generator.RECIPES_PER_WEEK,
            step=1,
            help=(
                f"Default is {generator.RECIPES_PER_WEEK} (one per day). "
                "Pick fewer for a short week — protein and cuisine mix scale "
                "down proportionally."
            ),
        )
    with g3:
        weekly_note = st.text_area(
            "What are you feeling this week?",
            height=140,
        )

    target_str = target_date.isoformat()
    recipe_count = int(recipe_count)

    @st.dialog("Overwrite cookbook_brief.md?")
    def _confirm_prompt_save(new_text: str) -> None:
        st.warning(
            "This will permanently overwrite **cookbook_brief.md** on disk. "
            "All future generations will use this version. "
            "Are you sure?"
        )
        c1, c2 = st.columns(2)
        with c1:
            if st.button("✅ Yes, save", type="primary", width="stretch"):
                generator.write_system_prompt(new_text)
                st.rerun()
        with c2:
            if st.button("Cancel", width="stretch"):
                st.rerun()

    with st.expander("Edit our taste & preferences"):
        st.caption(
            "This is the food half of the prompt — what we like to eat. "
            "The technical bits (JSON schema, tool format) live in a "
            "separate file and aren't editable here."
        )
        current_sys = generator.read_system_prompt()
        edit_col, preview_col = st.columns(2)
        with edit_col:
            st.markdown("**Markdown source**")
            edited_sys = st.text_area(
                "Markdown source",
                value=current_sys,
                height=560,
                key="sys_prompt_edit",
                label_visibility="collapsed",
            )
        with preview_col:
            st.markdown("**Live preview**")
            st.container(height=560, border=True).markdown(edited_sys)
        if st.button(
            "💾 Save changes",
            type="primary",
            disabled=(edited_sys == current_sys),
        ):
            _confirm_prompt_save(edited_sys)

    with st.expander("This week's user prompt (auto-generated)"):
        st.markdown(
            generator.build_user_prompt(target_str, weekly_note, recipe_count=recipe_count)
        )

    if st.button("✨ Generate week", type="primary", disabled=not generator.has_api_key()):
        with st.spinner(f"Claude is writing your {recipe_count} recipes…"):
            try:
                data = generator.generate_week(
                    target_str, weekly_note, recipe_count=recipe_count
                )
            except Exception as e:
                st.error(f"Generation failed: {e}")
                data = None
        if data:
            st.session_state["preview_week"] = data
            st.success("Generated! Review below and save when happy.")

    preview = st.session_state.get("preview_week")
    if preview:
        st.divider()
        st.markdown("### Preview")
        st.caption(
            f"Week of **{preview.get('week')}** — "
            f"{len(preview.get('recipes', []))} recipes"
        )
        for idx, r in enumerate(preview["recipes"]):
            st.markdown(
                render_recipe_html(r, is_added=False),
                unsafe_allow_html=True,
            )
            rc, _ = st.columns([2, 8])
            with rc:
                if st.button(
                    "🔄 Don't fancy this — replace",
                    key=f"replace_{idx}",
                    width="stretch",
                ):
                    with st.spinner(f"Generating a replacement for **{r['name']}**…"):
                        try:
                            new_recipe = generator.regenerate_recipe(
                                preview, idx, weekly_note
                            )
                            preview["recipes"][idx] = new_recipe
                            st.session_state["preview_week"] = preview
                            st.rerun()
                        except Exception as e:
                            st.error(f"Replacement failed: {e}")

        sv1, sv2 = st.columns(2)
        with sv1:
            if st.button("💾 Save to database", type="primary", width="stretch"):
                db.upsert_week(preview)
                st.session_state.pop("preview_week", None)
                st.session_state["nav"] = "this_week"
                st.rerun()
        with sv2:
            if st.button("🗑 Discard", width="stretch"):
                st.session_state.pop("preview_week", None)
                st.rerun()
