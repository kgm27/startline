"""FastAPI app: the dashboard page plus a manual "refresh data" action."""
import itertools
import json
import logging
import math
import os
import secrets
import time
from datetime import date, datetime, timedelta, timezone

from fastapi import FastAPI, Request, Depends, HTTPException, Header
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session
from apscheduler.schedulers.background import BackgroundScheduler
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware

# Nothing configured the root logger before the scheduled-refresh feature,
# so every logging.exception() call in this file has always worked
# (.exception() always logs at ERROR, which clears Python's default
# WARNING threshold) but a plain logging.info() would be silently
# dropped - confirmed 2026-09-23 running the scheduler locally: the
# startup log line never appeared. Render captures stdout, so this is
# the only thing needed to make INFO-level logs (the scheduler's "armed"
# and "finished" lines) actually visible there.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx logs every single outgoing request at INFO by default - harmless
# at the size of one manual /refresh, but Kalshi's own sync alone makes
# 60-80+ HTTP calls, which would otherwise bury the scheduler's one
# meaningful "finished" line in noise every single day. Everything else
# stays at the level set above.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from app.db import Base, engine, get_db, SessionLocal
from app.models import Player, DfsProjection, OddsProp, ThresholdSnapshot, PredictionSnapshot
from app.name_utils import normalize_name
from app.config import get_settings
from app.data_sources.sleeper import sync_players, fetch_current_week
from app.data_sources.odds_api import sync_odds, DFS_SOURCE_LABELS, american_odds_to_implied_probability
from app.data_sources.kalshi import sync_kalshi, fetch_live_quotes
from app.data_sources.actuals import fetch_week_stats, actual_points, played, current_season
from app.scoring.blend import (
    dfs_projection_points,
    DFS_SOURCE_FORMAT,
    DFS_SOURCE_BY_FORMAT,
    betting_derived_points,
    blend_expected_points,
    MARKET_TO_STAT,
    STAT_TO_RULE,
    DISCRETE_COUNT_STATS,
    NO_FALLBACK_STATS,
    MIN_THRESHOLDS_FOR_CURVE,
    LINE_MARKET_CV,
    RECEPTIONS_FIRST_CATCH_ANCHOR,
    has_complete_data,
    _pooled_survival_curve,
    _apply_stat_anchors,
    _discrete_tail_sum,
    _trapezoidal_expectation,
    _effective_line,
)
from app.scoring.config import SCORING_RULES
from app import chat

Base.metadata.create_all(bind=engine)


def _ensure_normalized_name_column() -> None:
    """`create_all` only creates missing tables, not columns on an existing
    one, so the `players` table on an already-running deploy needs this
    added by hand the first time this code runs there. Safe to call on
    every startup: no-ops once the column exists."""
    columns = {c["name"] for c in inspect(engine).get_columns("players")}
    if "normalized_name" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE players ADD COLUMN normalized_name VARCHAR"))


def _backfill_normalized_names() -> None:
    db = SessionLocal()
    try:
        stale = db.query(Player).filter(Player.normalized_name.is_(None)).all()
        for player in stale:
            player.normalized_name = normalize_name(player.name)
        if stale:
            db.commit()
    finally:
        db.close()


_ensure_normalized_name_column()
_backfill_normalized_names()

# Basic per-IP rate limiting (Phase 5.2) so a stranger can't hammer the
# public pages. In-memory, fixed-window: this app runs as a single
# process, so no Redis/shared store is needed. Not meant to stop a
# determined distributed attacker, just casual abuse or a runaway script.
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = 100
RATE_LIMIT_CLEANUP_INTERVAL_SECONDS = 300


def _client_ip(request):
    # Render (like most PaaS) sits the app behind a single proxy, so the
    # real visitor IP arrives via X-Forwarded-For, not request.client.host
    # (which would otherwise be the proxy's own address). Each hop
    # *appends* its own observed address, so with exactly one trusted
    # proxy in front, the LAST entry is the one Render itself recorded:
    # everything before it came from the client's own (spoofable) header
    # and can't be trusted for rate limiting. Falls back to
    # request.client.host for local dev, where that header isn't set.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self._counts = {}  # ip -> [window_start_ts, count]
        self._last_cleanup = time.time()

    async def dispatch(self, request, call_next):
        now = time.time()
        if now - self._last_cleanup > RATE_LIMIT_CLEANUP_INTERVAL_SECONDS:
            self._counts = {
                ip: v for ip, v in self._counts.items()
                if now - v[0] < RATE_LIMIT_WINDOW_SECONDS
            }
            self._last_cleanup = now

        ip = _client_ip(request)
        window_start, count = self._counts.get(ip, (now, 0))
        if now - window_start >= RATE_LIMIT_WINDOW_SECONDS:
            window_start, count = now, 0
        count += 1
        self._counts[ip] = (window_start, count)
        if count > RATE_LIMIT_MAX_REQUESTS:
            return JSONResponse(
                {"detail": "Too many requests, please slow down and try again shortly."},
                status_code=429,
            )
        return await call_next(request)


