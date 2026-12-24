#!/usr/bin/env python3
"""
Fetches today's Finnkino schedule and writes a self-contained index.html.

Local use:
    python3 generate.py
    xdg-open index.html   # or just open the file in a browser

In CI (GitHub Actions), set TOKEN_WORKER_URL to the Cloudflare Worker URL
as a repository variable (Settings → Variables → Actions → New repository variable).
The Worker lives in cf-worker/ and bypasses Cloudflare's IP-level blocking.
"""
import datetime
import gzip
import json
import os
import random
import re
import time
import urllib.request
from pathlib import Path

# curl_cffi reproduces Chrome's real TLS/HTTP2 fingerprint. Optional: without it
# we fall back to urllib, which still works but gets challenged far more often.
try:
    from curl_cffi import requests as _curl
except ImportError:
    _curl = None

# ── constants ───────────────────────────────────────────────────────────[...]

DIGITAL_API = "https://digital-api.finnkino.fi/WSVistaWebClient/ocapi/v1"
CINEMA_PAGE = "https://www.finnkino.fi/teatterit/finnkino-tennispalatsi/"
JWT_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"
)
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
# Full browser headers — work from residential IPs (local dev).
# GitHub Actions IPs are blocked by Cloudflare regardless of headers;
# use the CF Worker (TOKEN_WORKER_URL) in CI instead.
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "fi-FI,fi;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "max-age=0",
    "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
# Token fetching. Cloudflare's challenge verdict is stateful, not per-request:
# once our bot score crosses the line every request is challenged for a window
# of minutes, so retrying quickly just burns attempts inside the same window.
# These delays stretch six attempts over ~10 min to outlast it. Only paid when
# we are actually being challenged; a healthy run takes one attempt.
TOKEN_ATTEMPTS = 6
TOKEN_BACKOFF = (15, 45, 90, 180, 300)  # seconds before attempts 2..6
IMPERSONATE = "chrome124"  # keep roughly in step with BROWSER_UA
ATTR_RE = re.compile(
    r"^\dD$|^(IMAX|4DX|Dolby|ScreenX|D-BOX|LUXE|iSense|HFR|Laser|PLF|annisk)",
    re.I,
)
THEATER_URLS = {
    "Cine Atlas Tampere": "finnkino-cine-atlas",
    "Fantasia Jyväskylä": "finnkino-fantasia",
    "Flamingo Vantaa": "finnkino-flamingo",
    "Itis Helsinki": "finnkino-itis",
    "Kinopalatsi Helsinki": "finnkino-kinopalatsi-helsinki",
    "Kinopalatsi Turku": "finnkino-kinopalatsi-turku",
    "Kuvapalatsi Lahti": "finnkino-kuvapalatsi",
    "LUXE Mylly Raisio": "finnkino-luxe-mylly",
    "Maxim Helsinki": "finnkino-maxim",
    "Omena Espoo": "finnkino-omena",
    "Plaza Oulu": "finnkino-plaza",
    "Plevna Tampere": "finnkino-plevna",
    "Promenadi Pori": "finnkino-promenadi",
    "Scala Kuopio": "finnkino-scala",
    "Sello Espoo": "finnkino-sello",
    "Strand Lappeenranta": "finnkino-strand",
    "Tennispalatsi Helsinki": "finnkino-tennispalatsi",
}


# ── token acquisition ────────────────────────────────────────────────────────