app = FastAPI(title="StartLine", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(RateLimitMiddleware)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")

# Cache-busts /static/style.css and /static/app.js so a code change is never
# masked by a stale cached copy (browser or intermediate proxy): the query
# string changes whenever the file's contents change, forcing a fresh fetch.
templates.env.globals["style_version"] = str(int(os.path.getmtime("app/static/style.css")))
templates.env.globals["app_js_version"] = str(int(os.path.getmtime("app/static/app.js")))
templates.env.globals["favicon_version"] = str(int(os.path.getmtime("app/static/favicon.svg")))
templates.env.filters["tojson"] = json.dumps


def _script_safe_json(value):
    """JSON for direct embedding inside a <script> block (e.g. `const X =
    {{ rows_json | safe }}`). Escapes characters the HTML parser treats
    specially before JS ever sees them, so a value containing a literal
    "</script>" (or "<!--") can't prematurely close the block and let
    whatever follows run as unescaped markup. This is deliberately
    separate from the `tojson` filter above: that one feeds Alpine
    directive *attributes* (e.g. :style="...") and relies on Jinja's
    normal autoescaping of its plain, unmarked string output; this one is
    pre-escaped and always used with `| safe` for the different,
    script-tag context."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("'", "\\u0027")
    )


def _error_page(request, status_code, heading, message):
    return templates.TemplateResponse(
        "error.html",
        {"request": request, "status_code": status_code, "heading": heading, "message": message},
        status_code=status_code,
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    # Only 404s (a bad URL/player id) get the branded page. Every other
    # HTTPException (400 bad ?week=, 401 on /refresh, etc.) keeps the
    # plain JSON `{"detail": ...}` response FastAPI would normally send,
    # since those are meaningful, safe-to-show messages already, not a
    # leak to hide behind a generic page.
    if exc.status_code == 404:
        return _error_page(
            request, 404, "Page not found",
            "That page doesn't exist. It may have been moved, or the link might be out of date.",
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # A genuine bug/crash: log the real error (with traceback) server-side
    # only, never show it to a visitor, matching the same principle as the
    # /refresh error-logging fix in Phase 5.4 (raw exception text can leak
    # internal details, so it never reaches an HTTP response body).
    logging.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return _error_page(
        request, 500, "Something went wrong",
        "An unexpected error occurred on our end. Try refreshing, or come back in a bit.",
    )

STAT_LABELS = {
    "pass_yds": "Passing Yards",
    "rush_yds": "Rushing Yards",
    "reception_yds": "Receiving Yards",
    "receptions": "Receptions",
    "pass_tds": "Passing TDs",
    "interceptions": "Interceptions",
    "rush_rec_tds": "Rush/Receiving TDs",
}
# Fantasy-relevance order for the Sportsbook Markets section, not
# alphabetical: touchdowns first (the highest-value stat), then yardage
# roughly QB → RB → WR/TE, receptions, interceptions last (a penalty stat).
# A player only ever shows a subset of these (a QB won't have reception_yds,
# a WR won't have pass_tds), so this just governs the order of whichever
# markets that player actually has.
MARKET_ORDER = [
    "pass_tds",
    "rush_rec_tds",
    "pass_yds",
    "rush_yds",
    "reception_yds",
    "receptions",
    "interceptions",
]

STAT_UNITS = {
    "pass_yds": "yds",
    "rush_yds": "yds",
    "reception_yds": "yds",
    "receptions": "rec",
    "pass_tds": "TD",
    "interceptions": "INT",
    "rush_rec_tds": "TD",
}
# (visible label, hover-tooltip explanation) per calculation method: the
# tooltip carries the technical detail that used to sit in an always-visible
# paragraph under every market block.
METHOD_INFO = {
    "discrete": (
        "Exact count",
        "Every threshold's probability adds up directly to the expected count, "
        "no distribution assumed, just market-implied probabilities added together. "
        "De-vigged: the bookmaker's built-in margin is removed from every threshold "
        "before it's used, either directly (main lines quote both sides) or by "
        "applying that same book's own margin to its Over-only alternate lines.",
    ),
    "trapezoidal": (
        "Estimated from odds",
        "A curve connecting these threshold probabilities, assuming a 100% chance of "
        "at least zero up through the highest line quoted. Anything beyond the highest "
        "threshold isn't counted: a small, one-directional underestimate. De-vigged, "
        "same as the exact-count method above.",
    ),
    "legacy_probability": (
        "Estimated (limited data)",
        "Older data: averaged the raw market probability directly, since no threshold "
        "detail was stored for this stat yet. NOT de-vigged: these rows predate "
        "storing both sides of the price, so there's nothing to de-vig against, and "
        "this number runs slightly high as a result.",
    ),
    "fallback": (
        "Price-adjusted average",
        "Not enough threshold data to build a curve, so each book's line is nudged "
        "based on its price instead of averaged as-is. De-vigged before the nudge is "
        "computed, same as the curve-based methods.",
    ),
}


# Phase 3C: "boom potential", how much upside a player's main stat carries
# beyond what the market expects, read straight off the same alternate-line
# survival curve blend.py already builds for expected-value math. Margin is
# RELATIVE (not a fixed yardage number) so it means the same thing across
# very different stat scales (pass yards vs. reception yards). This never
# changes the blended score; it's a tiebreaker/context signal only, shown
# as a badge alongside the number.
MAIN_STAT_BY_POSITION = {
    "QB": "pass_yds",
    "RB": "rush_yds",
    "WR": "reception_yds",
    "TE": "reception_yds",
}
BOOM_MARGIN = 0.30  # "boom" = beating the market's own expectation by 30%+

# Length of the NFL regular season, used to draw the week thermometer on the
# dashboard. Separate from the 1-30 bound on ?week=, which stays permissive so
# playoff/edge weeks in the data still resolve.
REGULAR_SEASON_WEEKS = 18

# Short codes for the inline injury tag, mirroring INJURY_CODES in app.js.
# Spelling the status out inline costs about as much width as the dedicated
# column it replaced, so the tag shows the code and the hover carries the
# full definition.
INJURY_CODES = {
    "Questionable": "Q",
    "Doubtful": "D",
    "Out": "OUT",
    "IR": "IR",
    "PUP": "PUP",
    "DNR": "DNR",
    "NA": "NA",
}


# The assistant endpoint spends real money per request, so the site-wide
# limiter (100 req/60s, sized for static pages) is far too permissive for it:
# at that rate a single visitor could run up a meaningful bill in a minute.
# These are its own, much tighter limits.
ASK_MAX_PER_HOUR = 5
ASK_DAILY_TOKEN_BUDGET = 200_000  # a hard stop, not a target

_ASK_HITS: dict[str, list[float]] = {}
_ASK_SPEND: dict[str, int] = {}  # UTC date -> tokens used


def _ask_rate_ok(ip: str) -> bool:
    now = time.time()
    hits = [t for t in _ASK_HITS.get(ip, []) if now - t < 3600]
    if len(hits) >= ASK_MAX_PER_HOUR:
        _ASK_HITS[ip] = hits
        return False
    hits.append(now)
    _ASK_HITS[ip] = hits
    if len(_ASK_HITS) > 5000:  # keep memory bounded
        _ASK_HITS.clear()
        _ASK_HITS[ip] = hits
    return True


def _ask_budget_spent() -> int:
    return _ASK_SPEND.get(datetime.now(timezone.utc).date().isoformat(), 0)


def _ask_record_usage(input_tokens: int, output_tokens: int) -> None:
    today = datetime.now(timezone.utc).date().isoformat()
    # Read the running total *before* clearing, otherwise the count resets on
    # every call and the daily cap never fires.
    total = _ASK_SPEND.get(today, 0) + input_tokens + output_tokens
    _ASK_SPEND.clear()  # only today's figure matters; drop yesterday's
    _ASK_SPEND[today] = total


def _boom_tooltip_html(prob: float, points_upside: float, stat: str) -> str:
    """The high-ceiling hover, shared by the dashboard badge and the player page.

    The percentage and points boost are the headline: large, side by side, each
    labeled so neither number needs the paragraph below to be understood on its
    own. The explanation is real but secondary, kept small underneath.
    """
    stat_label = STAT_LABELS.get(stat, stat)
    return (
        '<div class="tooltip-title">High Ceiling</div>'
        '<div class="boom-tooltip-stats">'
        '<div class="boom-tooltip-stat">'
        f'<span class="boom-tooltip-value">{prob * 100:.0f}%</span>'
        '<span class="boom-tooltip-label">chance</span>'
        "</div>"
        '<span class="boom-tooltip-arrow">&rarr;</span>'
        '<div class="boom-tooltip-stat">'
        f'<span class="boom-tooltip-value">+{points_upside}</span>'
        '<span class="boom-tooltip-label">pts upside</span>'
        "</div>"
        "</div>"
        f'<div class="boom-tooltip-detail">Chance of beating the market\'s expected '
        f"{stat_label.lower()} by {BOOM_MARGIN * 100:.0f}% or more, worth about "
        f"+{points_upside} fantasy points if it happens.</div>"
    )


def _interpolate_survival(curve, x):
    """Linear interpolation of a survival curve {threshold: P(X > threshold)}
    at an arbitrary point x, using the two nearest quoted thresholds.
    Returns None when x falls outside the curve's quoted range: there's no
    responsible way to extrapolate a probability past the highest line a
    book was willing to quote, so boom potential shows "n/a" rather than a
    guess in that case."""
    thresholds = sorted(curve.keys())
    if not thresholds or x < thresholds[0] or x > thresholds[-1]:
        return None
    if x in curve:
        return curve[x]
    for lo, hi in zip(thresholds, thresholds[1:]):
        if lo <= x <= hi:
            p_lo, p_hi = curve[lo], curve[hi]
            frac = (x - lo) / (hi - lo)
            return p_lo + (p_hi - p_lo) * frac
    return None


def _main_stat_curve(props, stat):
    """Pools and anchors the survival curve for one stat from a player's raw
    props, same gate (MIN_THRESHOLDS_FOR_CURVE) betting_derived_points()
    uses elsewhere, so boom potential is only ever computed from curves rich
    enough to trust. Returns (curve, expected) or (None, None)."""
    stat_props = [p for p in props if MARKET_TO_STAT.get(p.market) == stat]
    curve = _pooled_survival_curve(stat_props)
    if not curve or len(curve) < MIN_THRESHOLDS_FOR_CURVE:
        return None, None
    curve = _apply_stat_anchors(curve, stat)
    expected = _trapezoidal_expectation(curve)
    return curve, expected


def _boom_probability(curve, expected):
    """Given an already-anchored survival curve and its expected value, the
    probability of beating that expectation by BOOM_MARGIN or more. Returns
    None when there isn't enough range in the curve to responsibly answer
    (see _interpolate_survival), shown as "n/a", never a fake 0."""
    if not curve or not expected:
        return None
    return _interpolate_survival(curve, expected * (1 + BOOM_MARGIN))


SCORING_FORMAT_LABELS = {
    "half_ppr": "Half PPR",
    "standard": "Standard",
    "full_ppr": "Full PPR",
}


def _resolve_scoring_format(requested_format):
    """An explicit ?format= is honored as long as it's one of the three
    real scoring formats (their point values live in SCORING_RULES).
    Anything else (missing, unrecognized, or one of the removed
    roster/league-structure options like Superflex that was never a real
    scoring formula) falls back to the site's configured default."""
    if requested_format in SCORING_RULES:
        return requested_format
    settings = get_settings()
    return settings.scoring_format if settings.scoring_format in SCORING_RULES else "half_ppr"


def _resolve_week(db, requested_week):
    """Picks which week to show. An explicit ?week= is always honored as-is.
    Otherwise: try the real current NFL week; if that week has no data yet
    (off-season, or before the first pull of a new season posts anything),
    fall back to the most recent week that actually has real data, so the
    site shows the Week 15 2025 backtest instead of a blank page. Returns
    (week, is_demo). is_demo is True only for that fallback substitution -
    the one case where we're silently showing something other than what was
    asked for - so callers can show a "demo data" banner rather than passing
    stale data off as current. An explicit ?week=N is never flagged demo,
    even once the live season has moved past it: once real per-week data
    exists (unlike when this flag was first added, when any non-current
    week necessarily meant the old fixed backtest), a past week of the
    CURRENT season is real data honestly labeled by its own week number,
    not a substitution - mislabeling Week 1 as "2025 demo" the moment
    Week 2 kicks off would be actively wrong, not just over-cautious."""
    if requested_week is not None and not (1 <= requested_week <= 30):
        # A regular season + playoffs never exceeds this range; anything
        # outside it is a malformed/abusive ?week= value (e.g. a huge
        # number that overflows SQLite's INTEGER column and crashes the
        # page) rather than a real week someone would legitimately request.
        raise HTTPException(status_code=400, detail="week must be between 1 and 30")

    current_week = None
    try:
        current_week = fetch_current_week()
    except Exception:
        pass

    if requested_week is not None:
        return requested_week, False

    def _has_data(w):
        return (
            db.query(DfsProjection).filter_by(week=w).first() is not None
            or db.query(OddsProp).filter_by(week=w).first() is not None
        )

    if current_week is not None and _has_data(current_week):
        return current_week, False

    fallback = db.query(OddsProp.week).order_by(OddsProp.week.desc()).first()
    if fallback is None:
        fallback = db.query(DfsProjection.week).order_by(DfsProjection.week.desc()).first()
    if fallback is not None:
        return fallback[0], True

    return current_week or 1, False


def _thin_thresholds(items, min_gap=5):
    """items: sorted [(threshold, probability), ...]. Display-only: picks a
    subset spaced >= min_gap apart so long lists (e.g. every alternate
    yardage line) don't overwhelm the page. Always keeps the first and last
    real threshold. Doesn't touch the expected-value math, which still uses
    every threshold in the full curve."""
    if not items:
        return items
    kept = [items[0]]
    for t, p in items[1:]:
        if t - kept[-1][0] >= min_gap:
            kept.append((t, p))
    if kept[-1][0] != items[-1][0]:
        kept.append(items[-1])
    return kept


_chart_gradient_ids = itertools.count()


def _nice_tick_step(rough_step):
    """Rounds a rough tick step up to a "nice" step for an axis: 0.5, 1, 2,
    2.5, 5, or 10 times a power of ten (10, 20, 25, 50, 100, ...). Always at
    least 0.5, so every axis this feeds only ever shows tick values that are
    a clean multiple of 0.5 - never an arbitrary decimal like 0.37 or 1.83."""
    if rough_step <= 0.5:
        return 0.5
    base_steps = (0.5, 1, 2, 2.5, 5, 10)
    exponent = 0
    while True:
        for base in base_steps:
            step = base * (10 ** exponent)
            if step >= rough_step:
                return step
        exponent += 1


def _trend_chart_svg(points, width=280, height=132, css_class="sparkline", value_fmt=None, max_value=None, tick_scale=1.0):
    """Shared renderer for both the real trend chart (once real history
    exists) and the illustrative placeholder mockup (before it does), so a
    preview looks exactly like the real thing. `points` is
    [(date_label, value), ...], oldest first, at least 2 entries. The
    y-axis is always scaled tightly around the data's own range (with some
    headroom) rather than a fixed range, the same "let the real numbers
    set the scale" approach used throughout this app - but the tick values
    themselves are snapped to a "nice" step (see `_nice_tick_step`) so the
    axis reads 20, 21, 22 rather than 20.4, 21.1, 21.8. `value_fmt` controls
    how a raw value is printed on the axis (defaults to a 0-1 probability
    as a percentage); `max_value` optionally caps the top of the range
    (e.g. 1.0 for a probability, left uncapped for a points total).
    `tick_scale` converts a raw value into the units the axis should look
    "nice" in before picking a step - 1.0 for a chart already in the
    display units (points), 100 for a 0-1 probability displayed as a
    percentage, so the step is a clean 1%/2%/5% rather than 0.01/0.02/0.05.
    X-axis tick labels are thinned to at most 5 so dates don't overlap once
    real history grows past a handful of days; the line and dots still plot
    every point regardless."""
    value_fmt = value_fmt or (lambda v: f"{v * 100:.0f}%")
    values = [v for _, v in points]
    labels = [l for l, _ in points]
    n = len(points)

    lo, hi = min(values), max(values)
    span = (hi - lo) or 0.02
    headroom = span * 0.25
    lo, hi = max(lo - headroom, 0.0), hi + headroom
    if max_value is not None:
        hi = min(hi, max_value)
    span = hi - lo or 0.02

    # Snap the tick step to a nice multiple of 0.5 (in display units), then
    # expand lo/hi out to the nearest step boundary so the gridlines land on
    # those clean values instead of clipping to the padded data range.
    target_ticks = 3
    rough_step = (span * tick_scale) / target_ticks
    tick_step = _nice_tick_step(rough_step) / tick_scale
    lo = math.floor(lo / tick_step) * tick_step
    hi = math.ceil(hi / tick_step) * tick_step
    if max_value is not None:
        hi = min(hi, math.ceil(max_value / tick_step) * tick_step)
    span = hi - lo or tick_step

    pad_left, pad_right, pad_top, pad_bottom = 38, 10, 10, 22
    chart_w = width - pad_left - pad_right
    chart_h = height - pad_top - pad_bottom

    def xy(i, v):
        x = pad_left + (i / (n - 1)) * chart_w if n > 1 else pad_left
        y = pad_top + chart_h - ((v - lo) / span) * chart_h
        return x, y

    coords = [xy(i, v) for i, v in enumerate(values)]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    dots = "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.5"/>' for x, y in coords)

    # A soft gradient fill under the line reads as a finished, "real" chart
    # rather than a bare debug plot, the same treatment used by most
    # consumer finance apps. Each chart needs its own gradient id since
    # several of these SVGs can appear on one page (a shared id would mean
    # every chart after the first reuses whichever gradient the browser
    # resolves first).
    gradient_id = f"chart-fill-{next(_chart_gradient_ids)}"
    baseline_y = pad_top + chart_h
    area_path = (
        f"M {coords[0][0]:.1f},{coords[0][1]:.1f} "
        + " ".join(f"L {x:.1f},{y:.1f}" for x, y in coords[1:])
        + f" L {coords[-1][0]:.1f},{baseline_y:.1f} L {coords[0][0]:.1f},{baseline_y:.1f} Z"
    )
    area_fill = (
        f'<defs><linearGradient id="{gradient_id}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="currentColor" stop-opacity="0.22"/>'
        f'<stop offset="100%" stop-color="currentColor" stop-opacity="0"/>'
        f"</linearGradient></defs>"
        f'<path d="{area_path}" fill="url(#{gradient_id})" stroke="none"/>'
    )

    y_tick_count = round(span / tick_step) + 1
    y_ticks = sorted({round(lo + i * tick_step, 6) for i in range(y_tick_count)}, reverse=True)
    y_axis = "".join(
        f'<text x="{pad_left - 6}" y="{pad_top + chart_h - ((v - lo) / span) * chart_h + 3:.1f}" '
        f'text-anchor="end" class="spark-axis-label">{value_fmt(v)}</text>'
        f'<line x1="{pad_left}" y1="{pad_top + chart_h - ((v - lo) / span) * chart_h:.1f}" '
        f'x2="{width - pad_right}" y2="{pad_top + chart_h - ((v - lo) / span) * chart_h:.1f}" '
        f'class="spark-gridline"/>'
        for v in y_ticks
    )

    max_labels = 5
    if n <= max_labels:
        label_idx = list(range(n))
    else:
        step = (n - 1) / (max_labels - 1)
        label_idx = sorted({round(i * step) for i in range(max_labels)})
    # The first/last labels sit right at the chart's own left/right edge
    # (that's where the first/last data point is), so centering their text
    # there like the interior labels get lets half of a wide label (e.g.
    # "Sep 13") overhang past the SVG's own boundary and get clipped -
    # anchoring them start/end instead keeps the text entirely inside the
    # viewBox no matter how wide it is, without needing to guess a padding
    # value that happens to be wide enough.
    x_axis = "".join(
        f'<text x="{coords[i][0]:.1f}" y="{height - 5}" '
        f'text-anchor="{"start" if i == 0 else "end" if i == n - 1 else "middle"}" '
        f'class="spark-axis-label">{labels[i]}</text>'
        for i in label_idx
    )

    return (
        f'<svg class="{css_class}" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
        f"{y_axis}"
        f'<line x1="{pad_left}" y1="{pad_top}" x2="{pad_left}" y2="{height - pad_bottom}" class="spark-axis-line"/>'
        f"{area_fill}"
        f'<polyline points="{path}" fill="none" stroke="currentColor" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round"/>'
        f'<g fill="currentColor">{dots}</g>'
        f"{x_axis}"
        f"</svg>"
    )


def _sparkline_svg(history):
    """A threshold's "Chance of Going Over" trend line, once there's real
    history to plot. `history` is [(date, probability), ...] oldest first.
    Returns "" when there isn't enough history yet (the caller shows the
    placeholder mockup instead)."""
    if len(history) < 2:
        return ""
    points = [(d.strftime("%b %-d"), p) for d, p in history]
    return _trend_chart_svg(points, css_class="sparkline", max_value=1.0, tick_scale=100)


def _placeholder_sparkline_svg(current_probability):
    """A mockup of the real trend chart, shown grayed out before there's
    enough history to plot one. Uses the real last-5-calendar-day dates on
    the x-axis and a y-axis scaled tightly around this threshold's actual
    current probability (the one real data point that already exists).
    The four earlier points are a plausible, deterministic wiggle around
    that real value, not real history: this is a preview of the shape, not
    a claim about what those days actually looked like, which is also why
    it's kept visually dimmed with the "not enough history yet" message
    layered on top rather than presented as if it were live data."""
    today = date.today()
    dates = [today - timedelta(days=i) for i in range(4, -1, -1)]
    # deterministic, illustrative offsets from the real value, oldest first;
    # the final offset is 0 so day 5 (today) always equals the real number
    offsets = [-0.05, 0.02, -0.035, 0.015, 0.0]
    values = [min(max(current_probability + o, 0.01), 0.99) for o in offsets]
    points = [(d.strftime("%b %-d"), v) for d, v in zip(dates, values)]
    return _trend_chart_svg(points, css_class="sparkline sparkline-placeholder", max_value=1.0, tick_scale=100)


def _prediction_trend_svg(history, width=560, height=170):
    """A headline number's (DFS/Sportsbook/Blended) trend line in fantasy
    points, once there's real history to plot. `history` is
    [(date, points), ...] oldest first. Returns "" when there isn't enough
    history yet (the caller shows the placeholder mockup instead). Sized
    larger than the per-threshold tooltip charts by default since this one
    renders inline on the page, not squeezed into a hover bubble."""
    if len(history) < 2:
        return ""
    points = [(d.strftime("%b %-d"), v) for d, v in history]
    return _trend_chart_svg(points, width=width, height=height, css_class="sparkline", value_fmt=lambda v: f"{v:.1f}")


def _placeholder_prediction_trend_svg(current_value, width=560, height=170):
    """A mockup of the headline-number trend chart, shown grayed out before
    there's enough history to plot one. Same approach as
    _placeholder_sparkline_svg() (real recent dates, real current value
    anchoring the last point, a deterministic illustrative wiggle for the
    rest) but for a fantasy-points total instead of a 0-1 probability, so
    the wiggle is a proportion of the real value rather than a fixed
    percentage-point offset."""
    today = date.today()
    dates = [today - timedelta(days=i) for i in range(4, -1, -1)]
    offset_pct = [-0.06, 0.03, -0.045, 0.02, 0.0]
    values = [max(current_value * (1 + o), 0.0) for o in offset_pct]
    points = [(d.strftime("%b %-d"), v) for d, v in zip(dates, values)]
    return _trend_chart_svg(
        points, width=width, height=height, css_class="sparkline sparkline-placeholder",
        value_fmt=lambda v: f"{v:.1f}",
    )


def _weekly_accuracy_svg(history, width=560, height=220):
    """Two-series line chart for the Player detail page's "Past weeks" tab:
    the Blended projection vs. the real result, one point per completed
    week, so the shape of over/under-projecting is visible across a
    season rather than read off one flat number at a time. `history` is
    [(week_label, projected, actual), ...] oldest first, at least 2
    entries - a single week can't draw a meaningful line, so the caller
    falls back to the existing flat comparison box in that case instead
    of calling this. Deliberately its own renderer rather than a second
    call into _trend_chart_svg: that one draws a single series (toggled
    between via tabs), while this always shows both lines on the same
    chart at once, which needs its own legend and a y-axis scaled to
    whichever series reaches higher/lower, not just one."""
    labels = [l for l, _, _ in history]
    projected = [p for _, p, _ in history]
    actual = [a for _, _, a in history]
    n = len(history)

    all_values = projected + actual
    lo, hi = min(all_values), max(all_values)
    span = (hi - lo) or 0.02
    headroom = span * 0.25
    lo, hi = max(lo - headroom, 0.0), hi + headroom
    span = hi - lo or 0.02

    target_ticks = 3
    tick_step = _nice_tick_step(span / target_ticks)
    lo = math.floor(lo / tick_step) * tick_step
    hi = math.ceil(hi / tick_step) * tick_step
    span = hi - lo or tick_step

    pad_left, pad_right, pad_top, pad_bottom = 38, 10, 10, 22
    chart_w = width - pad_left - pad_right
    chart_h = height - pad_top - pad_bottom

    def xy(i, v):
        x = pad_left + (i / (n - 1)) * chart_w if n > 1 else pad_left + chart_w / 2
        y = pad_top + chart_h - ((v - lo) / span) * chart_h
        return x, y

    def line_and_dots(values, css_class):
        coords = [xy(i, v) for i, v in enumerate(values)]
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
        dots = "".join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3"/>' for x, y in coords)
        return (
            f'<g class="{css_class}">'
            f'<polyline points="{path}" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round"/>'
            f'<g fill="currentColor">{dots}</g>'
            f"</g>"
        )

    projected_series = line_and_dots(projected, "weekly-accuracy-projected")
    actual_series = line_and_dots(actual, "weekly-accuracy-actual")

    y_tick_count = round(span / tick_step) + 1
    y_ticks = sorted({round(lo + i * tick_step, 6) for i in range(y_tick_count)}, reverse=True)
    y_axis = "".join(
        f'<text x="{pad_left - 6}" y="{pad_top + chart_h - ((v - lo) / span) * chart_h + 3:.1f}" '
        f'text-anchor="end" class="spark-axis-label">{v:.1f}</text>'
        f'<line x1="{pad_left}" y1="{pad_top + chart_h - ((v - lo) / span) * chart_h:.1f}" '
        f'x2="{width - pad_right}" y2="{pad_top + chart_h - ((v - lo) / span) * chart_h:.1f}" '
        f'class="spark-gridline"/>'
        for v in y_ticks
    )

    x_axis = "".join(
        f'<text x="{xy(i, 0)[0]:.1f}" y="{height - 5}" '
        f'text-anchor="{"start" if i == 0 else "end" if i == n - 1 else "middle"}" '
        f'class="spark-axis-label">{labels[i]}</text>'
        for i in range(n)
    )

    return (
        f'<svg class="weekly-accuracy-chart" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
        f"{y_axis}"
        f'<line x1="{pad_left}" y1="{pad_top}" x2="{pad_left}" y2="{height - pad_bottom}" class="spark-axis-line"/>'
        f"{projected_series}"
        f"{actual_series}"
        f"{x_axis}"
        f"</svg>"
    )


def _mini_sparkline_svg(history, width=64, height=22):
    """A tiny, axis-free line for inline use in a Dashboard table cell:
    the Player detail page's tooltip charts are too large to fit inline in
    a row, so this is a deliberately bare shape (no labels, no ticks) that
    just shows the direction of movement at a glance. `history` is
    [(date, points), ...] oldest first. Returns "" when there isn't enough
    history to plot (the caller shows a plain dash instead of an empty
    chart, unlike the Player detail page's larger hover mockups)."""
    if len(history) < 2:
        return ""
    values = [v for _, v in history]
    lo, hi = min(values), max(values)
    span = (hi - lo) or max(abs(hi), 1) * 0.05
    n = len(values)
    pad = 2
    chart_w, chart_h = width - pad * 2, height - pad * 2
    coords = [
        (pad + (i / (n - 1)) * chart_w, pad + chart_h - ((v - lo) / span) * chart_h)
        for i, v in enumerate(values)
    ]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    return (
        f'<svg class="mini-sparkline" viewBox="0 0 {width} {height}" width="{width}" height="{height}">'
        f'<polyline points="{path}" fill="none" stroke="currentColor" stroke-width="1.75" '
        f'stroke-linecap="round" stroke-linejoin="round"/>'
        f"</svg>"
    )


@app.get("/")
def landing(request: Request):
    return templates.TemplateResponse("landing.html", {
        "request": request,
        "active_page": "landing",
        "narrow": True,
    })


_PLAYER_ROWS_CACHE = {}
_PLAYER_ROWS_CACHE_TTL_SECONDS = 30


def _player_rows(db, week, scoring, scoring_format):
    """Every player's headline numbers for a given week: the shared dataset
    behind both the Dashboard table and the Comparison picker, so the two
    pages can never show different numbers for the same player/week.
    Batch-fetches each table once for the whole week rather than once per
    player: looping ~370+ players with 3 queries each (an N+1 pattern) was
    measured taking ~800ms-1000ms per page load. Profiling after that fix
    showed the remaining ~400ms was mostly SQLAlchemy hydrating ~30,000
    OddsProp rows into ORM objects, not the query count itself, so this
    also caches the built rows briefly (_PLAYER_ROWS_CACHE_TTL_SECONDS):
    the underlying data only changes when /refresh runs, which is gated
    behind a secret token and happens at most a few times a day, not on
    every page view.

    `scoring_format` picks which DFS site feeds the DFS Projection: those
    numbers come pre-scored in each site's own format (Underdog half PPR,
    PrizePicks full PPR) with no raw stat line behind them to re-score, so
    rather than convert or mix them, each format uses the site that scores
    that way natively (see blend.DFS_SOURCE_FORMAT). Standard has no
    matching site, and a player the matching site hasn't posted also has
    no DFS number - in both cases Blended becomes the Sportsbook-derived
    number alone, unlike that side, which is built from real market
    probabilities per stat and can honor any scoring rule."""
    cache_key = (week, scoring_format)
    cached = _PLAYER_ROWS_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _PLAYER_ROWS_CACHE_TTL_SECONDS:
        return cached[1]

    projections_by_player = {}
    for row in db.query(DfsProjection).filter_by(week=week).all():
        projections_by_player.setdefault(row.player_id, []).append(row)

    props_by_player = {}
    for row in db.query(OddsProp).filter_by(week=week).all():
        props_by_player.setdefault(row.player_id, []).append(row)

    rows = []
    for player in db.query(Player).all():
        projections = projections_by_player.get(player.id, [])
        props = props_by_player.get(player.id, [])

        dfs_pts = dfs_projection_points(projections, scoring_format)
        betting_pts = betting_derived_points(props, scoring)
        blended = blend_expected_points(dfs_pts, betting_pts)

        if blended is None:
            continue  # no data at all for this player yet, skip rather than show an empty row

        boom_stat = MAIN_STAT_BY_POSITION.get(player.position)
        boom_prob = None
        boom_points_upside = None
        if boom_stat:
            boom_curve, boom_expected = _main_stat_curve(props, boom_stat)
            if boom_expected:
                # what the 30% margin is worth in fantasy points, using the
                # same per-unit rate the blended score itself is built from,
                # so the boom flag speaks the site's usual "points" language
                # instead of leaving the reader to convert yards themselves
                boom_rate = getattr(scoring, STAT_TO_RULE[boom_stat])
                boom_points_upside = round(boom_expected * BOOM_MARGIN * boom_rate, 1)
                boom_prob = _boom_probability(boom_curve, boom_expected)

        rows.append({
            "id": player.id,
            "name": player.name,
            "position": player.position,
            "team": player.team,
            "injury": player.injury_status,
            "dfs_pts": dfs_pts,
            "betting_pts": betting_pts,
            "blended": blended,
            "boom_stat": boom_stat,
            "boom_prob": boom_prob,
            "boom_points_upside": boom_points_upside,
            "complete_data": has_complete_data(player.position, props),
        })

    # "High ceiling" flag: top quartile of boom_prob within each position,
    # not a fixed cutoff, since what counts as unusual upside is relative to
    # that week's own market data, and a fixed number would drift in
    # meaning as the underlying odds/margin math gets refined later.
    # Skipped for a position entirely when too few players have a real
    # boom_prob to rank meaningfully (e.g. only one game has alternate
    # lines pulled so far).
    by_position = {}
    for r in rows:
        if r["boom_prob"] is not None:
            by_position.setdefault(r["position"], []).append(r["boom_prob"])
    boom_cutoff = {}
    for pos, vals in by_position.items():
        if len(vals) < 4:
            continue
        vals_sorted = sorted(vals)
        idx = min(len(vals_sorted) - 1, int(len(vals_sorted) * 0.75))
        boom_cutoff[pos] = vals_sorted[idx]

    for r in rows:
        cutoff = boom_cutoff.get(r["position"])
        r["boom_flag"] = r["boom_prob"] is not None and cutoff is not None and r["boom_prob"] >= cutoff
        r["boom_tooltip"] = None
        if r["boom_flag"]:
            r["boom_tooltip"] = _boom_tooltip_html(
                r["boom_prob"], r["boom_points_upside"], r["boom_stat"]
            )

    rows.sort(key=lambda r: r["blended"], reverse=True)
    _PLAYER_ROWS_CACHE[cache_key] = (time.time(), rows)
    return rows


@app.get("/dashboard")
def dashboard(request: Request, week: int = None, position: str = None, note: str = None, format: str = None, db: Session = Depends(get_db)):
    settings = get_settings()
    week, is_demo_week = _resolve_week(db, week)
    scoring_format = _resolve_scoring_format(format)
    scoring = SCORING_RULES[scoring_format]

    # Position filtering/search/sort all happen client-side (see dashboard.html)
    # for a snappy no-reload experience, so this always loads every position:
    # `position` is only used to seed which pill starts active.
    all_rows = _player_rows(db, week, scoring, scoring_format)

    # The Dashboard only shows players with a complete-enough picture (see
    # has_complete_data) - a receiver with just an anytime-TD line and no
    # yardage/receptions market, or a QB with no interception line, isn't
    # "a low-usage player," it's a market that hasn't posted everything yet,
    # and showing it as a normal row understates the real number with no
    # visible sign why. This filter is display-only: Compare and Ask both
    # read the unfiltered _player_rows() output directly, so a hidden
    # player is still fully findable there, real numbers and all.
    rows = [r for r in all_rows if r["complete_data"]]
    hidden_count = len(all_rows) - len(rows)

    # Tiny inline Blended-score trend sparkline per row (Phase 3B.4). One
    # bulk query for the whole week rather than one per player/row.
    snapshots_by_player = {}
    for snap in (
        db.query(PredictionSnapshot)
        .filter_by(week=week)
        .order_by(PredictionSnapshot.snapshot_date)
        .all()
    ):
        if snap.blended is not None:
            snapshots_by_player.setdefault(snap.player_id, []).append((snap.snapshot_date, snap.blended))
    for row in rows:
        row["trend_svg"] = _mini_sparkline_svg(snapshots_by_player.get(row["id"], []))

    summary = {
        "total": len(rows),
        "qb": sum(1 for r in rows if r["position"] == "QB"),
        "rb": sum(1 for r in rows if r["position"] == "RB"),
        "wr": sum(1 for r in rows if r["position"] == "WR"),
        "te": sum(1 for r in rows if r["position"] == "TE"),
    }

    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "rows": rows,
        "rows_json": _script_safe_json(rows),
        "initial_position_json": _script_safe_json(position.upper() if position else "All"),
        "scoring_format_json": _script_safe_json(scoring_format),
        "summary": summary,
        "hidden_count": hidden_count,
        "week": week,
        "position": position,
        "scoring_format": scoring_format,
        "scoring_format_label": SCORING_FORMAT_LABELS[scoring_format],
        "odds_configured": bool(settings.odds_api_key),
        "note": note,
        "active_page": "dashboard",
        "is_demo_week": is_demo_week,
        "total_weeks": REGULAR_SEASON_WEEKS,
    })