def _token_via_worker(worker_url: str) -> str | None:
    """Call the Cloudflare Worker proxy to get the JWT."""
    req = urllib.request.Request(
        worker_url,
        headers={"Accept": "application/json", "User-Agent": "finnkino-schedule/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode())
        token = data.get("token", "").strip()
        if token:
            print("[token] acquired via CF Worker")
            return token
        print(f"[token] Worker returned no token: {data}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        print(f"[token] Worker returned HTTP {e.code}: {body[:500]}")
    except Exception as e:
        print(f"[token] Worker call failed: {e}")
    return None


def _fetch_impersonated(url: str) -> str | None:
    """Fetch as Chrome, matching its TLS and HTTP/2 fingerprint.

    Deliberately sends no headers of our own: impersonate= sets Chrome's real
    headers in Chrome's real order, and that order is itself fingerprinted, so
    passing BROWSER_HEADERS here would undo the point.
    """
    try:
        r = _curl.get(url, impersonate=IMPERSONATE, timeout=20)
    except Exception as e:
        print(f"[token] impersonated fetch failed: {e}")
        return None
    if r.status_code != 200:
        print(f"[token] impersonated fetch got HTTP {r.status_code}")
        return None
    return r.text


def _fetch_stdlib(url: str) -> str | None:
    """urllib fallback. Announces a Chrome UA over a handshake no Chrome ever
    produced, which is what Cloudflare's bot management scores against us."""
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
        try:
            return gzip.decompress(raw).decode("utf-8", errors="replace")
        except Exception:
            return raw.decode("utf-8", errors="replace")
    except Exception as e:
        print(f"[token] direct fetch failed: {e}")
        return None


def _fetch_html(url: str) -> str | None:
    """Fetch a page, preferring the browser-accurate client when available."""
    if _curl is not None:
        return _fetch_impersonated(url)
    return _fetch_stdlib(url)


def _token_candidates() -> list[str]:
    """Pages that carry a JWT, in the order we should try them.

    Cloudflare challenges a small share of requests no matter how browser-like
    the client is, so one page is not enough to be reliable. Every theater page
    embeds a usable token; the extras are shuffled so repeated runs spread out
    rather than hammering the same two URLs.
    """
    front = [CINEMA_PAGE, "https://www.finnkino.fi/"]
    rest = [
        f"https://www.finnkino.fi/teatterit/{slug}/" for slug in THEATER_URLS.values()
    ]
    rest = [u for u in rest if u not in front]
    random.shuffle(rest)
    return front + rest


def get_token() -> str:
    """Return a JWT token.

    In CI: calls TOKEN_WORKER_URL (Cloudflare Worker) — set as a GitHub
    repository variable (Settings → Variables → Actions).
    Locally: direct HTTP fetch with browser headers (works on residential IPs).
    A 403 means Cloudflare challenged us, not that we are blocked. The
    challenge applies for a window of minutes, so the retries deliberately
    stretch over ~10 min rather than hammering inside the same window.
    """
    worker_url = os.environ.get("TOKEN_WORKER_URL", "").strip()
    if worker_url:
        token = _token_via_worker(worker_url)
        if token:
            return token
        raise RuntimeError("CF Worker failed to return a token — check the Worker logs")

    client = f"curl_cffi/{IMPERSONATE}" if _curl is not None else "urllib (no curl_cffi)"
    print(f"[token] TOKEN_WORKER_URL not set, fetching directly via {client}…")
    urls = _token_candidates()[:TOKEN_ATTEMPTS]
    for attempt, url in enumerate(urls, start=1):
        if attempt > 1:
            base = TOKEN_BACKOFF[min(attempt - 2, len(TOKEN_BACKOFF) - 1)]
            delay = base + random.uniform(0, base * 0.1)
            print(f"[token] attempt {attempt}/{len(urls)} in {delay:.0f}s…")
            time.sleep(delay)
        html = _fetch_html(url)
        if html:
            m = JWT_RE.search(html)
            if m:
                print(f"[token] acquired from {url} (attempt {attempt})")
                return m.group(0)
        print(f"[token] no JWT at {url}")

    raise RuntimeError(
        f"Could not obtain JWT after {len(urls)} attempts — Cloudflare challenged "
        "every one. In CI, set the TOKEN_WORKER_URL repository variable."
    )


# ── API helpers ──────────────────────────────────────────────────────────[...]

def _api_headers(token: str) -> dict:
    return {
        "authorization": f"Bearer {token}",
        "user-agent": BROWSER_UA,
        "accept": "application/json",
        "referer": "https://www.finnkino.fi/",
    }


def _get_json(url: str, headers: dict) -> dict | list:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def fetch_sites(headers: dict) -> list[dict]:
    print("[sites] fetching…")
    data = _get_json(f"{DIGITAL_API}/sites", headers)
    raw = data.get("sites", data) if isinstance(data, dict) else data
    sites = [
        {"id": str(s["id"]), "name": s["name"]["text"]}
        for s in raw
        if s.get("id") and s.get("name", {}).get("text")
    ]
    print(f"[sites] got {len(sites)} cinemas")
    return sites


def fetch_schedule(headers: dict, site_ids: list[str], date: str) -> dict:
    qs = "&".join(f"siteIds={i}" for i in site_ids)
    url = f"{DIGITAL_API}/showtimes/by-business-date/{date}?{qs}"
    print(f"[schedule] fetching {url[:100]}…")
    data = _get_json(url, headers)
    count = len(data.get("showtimes", [])) if isinstance(data, dict) else "?"
    print(f"[schedule] got {count} showtimes")
    return data if isinstance(data, dict) else {}


# ── data parsing ───────────────────────────────────────────────────────────[...]

def _fmt_time(dt_str: str) -> str:
    if not dt_str:
        return ""
    try:
        return datetime.datetime.fromisoformat(dt_str).strftime("%H:%M")
    except ValueError:
        return ""


def parse_shows(data: dict) -> list[dict]:
    showtimes = data.get("showtimes", [])
    rd = data.get("relatedData", {})

    films = {str(f["id"]): f for f in rd.get("films", [])}
    sites = {str(s["id"]): s for s in rd.get("sites", [])}
    screens = {str(s["id"]): s for s in rd.get("screens", [])}
    attrs = {str(a["id"]): a for a in rd.get("attributes", [])}
    ratings = {str(r["id"]): r for r in rd.get("censorRatings", [])}

    shows = []
    for s in showtimes:
        film = films.get(str(s.get("filmId", "")), {})
        site = sites.get(str(s.get("siteId", "")), {})
        screen = screens.get(str(s.get("screenId", "")), {})

        attr_names = " · ".join(
            label
            for aid in (s.get("attributeIds") or [])
            if (
                label := (
                    attrs.get(str(aid), {}).get("shortName", {}).get("text")
                    or attrs.get(str(aid), {}).get("name", {}).get("text")
                    or ""
                )
            )
            and ATTR_RE.match(label)
        )

        rating_id = str(film.get("censorRatingId", ""))
        rating_raw = ratings.get(rating_id, {}).get("classification", {}).get("text", "")
        num_match = re.match(r"^\d+", rating_raw)
        rating = f"K-{num_match.group(0)}" if num_match else rating_raw

        shows.append(
            {
                "start": _fmt_time(s.get("schedule", {}).get("startsAt", "")),
                "end": _fmt_time(s.get("schedule", {}).get("endsAt", "")),
                "title": film.get("title", {}).get("text", "?"),
                "originalTitle": film.get("originalTitle", {}).get("text", ""),
                "theater": site.get("name", {}).get("text", ""),
                "hall": screen.get("name", {}).get("text", ""),
                "attrs": attr_names,
                "rating": rating,
                "siteId": str(s.get("siteId", "")),
                "filmId": str(s.get("filmId", "")),
                "showtimeId": str(s.get("id", "")),
            }
        )

    shows.sort(key=lambda x: x["start"])
    return shows


# ── HTML generation ──────────────────────────────────────────────────────────[...]

def render_html(
    sites: list[dict],
    shows_by_date: dict[str, list[dict]],
    dates: list[str],
    generated_at: datetime.datetime,
) -> str:
    shows_by_date_js = json.dumps(shows_by_date, ensure_ascii=False, separators=(",", ":"))
    dates_js         = json.dumps(dates, ensure_ascii=False)
    sites_js         = json.dumps(sites, ensure_ascii=False, separators=(",", ":"))
    theater_urls_js  = json.dumps(THEATER_URLS, ensure_ascii=False)

    generated_display = (
        f"{generated_at.day}.{generated_at.month}.{generated_at.year} "
        f"klo {generated_at.strftime('%H:%M')}"
    )
    generated_iso = generated_at.isoformat()

    return f"""<!DOCTYPE html>
<html lang="fi">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Finnkino näytösajat</title>
  <link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>🎬</text></svg>">
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

    body {{
      font-family: system-ui, -apple-system, sans-serif;
      background: #0f0f0f;
      color: #e8e8e8;
      min-height: 100vh;
    }}

    header {{
      padding: 0.75rem 1.5rem;
      border-bottom: 1px solid #222;
      display: flex;
      align-items: center;
      gap: 1rem;
      flex-wrap: wrap;
    }}

    header h1 {{ font-size: 1.1rem; font-weight: 600; letter-spacing: -0.02em; white-space: nowrap; }}
    header h1 span {{ color: #e5ac00; font-weight: 700; }}
    footer {{ padding: 1.25rem 1.5rem; font-size: 0.72rem; color: #555; border-top: 1px solid #1a1a1a; }}

    #stale-warning {{
      display: none;
      padding: 0.6rem 1.5rem;
      background: #2d1f00;
      border-bottom: 1px solid #5a3d00;
      color: #f0c060;
      font-size: 0.8rem;
    }}
    #stale-warning a {{ color: inherit; text-decoration: underline; }}

    .date-tabs {{
      display: flex;
      gap: 0.375rem;
    }}

    .date-tab {{
      background: none;
      border: 1px solid #333;
      color: #777;
      padding: 0.3rem 0.7rem;
      border-radius: 6px;
      cursor: pointer;
      font-size: 0.78rem;
      display: flex;
      flex-direction: column;
      align-items: center;
      line-height: 1.25;
      transition: border-color 0.15s, color 0.15s, background 0.15s;
    }}
    .date-tab:hover {{ border-color: #555; color: #bbb; }}
    .date-tab.active {{
      border-color: #e5ac00;
      color: #e5ac00;
      background: rgba(229,172,0,0.08);
    }}
    .tab-label {{ font-weight: 600; }}
    .tab-sub   {{ font-size: 0.68rem; opacity: 0.75; }}

    .date-tab-more {{
      background: none;
      border: 1px solid #333;
      color: #777;
      padding: 0.3rem 0.5rem;
      border-radius: 6px;
      font-size: 0.78rem;
      cursor: pointer;
    }}
    .date-tab-more:focus {{ outline: none; border-color: #555; }}
    .date-tab-more.active {{ border-color: #e5ac00; color: #e5ac00; background: rgba(229,172,0,0.08); }}

    .filters {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem;
      padding: 0.75rem 1.5rem;
      border-bottom: 1px solid #222;
      background: #141414;
    }}

    .filters select {{
      background: #1e1e1e;
      border: 1px solid #333;
      color: #e8e8e8;
      padding: 0.375rem 0.625rem;
      border-radius: 6px;
      font-size: 0.8rem;
      min-width: 180px;
    }}
    .filters select:focus {{ outline: none; border-color: #e5ac00; }}

    .show-count {{ padding: 0.6rem 1.5rem; font-size: 0.75rem; color: #555; }}

    .shows-grid {{
      padding: 1rem 1.5rem;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 0.625rem;
    }}

    .show-card {{
      background: #1a1a1a;
      border: 1px solid #2a2a2a;
      border-radius: 8px;
      padding: 0.625rem 0.875rem;
      display: flex;
      flex-direction: column;
      gap: 0.3rem;
      transition: border-color 0.15s;
    }}
    .show-card:hover {{ border-color: #444; }}

    .show-time {{ font-size: 1.1rem; font-weight: 700; color: #fff; letter-spacing: -0.03em; }}
    .show-time .end {{ font-size: 0.8rem; font-weight: 400; color: #666; margin-left: 0.35rem; }}
    .show-title {{ font-size: 0.875rem; font-weight: 600; color: #f0f0f0; line-height: 1.3; }}
    .show-title a {{ color: inherit; text-decoration: none; }}
    .show-title a:hover {{ color: #e5ac00; }}
    .show-orig {{ font-size: 0.75rem; color: #666; }}
    .show-meta {{ display: flex; flex-wrap: wrap; gap: 0.3rem; margin-top: 0.15rem; }}

    .tag {{
      font-size: 0.7rem;
      padding: 0.2rem 0.5rem;
      border-radius: 4px;
      background: #252525;
      color: #aaa;
      border: 1px solid #333;
    }}
    .tag.theater {{ color: #7eb8f7; border-color: #2a4a6a; background: #1a2d40; }}
    .tag.theater a {{ color: inherit; text-decoration: none; }}
    .tag.theater a:hover {{ color: #e5ac00; }}
    .tag.hall   {{ color: #9e9e9e; }}
    .tag.attr   {{ color: #a0e0a0; border-color: #2a4a2a; background: #1a2d1a; }}
    button.tag {{ font-family: inherit; line-height: inherit; cursor: pointer; }}
    button.tag:hover {{ border-color: #a0e0a0; }}
    button.tag:focus-visible, .clear-format:focus-visible {{ outline: 2px solid #e5ac00; outline-offset: 1px; }}
    button.tag[aria-pressed="true"] {{ color: #e5ac00; border-color: #e5ac00; background: rgba(229,172,0,0.08); }}
    .clear-format {{
      font: inherit;
      color: #e5ac00;
      background: rgba(229,172,0,0.08);
      border: 1px solid #e5ac00;
      border-radius: 4px;
      padding: 0.15rem 0.5rem;
      margin-left: 0.4rem;
      cursor: pointer;
    }}
    .tag.rating {{ color: #f0c060; border-color: #4a3a1a; background: #2d2010; }}

    #link-note {{ padding: 0.6rem 1.5rem 0; font-size: 0.8rem; color: #f0c060; }}

    /* Christmas Eve greeting and snow, switched on by the script on 24.12. */
    #xmas {{ padding: 2rem 1.5rem 1.25rem; }}
    #xmas strong {{ display: block; font-size: 2rem; color: #e5ac00; letter-spacing: -0.02em; }}
    #xmas span {{ font-size: 0.85rem; color: #999; }}
    #shows-area.snowing {{ position: relative; min-height: calc(100vh - 10rem); overflow: clip; }}
    /* Follows the scroll inside the area, takes no space and lets clicks through */
    #snow {{
      position: sticky;
      top: 0;
      height: 100vh;
      margin-bottom: -100vh;
      z-index: 1;
      pointer-events: none;
      overflow: hidden;
    }}
    #snow i {{
      position: absolute;
      top: -8px;
      border-radius: 50%;
      background: #fff;
      animation: snowfall linear infinite;
    }}
    @keyframes snowfall {{ to {{ transform: translate(var(--drift), calc(100vh + 16px)); }} }}
    @media (prefers-reduced-motion: reduce) {{ #snow {{ display: none; }} }}

    #empty {{
      padding: 2rem 1.5rem;
      color: #555;
      font-size: 0.875rem;
    }}

    @media (max-width: 600px) {{
      header, .filters, .shows-grid, .show-count, #link-note, #xmas, #empty {{ padding-left: 1rem; padding-right: 1rem; }}
      .shows-grid {{ grid-template-columns: 1fr; }}
      footer {{ padding-left: 1rem; padding-right: 1rem; }}
    }}

    @media (max-width: 390px) {{
      header, .filters, .shows-grid, .show-count, #link-note, #xmas, #empty, footer {{ padding-left: 0.5rem; padding-right: 0.5rem; }}
      header {{ gap: 0.5rem; }}
      .date-tab {{ padding: 0.25rem 0.45rem; }}
      .date-tab-more {{ padding: 0.25rem 0.35rem; }}
    }}
  </style>
</head>
<body>

<header>
  <h1><span>Finnkino</span> näytösajat</h1>
  <div class="date-tabs" id="date-tabs"></div>
</header>

<div id="stale-warning"></div>

<div class="filters">
  <select id="theater-select" autocomplete="off"><option value="">Kaikki teatterit</option></select>
  <select id="movie-select" autocomplete="off"><option value="">Kaikki elokuvat</option></select>
</div>

<main id="shows-area">
<div id="snow" aria-hidden="true" hidden></div>
<div id="xmas" hidden><strong>Hyvää joulua!</strong><span>Tänään ei ole näytöksiä.</span></div>
<div id="link-note" role="status" hidden></div>
<div class="show-count" id="show-count"></div>
<div class="shows-grid" id="shows-grid"></div>
<div id="empty" hidden>Ei näytöksiä valittuna päivänä.</div>
</main>
<footer>Päivitetty {generated_display}</footer>

<script>
const SHOWS_BY_DATE = {shows_by_date_js};
const DATES         = {dates_js};
const SITES         = {sites_js};
const THEATER_URLS  = {theater_urls_js};

const DAY_LABELS = ['Tänään', 'Huomenna', 'Ylihuomenna'];
const FI_WEEKDAYS = ['su','ma','ti','ke','to','pe','la'];

const tabsEl        = document.getElementById('date-tabs');
const theaterSelect = document.getElementById('theater-select');
const movieSelect   = document.getElementById('movie-select');
const showsGrid     = document.getElementById('shows-grid');
const showCount     = document.getElementById('show-count');
const emptyEl       = document.getElementById('empty');

// Default to first date that has shows; fall back to today
const DEFAULT_DATE = DATES.find(d => SHOWS_BY_DATE[d].length > 0) || DATES[0];
let activeDate = DEFAULT_DATE;

// Build date-tab buttons for first 3 days, date picker for the rest
DATES.slice(0, 3).forEach((d, i) => {{
  const [y, m, day] = d.split('-').map(Number);
  const weekday = FI_WEEKDAYS[new Date(y, m - 1, day).getDay()];
  const btn = document.createElement('button');
  btn.className = 'date-tab' + (d === activeDate ? ' active' : '');
  btn.dataset.date = d;
  btn.innerHTML = `<span class="tab-label">${{DAY_LABELS[i]}}</span>`
                + `<span class="tab-sub">${{weekday}} ${{day}}.${{m}}.</span>`;
  btn.addEventListener('click', () => {{ activeDate = d; extraDateSel.value = ''; update(); syncUrl(); }});
  tabsEl.appendChild(btn);
}});

// Extra date picker for days 3–6 that have shows
const extraDates = DATES.slice(3).filter(d => SHOWS_BY_DATE[d].length > 0);
const extraDateSel = document.createElement('select');
extraDateSel.className = 'date-tab-more' + (extraDates.includes(activeDate) ? ' active' : '');
extraDateSel.innerHTML = '<option value="">···</option>';
extraDates.forEach(d => {{
  const [y, m, day] = d.split('-').map(Number);
  const weekday = FI_WEEKDAYS[new Date(y, m - 1, day).getDay()];
  const o = document.createElement('option');
  o.value = d;
  o.textContent = `${{weekday}} ${{day}}.${{m}}.`;
  if (d === activeDate) o.selected = true;
  extraDateSel.appendChild(o);
}});
extraDateSel.addEventListener('change', () => {{
  if (!extraDateSel.value) return;
  activeDate = extraDateSel.value;
  update();
  syncUrl();
}});
if (extraDates.length) tabsEl.appendChild(extraDateSel);

// "Dyyni: Osa kolme" -> "dyyni-osa-kolme"; a title with no Latin letters stays as it is
function slugify(text) {{
  return text.normalize('NFD').replace(/[^\\x00-\\x7f]/g, '').toLowerCase()
    .replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || text;
}}

// Theater groups — selectable at the top of the dropdown
const THEATER_GROUPS = [
  {{ slug: 'paakaupunkiseutu', label: 'Pääkaupunkiseudun ohjelmisto', names: ['Flamingo Vantaa','Itis Helsinki','Kinopalatsi Helsinki','Maxim Helsinki','Omena Espoo','Sello Espoo','Tennispalatsi Helsinki'] }},
  {{ slug: 'tampere', label: 'Tampereen ohjelmisto',         names: ['Cine Atlas Tampere','Plevna Tampere'] }},
  {{ slug: 'turku', label: 'Turun ja Raision ohjelmisto',  names: ['Kinopalatsi Turku','LUXE Mylly Raisio'] }},
];
const allSiteIds   = new Set(DATES.flatMap(d => SHOWS_BY_DATE[d].map(s => s.siteId)));
const availSites   = SITES.filter(s => allSiteIds.has(s.id));
const nameToId     = Object.fromEntries(availSites.map(s => [s.name, s.id]));
const groupedNames = new Set(THEATER_GROUPS.flatMap(g => g.names));

// Group options at the top
const ogGroups = document.createElement('optgroup');
ogGroups.label = 'Alueet';
THEATER_GROUPS.forEach(group => {{
  const memberIds = group.names.map(n => nameToId[n]).filter(Boolean);
  if (!memberIds.length) return;
  const o = document.createElement('option');
  o.value = 'g:' + group.label;
  o.textContent = group.label;
  o.dataset.siteids = memberIds.join(',');
  o.dataset.slug = group.slug;
  ogGroups.appendChild(o);
}});
theaterSelect.appendChild(ogGroups);

// Individual theaters below
const ogSingle = document.createElement('optgroup');
ogSingle.label = 'Teatterit';
availSites.sort((a, b) => a.name.localeCompare(b.name, 'fi')).forEach(s => {{
  const o = document.createElement('option');
  o.value = s.id; o.textContent = s.name;
  o.dataset.slug = slugify(s.name);
  ogSingle.appendChild(o);
}});
theaterSelect.appendChild(ogSingle);

// Returns a Set of siteIds for the current selection, or null for "all"
function getFilterIds() {{
  const val = theaterSelect.value;
  if (!val) return null;
  if (val.startsWith('g:')) {{
    const ids = theaterSelect.options[theaterSelect.selectedIndex].dataset.siteids.split(',');
    return new Set(ids);
  }}
  return new Set([val]);
}}

function theaterUrl(name) {{
  const slug = THEATER_URLS[name];
  return slug ? `https://www.finnkino.fi/teatterit/${{slug}}/` : null;
}}

// Formats that work as filters when their tag is clicked
const FORMATS = ['IMAX', 'iSense', 'LUXE'];
let activeFormat = '';

function showLabels(s) {{
  return s.attrs ? s.attrs.split(' · ') : [];
}}

// Screenings for the chosen day, theater and format; the movie filter comes on top
function visibleShows() {{
  const ids = getFilterIds();
  return SHOWS_BY_DATE[activeDate].filter(s =>
    (!ids || ids.has(s.siteId)) && (!activeFormat || showLabels(s).includes(activeFormat)));
}}

function setFormat(format) {{
  activeFormat = format;
  updateMovieDropdown();
  render();
  syncUrl();
}}

function updateTabs() {{
  tabsEl.querySelectorAll('.date-tab').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.date === activeDate)
  );
  const isExtra = extraDates.includes(activeDate);
  extraDateSel.classList.toggle('active', isExtra);
  if (!isExtra) extraDateSel.value = '';
}}

function updateMovieDropdown() {{
  const visible = visibleShows();
  const prev    = movieSelect.value;
  const titles  = [...new Set(visible.map(s => s.title))].sort((a, b) => a.localeCompare(b, 'fi'));
  movieSelect.innerHTML = '<option value="">Kaikki elokuvat</option>';
  titles.forEach(t => {{
    const o = document.createElement('option');
    o.value = t; o.textContent = t;
    movieSelect.appendChild(o);
  }});
  movieSelect.value = titles.includes(prev) ? prev : '';
}}

function render() {{
  const title  = movieSelect.value;
  let filtered = visibleShows();
  if (title)  filtered = filtered.filter(s => s.title  === title);

  const isXmas = activeDate === xmasDay;
  document.getElementById('snow').hidden = document.getElementById('xmas').hidden = !isXmas;
  document.getElementById('shows-area').classList.toggle('snowing', isXmas);

  showsGrid.innerHTML = '';
  if (filtered.length === 0) {{
    emptyEl.hidden = isXmas;  // the greeting already says so
    showCount.textContent = '';
  }} else {{
    emptyEl.hidden = true;
    showCount.textContent = `${{filtered.length}} näytöstä`;
  }}
  // Stays visible with no results too, so the filter can always be removed
  if (activeFormat) {{
    const clear = document.createElement('button');
    clear.type = 'button';
    clear.className = 'clear-format';
    clear.textContent = `${{activeFormat}} ✕`;
    clear.setAttribute('aria-label', `Poista suodatin ${{activeFormat}}`);
    clear.addEventListener('click', () => setFormat(''));
    showCount.appendChild(clear);
  }}

  filtered.forEach(s => {{
    const url = theaterUrl(s.theater);
    const theaterTag = url
      ? `<a href="${{url}}" target="_blank" rel="noopener">${{s.theater}}</a>`
      : s.theater;
    const labels  = showLabels(s);
    const formats = labels.filter(l => FORMATS.includes(l));
    const others  = labels.filter(l => !FORMATS.includes(l)).join(' · ');
    // A hall named exactly like its format (IMAX, iSense, LUXE) would show twice
    const hall    = formats.includes(s.hall) ? '' : s.hall;
    const card = document.createElement('div');
    card.className = 'show-card';
    card.innerHTML = `
      <div class="show-time">${{s.start}}<span class="end">→ ${{s.end}}</span></div>
      <div class="show-title">${{s.showtimeId
        ? `<a href="https://www.finnkino.fi/liput/valitse-paikat/?showtimeId=${{s.showtimeId}}" target="_blank" rel="noopener">${{s.title}}</a>`
        : s.title}}</div>
      ${{s.originalTitle && s.originalTitle !== s.title
        ? `<div class="show-orig">${{s.originalTitle}}</div>` : ''}}
      <div class="show-meta">
        ${{s.theater ? `<span class="tag theater">${{theaterTag}}</span>` : ''}}
        ${{hall      ? `<span class="tag hall">${{hall}}</span>` : ''}}
        ${{formats.map(f => `<button type="button" class="tag attr" data-format="${{f}}" aria-pressed="${{f === activeFormat}}">${{f}}</button>`).join('')}}
        ${{others    ? `<span class="tag attr">${{others}}</span>` : ''}}
        ${{s.rating  ? `<span class="tag rating">${{s.rating}}</span>` : ''}}
      </div>`;
    showsGrid.appendChild(card);
  }});
}}

function update() {{
  updateTabs();
  updateMovieDropdown();
  render();
}}

// ── Links: ?teatteri=itis-helsinki&sali=imax&paiva=2026-12-27&elokuva=avengers-doomsday
const LINK_KEYS = ['teatteri', 'sali', 'paiva', 'elokuva'];
const linkNote  = document.getElementById('link-note');

// Why the day in a link can't be shown
function missingDayNote(date) {{
  const [y, m, d] = /^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$/.test(date) ? date.split('-').map(Number) : [];
  const real = new Date(Date.UTC(y, m - 1, d));
  if (!y || real.getUTCMonth() !== m - 1 || real.getUTCDate() !== d) return 'Linkin päivää ei löytynyt.';
  const shown = `${{d}}.${{m}}.${{y}}`;
  return date < DATES[0] ? `${{shown}} on menneisyydessä.` : `Päivälle ${{shown}} ei ole näytöksiä.`;
}}

// Selects what the address asks for and returns false if it asks for nothing.
// A filter the link leaves out is off, so everyone who opens it sees the same view.
function applyLink() {{
  const params = new URLSearchParams(location.search);
  if (!LINK_KEYS.some(k => params.get(k))) return false;
  const asked = k => slugify((params.get(k) || '').trim());
  const notes = [];

  const theater = [...theaterSelect.options].find(o => o.dataset.slug && o.dataset.slug === asked('teatteri'));
  theaterSelect.value = theater ? theater.value : '';
  activeFormat = FORMATS.find(f => slugify(f) === asked('sali')) || '';

  const day = asked('paiva');
  if (day) {{
    const named = ['tanaan', 'huomenna', 'ylihuomenna'].indexOf(day);
    const date  = named >= 0 ? DATES[named] : day;
    if (DATES.slice(0, 3).includes(date) || extraDates.includes(date)) activeDate = date;
    else notes.push(missingDayNote(date));
  }}
  if (extraDates.includes(activeDate)) extraDateSel.value = activeDate;

  updateMovieDropdown();
  const movie = asked('elokuva');
  if (movie) {{
    const option = [...movieSelect.options].find(o => o.value && slugify(o.value) === movie);
    if (option) movieSelect.value = option.value;
    else notes.push('Elokuvaa ei löytynyt näillä valinnoilla.');
  }}
  linkNote.textContent = notes.join(' ');
  linkNote.hidden = !notes.length;
  return true;
}}

// Keeps the address matching the filters, without adding steps to the Back button.
// The default day is left out so that a bookmark always opens the current schedule.
function syncUrl() {{
  linkNote.hidden = true;
  const url = new URL(location.href);
  LINK_KEYS.forEach(k => url.searchParams.delete(k));
  const chosen = theaterSelect.selectedOptions[0];
  if (chosen && chosen.dataset.slug) url.searchParams.set('teatteri', chosen.dataset.slug);
  if (activeFormat) url.searchParams.set('sali', slugify(activeFormat));
  if (activeDate !== DEFAULT_DATE) url.searchParams.set('paiva', activeDate);
  if (movieSelect.value) url.searchParams.set('elokuva', slugify(movieSelect.value));
  // With no filters left a reload would bring back the saved theater, so say "all"
  if (!LINK_KEYS.some(k => url.searchParams.has(k)) && localStorage.getItem('finnkino-theater'))
    url.searchParams.set('teatteri', 'kaikki');
  try {{ history.replaceState(null, '', url); }} catch {{ /* some browsers refuse this for local files */ }}
}}

// A link wins over the saved theater, but never replaces it
const fromLink = applyLink();
if (!fromLink) {{
  const savedTheater = localStorage.getItem('finnkino-theater');
  if (savedTheater) theaterSelect.value = savedTheater;
}}

// Christmas Eve: only on 24.12. in Finland, and only when nothing is showing that day.
// render() shows the greeting while that day is selected
const todayFi = new Intl.DateTimeFormat('sv-SE', {{ timeZone: 'Europe/Helsinki' }}).format(new Date());
const xmasDay = todayFi.endsWith('-12-24') && !(SHOWS_BY_DATE[todayFi] || []).length ? todayFi : '';
if (xmasDay) {{
  if (!fromLink) activeDate = xmasDay;  // the plain address opens on the greeting
  const snow = document.getElementById('snow');
  for (let i = 0; i < 70; i++) {{
    const flake = document.createElement('i');
    const size  = 2 + Math.random() * 3;
    const time  = 10 + Math.random() * 12;
    flake.style.cssText = `left:${{Math.random() * 100}}%;width:${{size}}px;height:${{size}}px;`
      + `opacity:${{0.25 + Math.random() * 0.5}};--drift:${{Math.random() * 80 - 40}}px;`
      + `animation-duration:${{time}}s;animation-delay:-${{Math.random() * time}}s`;
    snow.appendChild(flake);
  }}
}}

// Staleness warning
const GENERATED_AT = new Date("{generated_iso}");
const hoursOld = (Date.now() - GENERATED_AT) / 3600000;
if (hoursOld >= 2) {{
  const w = document.getElementById('stale-warning');
  const base = `⚠️ Tiedot saattavat olla vanhentuneita — päivitetty ${{Math.floor(hoursOld)}}h sitten. `;
  const msg = document.createElement('span');
  msg.textContent = base;
  const link = document.createElement('a');
  link.href = 'https://www.githubstatus.com';
  link.target = '_blank';
  link.rel = 'noopener';
  link.textContent = 'Tarkista GitHubin tila';
  w.append(msg, link);
  w.style.display = 'block';

  // Päivitys ajetaan GitHub Actionsissa ja julkaistaan Pagesin kautta, joten katkos
  // kummassa tahansa selittää viiveen. Tämä vain täydentää yllä olevan viestin —
  // jos kutsu epäonnistuu tai rajapinta muuttuu, staattinen linkki jää voimaan.
  const STATUS_FI = {{
    degraded_performance: 'suorituskykyongelma',
    partial_outage: 'osittainen käyttökatko',
    major_outage: 'käyttökatko',
    under_maintenance: 'huoltokatko',
  }};
  const SEVERITY = ['under_maintenance', 'degraded_performance', 'partial_outage', 'major_outage'];

  fetch('https://www.githubstatus.com/api/v2/summary.json')
    .then(r => r.ok ? r.json() : Promise.reject())
    .then(data => {{
      const hit = (data.components || [])
        .filter(c => (c.name === 'Actions' || c.name === 'Pages') && STATUS_FI[c.status])
        .sort((a, b) => SEVERITY.indexOf(b.status) - SEVERITY.indexOf(a.status))[0];
      if (!hit) return;
      msg.textContent = base
        + `GitHub ${{hit.name}}issa on ${{STATUS_FI[hit.status]}}, mikä saattaa selittää viiveen — `;
      link.textContent = 'githubstatus.com';
    }})
    .catch(() => {{}});
}}

showsGrid.addEventListener('click', e => {{
  const btn = e.target.closest('button[data-format]');
  if (btn) setFormat(btn.dataset.format === activeFormat ? '' : btn.dataset.format);
}});

theaterSelect.addEventListener('change', () => {{
  activeFormat = '';
  localStorage.setItem('finnkino-theater', theaterSelect.value);
  updateMovieDropdown();
  render();
  syncUrl();
}});
movieSelect.addEventListener('change', () => {{ render(); syncUrl(); }});

update();
</script>
</body>
</html>"""


# ── main ────────────────────────────────────────────────────────────…[...]

def main() -> None:
    generated_at = datetime.datetime.now().astimezone()

    token = get_token()
    headers = _api_headers(token)

    sites = fetch_sites(headers)
    site_ids = [s["id"] for s in sites]

    # Fetch today + next 6 days so the user can browse the full week.
    today = datetime.date.today()
    dates = [today + datetime.timedelta(days=i) for i in range(10)]
    shows_by_date: dict[str, list[dict]] = {}
    for d in dates:
        raw = fetch_schedule(headers, site_ids, d.isoformat())
        shows_by_date[d.isoformat()] = parse_shows(raw)

    html = render_html(sites, shows_by_date, [d.isoformat() for d in dates], generated_at)

    total = sum(len(v) for v in shows_by_date.values())
    if total == 0:
        raise RuntimeError("No shows fetched across any of the 10 days — Finnkino API may have changed")

    out = Path(__file__).parent / "index.html"
    out.write_text(html, encoding="utf-8")
    print(f"[main] wrote {out} ({total} total shows across {len(dates)} days, {out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