@app.get("/compare")
def compare(request: Request, week: int = None, a: str = None, b: str = None, format: str = None, db: Session = Depends(get_db)):
    week, is_demo_week = _resolve_week(db, week)
    scoring_format = _resolve_scoring_format(format)
    scoring = SCORING_RULES[scoring_format]
    rows = _player_rows(db, week, scoring, scoring_format)

    # ?a=&b= (player IDs) preselect the two pickers so a comparison can be
    # bookmarked/shared, same convention as the Dashboard/Player pages' ?week=.
    # Ignored (left null) if the ID isn't in this week's row set.
    row_ids = {str(r["id"]) for r in rows}
    initial_a = a if a in row_ids else None
    initial_b = b if b in row_ids else None

    return templates.TemplateResponse("compare.html", {
        "request": request,
        "rows_json": _script_safe_json(rows),
        "initial_a_json": _script_safe_json(initial_a),
        "initial_b_json": _script_safe_json(initial_b),
        "week": week,
        "is_demo_week": is_demo_week,
        "scoring_format": scoring_format,
        "scoring_format_json": _script_safe_json(scoring_format),
        "scoring_format_label": SCORING_FORMAT_LABELS[scoring_format],
        "active_page": "compare",
    })


@app.get("/about")
def about(request: Request, format: str = None, db: Session = Depends(get_db)):
    week, is_demo_week = _resolve_week(db, None)
    scoring_format = _resolve_scoring_format(format)
    scoring = SCORING_RULES[scoring_format]

    # A real, live worked example beats a made-up one: this week's #1
    # blended score, whoever that happens to be, so the walkthrough below
    # always points at genuine (not fabricated) numbers a reader can click
    # into and verify on that player's own page.
    rows = _player_rows(db, week, scoring, scoring_format)
    example = rows[0] if rows else None

    return templates.TemplateResponse("about.html", {
        "request": request,
        "week": week,
        "is_demo_week": is_demo_week,
        "example": example,
        "scoring": scoring,
        "scoring_format": scoring_format,
        "scoring_format_label": SCORING_FORMAT_LABELS[scoring_format],
        "active_page": "about",
        "narrow": True,
    })


@app.get("/ask")
def ask_page(request: Request, format: str = None, db: Session = Depends(get_db)):
    week, is_demo_week = _resolve_week(db, None)
    scoring_format = _resolve_scoring_format(format)
    return templates.TemplateResponse("ask.html", {
        "request": request,
        "week": week,
        "is_demo_week": is_demo_week,
        "scoring_format": scoring_format,
        "scoring_format_label": SCORING_FORMAT_LABELS[scoring_format],
        "chat_configured": bool(os.getenv("ANTHROPIC_API_KEY")),
        "active_page": "ask",
        "narrow": True,
    })


@app.post("/api/ask")
async def api_ask(request: Request, format: str = None, db: Session = Depends(get_db)):
    """Answer one natural-language question about this week's players.

    Unlike every other route on this site, this one spends money per request, so
    it carries its own limits on top of the global rate limiter: a much tighter
    per-IP quota and a hard daily token budget that takes the feature offline
    rather than running up a bill.
    """
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="The assistant is not configured.")

    if not _ask_rate_ok(_client_ip(request)):
        raise HTTPException(
            status_code=429,
            detail=f"You can ask {ASK_MAX_PER_HOUR} questions per hour. Try again later.",
        )
    if _ask_budget_spent() >= ASK_DAILY_TOKEN_BUDGET:
        raise HTTPException(
            status_code=503,
            detail="The assistant has hit today's usage limit. Try again tomorrow.",
        )

    body = await request.json()
    question = (body or {}).get("question", "")
    if not isinstance(question, str) or not question.strip():
        raise HTTPException(status_code=400, detail="Ask a question first.")

    week, _ = _resolve_week(db, None)
    scoring_format = _resolve_scoring_format(format)
    rows = _player_rows(db, week, SCORING_RULES[scoring_format], scoring_format)
    # Every active skill-position player, not just ones with data this week —
    # a benched or bye-week player still needs to be recognized by name so we
    # can honestly say "no data" instead of the assistant not knowing who
    # they are at all.
    all_players = [{"id": p.id, "name": p.name} for p in db.query(Player).all()]

    try:
        answer = chat.answer_question(
            question=question,
            rows=rows,
            all_players=all_players,
            week=week,
            scoring_format_label=SCORING_FORMAT_LABELS[scoring_format],
            on_usage=_ask_record_usage,
        )
    except chat.ChatNotConfigured:
        raise HTTPException(status_code=503, detail="The assistant is not configured.")
    except chat.ChatAuthFailed:
        # Say which half is wrong. The key itself is never echoed.
        logging.error("Anthropic rejected the configured API key")
        raise HTTPException(
            status_code=503,
            detail="The assistant's API key was rejected. Check ANTHROPIC_API_KEY.",
        )
    except Exception:
        # Never surface the raw exception: like the Odds API path, the message
        # can carry the API key inside a request URL.
        logging.exception("Assistant question failed")
        raise HTTPException(status_code=502, detail="The assistant is unavailable right now.")

    return JSONResponse({"answer": answer})


@app.get("/player/{player_id}")
def player_detail(request: Request, player_id: str, week: int = None, format: str = None, db: Session = Depends(get_db)):
    """Shows exactly what fed into a player's blended score: each DFS site's
    number separately, and every sportsbook's line for every market,
    not just the single averaged numbers shown on the dashboard."""
    week, is_demo_week = _resolve_week(db, week)

    player = db.query(Player).get(player_id)
    if not player:
        raise HTTPException(status_code=404, detail="Player not found")

    scoring_format = _resolve_scoring_format(format)
    scoring = SCORING_RULES[scoring_format]

    dfs_rows = db.query(DfsProjection).filter_by(player_id=player.id, week=week).all()
    props = (
        db.query(OddsProp)
        .filter_by(player_id=player.id, week=week)
        .order_by(OddsProp.market, OddsProp.bookmaker)
        .all()
    )
    # one query for every threshold's snapshot history (3B.10), grouped so
    # the per-threshold loop below can just look up its own trend by key
    history_by_stat_threshold = {}
    snapshots = (
        db.query(ThresholdSnapshot)
        .filter_by(player_id=player.id, week=week)
        .order_by(ThresholdSnapshot.snapshot_date)
        .all()
    )
    for snap in snapshots:
        history_by_stat_threshold.setdefault((snap.stat, snap.threshold), []).append(
            (snap.snapshot_date, snap.probability)
        )

    props_by_stat = {}
    for prop in props:
        stat = MARKET_TO_STAT.get(prop.market)
        if stat is None:
            continue
        props_by_stat.setdefault(stat, []).append(prop)

    # Interception props are one of the later/thinner sportsbook markets to
    # get posted (same pattern seen elsewhere this early in a week), so a
    # QB missing one doesn't mean "no risk" - betting_derived_points() just
    # sums whichever stats have data and silently skips ones that don't,
    # which would otherwise make this number look better than it really is
    # with no visible sign why. Only QBs throw interceptions, so this only
    # applies there.
    missing_interceptions = player.position == "QB" and "interceptions" not in props_by_stat

    # Boom potential (Phase 3C): computed inline in this same loop, reusing
    # the curve/expected_count already built for the player's main stat
    # rather than pooling the props a second time.
    main_stat = MAIN_STAT_BY_POSITION.get(player.position)
    boom = None

    stats = []
    for stat, stat_props in props_by_stat.items():
        rate = getattr(scoring, STAT_TO_RULE[stat])
        curve = _pooled_survival_curve(stat_props)
        books = None
        thresholds = None

        if curve and (stat in NO_FALLBACK_STATS or len(curve) >= MIN_THRESHOLDS_FOR_CURVE):
            method = "discrete" if stat in DISCRETE_COUNT_STATS else "trapezoidal"
            # decide richness from real market data only, THEN anchor:
            # matches betting_derived_points() exactly, so what's displayed
            # is always what was actually used to compute the score
            curve = _apply_stat_anchors(curve, stat)
            expected_count = (
                _discrete_tail_sum(curve) if stat in DISCRETE_COUNT_STATS
                else _trapezoidal_expectation(curve)
            )
            if stat == main_stat:
                boom = {
                    "stat": stat,
                    "label": STAT_LABELS.get(stat, stat),
                    "unit": STAT_UNITS.get(stat, ""),
                    "expected": round(expected_count, 1),
                    "target": round(expected_count * (1 + BOOM_MARGIN), 1),
                    "margin_pct": round(BOOM_MARGIN * 100),
                    "points_upside": round(expected_count * BOOM_MARGIN * rate, 1),
                    "probability": _boom_probability(curve, expected_count),
                }
            # for display: each threshold, its pooled probability, and which
            # books quoted it (0 + "assumed" for the receptions first-catch
            # anchor, which isn't from any real book)
            books_by_threshold = {}
            for prop in stat_props:
                if prop.line is None or (prop.odds is None and prop.implied_probability is None):
                    continue
                books_by_threshold.setdefault(prop.line, []).append({
                    "bookmaker": prop.bookmaker or "unknown",
                    "odds": prop.odds,
                    "under_odds": prop.under_odds,
                    # Only set for a source that prices probability directly
                    # rather than through American odds (Kalshi) — lets the
                    # per-book hover show its real price instead of "—".
                    "implied_probability": prop.implied_probability if prop.odds is None else None,
                })
            for book_list in books_by_threshold.values():
                book_list.sort(key=lambda b: b["bookmaker"])

            # long lists (every alternate yardage line) get thinned to every
            # ~5 units apart for display; discrete low-count stats (receptions,
            # TDs) keep every threshold since each unit matters there
            display_items = sorted(curve.items())
            if method != "discrete":
                display_items = _thin_thresholds(display_items)
            # the receptions "first catch" threshold is a deliberate
            # assumption (RECEPTIONS_FIRST_CATCH_ANCHOR), not a real market
            # quote, expected_count above already used it, so the math is
            # unaffected by leaving it out of what's actually displayed
            if stat == "receptions":
                display_items = [
                    (t, p) for t, p in display_items
                    if not (t == 0.5 and t not in books_by_threshold)
                ]

            thresholds = []
            for t, p in display_items:
                history = history_by_stat_threshold.get((stat, t), [])
                # every threshold's percentage is hoverable: either the real
                # date-by-date table once there's history, or a plain-language
                # explanation of when that history will start existing
                svg = _sparkline_svg(history)
                if svg:
                    trend_tooltip = f'<div class="tooltip-title">Chance of Going Over: Trend</div>{svg}'
                else:
                    # Not enough history yet: show the same chart frame, grayed
                    # out, with the explanation overlaid on top rather than as
                    # bare text, so the "coming soon" state previews the shape
                    # of the real thing.
                    placeholder_svg = _placeholder_sparkline_svg(p)
                    trend_tooltip = (
                        '<div class="tooltip-title">Chance of Going Over: Trend</div>'
                        f'<div class="sparkline-pending">{placeholder_svg}'
                        '<div class="sparkline-pending-message">Trend data starts updating about a week '
                        "before kickoff, once lines are posted for this week's games. Check back closer "
                        "to game time.</div></div>"
                    )
                thresholds.append({
                    "threshold": t,
                    "probability": round(p, 4),
                    "book_count": len(books_by_threshold.get(t, [])),
                    "books": books_by_threshold.get(t, []),
                    "assumed": stat == "receptions" and t == 0.5 and t not in books_by_threshold,
                    "trend_tooltip": trend_tooltip,
                })
        elif stat in NO_FALLBACK_STATS:
            # Older rows (pre-2026-07-28) never recorded a "line" for
            # rush_rec_tds, so there's no threshold curve to build, fall
            # back to directly averaging the raw implied_probability values,
            # same as betting_derived_points()'s legacy path.
            method = "legacy_probability"
            probs = [p.implied_probability for p in stat_props if p.implied_probability is not None]
            if not probs:
                continue
            expected_count = sum(probs) / len(probs)
        else:
            method = "fallback"
            cv = LINE_MARKET_CV.get(stat, 0.5)
            books = sorted([p for p in stat_props if p.line is not None], key=lambda p: p.bookmaker or "")
            if not books:
                continue
            for book in books:
                book.effective_line = round(_effective_line(book, cv), 2)
            expected_count = sum(book.effective_line for book in books) / len(books)

        method_label, method_tooltip = METHOD_INFO[method]
        stats.append({
            "key": stat,
            "label": STAT_LABELS.get(stat, stat),
            "method": method,
            "method_label": method_label,
            "method_tooltip": method_tooltip,
            "unit": STAT_UNITS.get(stat, ""),
            "thresholds": thresholds,
            "books": books,
            "average": round(expected_count, 2),
            "rate": rate,
            "points": round(expected_count * rate, 2),
        })
    stats.sort(key=lambda m: MARKET_ORDER.index(m["key"]) if m["key"] in MARKET_ORDER else len(MARKET_ORDER))
    markets = stats

    # A real, computed boom probability isn't the same as "has boom
    # potential" — the dashboard's 🚀 badge only lights up for the top
    # quartile of the player's position that week (see _player_rows), and
    # this page should never disagree with that by calling out a number
    # that didn't actually clear the bar. Reuses _player_rows() (cached,
    # so this costs nothing extra) as the single source of truth for
    # whether THIS player cleared it, rather than re-deriving the cutoff
    # here. Only suppresses the real-number case — "not enough data to
    # estimate at all" (probability is None) is a different, legitimate
    # message and stays as-is.
    if boom and boom.get("probability") is not None:
        rows = _player_rows(db, week, scoring, scoring_format)
        row = next((r for r in rows if r["id"] == player.id), None)
        if not (row and row["boom_flag"]):
            boom = None

    dfs_pts = dfs_projection_points(dfs_rows, scoring_format)
    betting_pts = betting_derived_points(props, scoring)
    blended = blend_expected_points(dfs_pts, betting_pts)

    # The one DFS site that feeds this format's DFS Projection (None for
    # Standard, which no site scores). The table below still lists every
    # site's raw number, tagged with how it scores, so it's visible which
    # one is used and why the other isn't mixed in.
    dfs_used_source = DFS_SOURCE_BY_FORMAT.get(scoring_format)
    dfs_source_formats = {
        source: SCORING_FORMAT_LABELS[fmt] for source, fmt in DFS_SOURCE_FORMAT.items()
    }

    # feeds the summary-box hover breakdowns: what the DFS Projection /
    # Sportsbook Projection / Blended numbers are actually built from, in
    # the same order and using the same rounded numbers already shown in
    # each section
    dfs_breakdown = [
        {"label": DFS_SOURCE_LABELS.get(row.source, row.source), "points": row.projected_points}
        for row in dfs_rows
        if row.source == dfs_used_source
    ]
    betting_breakdown = [{"label": m["label"], "points": m["points"]} for m in markets]
    blended_breakdown = None
    if dfs_pts is not None and betting_pts is not None:
        blended_breakdown = [
            {"label": "DFS Projection", "points": dfs_pts},
            {"label": "Sportsbook Projection", "points": betting_pts},
        ]

    # Headline-score trend chart (Phase 3B): DFS/Sportsbook/Blended over the
    # days leading up to kickoff, toggleable in the template. Falls back to
    # a placeholder mockup (anchored to today's real number) for whichever
    # metric doesn't have 2+ real days of PredictionSnapshot history yet.
    # Metrics with no current value at all (e.g. no DFS projections this
    # week) are left out of the toggle entirely rather than showing an
    # empty chart for a number that doesn't exist.
    prediction_snapshots = (
        db.query(PredictionSnapshot)
        .filter_by(player_id=player.id, week=week)
        .order_by(PredictionSnapshot.snapshot_date)
        .all()
    )
    headline_trend = {}
    for key, label, current_value in (
        ("blended", "Blended", blended),
        ("dfs_pts", "DFS Projection", dfs_pts),
        ("betting_pts", "Sportsbook Projection", betting_pts),
    ):
        if current_value is None:
            continue
        history = [
            (snap.snapshot_date, getattr(snap, key))
            for snap in prediction_snapshots
            if getattr(snap, key) is not None
        ]
        svg = _prediction_trend_svg(history)
        headline_trend[key] = {
            "label": label,
            "svg": svg or _placeholder_prediction_trend_svg(current_value),
            "is_placeholder": not svg,
        }

    # Past-weeks accuracy history (feeds the "Past weeks" tab): the Blended
    # projection vs. what actually happened, for every week that's really
    # concluded - independent of whichever week happens to be selected via
    # ?week=, unlike the old single-week version this replaced. Each week
    # uses its OWN last snapshot captured before that week's kickoff, not
    # today's live numbers, priced with the same ScoringRules so it's
    # apples-to-apples with DFS/Sportsbook/Blended. Bounded to weeks
    # strictly before the real live NFL week (fetch_current_week()), not
    # "not the requested week" - a real completed week can never be at or
    # after the live week, which also means the fixed Week 15 2025 demo
    # dataset can never leak in here once the real season reaches week 15:
    # it predates PredictionSnapshot's existence and so was never given
    # snapshot rows of its own, and even if it had been, week 15 simply
    # isn't < the live week yet. A week missing either a snapshot or a
    # real "played" stat line (game hasn't happened, bye week, or an older
    # week from before this feature existed) is just left out rather than
    # shown with a fabricated "0.0 actual".
    weekly_accuracy_history = []
    try:
        live_week = fetch_current_week()
    except Exception:
        live_week = None
    if live_week is not None:
        past_snapshots = (
            db.query(PredictionSnapshot)
            .filter(PredictionSnapshot.player_id == player.id, PredictionSnapshot.week < live_week)
            .order_by(PredictionSnapshot.week, PredictionSnapshot.snapshot_date)
            .all()
        )
        last_snapshot_by_week = {}
        for snap in past_snapshots:
            last_snapshot_by_week[snap.week] = snap  # ascending date order, so last write wins

        for wk in sorted(last_snapshot_by_week):
            snap = last_snapshot_by_week[wk]
            if snap.blended is None:
                continue
            try:
                week_stats = fetch_week_stats(current_season(), wk)
            except Exception:
                logging.exception("Fetching actual stats failed for week %s", wk)
                continue
            player_stats = week_stats.get(player.id)
            if not player_stats or not played(player_stats):
                continue
            actual_pts = round(actual_points(player_stats, scoring), 1)
            weekly_accuracy_history.append({
                "week": wk,
                "projected_date": snap.snapshot_date,
                "dfs_pts": snap.dfs_pts,
                "betting_pts": snap.betting_pts,
                "blended": snap.blended,
                "actual_pts": actual_pts,
                "diff": round(actual_pts - snap.blended, 1),
            })

    weekly_accuracy_svg = None
    if len(weekly_accuracy_history) >= 2:
        weekly_accuracy_svg = _weekly_accuracy_svg([
            (f"Wk {h['week']}", h["blended"], h["actual_pts"]) for h in weekly_accuracy_history
        ])

    return templates.TemplateResponse("player_detail.html", {
        "request": request,
        "player": player,
        "week": week,
        "dfs_rows": dfs_rows,
        "dfs_source_labels": DFS_SOURCE_LABELS,
        "dfs_used_source": dfs_used_source,
        "dfs_source_formats": dfs_source_formats,
        "dfs_pts": dfs_pts,
        "dfs_breakdown": dfs_breakdown,
        "markets": markets,
        "betting_pts": betting_pts,
        "betting_breakdown": betting_breakdown,
        "blended_breakdown": blended_breakdown,
        "blended": blended,
        "headline_trend": headline_trend,
        "headline_trend_json": _script_safe_json(headline_trend),
        "weekly_accuracy_history": weekly_accuracy_history,
        "weekly_accuracy_svg": weekly_accuracy_svg,
        "boom": boom,
        "boom_tag_tooltip": (
            _boom_tooltip_html(boom["probability"], boom["points_upside"], boom["stat"])
            if boom and boom.get("probability") is not None else None
        ),
        "injury_code": INJURY_CODES.get(player.injury_status, player.injury_status),
        "is_demo_week": is_demo_week,
        "missing_interceptions": missing_interceptions,
        "scoring_format": scoring_format,
        "scoring_format_label": SCORING_FORMAT_LABELS[scoring_format],
    })


def capture_threshold_snapshots(db: Session, week: int) -> int:
    """Writes one ThresholdSnapshot row per (player, stat, threshold) that
    has real curve data for `week`, so the Player detail page can eventually
    chart how each threshold's "Chance of Going Over" moved across pulls.
    A same-day refresh updates today's row rather than piling up duplicates,
    one reading per day, matching the plan's daily-snapshot cadence.
    Skips stats without enough threshold data for a curve (the same gate
    betting_derived_points() uses) since there's no per-threshold
    probability to snapshot in that case. Returns rows written/updated."""
    today = date.today()
    now = datetime.now(timezone.utc)

    player_ids = [pid for (pid,) in db.query(OddsProp.player_id).filter_by(week=week).distinct()]
    written = 0

    for player_id in player_ids:
        props = db.query(OddsProp).filter_by(player_id=player_id, week=week).all()
        props_by_stat = {}
        for prop in props:
            stat = MARKET_TO_STAT.get(prop.market)
            if stat is None:
                continue
            props_by_stat.setdefault(stat, []).append(prop)

        for stat, stat_props in props_by_stat.items():
            curve = _pooled_survival_curve(stat_props)
            if not curve or (stat not in NO_FALLBACK_STATS and len(curve) < MIN_THRESHOLDS_FOR_CURVE):
                continue
            curve = _apply_stat_anchors(curve, stat)

            for threshold, probability in curve.items():
                existing = (
                    db.query(ThresholdSnapshot)
                    .filter_by(player_id=player_id, week=week, stat=stat, threshold=threshold, snapshot_date=today)
                    .first()
                )
                if existing:
                    existing.probability = probability
                    existing.updated_at = now
                else:
                    db.add(ThresholdSnapshot(
                        player_id=player_id,
                        week=week,
                        stat=stat,
                        threshold=threshold,
                        probability=probability,
                        snapshot_date=today,
                        updated_at=now,
                    ))
                written += 1

    db.commit()
    return written


def capture_prediction_snapshots(db: Session, week: int) -> int:
    """Writes one PredictionSnapshot row per player with any data for
    `week`, recording that day's DFS Projection, Sportsbook Projection, and
    Blended score so the Dashboard and Player detail pages can chart how
    the headline numbers moved leading up to kickoff. A same-day refresh
    updates today's row rather than piling up duplicates, same pattern as
    capture_threshold_snapshots(). Returns rows written/updated."""
    settings = get_settings()
    snapshot_format = settings.scoring_format if settings.scoring_format in SCORING_RULES else "half_ppr"
    scoring = SCORING_RULES[snapshot_format]
    today = date.today()
    now = datetime.now(timezone.utc)

    written = 0
    for player in db.query(Player).all():
        projections = db.query(DfsProjection).filter_by(player_id=player.id, week=week).all()
        props = db.query(OddsProp).filter_by(player_id=player.id, week=week).all()

        dfs_pts = dfs_projection_points(projections, snapshot_format)
        betting_pts = betting_derived_points(props, scoring)
        blended = blend_expected_points(dfs_pts, betting_pts)

        if blended is None:
            continue  # nothing to snapshot yet for this player/week

        existing = (
            db.query(PredictionSnapshot)
            .filter_by(player_id=player.id, week=week, snapshot_date=today)
            .first()
        )
        if existing:
            existing.dfs_pts = dfs_pts
            existing.betting_pts = betting_pts
            existing.blended = blended
            existing.updated_at = now
        else:
            db.add(PredictionSnapshot(
                player_id=player.id,
                week=week,
                dfs_pts=dfs_pts,
                betting_pts=betting_pts,
                blended=blended,
                snapshot_date=today,
                updated_at=now,
            ))
        written += 1

    db.commit()
    return written


# TEMPORARY (2026-12-07): one-time backup + removal of the Week 15 2025 demo
# rows before real 2026 Week 15 data arrives. Remove these two routes after use.
_DEMO_MODELS = (OddsProp, DfsProjection, ThresholdSnapshot, PredictionSnapshot)
_DEMO_WEEK = 15
_DEMO_CUTOFF = datetime(2026, 9, 1)  # everything demo was loaded before the season


def _demo_query(db, model):
    return db.query(model).filter(model.week == _DEMO_WEEK, model.updated_at < _DEMO_CUTOFF)


def _require_refresh_token(token):
    secret = get_settings().refresh_secret
    if not secret or not secrets.compare_digest(token or "", secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")


@app.get("/admin/demo-data")
def export_demo_data(db: Session = Depends(get_db), x_refresh_token: str = Header(None)):
    _require_refresh_token(x_refresh_token)
    out = {}
    for model in _DEMO_MODELS:
        columns = [c.name for c in model.__table__.columns]
        out[model.__tablename__] = {
            "all_week_15_rows": db.query(model).filter(model.week == _DEMO_WEEK).count(),
            "rows": [
                {c: (str(getattr(r, c)) if isinstance(getattr(r, c), (date, datetime)) else getattr(r, c)) for c in columns}
                for r in _demo_query(db, model).all()
            ],
        }
    return out


@app.post("/admin/purge-demo-data")
def purge_demo_data(expected: int, db: Session = Depends(get_db), x_refresh_token: str = Header(None)):
    """Deletes only if the matching row count equals what was just backed up."""
    _require_refresh_token(x_refresh_token)
    found = sum(_demo_query(db, m).count() for m in _DEMO_MODELS)
    if found != expected:
        raise HTTPException(status_code=409, detail=f"found {found} demo rows, expected {expected}")
    deleted = {m.__tablename__: _demo_query(db, m).delete(synchronize_session=False) for m in _DEMO_MODELS}
    db.commit()
    _PLAYER_ROWS_CACHE.clear()
    return deleted


@app.get("/debug/snapshots")
def debug_snapshots(week: int, db: Session = Depends(get_db), x_refresh_token: str = Header(None)):
    """One-off diagnostic, not linked anywhere in the UI: each player's LAST
    PredictionSnapshot for a week (the last reading captured before that
    week's games, same one the Past weeks graph uses), for backtesting
    outside sources against what we actually projected. Token-gated."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")
    last = {}
    for snap in db.query(PredictionSnapshot).filter_by(week=week).order_by(PredictionSnapshot.snapshot_date).all():
        last[snap.player_id] = snap
    return {"week": week, "rows": [
        {"player_id": pid, "date": str(s.snapshot_date), "dfs_pts": s.dfs_pts, "betting_pts": s.betting_pts, "blended": s.blended}
        for pid, s in last.items()
    ]}


@app.get("/debug/dfs-sources")
def debug_dfs_sources(week: int, db: Session = Depends(get_db), x_refresh_token: str = Header(None)):
    """One-off diagnostic, not linked anywhere in the UI: per player, each DFS
    site's fantasy-points projection next to the market-implied expected
    receptions and interceptions, to test whether the sites' differing
    scoring rules (PrizePicks full PPR, Underdog half PPR) show up in the
    numbers. Gated behind the refresh secret like the other /debug routes."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")

    dfs_by_player = {}
    for row in db.query(DfsProjection).filter_by(week=week).all():
        dfs_by_player.setdefault(row.player_id, {})[row.source] = row.projected_points

    props_by_player = {}
    for prop in db.query(OddsProp).filter_by(week=week).all():
        props_by_player.setdefault(prop.player_id, []).append(prop)

    names = {p.id: (p.name, p.position) for p in db.query(Player).filter(Player.id.in_(list(dfs_by_player))).all()}
    rows = []
    for pid, sources in dfs_by_player.items():
        expected = {}
        for stat in ("receptions", "interceptions"):
            stat_props = [p for p in props_by_player.get(pid, []) if MARKET_TO_STAT.get(p.market) == stat]
            curve = _pooled_survival_curve(stat_props)
            if curve and len(curve) >= MIN_THRESHOLDS_FOR_CURVE:
                curve = _apply_stat_anchors(curve, stat)
                expected[stat] = round(_discrete_tail_sum(curve), 2)
        name, position = names.get(pid, (pid, None))
        rows.append({"player": name, "position": position, "sources": sources, **{f"exp_{k}": v for k, v in expected.items()}})
    return {"week": week, "players": len(rows), "rows": rows}


@app.get("/debug/raw-props")
def debug_raw_props(
    week: int, player_id: str, market: str,
    db: Session = Depends(get_db), x_refresh_token: str = Header(None),
):
    """One-off diagnostic, not linked anywhere in the UI: dumps the raw
    OddsProp rows behind one player/market/week so a pooled number reported
    elsewhere (e.g. /debug/kalshi-vs-sportsbook) can be checked against the
    real per-book prices it was built from."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")

    props = (
        db.query(OddsProp)
        .filter_by(week=week, player_id=player_id, market=market)
        .order_by(OddsProp.line, OddsProp.bookmaker)
        .all()
    )
    return [
        {
            "bookmaker": p.bookmaker,
            "line": p.line,
            "odds": p.odds,
            "under_odds": p.under_odds,
            "implied_probability": p.implied_probability,
            "raw_over_probability": round(american_odds_to_implied_probability(p.odds), 4) if p.odds is not None else None,
        }
        for p in props
    ]


def _raw_survival_curve(props):
    """Like blend.py's _pooled_survival_curve, but deliberately skips
    de-vigging: averages each book's RAW (vig-included) implied
    probability at each threshold instead of stripping the bookmaker's
    margin out first. This is the price a bettor actually pays to make
    that bet, not the de-vigged "fair value" estimate the site's own
    projections are built from - kept separate from blend.py on purpose
    so this diagnostic-only view never leaks into the real scoring math."""
    by_threshold = {}
    for prop in props:
        if prop.line is None:
            continue
        if prop.odds is not None:
            p = american_odds_to_implied_probability(prop.odds)
        elif prop.implied_probability is not None:
            p = prop.implied_probability
        else:
            continue
        by_threshold.setdefault(prop.line, []).append(p)
    return {threshold: sum(ps) / len(ps) for threshold, ps in by_threshold.items()}


@app.get("/debug/kalshi-vs-sportsbook")
def debug_kalshi_vs_sportsbook(
    week: int, devig: bool = False, db: Session = Depends(get_db), x_refresh_token: str = Header(None),
):
    """One-off diagnostic, not linked anywhere in the UI: for a given week,
    finds where Kalshi's price disagrees most with the sportsbooks at the
    same threshold. Defaults to RAW prices on both sides - what a bettor
    would actually pay/receive at each venue, no vig removed - since
    that's the real, tradeable comparison; pass ?devig=true to instead use
    the de-vigged "fair value" pooling the site's own projections use
    (_pooled_survival_curve), which is not what a bettor experiences at
    either venue. Gated behind the same refresh secret as /refresh: it's a
    free read, not a paid one, but it walks every OddsProp row for a week
    and has no reason to be public."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")

    curve_fn = _pooled_survival_curve if devig else _raw_survival_curve

    props_by_group = {}
    for prop in db.query(OddsProp).filter_by(week=week).all():
        props_by_group.setdefault((prop.player_id, prop.market), []).append(prop)

    rows = []
    for (player_id, market), props in props_by_group.items():
        kalshi_props = [p for p in props if p.bookmaker == "kalshi"]
        book_props = [p for p in props if p.bookmaker != "kalshi"]
        if not kalshi_props or not book_props:
            continue
        # Kalshi's own price is already a real, tradeable mid-market number
        # (bid/ask spread netted out at ingestion - see kalshi.py), so it's
        # never de-vigged further either way; only the sportsbook side
        # switches between raw and de-vigged.
        kalshi_curve = _raw_survival_curve(kalshi_props)
        book_curve = curve_fn(book_props)
        for line, k_prob in kalshi_curve.items():
            b_prob = book_curve.get(line)
            if b_prob is None:
                continue
            rows.append({
                "player_id": player_id,
                "market": market,
                "stat": MARKET_TO_STAT.get(market, market),
                "line": line,
                "kalshi_probability": round(k_prob, 4),
                "sportsbook_probability": round(b_prob, 4),
                "sportsbook_pricing": "devigged" if devig else "raw",
                "disparity": round(abs(k_prob - b_prob), 4),
                "sportsbook_count": len({p.bookmaker for p in book_props if p.line == line}),
            })

    rows.sort(key=lambda r: r["disparity"], reverse=True)
    # Returns everything, not just a top slice: the raw disparity ranking
    # skews toward long-tail thresholds (a 10-point gap on a ~20% line
    # reads bigger than the same 10 points on a ~55% line), so the caller
    # may want to re-slice by probability range rather than trust this
    # ordering alone. 204 rows for a typical week is small enough to just
    # return in full.
    top = rows
    player_names = {
        p.id: p.name for p in db.query(Player).filter(Player.id.in_([r["player_id"] for r in top])).all()
    }
    for r in top:
        r["player_name"] = player_names.get(r["player_id"], r["player_id"])

    return {"week": week, "lines_compared": len(rows), "top": top}


def _kalshi_fee(contracts: float, price: float) -> float:
    """Kalshi's real per-trade taker fee: round up to the cent of
    7% x contracts x price x (1-price), charged on both the buy and the
    sell. Verified 2026-09-15 against a real fill (50 contracts @ 18c
    cost exactly $0.52 in fees on top of the $9.00 principal) and against
    Kalshi's own published fee schedule."""
    if price <= 0 or price >= 1:
        return 0.0
    return math.ceil(0.07 * contracts * price * (1 - price) * 100) / 100


@app.get("/debug/kalshi-opportunities")
def debug_kalshi_opportunities(
    week: int, stake: float = 30.0, candidates: int = 15, min_sportsbook_count: int = 4,
    db: Session = Depends(get_db), x_refresh_token: str = Header(None),
):
    """One-off diagnostic, not linked anywhere in the UI: finds the Kalshi
    lines with the biggest gap to the raw sportsbook consensus, checks
    each candidate's REAL live ask price (not the stored bid/ask midpoint
    - see fetch_live_quotes), and computes the actual net profit on a
    $`stake` position after Kalshi's real per-trade fee on both the buy
    and an assumed sell at the sportsbook's price. Repeatable version of
    the manual analysis worked through in chat on 2026-09-15. Requires at
    least `min_sportsbook_count` books on the same threshold before a line
    is even a candidate (default 4): once a full alternate-line ladder is
    posted mid-week, the raw-disparity ranking gets swamped by obscure,
    barely-traded thresholds (e.g. a backup RB's "9.5+ rush yards" priced
    off a single book) that read as huge gaps but aren't a real signal -
    caught 2026-09-17 when a run came back with zero results because the
    entire top-15 candidate slate was exactly that kind of noise. Only
    live-checks the top `candidates` rows by disparity after that filter
    (default 15) to keep the live-lookup pass small - one call-set per
    distinct market series touched, not per candidate. A candidate whose
    price has already caught up to (or passed) the sportsbook target, or
    whose contract is no longer open, is silently dropped rather than
    shown with a fake or negative "opportunity". Gated behind the same
    refresh secret as /refresh."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")

    props_by_group = {}
    for prop in db.query(OddsProp).filter_by(week=week).all():
        props_by_group.setdefault((prop.player_id, prop.market), []).append(prop)

    disparities = []
    for (player_id, market), props in props_by_group.items():
        kalshi_props = [p for p in props if p.bookmaker == "kalshi"]
        book_props = [p for p in props if p.bookmaker != "kalshi"]
        if not kalshi_props or not book_props:
            continue
        kalshi_curve = _raw_survival_curve(kalshi_props)
        book_curve = _raw_survival_curve(book_props)
        for line, k_prob in kalshi_curve.items():
            b_prob = book_curve.get(line)
            if b_prob is None:
                continue
            sportsbook_count = len({p.bookmaker for p in book_props if p.line == line})
            if sportsbook_count < min_sportsbook_count:
                continue
            disparities.append({
                "player_id": player_id,
                "market": market,
                "line": line,
                "sportsbook_probability": b_prob,
                "sportsbook_count": sportsbook_count,
                "disparity": abs(k_prob - b_prob),
            })
    disparities.sort(key=lambda r: r["disparity"], reverse=True)
    top_candidates = disparities[:candidates]

    quotes_by_market = {
        market: fetch_live_quotes(db, market) for market in {c["market"] for c in top_candidates}
    }

    opportunities = []
    for c in top_candidates:
        quote = quotes_by_market.get(c["market"], {}).get((c["player_id"], c["line"]))
        if quote is None:
            continue  # contract no longer open (or unavailable) right now
        ask = quote["ask"]
        if ask <= 0 or ask >= 1:
            continue
        sell_price = round(c["sportsbook_probability"] * 100) / 100  # nearest tradeable cent
        if sell_price <= ask:
            continue  # live price already caught up to the target - no edge left to show

        contracts = stake / ask
        buy_fee = _kalshi_fee(contracts, ask)
        sell_fee = _kalshi_fee(contracts, sell_price)
        total_cost = stake + buy_fee
        proceeds = contracts * sell_price - sell_fee
        profit = proceeds - total_cost

        player = db.query(Player).get(c["player_id"])
        opportunities.append({
            "player_name": player.name if player else c["player_id"],
            "stat": MARKET_TO_STAT.get(c["market"], c["market"]),
            "line": c["line"],
            "kalshi_bid": quote["bid"],
            "kalshi_ask": ask,
            "sportsbook_target": round(c["sportsbook_probability"], 4),
            "sportsbook_count": c["sportsbook_count"],
            "stake": stake,
            "contracts": round(contracts, 1),
            "total_cost_with_fee": round(total_cost, 2),
            "sell_at": sell_price,
            "net_proceeds_after_fee": round(proceeds, 2),
            "profit": round(profit, 2),
            "return_pct": round((profit / total_cost) * 100, 1),
        })

    opportunities.sort(key=lambda r: r["profit"], reverse=True)
    return {
        "week": week,
        "stake": stake,
        "min_sportsbook_count": min_sportsbook_count,
        "candidates_checked": len(top_candidates),
        "opportunities": opportunities,
    }


def _run_refresh(db: Session, skip_odds: bool = False) -> list[str]:
    """The actual refresh work, shared by the manual POST /refresh route
    and the scheduled daily job (_start_scheduler) - one implementation,
    two callers, so the automated run can never silently drift from what
    a manual refresh does. Returns human-readable notes describing what
    happened; never raises (each source's own failure is caught and
    logged so one bad source can't sink the rest of the refresh)."""
    settings = get_settings()
    sync_players(db)
    week = fetch_current_week()

    notes = []
    if skip_odds:
        notes.append("Odds: skipped (?skip_odds=true)")
    if settings.odds_api_key and not skip_odds:
        try:
            result = sync_odds(db)
            notes.append(
                f"Odds: checked {result['events_checked']} near-term game(s), "
                f"stored {result['props_stored']} sportsbook prop(s), "
                f"{result['dfs_stored']} DFS projection(s)"
            )
            if result["unmatched"]:
                notes.append(f"{len(result['unmatched'])} player name(s) didn't match our roster")

            _PLAYER_ROWS_CACHE.clear()  # so the new data shows immediately, not after the cache TTL
        except Exception:
            # Never surface the raw exception text on the public dashboard
            # or in the redirect URL: httpx includes the request URL in its
            # error messages, and the Odds API key travels as a query
            # param, so a raw failure could print the real key on a public
            # page and in access logs. Log server-side only.
            logging.exception("Odds refresh failed")
            notes.append("Odds refresh failed, check server logs for details")

    # Kalshi is public and free (no key, no per-call cost), so it isn't
    # gated behind a settings check the way the paid Odds API is — it runs
    # every refresh regardless.
    try:
        kalshi_result = sync_kalshi(week, db)
        notes.append(
            f"Kalshi: checked {kalshi_result['events_checked']} open event(s), "
            f"stored {kalshi_result['props_stored']} contract price(s)"
        )
        if kalshi_result["unmatched"]:
            notes.append(f"{len(kalshi_result['unmatched'])} Kalshi player name(s) didn't match our roster")
        _PLAYER_ROWS_CACHE.clear()
    except Exception:
        logging.exception("Kalshi refresh failed")
        notes.append("Kalshi refresh failed, check server logs for details")

    # Daily history capture, deliberately OUTSIDE the Odds API block above.
    # These two read what's already in the database rather than calling any
    # API, so a skipped (?skip_odds=true) or failed odds pull should still
    # put the day on record instead of silently punching a hole in the trend
    # charts — and in the accuracy history they accumulate for backtesting,
    # where a missing day can't be recovered after the fact. Runs after
    # Kalshi as well, so the captured Sportsbook number reflects Kalshi's
    # contribution rather than the pre-Kalshi state it used to freeze.
    try:
        snapshot_count = capture_threshold_snapshots(db, week)
        notes.append(f"Captured {snapshot_count} threshold snapshot(s) for the historical % chance charts")
        prediction_count = capture_prediction_snapshots(db, week)
        notes.append(f"Captured {prediction_count} headline-score snapshot(s) for the trend charts")
        _PLAYER_ROWS_CACHE.clear()
    except Exception:
        logging.exception("Snapshot capture failed")
        notes.append("Snapshot capture failed, check server logs for details")

    return notes


@app.post("/refresh")
def refresh(skip_odds: bool = False, db: Session = Depends(get_db), x_refresh_token: str = Header(None)):
    """Pulls fresh data from every source that's currently set up. Requires
    a matching X-Refresh-Token header (see REFRESH_SECRET in .env) so a
    stranger who finds this URL can't spend real Odds API credits. Fails
    closed: if REFRESH_SECRET isn't configured at all, every request is
    rejected rather than silently allowed through.

    `?skip_odds=true` runs everything except the Odds API pull - useful
    for retrying Kalshi on its own (free) without re-spending Odds API
    credits on sportsbook lines that are still fresh from an earlier call
    this same session."""
    settings = get_settings()
    if not settings.refresh_secret or not secrets.compare_digest(x_refresh_token or "", settings.refresh_secret):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Refresh-Token header")

    notes = _run_refresh(db, skip_odds=skip_odds)

    query = ""
    if notes:
        from urllib.parse import quote
        query = f"?note={quote(' | '.join(notes))}"
    return RedirectResponse(url=f"/dashboard{query}", status_code=303)


def _scheduled_refresh_job() -> None:
    """Runs _run_refresh on its own DB session, for the daily cron job -
    there's no HTTP request/response here, so the result is just logged
    rather than turned into a redirect."""
    db = SessionLocal()
    try:
        notes = _run_refresh(db)
        logging.info("Scheduled refresh finished: %s", " | ".join(notes))
    except Exception:
        logging.exception("Scheduled refresh failed")
    finally:
        db.close()


def _start_scheduler() -> None:
    """Starts the daily 9:30am Pacific auto-refresh, replacing the owner
    manually triggering /refresh every day (D5/7.1). Off by default - see
    Settings.enable_scheduled_refresh - so a local dev server never starts
    silently spending real Odds API credits on a schedule. Runs in-process
    (APScheduler) rather than a separate Render Cron Jobs service or an
    external scheduler hitting the endpoint, per 7.4's decision: no extra
    hosting cost, one fewer moving part. Uses a real IANA timezone (not a
    fixed UTC offset) so 9:30am stays 9:30am Pacific across the DST
    transition rather than drifting an hour twice a year. Safe as a single
    in-process job specifically because this app runs as one Render
    instance with one uvicorn worker (see Procfile) - on multiple
    instances/workers each would start its own scheduler and the job would
    fire once per instance, duplicating (harmless but wasteful) API calls."""
    scheduler = BackgroundScheduler(timezone="America/Los_Angeles")
    scheduler.add_job(_scheduled_refresh_job, "cron", hour=9, minute=30, id="daily_refresh")
    scheduler.start()
    logging.info("Scheduled daily refresh armed: 9:30am America/Los_Angeles")


@app.on_event("startup")
def _on_startup() -> None:
    if get_settings().enable_scheduled_refresh:
        _start_scheduler()
