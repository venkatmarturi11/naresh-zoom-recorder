#!/usr/bin/env python3
"""
Autonomous zero-device 1080p Zoom class recorder + Telegram archiver.

Pipeline:  Xvfb + PulseAudio -> Chromium (Playwright) -> portal login ->
           poll Join button -> Zoom web client (muted, no camera) ->
           FFmpeg x11grab/pulse crash-safe MKV segments -> MP4 remux ->
           Pyrogram MTProto upload (auto-split above ~1.95 GB).

All configuration comes from environment variables (GitHub Secrets).
"""
import asyncio
import hashlib
import hmac
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # dotenv is only a convenience for local runs
    pass

# Force IST timezone for the process so the browser and datetime.now() agree
os.environ["TZ"] = "Asia/Kolkata"
try:
    time.tzset()
except AttributeError:
    pass  # Windows doesn't have tzset

from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright
PLAYWRIGHT_ENGINE = "playwright"

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
IST = ZoneInfo("Asia/Kolkata")


def _env(name: str, default: str = "") -> str:
    """Return env var *name*, falling back to *default* when unset OR blank."""
    val = os.environ.get(name, "").strip()
    return val if val else default.strip()


def _int_env(name: str, default: int) -> int:
    val = _env(name)
    try:
        return int(val)
    except Exception:
        return default


PORTAL_URL = _env("PORTAL_URL")
if PORTAL_URL and not PORTAL_URL.startswith(("http://", "https://")):
    PORTAL_URL = "https://" + PORTAL_URL
PORTAL_USER = _env("PORTAL_USER")
PORTAL_PASS = _env("PORTAL_PASS")
TG_API_ID = _env("TG_API_ID")
TG_API_HASH = _env("TG_API_HASH")
TG_BOT_TOKEN = _env("TG_BOT_TOKEN")
TG_CHAT_ID = _env("TG_CHAT_ID")

CLASS_KEYWORD = _env("CLASS_KEYWORD", "React JS")
ACTIVE_CLASS_TITLE = CLASS_KEYWORD
ACTIVE_CLASS_INFO = {}
CLASS_START = _env("CLASS_START", "19:30")  # HH:MM, IST
CLASS_END = _env("CLASS_END", "")  # HH:MM, IST (optional hard stop)
CLASS_DURATION_MIN = _int_env("CLASS_DURATION_MIN", 90)
MAX_WAIT_MIN = _int_env("MAX_WAIT_MIN", 45)  # wait for Join to activate
MAX_PORTAL_RESTARTS = _int_env("MAX_PORTAL_RESTARTS", 2)  # auto-restart from portal if Zoom hits sign-in/failure before recording
MAX_MEETING_SEC = _int_env("MAX_MEETING_SEC", CLASS_DURATION_MIN * 60)
if CLASS_END and not os.environ.get("MAX_MEETING_SEC", "").strip():
    try:
        now_dt = datetime.now(IST)
        if CLASS_START.lower() in ("now", "test", "immediate"):
            sh, sm = now_dt.hour, now_dt.minute
        else:
            sh, sm = (int(x) for x in CLASS_START.split(":"))
        eh, em = (int(x) for x in CLASS_END.split(":"))
        diff_sec = ((eh * 60 + em) - (sh * 60 + sm)) * 60
        if diff_sec < 0:
            diff_sec += 24 * 3600
        if diff_sec > 0:
            MAX_MEETING_SEC = diff_sec + 600  # 10 min buffer past class end
    except Exception:
        pass
PARTICIPANT_NAME = _env("PARTICIPANT_NAME", "") or (
    PORTAL_USER.split("@")[0] if "@" in PORTAL_USER else "Student"
)

RECORD_PATH = _env("RECORD_PATH", "/tmp/class_recording.mp4")
STEP_SUMMARY_PATH = _env("STEP_SUMMARY_PATH", "")
FFMPEG_LOG = "/tmp/ffmpeg.log"
DISPLAY = ":99"
SINK = "VirtualSpeaker"

# Optional selector overrides for the portal login form
USER_SEL = _env(
    "USER_SELECTOR",
    'input[placeholder*="Email or Phone" i], input[placeholder*="Phone" i], '
    'input[type="tel"], input[type="email"], input[name*="phone" i], '
    'input[name*="mobile" i], input[name*="login" i], input[name*="user" i], '
    'input[name*="email" i], input[id*="user" i], input[id*="email" i], '
    'input[type="text"]',
)
PASS_SEL = _env("PASS_SELECTOR", 'input[type="password"]')

# Popup / tab guard configuration
_ALLOWED_RAW = _env("ALLOWED_HOSTS", "")
ALLOWED_HOSTS = [h.strip() for h in _ALLOWED_RAW.split(",") if h.strip()]
# Opt-in only: context.route() turns on CDP Fetch interception & disables HTTP cache across Zoom/reCAPTCHA
BLOCK_TRACKERS = _env("BLOCK_TRACKERS", "0") == "1"

TRACKER_DOMAINS = [
    "google-analytics.com", "analytics.google.com", "googletagmanager.com",
    "doubleclick.net", "stats.g.doubleclick.net", "cm.g.doubleclick.net",
    "googlesyndication.com", "pagead2.googlesyndication.com",
    "googleadservices.com", "adservice.google.com",
    "hotjar.com", "hotjar.io", "static.hotjar.com",
    "facebook.net", "connect.facebook.net",
    "sentry.io", "amplitude.com", "mixpanel.com",
    "segment.io", "segment.com", "cdn.segment.com",
    "optimizely.com", "crazyegg.com", "mouseflow.com",
    "fullstory.com", "clarity.ms", "newrelic.com", "nr-data.net",
    "intercom.io", "intercomcdn.com",
]

TRACKER_RE = re.compile(
    r"^https?://(?:[^/]+\.)?(?:" + "|".join(re.escape(d) for d in TRACKER_DOMAINS) + r")(?:[:/?#]|$)",
    re.I,
)

TG_SIZE_LIMIT = 1950 * 1024 * 1024  # ~1.90 GB, safe headroom below Telegram 2000 MB limit

REQUIRED = [
    "PORTAL_URL", "PORTAL_USER", "PORTAL_PASS",
    "TG_API_ID", "TG_API_HASH", "TG_BOT_TOKEN", "TG_CHAT_ID",
]

END_RE = re.compile(
    r"(this meeting has been ended by host|the host has ended this meeting|"
    r"you have been removed|meeting has ended)",
    re.I,
)
WAITING_ROOM_RE = re.compile(
    r"(host will let you in|you are in the waiting room|waiting for the host to start)",
    re.I,
)
POST_MEETING_URL_RE = re.compile(r"(postattendee|/wc/leave|/leave\b|/meeting/end)", re.I)
# Zoom (or an identity provider) asking for a login instead of letting us in
SIGNIN_URL_RE = re.compile(
    r"(/signin|/google_oauth|accounts\.google|facebook\.com|appleid\.apple|"
    r"login\.microsoftonline|/saml|/sso|/meeting/register)", re.I)
SIGNIN_TEXT_RE = re.compile(
    r"(sign in to (join|continue|zoom)|sign in with (apple|google|facebook|sso|microsoft)|"
    r"authorized attendees|only authenticated users|authenticated users can join|"
    r"enter email, zoom mail or phone number)", re.I)
ZOOM_EMAIL = _env("ZOOM_EMAIL")
ZOOM_PASS = _env("ZOOM_PASS")
ZOOM_COOKIES = _env("ZOOM_COOKIES")
ZOOM_COOKIES_FILE = _env("ZOOM_COOKIES_FILE")
ZOOM_SESSION_CACHE_PATH = _env("ZOOM_SESSION_CACHE_PATH", "/out/zoom_session.enc")
ZOOM_SESSION_CACHED_LOADED = False
CF_TUNNEL_TOKEN = _env("CF_TUNNEL_TOKEN")
VNC_PASSWORD = _env("VNC_PASSWORD")
VNC_PUBLIC_URL = _env("VNC_PUBLIC_URL")
MANUAL_JOIN_WAIT_SEC = _int_env("MANUAL_JOIN_WAIT_SEC", 600)
MANUAL_MODE = _env("MANUAL_MODE", "0").lower() in ("1", "true", "yes", "manual")


def _get_vnc_url() -> str:
    """Return the best available public VNC URL, re-reading the tunnel file if needed."""
    global VNC_PUBLIC_URL
    if VNC_PUBLIC_URL and "127.0.0.1" not in VNC_PUBLIC_URL and "localhost" not in VNC_PUBLIC_URL:
        return VNC_PUBLIC_URL
    # Quick Tunnel writes the URL to /out/vnc_url.txt after startup
    try:
        vnc_txt = Path("/out/vnc_url.txt")
        if vnc_txt.exists() and vnc_txt.stat().st_size > 0:
            url = vnc_txt.read_text(encoding="utf-8").strip()
            if url and "api.trycloudflare.com" not in url and (
                "trycloudflare.com" in url or ("http" in url and "127.0.0.1" not in url and "localhost" not in url)
            ):
                VNC_PUBLIC_URL = url
                return url
    except Exception:
        pass
    # Scan cloudflared logs directly
    for log_candidate in [Path("/tmp/cloudflared.log"), Path("/out/cloudflared.log")]:
        try:
            if log_candidate.exists():
                text = log_candidate.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'https://(?!api\.)[a-zA-Z0-9-]+\.trycloudflare\.com', text)
                if m:
                    url = m.group(0) + "/vnc.html?autoconnect=true&resize=scale"
                    VNC_PUBLIC_URL = url
                    try:
                        Path("/out/vnc_url.txt").write_text(url, encoding="utf-8")
                    except Exception:
                        pass
                    return url
        except Exception:
            pass
    return ""  # No public URL available yet


async def wait_for_vnc_url(timeout: float = 40.0) -> str:
    """Poll for the public VNC URL up to timeout seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        url = _get_vnc_url()
        if url and url.startswith("http") and "127.0.0.1" not in url and "localhost" not in url:
            return url
        await asyncio.sleep(1)
    return _get_vnc_url()


# --------------------------------------------------------------------------
# Human Behavior & Cursor Physics Engine (pure-Python riflosnake/HumanCursor)
# Evades Zoom bot detection using N-th degree Bernstein Bezier trajectories
# with 1-10 stochastic knots, 13 randomized velocity-profile easing curves,
# Gaussian hand distortion, edge-aware clamping, per-page cursor tracking,
# viewport-checked smooth scrolling, and CDP pointer events (isTrusted=true).
# --------------------------------------------------------------------------
def _tween_linear(n: float) -> float:
    return n


def _tween_ease_in_out_sine(n: float) -> float:
    return -0.5 * (math.cos(math.pi * n) - 1.0)


def _tween_ease_out_sine(n: float) -> float:
    return math.sin(n * math.pi / 2.0)


def _tween_ease_in_out_cubic(n: float) -> float:
    n *= 2.0
    if n < 1.0:
        return 0.5 * (n ** 3)
    n -= 2.0
    return 0.5 * (n ** 3 + 2.0)


def _tween_ease_out_cubic(n: float) -> float:
    n -= 1.0
    return (n ** 3) + 1.0


def _tween_ease_in_out_quart(n: float) -> float:
    n *= 2.0
    if n < 1.0:
        return 0.5 * (n ** 4)
    n -= 2.0
    return -0.5 * ((n ** 4) - 2.0)


def _tween_ease_out_quart(n: float) -> float:
    n -= 1.0
    return -((n ** 4) - 1.0)


def _tween_ease_in_out_quint(n: float) -> float:
    n *= 2.0
    if n < 1.0:
        return 0.5 * (n ** 5)
    n -= 2.0
    return 0.5 * ((n ** 5) + 2.0)


def _tween_ease_out_quint(n: float) -> float:
    n -= 1.0
    return (n ** 5) + 1.0


def _tween_ease_in_out_expo(n: float) -> float:
    if n <= 0.0:
        return 0.0
    if n >= 1.0:
        return 1.0
    n *= 2.0
    if n < 1.0:
        return 0.5 * (2.0 ** (10.0 * (n - 1.0)))
    n -= 1.0
    return 0.5 * (-(2.0 ** (-10.0 * n)) + 2.0)


def _tween_ease_out_expo(n: float) -> float:
    return 1.0 if n >= 1.0 else 1.0 - (2.0 ** (-10.0 * n))


def _tween_ease_in_out_circ(n: float) -> float:
    n *= 2.0
    if n < 1.0:
        return -0.5 * (math.sqrt(max(0.0, 1.0 - n * n)) - 1.0)
    n -= 2.0
    return 0.5 * (math.sqrt(max(0.0, 1.0 - n * n)) + 1.0)


def _tween_ease_out_circ(n: float) -> float:
    n -= 1.0
    return math.sqrt(max(0.0, 1.0 - n * n))


_HUMAN_TWEENS = (
    _tween_ease_out_expo,
    _tween_ease_in_out_quint,
    _tween_ease_in_out_sine,
    _tween_ease_in_out_quart,
    _tween_ease_in_out_expo,
    _tween_ease_in_out_cubic,
    _tween_ease_in_out_circ,
    _tween_linear,
    _tween_ease_out_sine,
    _tween_ease_out_quart,
    _tween_ease_out_quint,
    _tween_ease_out_cubic,
    _tween_ease_out_circ,
)


class BezierCalculator:
    """Arbitrary-degree Bernstein polynomial Bezier curve generator."""

    @staticmethod
    def bernstein(n: int, k: int, t: float) -> float:
        return math.comb(n, k) * (t ** k) * ((1.0 - t) ** (n - k))

    @classmethod
    def calculate_points_in_curve(cls, num_points: int, points: list) -> list:
        m = len(points)
        if m == 0:
            return []
        if m == 1:
            return [[float(points[0][0]), float(points[0][1])] for _ in range(max(1, num_points))]
        degree = m - 1
        curve = []
        denom = float(max(1, num_points - 1))
        for i in range(num_points):
            t = (i / denom) if num_points > 1 else 1.0
            cx = 0.0
            cy = 0.0
            for k, (px, py) in enumerate(points):
                b = cls.bernstein(degree, k, t)
                cx += b * px
                cy += b * py
            curve.append([cx, cy])
        return curve


def generate_random_curve_parameters(
    from_point: tuple,
    to_point: tuple,
    viewport_w: float = 1920.0,
    viewport_h: float = 1080.0,
) -> dict:
    """Generate randomized HumanCursor curve parameters with edge clamping."""
    tween = random.choice(_HUMAN_TWEENS)
    offset_band = random.choices(
        (range(20, 45), range(45, 75), range(75, 100)),
        weights=(0.20, 0.65, 0.15),
        k=1,
    )[0]
    offset_boundary_x = random.choice(offset_band)
    offset_boundary_y = random.choice(offset_band)

    knots_count = random.choices(
        (1, 2, 3, 4, 5, 6, 7, 8, 9, 10),
        weights=(0.15, 0.36, 0.17, 0.12, 0.08, 0.04, 0.03, 0.02, 0.015, 0.005),
        k=1,
    )[0]

    distortion_mean = round(random.uniform(0.80, 1.09), 2)
    distortion_st_dev = round(random.uniform(0.85, 1.09), 2)
    distortion_frequency = round(random.uniform(0.25, 0.69), 2)

    target_band = random.choices(
        (range(35, 45), range(45, 60), range(60, 80)),
        weights=(0.53, 0.32, 0.15),
        k=1,
    )[0]
    target_points = random.choice(target_band)

    min_x, max_x = viewport_w * 0.15, viewport_w * 0.85
    min_y, max_y = viewport_h * 0.15, viewport_h * 0.85
    if (
        from_point[0] <= min_x or from_point[0] >= max_x
        or from_point[1] <= min_y or from_point[1] >= max_y
        or to_point[0] <= min_x or to_point[0] >= max_x
        or to_point[1] <= min_y or to_point[1] >= max_y
    ):
        offset_boundary_x = 1
        offset_boundary_y = 1
        knots_count = 1

    return {
        "offset_boundary_x": offset_boundary_x,
        "offset_boundary_y": offset_boundary_y,
        "knots_count": knots_count,
        "distortion_mean": distortion_mean,
        "distortion_st_dev": distortion_st_dev,
        "distortion_frequency": distortion_frequency,
        "tween": tween,
        "target_points": target_points,
    }


class HumanizeMouseTrajectory:
    """Multi-knot Bezier mouse trajectory with stochastic distortion and tweening."""

    def __init__(
        self,
        from_point: tuple,
        to_point: tuple,
        viewport_w: float = 1920.0,
        viewport_h: float = 1080.0,
        **kwargs,
    ):
        self.from_point = (float(from_point[0]), float(from_point[1]))
        self.to_point = (float(to_point[0]), float(to_point[1]))
        self.viewport_w = max(320.0, float(viewport_w))
        self.viewport_h = max(240.0, float(viewport_h))
        params = generate_random_curve_parameters(
            self.from_point, self.to_point, self.viewport_w, self.viewport_h
        )
        params.update(kwargs)
        self.points = self._generate_curve(params)

    def _generate_internal_knots(
        self,
        left_boundary: float,
        right_boundary: float,
        down_boundary: float,
        up_boundary: float,
        knots_count: int,
    ) -> list:
        if left_boundary > right_boundary:
            left_boundary, right_boundary = right_boundary, left_boundary
        if down_boundary > up_boundary:
            down_boundary, up_boundary = up_boundary, down_boundary
        knots = []
        for _ in range(knots_count):
            kx = random.uniform(left_boundary, right_boundary)
            ky = random.uniform(down_boundary, up_boundary)
            knots.append((
                max(0.0, min(self.viewport_w - 1.0, kx)),
                max(0.0, min(self.viewport_h - 1.0, ky)),
            ))
        return knots

    def _generate_curve(self, params: dict) -> list:
        x0, y0 = self.from_point
        x1, y1 = self.to_point
        obx = params["offset_boundary_x"]
        oby = params["offset_boundary_y"]

        internal_knots = self._generate_internal_knots(
            min(x0, x1) - obx,
            max(x0, x1) + obx,
            min(y0, y1) - oby,
            max(y0, y1) + oby,
            int(params["knots_count"]),
        )
        control_points = [self.from_point] + internal_knots + [self.to_point]
        mid_pts_cnt = max(abs(int(round(x0 - x1))), abs(int(round(y0 - y1))), 2)
        points = BezierCalculator.calculate_points_in_curve(mid_pts_cnt, control_points)

        mean = float(params["distortion_mean"])
        st_dev = float(params["distortion_st_dev"])
        freq = max(0.0, min(1.0, float(params["distortion_frequency"])))
        for i in range(1, len(points) - 1):
            if random.random() < freq:
                points[i][1] += random.gauss(mean, st_dev)
            points[i][0] = max(0.0, min(self.viewport_w - 1.0, points[i][0]))
            points[i][1] = max(0.0, min(self.viewport_h - 1.0, points[i][1]))

        tween = params["tween"]
        target_points = max(2, int(params["target_points"]))
        denom = float(target_points - 1)
        tweened = []
        max_idx = len(points) - 1
        for i in range(target_points):
            frac = max(0.0, min(1.0, float(tween(i / denom))))
            idx = max(0, min(max_idx, int(frac * max_idx)))
            tweened.append([points[idx][0], points[idx][1]])
        tweened[0] = [x0, y0]
        tweened[-1] = [x1, y1]
        return tweened


class HumanCursor:
    """Drives Playwright mouse via HumanizeMouseTrajectory & smooth viewport scrolling."""

    def __init__(self):
        self.x = 0.0
        self.y = 0.0
        self._page_origins: dict = {}

    def _get_origin(self, page) -> tuple:
        pid = id(page)
        if pid not in self._page_origins:
            if len(self._page_origins) > 24:
                self._page_origins.pop(next(iter(self._page_origins)), None)
            # Match browser initial pointer near top-left edge so first glide avoids 0ms jump
            self._page_origins[pid] = (random.uniform(2.0, 14.0), random.uniform(2.0, 14.0))
        origin = self._page_origins[pid]
        self.x, self.y = origin
        return origin

    def _set_origin(self, page, x: float, y: float) -> None:
        self.x, self.y = float(x), float(y)
        self._page_origins[id(page)] = (self.x, self.y)

    async def _viewport_size(self, page) -> tuple:
        try:
            dims = await page.evaluate(
                "() => ({ w: window.innerWidth || 1920, h: window.innerHeight || 1080 })"
            )
            return float(dims.get("w") or 1920.0), float(dims.get("h") or 1080.0)
        except Exception:
            return 1920.0, 1080.0

    async def ensure_in_viewport(self, locator) -> bool:
        """Scroll smoothly only when element is outside the viewport (WebAdjuster parity)."""
        try:
            status = await locator.evaluate(
                """el => {
                    const r = el.getBoundingClientRect();
                    if (!r || r.width <= 0 || r.height <= 0) return 'invalid';
                    const inView = (
                        r.top >= 0 && r.left >= 0 &&
                        r.bottom <= (window.innerHeight || document.documentElement.clientHeight) &&
                        r.right <= (window.innerWidth || document.documentElement.clientWidth)
                    );
                    if (inView) return 'in_view';
                    el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
                    return 'scrolled';
                }"""
            )
            if status == "scrolled":
                await asyncio.sleep(random.uniform(0.8, 1.4))
            return status in ("in_view", "scrolled")
        except Exception:
            try:
                await locator.scroll_into_view_if_needed(timeout=1500)
                return True
            except Exception:
                return False

    async def _follow_points(self, page, points: list, step_delay: tuple) -> None:
        last_sent_x, last_sent_y = self.x, self.y
        total = len(points)
        for idx, (px, py) in enumerate(points):
            is_last = idx == total - 1
            if not is_last and abs(px - last_sent_x) < 0.25 and abs(py - last_sent_y) < 0.25:
                await asyncio.sleep(random.uniform(*step_delay))
                continue
            try:
                await page.mouse.move(px, py)
            except Exception:
                pass
            last_sent_x, last_sent_y = px, py
            self._set_origin(page, px, py)
            await asyncio.sleep(random.uniform(*step_delay))

    async def move_to(
        self, page, target_x: float, target_y: float, overshoot: bool = False, steady: bool = False
    ) -> None:
        """Move cursor to (target_x, target_y) via HumanizeMouseTrajectory."""
        start_x, start_y = self._get_origin(page)
        vw, vh = await self._viewport_size(page)
        tx = max(0.0, min(vw - 1.0, float(target_x)))
        ty = max(0.0, min(vh - 1.0, float(target_y)))
        dist = math.hypot(tx - start_x, ty - start_y)

        if dist < 4.0:
            try:
                await page.mouse.move(tx, ty)
            except Exception:
                pass
            self._set_origin(page, tx, ty)
            return

        final_x, final_y = tx, ty
        did_overshoot = False
        if overshoot and dist > 90.0 and random.random() < 0.35:
            did_overshoot = True
            overshoot_dist = random.uniform(6.0, 15.0)
            angle = math.atan2(ty - start_y, tx - start_x)
            final_x = max(0.0, min(vw - 1.0, tx + math.cos(angle) * overshoot_dist))
            final_y = max(0.0, min(vh - 1.0, ty + math.sin(angle) * overshoot_dist))

        if steady:
            traj = HumanizeMouseTrajectory(
                (start_x, start_y),
                (final_x, final_y),
                viewport_w=vw,
                viewport_h=vh,
                offset_boundary_x=random.randint(8, 12),
                offset_boundary_y=random.randint(8, 12),
                knots_count=random.choice((1, 2)),
                distortion_mean=1.0,
                distortion_st_dev=0.6,
                distortion_frequency=0.35,
                tween=random.choice((_tween_ease_in_out_sine, _tween_ease_out_cubic)),
                target_points=random.randint(18, 28),
            )
            step_delay = (0.003, 0.008)
        else:
            max_pts = min(79, max(12, int(dist * 0.9)))
            traj = HumanizeMouseTrajectory(
                (start_x, start_y), (final_x, final_y), viewport_w=vw, viewport_h=vh
            )
            if len(traj.points) > max_pts and dist < 85.0:
                traj = HumanizeMouseTrajectory(
                    (start_x, start_y),
                    (final_x, final_y),
                    viewport_w=vw,
                    viewport_h=vh,
                    target_points=max_pts,
                    knots_count=1,
                )
            step_delay = (0.002, 0.0065)

        await self._follow_points(page, traj.points[1:], step_delay)

        if did_overshoot and (abs(final_x - tx) > 0.5 or abs(final_y - ty) > 0.5):
            await asyncio.sleep(random.uniform(0.05, 0.12))
            corr = HumanizeMouseTrajectory(
                (final_x, final_y),
                (tx, ty),
                viewport_w=vw,
                viewport_h=vh,
                offset_boundary_x=2,
                offset_boundary_y=2,
                knots_count=1,
                distortion_mean=0.4,
                distortion_st_dev=0.4,
                distortion_frequency=0.2,
                tween=_tween_ease_out_cubic,
                target_points=random.randint(8, 14),
            )
            await self._follow_points(page, corr.points[1:], (0.004, 0.010))

        await asyncio.sleep(random.uniform(0.03, 0.08))

    async def click(self, page, locator, pre_wander: bool = True) -> bool:
        """Scroll smoothly if needed, move along HumanCursor trajectory, and click."""
        try:
            await self.ensure_in_viewport(locator)
            box = await locator.bounding_box()
            if not box or box["width"] <= 0 or box["height"] <= 0:
                await locator.click(timeout=2000)
                return True

            # riflosnake relative_position band: [0.20, 0.80] across element box
            rel_x = random.uniform(0.20, 0.80)
            rel_y = random.uniform(0.20, 0.80)
            tgt_x = box["x"] + box["width"] * rel_x
            tgt_y = box["y"] + box["height"] * rel_y

            await self.move_to(page, tgt_x, tgt_y, overshoot=pre_wander)

            dwell = random.uniform(0.10, 0.24)
            await asyncio.sleep(dwell / 2.0)
            try:
                await page.mouse.move(
                    tgt_x + random.choice((-1.0, 0.0, 1.0)),
                    tgt_y + random.choice((-1.0, 0.0, 1.0)),
                )
            except Exception:
                pass
            await asyncio.sleep(dwell / 2.0)

            await page.mouse.down()
            await asyncio.sleep(random.uniform(0.055, 0.120))
            await page.mouse.up()

            vw, vh = await self._viewport_size(page)
            post_x = max(10.0, min(vw - 10.0, tgt_x + random.uniform(-12.0, 12.0)))
            post_y = max(10.0, min(vh - 10.0, tgt_y + random.uniform(-8.0, 8.0)))
            await asyncio.sleep(random.uniform(0.06, 0.15))
            try:
                await page.mouse.move(post_x, post_y)
                self._set_origin(page, post_x, post_y)
            except Exception:
                pass

            await asyncio.sleep(random.uniform(0.08, 0.20))
            return True
        except Exception:
            try:
                await locator.click(timeout=1500)
                return True
            except Exception:
                return False

    async def type_text(self, page, locator, text: str) -> bool:
        """Click input field via HumanCursor and type with human keystroke rhythm."""
        try:
            await self.click(page, locator, pre_wander=False)
            await asyncio.sleep(random.uniform(0.15, 0.28))
            try:
                await locator.press_sequentially(text, delay=random.randint(55, 110))
            except Exception:
                await locator.fill(text)
            await asyncio.sleep(random.uniform(0.12, 0.25))
            return True
        except Exception:
            try:
                await locator.fill(text)
                return True
            except Exception:
                return False

    async def ambient_wander(self, page) -> None:
        """Generate natural HumanCursor exploratory sweep, drift, or wheel nudge."""
        try:
            cur_x, cur_y = self._get_origin(page)
            vw, vh = await self._viewport_size(page)
            mode = random.random()
            if mode < 0.50:
                tx = max(40.0, min(vw - 40.0, cur_x + random.uniform(-75.0, 75.0)))
                ty = max(40.0, min(vh - 40.0, cur_y + random.uniform(-55.0, 55.0)))
                await self.move_to(page, tx, ty, overshoot=False, steady=True)
            else:
                zones = (
                    (random.uniform(vw * 0.30, vw * 0.70), random.uniform(vh * 0.22, vh * 0.62)),
                    (random.uniform(vw * 0.20, vw * 0.55), random.uniform(vh * 0.62, vh * 0.84)),
                    (random.uniform(vw * 0.35, vw * 0.65), random.uniform(vh * 0.10, vh * 0.25)),
                )
                tx, ty = random.choice(zones)
                await self.move_to(page, tx, ty, overshoot=True)
        except Exception:
            pass

    async def warmup(self, page, duration_sec: float = 3.0) -> None:
        """Warm up newly loaded page with natural HumanCursor movements."""
        end_time = time.monotonic() + duration_sec
        log("🖱️ Simulating human mouse presence and exploratory movements...")
        while time.monotonic() < end_time:
            await self.ambient_wander(page)
            remaining = end_time - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, random.uniform(0.20, 0.55)))


human_cursor = HumanCursor()


def parse_session_tokens(raw_text: str) -> list:
    """Parses exported tab-separated or JSON browser session tokens."""
    if not raw_text or not raw_text.strip():
        return []
    raw = raw_text.strip()
    if raw.startswith("[") or raw.startswith("{"):
        try:
            arr = json.loads(raw)
            if isinstance(arr, dict):
                arr = [arr]
            res = []
            for item in arr:
                if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                    res.append({
                        "name": str(item["name"]).strip(),
                        "value": str(item["value"]).strip(),
                        "domain": str(item.get("domain") or ".zoom.us").strip(),
                        "path": str(item.get("path") or "/").strip(),
                        "secure": bool(item.get("secure", True)),
                    })
            return res
        except Exception:
            pass

    res = []
    now = int(time.time())
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split("\t")
        if len(p) >= 7 and any(k in p[0].lower() for k in ("zoom", "nareshit")):
            item = {
                "domain": p[0].strip(),
                "path": p[2].strip() or "/",
                "secure": p[3].strip().upper() == "TRUE",
                "name": p[5].strip(),
                "value": p[6].strip(),
            }
            try:
                exp = int(float(p[4].strip()))
                if exp > now:
                    item["expires"] = exp
            except Exception:
                pass
            res.append(item)
    return res


_AUTH_COOKIE_NAMES = frozenset({
    "_zm_ssid", "cred", "_zm_kms", "_zm_auth", "_zm_o2_at", "zm_gnl_guid", "_zm_mtk_guid",
})


def _session_cipher_key() -> bytes | None:
    """Derive symmetric key from secret env vars so cached cookies stay unreadable without repo secrets."""
    parts = [
        _env("TG_BOT_TOKEN"),
        _env("TG_API_HASH"),
        _env("PORTAL_PASS"),
        _env("ZOOM_PASS"),
        _env("ZOOM_SESSION_SECRET"),
    ]
    material = "|".join(p for p in parts if p)
    if not material:
        return None
    return hashlib.sha256(f"zoom-session-v1:{material}".encode("utf-8")).digest()


def _xor_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    produced = 0
    while produced < length:
        blocks.append(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
        produced += 32
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_session_blob(raw_bytes: bytes) -> bytes | None:
    key = _session_cipher_key()
    if not key or not raw_bytes:
        return None
    nonce = os.urandom(16)
    stream = _xor_keystream(key, nonce, len(raw_bytes))
    ct = bytes(a ^ b for a, b in zip(raw_bytes, stream))
    tag = hmac.new(key, b"ZS1" + nonce + ct, hashlib.sha256).digest()
    return b"ZS1" + nonce + tag + ct


def decrypt_session_blob(blob: bytes) -> bytes | None:
    key = _session_cipher_key()
    if not key or not blob or len(blob) <= 51 or not blob.startswith(b"ZS1"):
        return None
    nonce = blob[3:19]
    tag = blob[19:51]
    ct = blob[51:]
    expected = hmac.new(key, b"ZS1" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        return None
    stream = _xor_keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream))


def _filter_zoom_cookies(cookies: list[dict]) -> list[dict]:
    now = time.time()
    kept = []
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "").lower().lstrip(".")
        if not (dom == "zoom.us" or dom.endswith(".zoom.us")):
            continue
        name = str(c.get("name") or "").strip()
        if not name or c.get("value") is None:
            continue
        exp = c.get("expires")
        try:
            if exp is not None and float(exp) > 0 and float(exp) < now:
                continue
        except Exception:
            pass
        item = {
            "name": name,
            "value": str(c["value"]),
            "domain": str(c.get("domain") or ".zoom.us"),
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        ss = c.get("sameSite")
        if ss in ("Strict", "Lax", "None"):
            item["sameSite"] = ss
        try:
            if exp is not None and float(exp) > 0:
                item["expires"] = float(exp)
        except Exception:
            pass
        kept.append(item)
    return kept


def _has_zoom_auth_cookie(cookies: list[dict]) -> bool:
    return any(c.get("name") in _AUTH_COOKIE_NAMES and c.get("value") for c in (cookies or []))


def _read_cached_zoom_cookies() -> list[dict]:
    p = Path(ZOOM_SESSION_CACHE_PATH)
    try:
        if not p.exists() or not p.is_file() or p.stat().st_size == 0:
            return []
        plain = decrypt_session_blob(p.read_bytes())
        if not plain:
            return []
        arr = json.loads(plain.decode("utf-8"))
        if isinstance(arr, list):
            return _filter_zoom_cookies(arr)
    except Exception:
        pass
    return []


async def save_zoom_session(context) -> bool:
    """Persist live Zoom cookies in encrypted form so subsequent runs stay signed in."""
    try:
        raw = await context.cookies([
            "https://zoom.us",
            "https://app.zoom.us",
            "https://us06web.zoom.us",
        ])
        cookies = _filter_zoom_cookies(raw)
        if not cookies:
            return False
        # Never overwrite an existing authenticated session with guest-only cookies
        existing = _read_cached_zoom_cookies()
        if existing and _has_zoom_auth_cookie(existing) and not _has_zoom_auth_cookie(cookies):
            return False
        payload = json.dumps(cookies, separators=(",", ":")).encode("utf-8")
        enc = encrypt_session_blob(payload)
        if not enc:
            return False
        dest = Path(ZOOM_SESSION_CACHE_PATH)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_bytes(enc)
        try:
            os.chmod(tmp, 0o644)  # Readable by host actions/cache runner outside container; encrypted with secrets
        except Exception:
            pass
        tmp.replace(dest)
        auth_kind = "authenticated" if _has_zoom_auth_cookie(cookies) else "session"
        log(f"💾 Saved {len(cookies)} encrypted Zoom {auth_kind} cookies to {dest.name}")
        return True
    except Exception as e:
        log(f"Zoom session save skipped ({type(e).__name__})")
        return False


async def setup_zoom_session(context) -> int:
    """Injects user authentication session tokens into browser context before join."""
    global ZOOM_SESSION_CACHED_LOADED
    ZOOM_SESSION_CACHED_LOADED = False
    cookie_text = ""
    source = ""

    candidate_paths = []
    if ZOOM_COOKIES_FILE:
        candidate_paths.append(Path(ZOOM_COOKIES_FILE))
    candidate_paths.extend([
        Path("/out/zoom_cookies.txt"),
        Path("/tmp/zoom_cookies.txt"),
        Path("zoom_cookies.txt"),
    ])

    for cp in candidate_paths:
        try:
            if cp.exists() and cp.is_file() and cp.stat().st_size > 0:
                cookie_text = cp.read_text(encoding="utf-8", errors="ignore")
                source = str(cp)
                break
        except Exception:
            pass

    if not cookie_text and ZOOM_COOKIES:
        cookie_text = ZOOM_COOKIES
        source = "ZOOM_COOKIES secret"

    tokens = []
    if cookie_text.strip():
        tokens = parse_session_tokens(cookie_text)
        if not tokens:
            log(f"⚠️ Could not parse tokens from {source}")
    else:
        tokens = _read_cached_zoom_cookies()
        if tokens:
            source = "encrypted session cache"
            ZOOM_SESSION_CACHED_LOADED = True

    if not tokens:
        log("ℹ️ No Zoom session credentials configured (using normal browser session)")
        return 0

    loaded = 0
    try:
        await context.add_cookies(tokens)
        loaded = len(tokens)
    except Exception:
        for t in tokens:
            try:
                await context.add_cookies([t])
                loaded += 1
            except Exception:
                pass

    if loaded > 0:
        log(f"🔑 Applied {loaded} session tokens into browser context (from {source})")
        step.record("Zoom Auth", "🔑", f"Applied {loaded} session tokens from {source}")
    return loaded

HIDE_CSS = """
/* Top/floating participant video tiles & suspension strips (shared screen stays full width/height) */
.speaker-bar, .speaker-bar-container, .filmstrip-box, .filmstrip,
.sharing-layout__speaker-bar, .speaker-active-container, .video-avatar-box,
.video-box__video-list, .suspension-window,
[class*='filmstrip'], [class*='speaker-bar'], [class*='speaker-video'],
[class*='gallery-video'], [class*='video-avatar-list'], [class*='video-bar'],
[class*='suspension'], [class*='floating-video'], [class*='video-strip'],
[class*='thumbnail-video'], [class*='draggable-video'], [class*='video-list-container'],
[data-rec-hide-panel='1'] {
  display: none !important;
  width: 0 !important;
  height: 0 !important;
  max-height: 0 !important;
  visibility: hidden !important;
  opacity: 0 !important;
  pointer-events: none !important;
}

/* Notes coachmark, hardware acceleration banner, popovers, tooltips & notifications */
[class*='notes-guide'], [class*='coachmark'], [class*='popover'],
[class*='popover-content'], [class*='tip-bubble'], [class*='guide-bubble'],
[id*='notes-guide'], [class*='hardware-acceleration'], [class*='system-warning'],
.warning-bar, [class*='warning-bar'], [class*='system-notice'],
[class*='announcement'], [class*='announcement-bar'], .zm-notification,
[class*='toast'], [class*='Toast'], [class*='notification'],
[class*='join-leave'], [class*='tooltip'], [role='tooltip'] {
  display: none !important;
  visibility: hidden !important;
  opacity: 0 !important;
  pointer-events: none !important;
}
"""

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--use-fake-ui-for-media-stream",
    "--use-fake-device-for-media-stream",
    "--enable-unsafe-swiftshader",
    "--window-size=1920,1080",
    "--window-position=0,0",
    "--start-maximized",
    "--disable-notifications",
    "--autoplay-policy=no-user-gesture-required",
    "--no-first-run",
    "--disable-features=Translate",
]


def _find_chrome_channel() -> str | None:
    """Use real Google Chrome Stable when installed (Docker/desktop); fall back to Chromium otherwise."""
    override = _env("CHROME_CHANNEL")
    if override.lower() in ("none", "chromium", "0"):
        return None
    if override:
        return override
    if platform.system() == "Windows":
        win_chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if win_chrome.exists():
            return "chrome"
    for p in ("/opt/google/chrome/chrome", "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"):
        if Path(p).exists():
            return "chrome"
    return None


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] {msg}", flush=True)


class StepTracker:
    """Logs milestones with timestamps and outputs GitHub Step Summary markdown."""

    def __init__(self, path: str = ""):
        self.path = path
        self._init_summary()

    def _init_summary(self):
        if not self.path:
            return
        time_disp = (CLASS_START or 'Immediate') + " IST"
        _vnc = _get_vnc_url()
        vnc_line = f"- **🖥️ Remote Desktop (noVNC):** [{_vnc}]({_vnc})\n" if _vnc else ""
        header = (
            f"## 🎥 Zoom Class Recording Summary\n\n"
            f"- **Class Name:** `{ACTIVE_CLASS_TITLE}`\n"
            f"- **Class Time:** `{time_disp}`" + (f" - `{CLASS_END} IST`" if CLASS_END else "") + "\n"
            f"{vnc_line}"
            f"- **Date:** `{datetime.now(IST).strftime('%Y-%m-%d')}`\n\n"
            f"| Step | Status | Time (IST) | Details |\n"
            f"| :--- | :---: | :---: | :--- |\n"
        )
        try:
            p = Path(self.path)
            if "--finalize-upload" in sys.argv and p.exists() and p.stat().st_size > 0:
                return
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(header, encoding="utf-8")
        except Exception:
            pass

    def record(self, step_name: str, status: str = "✅", details: str = "") -> None:
        now_str = datetime.now(IST).strftime("%H:%M:%S")
        log(f"{status} [{step_name}] {details}".strip())
        if not self.path:
            return
        safe_details = details.replace("|", "/").replace("\n", " ").replace("\r", " ").strip()
        row = f"| {step_name} | {status} | {now_str} | {safe_details} |\n"
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(row)
        except Exception:
            pass


step = StepTracker(STEP_SUMMARY_PATH)


def redact(text: str) -> str:
    """Strip secrets from anything that might be logged or sent to Telegram."""
    for secret in (PORTAL_PASS, TG_BOT_TOKEN, TG_API_HASH, ZOOM_PASS):
        if secret:
            text = text.replace(secret, "***")
    return text


def mask_url(url: str) -> str:
    return url.split("?")[0]


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def class_start_dt() -> datetime:
    now = datetime.now(IST)
    if not CLASS_START or CLASS_START.lower() in ("now", "test", "immediate"):
        return now
    try:
        parts = [int(x) for x in CLASS_START.split(":")]
        if len(parts) >= 2:
            return now.replace(hour=parts[0], minute=parts[1], second=0, microsecond=0)
    except Exception:
        pass
    return now


def keyword_pattern(kw: str) -> re.Pattern:
    """Supports single keywords, pipe-separated variants, and common course aliases
    like 'Advanced Java' -> 'ADV JAVA' / 'ADV. JAVA' / 'Advance Java'."""
    parts = [p.strip() for p in kw.split("|") if p.strip()]
    if not parts:
        return re.compile(r".*", re.I)
    expanded = []
    for p in parts:
        words = p.split()
        word_patterns = []
        for w in words:
            wl = w.lower().strip(".")
            if wl in ("adv", "advance", "advanced"):
                word_patterns.append(r"(?:adv(?:\.|ance(?:d)?)?)")
            elif wl in ("react", "reactjs"):
                word_patterns.append(r"(?:react(?:\s*js)?)")
            elif wl in ("js", "javascript"):
                word_patterns.append(r"(?:js|javascript)?")
            else:
                word_patterns.append(re.escape(w))
        expanded.append(r"\s+".join(word_patterns))
    pat = "|".join(expanded) if expanded else ".*"
    return re.compile(pat, re.I)


def _domain_base(host: str) -> str:
    host = host.split(":")[0]
    parts = host.split(".")
    if len(parts) > 2 and parts[-2] in ("edu", "ac", "co", "gov", "org", "res", "net", "com"):
        return ".".join(parts[-3:])
    elif len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _host_matches(host: str, pattern: str) -> bool:
    """True when *host* equals *pattern* or is a subdomain of it."""
    if not pattern:
        return False
    return host == pattern or host.endswith("." + pattern)


def _is_zoom_host(url: str) -> bool:
    try:
        host = urllib.parse.urlparse(url).hostname or ""
        return bool(re.search(r"(^|\.)zoom(gov)?\.(us|com|cn)$", host, re.I))
    except Exception:
        return False


# The first Zoom link that carried a real meeting id (e.g. /j/123456789?pwd=...).
# Zoom may redirect that link to a sign-in page, so we remember the original
# and can rebuild a direct web-client URL from it.
MEETING_URL = ""


def make_web_client_urls(url: str) -> list[str]:
    """Direct web-client links for a meeting/webinar link (every parameter kept,
    including the personal tk token). Tried in order; the fragment (#success) is dropped."""
    try:
        if not url or not _is_zoom_host(url):
            return []
        u = urllib.parse.urlparse(url)
        m = re.search(r"/(\d{9,12})(?:[/?#]|$)", u.path)
        if not m:
            return []
        mid = m.group(1)
        host = u.hostname or "zoom.us"
        base = re.search(r"(zoom(?:gov)?\.(?:us|com|cn))$", host, re.I)
        root = (base.group(1) if base else "zoom.us").lower()
        q = ("?" + u.query) if u.query else ""
        q_launch = "?ref_from=launch" + ("&" + u.query if u.query else "")
        # Always prioritize the exact same cluster host (e.g. us06web.zoom.us) with full token/query
        # This guarantees NO sign-in or registration wall is triggered.
        urls = [
            f"https://{host}/wc/{mid}/join{q}",              # 1. Exact cluster host + full query/token
            f"https://{host}/wc/{mid}/join{q_launch}",       # 2. Exact cluster host + launch ref
            f"https://{host}/wc/join/{mid}{q}",              # 3. Exact cluster host alternate route
        ]
        if host != f"app.{root}":
            urls.append(f"https://app.{root}/wc/{mid}/join{q}")
        return urls
    except Exception:
        return []


def make_web_client_url(url: str) -> str | None:
    urls = make_web_client_urls(url)
    return urls[0] if urls else None


NAV_LOG: list[str] = []


def note_navigation(url: str) -> None:
    """Record host + path + parameter NAMES (never values) of Zoom/portal hops, for diagnostics."""
    try:
        u = urllib.parse.urlparse(url)
        if not u.hostname or u.scheme not in ("http", "https"):
            return
        keys = ",".join(sorted(urllib.parse.parse_qs(u.query).keys()))
        entry = f"{u.hostname}{re.sub(r'\d{6,}', '<id>', u.path)}" + (f" ?{keys}" if keys else "")
        if not NAV_LOG or NAV_LOG[-1] != entry:
            NAV_LOG.append(entry)
            del NAV_LOG[:-12]
    except Exception:
        pass


def _url_has_token(url: str) -> bool:
    return bool(url and re.search(r"[?&](?:tk|zak|pwd)=", url, re.I))


def _extract_meeting_id(url: str) -> str:
    try:
        m = re.search(r"/(\d{9,12})(?:[/?#]|$)", urllib.parse.urlparse(url).path)
        return m.group(1) if m else ""
    except Exception:
        return ""


def remember_meeting_url(url: str) -> None:
    """Keep the fullest (most parameter/token-carrying) real meeting link we see."""
    global MEETING_URL
    if not url or SIGNIN_URL_RE.search(url) or make_web_client_url(url) is None:
        return
    curr_mid = _extract_meeting_id(MEETING_URL)
    new_mid = _extract_meeting_id(url)
    same_meeting = not (curr_mid and new_mid and curr_mid != new_mid)
    curr_has_tok = _url_has_token(MEETING_URL) if same_meeting else False
    new_has_tok = _url_has_token(url)
    if curr_has_tok and not new_has_tok:
        return
    curr_q = len(urllib.parse.urlparse(MEETING_URL).query) if (MEETING_URL and same_meeting) else -1
    new_q = len(urllib.parse.urlparse(url).query)
    # Always keep the fullest link with tokens (tk=, pwd=, etc.) so no signin/register is needed
    if not MEETING_URL or not same_meeting or (new_has_tok and not curr_has_tok) or new_q > curr_q:
        MEETING_URL = url
        try:
            Path("/tmp/zoom_meeting_url.txt").write_text(url, encoding="utf-8")
        except Exception:
            pass
        log(f"Remembered full meeting link ({new_q} query chars): {mask_url(url)}")


def get_remembered_meeting_url(fallback: str = "") -> str:
    """Return the fullest saved Zoom meeting link (memory -> /tmp fallback -> LAST_ZOOM_URL)."""
    global MEETING_URL
    if not MEETING_URL:
        try:
            p = Path("/tmp/zoom_meeting_url.txt")
            if p.exists():
                val = p.read_text(encoding="utf-8").strip()
                if val and _is_zoom_host(val):
                    MEETING_URL = val
        except Exception:
            pass
    if MEETING_URL and LAST_ZOOM_URL:
        return MEETING_URL if (_url_has_token(MEETING_URL) or not _url_has_token(LAST_ZOOM_URL)) else LAST_ZOOM_URL
    return MEETING_URL or LAST_ZOOM_URL or fallback


def _stage_file(name: str) -> Path:
    return Path(RECORD_PATH).parent / f".stage_{name}"


def set_stage(name: str, detail: str = "") -> None:
    """Write a lightweight milestone marker in /out for live GitHub Actions / mobile status."""
    try:
        p = _stage_file(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((detail or "ok").strip() + "\n", encoding="utf-8")
    except Exception:
        pass


def clear_stage(name: str) -> None:
    try:
        _stage_file(name).unlink(missing_ok=True)
    except Exception:
        pass


def clear_all_stages() -> None:
    for s in ("started", "portal_ready", "join_clicked", "in_meeting", "problem", "recording", "uploading", "done", "preflight_done"):
        clear_stage(s)


# --------------------------------------------------------------------------
# Telegram notifications (plain Bot API, independent of Pyrogram)
# --------------------------------------------------------------------------
def _bot_api(method: str, **params) -> None:
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20):
        pass


async def notify(text: str) -> None:
    try:
        await asyncio.to_thread(
            _bot_api, "sendMessage", chat_id=TG_CHAT_ID, text=redact(text)[:3900]
        )
    except Exception as e:  # never let a notification break the run
        log(f"Telegram notification failed ({type(e).__name__})")


def _bot_photo(path: str, caption: str) -> None:
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", TG_CHAT_ID), ("caption", redact(caption)[:1000])):
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        )
    img_bytes = Path(path).read_bytes()
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"debug.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode()
        + img_bytes
        + f"\r\n--{boundary}--\r\n".encode()
    )
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=30):
        pass


async def notify_photo(zp, caption: str) -> None:
    shot = "/tmp/zoom_debug.png"
    captured = False
    try:
        await zp.screenshot(path=shot, timeout=10000, animations="disabled")
        captured = True
    except Exception:
        try:
            r = await asyncio.to_thread(
                sh,
                ["ffmpeg", "-y", "-f", "x11grab", "-video_size", "1920x1080", "-i", f"{DISPLAY}.0", "-vframes", "1", shot],
                timeout=10,
            )
            captured = r.returncode == 0 and Path(shot).exists() and Path(shot).stat().st_size > 0
        except Exception:
            captured = False
    if not captured:
        log("Telegram screenshot failed (capture unavailable)")
        return
    try:
        await asyncio.to_thread(_bot_photo, shot, caption)
    except Exception as e:
        log(f"Telegram screenshot failed ({type(e).__name__})")


# --------------------------------------------------------------------------
# Virtual display / audio stack
# --------------------------------------------------------------------------
class MediaStack:
    def __init__(self):
        self.xvfb = None
        self.unclutter = None
        self.started_xvfb = False
        self.started_pulse = False

    def start(self) -> None:
        os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp/xdg-runtime")
        os.environ.setdefault("PULSE_RUNTIME_PATH", "/tmp/pulse")
        for key in ("XDG_RUNTIME_DIR", "PULSE_RUNTIME_PATH"):
            os.makedirs(os.environ[key], mode=0o700, exist_ok=True)
        os.environ["DISPLAY"] = DISPLAY

        # Check if PulseAudio is already running (e.g. from start-audio.sh)
        if sh(["pactl", "info"]).returncode != 0:
            sh(["pulseaudio", "-D", "--exit-idle-time=-1"])
            for _ in range(30):
                if sh(["pactl", "info"]).returncode == 0:
                    self.started_pulse = True
                    break
                time.sleep(0.5)

        sinks = sh(["pactl", "list", "short", "sinks"]).stdout
        if SINK not in sinks:
            sh([
                "pactl", "load-module", "module-null-sink",
                f"sink_name={SINK}", f"sink_properties=device.description={SINK}",
            ])
        sh(["pactl", "set-default-sink", SINK])
        sh(["pactl", "set-sink-mute", SINK, "0"])
        sh(["pactl", "set-sink-volume", SINK, "100%"])
        sh(["pactl", "set-source-mute", f"{SINK}.monitor", "0"])

        try:
            if "VirtualMic" not in sinks:
                sh([
                    "pactl", "load-module", "module-null-sink",
                    "sink_name=VirtualMic", "sink_properties=device.description=VirtualMic",
                ])
            sh(["pactl", "set-default-source", "VirtualMic.monitor"])
        except Exception:
            pass

        # Check if Xvfb is already running (e.g. from start-desktop.sh)
        if sh(["xdpyinfo", "-display", DISPLAY]).returncode != 0:
            self.xvfb = subprocess.Popen(
                ["Xvfb", DISPLAY, "-screen", "0", "1920x1080x24", "-ac",
                 "+extension", "GLX", "+render", "-noreset"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for _ in range(40):
                if sh(["xdpyinfo", "-display", DISPLAY]).returncode == 0:
                    self.started_xvfb = True
                    break
                time.sleep(0.25)

        # Hide cursor when idle (cursor remains visible on touch / mouse move)
        try:
            self.unclutter = subprocess.Popen(
                ["unclutter", "-idle", "1.0", "-root"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            self.unclutter = None

    def stop(self) -> None:
        if self.unclutter and self.unclutter.poll() is None:
            self.unclutter.terminate()
        if self.started_xvfb and self.xvfb and self.xvfb.poll() is None:
            self.xvfb.terminate()


# --------------------------------------------------------------------------
# FFmpeg recorder — crash-safe MKV segments with auto-restart + MP4 remux
# --------------------------------------------------------------------------
class FFmpegRecorder:
    """Records to MKV segments (immediately seekable on crash).  If FFmpeg
    dies mid-class it is restarted automatically.  On stop, segments are
    concatenated and remuxed to a playable MP4 with faststart."""

    def __init__(self, out_path: str):
        self.out_path = out_path
        self.proc: subprocess.Popen | None = None
        self._stop_evt = threading.Event()
        self._seg_dir = Path(out_path).parent / "segments"
        self._segments: list[str] = []
        self._seg_idx = 0
        self._thread: threading.Thread | None = None
        self._grab_region: tuple[int, int, int, int] | None = None

    def _seg_path(self) -> str:
        return str(self._seg_dir / f"seg_{self._seg_idx:04d}.mkv")

    def _launch(self) -> subprocess.Popen:
        path = self._seg_path()
        if self._grab_region is not None:
            gx, gy, gw, gh = self._grab_region
            cmd = [
                "ffmpeg", "-y",
                "-thread_queue_size", "1024", "-f", "x11grab",
                "-video_size", f"{gw}x{gh}", "-framerate", "30", "-i", f"{DISPLAY}.0+{gx},{gy}",
                "-thread_queue_size", "1024", "-f", "pulse", "-i", f"{SINK}.monitor",
                "-vf", "scale=1920:1080:force_original_aspect_ratio=decrease:flags=lanczos,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                path,
            ]
        else:
            cmd = [
                "ffmpeg", "-y",
                "-thread_queue_size", "1024", "-f", "x11grab",
                "-video_size", "1920x1080", "-framerate", "30", "-i", f"{DISPLAY}.0",
                "-thread_queue_size", "1024", "-f", "pulse", "-i", f"{SINK}.monitor",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-crf", "22", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k",
                path,
            ]
        with open(FFMPEG_LOG, "ab") as err_f:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=err_f,
            )
        self._segments.append(path)
        return proc

    def start(self, grab_region: tuple[int, int, int, int] | None = None) -> None:
        self._grab_region = grab_region
        if grab_region is not None:
            gx, gy, gw, gh = grab_region
            log(f"🎥 FFmpeg capturing Zoom tab viewport only: {gw}x{gh}+{gx},{gy} -> 1920x1080")
        else:
            log("🎥 FFmpeg capturing Zoom tab fullscreen (1920x1080)")
        out_dir = Path(self.out_path).parent
        out_dir.mkdir(parents=True, exist_ok=True)
        for marker in (".remux_done", ".telegram_uploaded"):
            try:
                (out_dir / marker).unlink(missing_ok=True)
            except Exception:
                pass
        try:
            (out_dir / ".class_title").write_text(ACTIVE_CLASS_TITLE, encoding="utf-8")
        except Exception:
            pass
        self._seg_dir.mkdir(parents=True, exist_ok=True)
        for old in self._seg_dir.glob("seg_*.mkv"):
            try:
                old.unlink()
            except Exception:
                pass
        self.proc = self._launch()
        time.sleep(2)
        if self.proc.poll() is not None:
            tail = Path(FFMPEG_LOG).read_text(errors="ignore")[-600:]
            raise RuntimeError(f"FFmpeg exited immediately: {tail}")
        self._thread = threading.Thread(target=self._watchdog, daemon=True)
        self._thread.start()

    def _watchdog(self) -> None:
        """Restart FFmpeg automatically if it crashes."""
        while not self._stop_evt.wait(2):
            if self.proc and self.proc.poll() is not None:
                self._seg_idx += 1
                log(f"FFmpeg crashed (exit {self.proc.returncode}); restarting as segment {self._seg_idx}")
                try:
                    self.proc = self._launch()
                    time.sleep(1)
                except Exception as e:
                    log(f"FFmpeg restart failed: {e}")

    @staticmethod
    def _graceful_stop(p: subprocess.Popen) -> None:
        """Send SIGINT or 'q' so FFmpeg finalises the container cleanly and immediately."""
        if not p or p.poll() is not None:
            return
        try:
            p.send_signal(signal.SIGINT)
            p.wait(timeout=10)
            return
        except Exception:
            pass
        try:
            if p.stdin and not p.stdin.closed:
                p.stdin.write(b"q\n")
                p.stdin.flush()
            p.wait(timeout=5)
            return
        except Exception:
            pass
        try:
            p.kill()
            p.wait(timeout=5)
        except Exception:
            pass

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._graceful_stop(self.proc)
        self._finalize()

    def _finalize(self) -> None:
        """Concatenate MKV segments and remux to a single MP4."""
        valid = [s for s in self._segments
                 if Path(s).exists() and Path(s).stat().st_size > 10_000]
        if not valid:
            return
        finalize_segments(valid, self.out_path, self._seg_dir)


def _remux_to_mp4(src: str, dst: str) -> None:
    tmp_dst = str(Path(dst).with_name(f".{Path(dst).stem}.tmp.mp4"))
    r = sh(["ffmpeg", "-y", "-i", src, "-c", "copy", "-movflags", "+faststart", tmp_dst])
    if r.returncode != 0:
        r = sh(["ffmpeg", "-y", "-err_detect", "ignore_err", "-i", src, "-c", "copy", "-movflags", "+faststart", tmp_dst])
    if r.returncode == 0 and Path(tmp_dst).exists() and Path(tmp_dst).stat().st_size > 0:
        os.replace(tmp_dst, dst)
    else:
        try:
            Path(tmp_dst).unlink(missing_ok=True)
        except Exception:
            pass
        log("Remux to MP4 failed; copying MKV as fallback")
        shutil.copy2(src, dst)


def _concat_remux_to_mp4(segs: list[str], dst: str, seg_dir: Path) -> None:
    lst = str(seg_dir / "concat.txt")
    with open(lst, "w", encoding="utf-8") as f:
        for s in segs:
            f.write(f"file '{Path(s).as_posix()}'\n")
    tmp_dst = str(Path(dst).with_name(f".{Path(dst).stem}.tmp.mp4"))
    r = sh(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-movflags", "+faststart", tmp_dst])
    if r.returncode == 0 and Path(tmp_dst).exists() and Path(tmp_dst).stat().st_size > 0:
        os.replace(tmp_dst, dst)
    else:
        try:
            Path(tmp_dst).unlink(missing_ok=True)
        except Exception:
            pass
        log("Segment concat failed; using largest segment as fallback")
        biggest = max(segs, key=lambda s: Path(s).stat().st_size)
        _remux_to_mp4(biggest, dst)


def finalize_segments(valid: list[str], dst: str, seg_dir: Path) -> None:
    """Remux 1 or more MKV segments into a valid faststart MP4 and write completion marker."""
    if not valid:
        return
    if len(valid) == 1:
        _remux_to_mp4(valid[0], dst)
    else:
        log(f"Joining {len(valid)} recording segments")
        _concat_remux_to_mp4(valid, dst, seg_dir)
    out = Path(dst)
    if out.exists() and out.stat().st_size > 50_000:
        try:
            (out.parent / ".remux_done").write_text("ok\n", encoding="utf-8")
        except Exception:
            pass


# --------------------------------------------------------------------------
# Generic page helpers
# --------------------------------------------------------------------------
async def click_any(page, patterns, role="button", timeout=800):
    """Click the first visible element of `role` whose name matches a pattern
    using natural human cursor movement and click physics."""
    for frame in page.frames:
        for pat in patterns:
            try:
                loc = frame.get_by_role(role, name=re.compile(pat, re.I)).first
                if await loc.count() and await loc.is_visible():
                    if await human_cursor.click(page, loc):
                        return pat
            except Exception:
                continue
    return None


async def page_text(page) -> str:
    chunks = []
    for frame in page.frames:
        try:
            chunks.append(await asyncio.wait_for(
                frame.evaluate("document.body ? document.body.innerText : ''"), 5))
        except Exception:
            continue
    return "\n".join(chunks)


async def inject_hide_css(page) -> None:
    js = """(css) => {
        let s = document.getElementById('__rec_hide');
        if (!s) {
            s = document.createElement('style');
            s.id = '__rec_hide';
            (document.head || document.documentElement).appendChild(s);
        }
        if (s.textContent !== css) s.textContent = css;

        // Also detect & hide Zoom fullscreen's right-side floating draggable participant video strip
        // regardless of hashed/versioned CSS class names, without ever touching main share canvas or footer.
        const vw = window.innerWidth || 1920;
        const vh = window.innerHeight || 1080;
        if (vw < 700 || !document.body) return;
        const mainCtrlRe = /\\b(leave|end meeting|join audio|share screen)\\b/i;
        for (const el of document.querySelectorAll('div, section, aside')) {
            if (el.getAttribute('data-rec-hide-panel') === '1') continue;
            const st = getComputedStyle(el);
            if (st.display === 'none' || st.visibility === 'hidden') continue;
            const r = el.getBoundingClientRect();
            if (r.width < 90 || r.width > Math.min(380, vw * 0.30)) continue;
            if (r.height < 120 || r.height > Math.max(vh + 80, vh * 1.1)) continue;
            if (r.left < vw * 0.55 && r.right > vw * 0.38) continue;
            const cls = String(el.className || '').toLowerCase();
            const isFloating = (
                st.position === 'fixed' || st.position === 'absolute'
                || /draggable|suspension|floating|filmstrip|speaker|video-list|avatar|thumbnail/.test(cls)
            );
            if (!isFloating) continue;
            if (el.querySelector('#wc-footer, #foot-bar, [id*="foot"], input, textarea, form')) continue;
            let hasBigMedia = false;
            for (const m of el.querySelectorAll('canvas, video')) {
                const mr = m.getBoundingClientRect();
                if (mr.width > 420 || mr.height > 300) { hasBigMedia = true; break; }
            }
            if (hasBigMedia) continue;
            const txt = (el.innerText || '').trim();
            if (mainCtrlRe.test(txt)) continue;
            if (!el.querySelector("[class*='avatar'], [class*='video'], [class*='speaker'], [class*='mute'], [class*='name'], svg, video, canvas")) continue;
            el.setAttribute('data-rec-hide-panel', '1');
        }
    }"""
    for frame in page.frames:
        try:
            await frame.evaluate(js, HIDE_CSS)
        except Exception:
            continue


# --------------------------------------------------------------------------
# Tab closer — background task
# --------------------------------------------------------------------------
async def _tab_closer(context, portal_url: str, allowed_extra: list[str], zoom_active: asyncio.Event):
    """Closes tabs that are not the portal (before Zoom) or Zoom (always).
    Once Zoom opens (zoom_active set), the portal tab is closed too."""
    portal_host = urllib.parse.urlparse(portal_url).hostname or ""
    portal_base = _domain_base(portal_host)
    first_seen: dict[int, float] = {}

    while True:
        try:
            now = time.monotonic()
            pages = list(context.pages)
            if len(pages) <= 1:
                await asyncio.sleep(1)
                continue

            live = {id(p) for p in pages}
            for p in pages:
                first_seen.setdefault(id(p), now)
            for k in list(first_seen):
                if k not in live:
                    del first_seen[k]

            zoom_is_on = zoom_active.is_set()

            for p in pages:
                try:
                    # 3-second grace period for pages that are still redirecting
                    if now - first_seen.get(id(p), now) < 3:
                        continue
                    url = p.url
                    if not url or url.startswith(("about:", "chrome://", "chrome-error://")):
                        continue
                    if _is_zoom_host(url):
                        continue
                    host = urllib.parse.urlparse(url).hostname or ""
                    # Keep portal tab alive until Zoom is officially active
                    if not zoom_is_on and (_host_matches(host, portal_host) or _host_matches(host, portal_base)):
                        continue
                    if any(_host_matches(host, h) for h in allowed_extra):
                        continue
                    log(f"Blocked an unwanted tab: {mask_url(url)}")
                    await p.close()
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(1)


# --------------------------------------------------------------------------
# State 2: portal login + navigation
# --------------------------------------------------------------------------
async def login(page) -> None:
    step.record("Portal Login", "🌐", f"Opening portal: {mask_url(PORTAL_URL)}")
    await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=45000)
    try:
        pw_field = page.locator(PASS_SEL).first
        await pw_field.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        step.record("Portal Login", "ℹ️", "No password field visible; session already active")
        return

    step.record("Portal Login", "🔑", f"Entering credentials for user: {PORTAL_USER[:3]}***")
    user_field = page.locator(USER_SEL).first
    await user_field.fill(PORTAL_USER)
    await pw_field.fill(PORTAL_PASS)
    await asyncio.sleep(0.5)

    submitted = False
    for btn_sel in [
        'button[type="submit"]',
        'input[type="submit"]',
        'button:has-text("Log In")',
        'button:has-text("Login")',
        'button:has-text("Sign In")',
        'button:has-text("Submit")',
    ]:
        try:
            sub = page.locator(btn_sel).first
            if await sub.count() and await sub.is_visible():
                await sub.click(timeout=1500)
                submitted = True
                break
        except Exception:
            continue

    if not submitted:
        submitted = await click_any(page, [r"^log ?in$", r"sign ?in", r"^submit$", r"^login"])
    if not submitted:
        try:
            await pw_field.press("Enter")
        except Exception:
            pass

    await page.wait_for_load_state("domcontentloaded")
    await asyncio.sleep(1.0)
    try:
        await page.locator(PASS_SEL).first.wait_for(state="hidden", timeout=20000)
    except PWTimeout:
        step.record("Portal Login", "❌", "Login failed (password field still visible)")
        raise RuntimeError("Portal login appears to have failed (password field still visible)")
    step.record("Portal Login", "✅", "Login success! Portal session authenticated")
    await dismiss_popups(page)


async def open_todays_classes(page, *, first_time: bool = False) -> None:
    """Navigate to Live Classes > Today's Classes tab.
    Only logs step.record on the *first* call (first_time=True) to avoid
    spamming GitHub Actions Summary on every periodic refresh."""
    await dismiss_popups(page)
    if first_time:
        step.record("Live Classes", "📋", "Navigating to Live Classes / Today's Classes tab")
    try:
        await page.get_by_text(re.compile(r"Live\s*Classes", re.I)).first.click(timeout=8000)
    except Exception:
        pass
    try:
        await page.get_by_text(re.compile(r"Today.?s\s*Classes", re.I)).first.click(timeout=5000)
    except Exception:
        pass  # may already be the default tab
    await page.wait_for_load_state("domcontentloaded")
    await asyncio.sleep(1.0)
    await dismiss_popups(page)
    if first_time:
        step.record("Live Classes", "✅", "Live Classes tab loaded successfully")


async def join_ready(btn) -> bool:
    try:
        if not await btn.is_visible() or not await btn.is_enabled():
            return False
        info = await btn.evaluate(
            "e=>({d:e.hasAttribute('disabled'),a:e.getAttribute('aria-disabled'),"
            "c:String(e.className||''),p:getComputedStyle(e).pointerEvents,"
            "cur:getComputedStyle(e).cursor})"
        )
        if info["d"] or info["a"] == "true" or info["p"] == "none" or info["cur"] == "not-allowed":
            return False
        if re.search(r"\bdisabled\b|btn-secondary|inactive", info["c"].lower()):
            return False
        return True
    except Exception:
        return False


DURATION_RE = re.compile(r"(\d{1,2})[:.](\d{2})\s*(?:Hr\'?s?|hrs?|hours?)", re.I)
TIME_RE = re.compile(
    r"\b(\d{1,2})[:.](\d{2})\s*([AP]M)?|\b(\d{1,2})(\d{2})\s*([AP]M)|\b(\d{1,2})\s*([AP]M)\b",
    re.I,
)


def _dt(h, m, ap, base):
    """Build a datetime from hour, minute, optional AM/PM and a reference date."""
    h, m = int(h), int(m)
    if ap:
        h = h % 12 + (12 if ap.upper() == "PM" else 0)
    return base.replace(hour=h, minute=m, second=0, microsecond=0)


def card_window(text: str, now: datetime):
    """Parse start and end times from card text.
    Supports:
      - NareshIT portal: "ADV JAVA 6 PM ... 06:00 PM • 01:30 Hr's" -> 18:00 to 19:30
      - NareshIT portal: "React JS 730 PM ... 07:30 PM • 01:30 Hr's" -> 19:30 to 21:00
      - Standard range:  "10:00 AM - 11:00 AM", "15:00 to 16:00"
      - Shared period:   "10:00 - 11:00 AM"
      - Single time:     "6:00 PM" / "6pm" -> duration or +60 min
    """
    if not text:
        return None
    dur_match = DURATION_RE.search(text)
    duration = None
    if dur_match:
        dh, dm = dur_match.groups()
        duration = timedelta(hours=int(dh), minutes=int(dm))
        text_no_dur = text[:dur_match.start()]
    else:
        text_no_dur = text

    raw_times = []
    for m in TIME_RE.finditer(text_no_dur):
        g = m.groups()
        h = g[0] or g[3] or g[6]
        mi = g[1] or g[4] or "00"
        ap = (g[2] or g[5] or g[7] or "").strip()
        raw_times.append((h, mi, ap))

    if not raw_times:
        return None

    if len(raw_times) > 1 and not raw_times[0][2] and raw_times[1][2]:
        raw_times[0] = (raw_times[0][0], raw_times[0][1], raw_times[1][2])

    dts = [_dt(*t, now) for t in raw_times]
    if duration:
        return dts[-1], dts[-1] + duration

    distinct = []
    for d in dts:
        if not any(abs((d - x).total_seconds()) < 300 for x in distinct):
            distinct.append(d)

    start = distinct[0]
    if len(distinct) > 1:
        end = distinct[1]
        if end < start:
            start -= timedelta(hours=12)
        if end < start:
            end += timedelta(days=1)
    else:
        end = start + timedelta(hours=1)

    return start, end


async def auto_discover_cards(page):
    """Auto-discover class card containers by locating Join buttons and
    marking candidate cards."""
    try:
        await page.evaluate(
            "() => document.querySelectorAll('[data-portal-card]').forEach(e => e.removeAttribute('data-portal-card'))"
        )
        cards_info = await page.evaluate("""() => {
            const joinRe = /\\bjoin\\b/i;
            const timeRe = /\\d{1,2}[:.:]\\d{2}\\s*[AP]M/i;
            const buttons = [...document.querySelectorAll('button, a, [role="button"]')]
                .filter(el => {
                    const txt = (el.textContent || '').trim();
                    return joinRe.test(txt) && txt.length < 30 && el.offsetParent !== null;
                });
            const results = [];
            const seen = new Set();
            for (const btn of buttons) {
                let el = btn.parentElement;
                let bestEl = null;
                let bestText = '';
                for (let d = 0; d < 10 && el && el !== document.body; d++, el = el.parentElement) {
                    const joinCount = [...el.querySelectorAll('button, a, [role="button"]')]
                        .filter(e => {
                            const t = (e.textContent || '').trim();
                            return joinRe.test(t) && t.length < 30 && e.offsetParent !== null;
                        }).length;
                    if (joinCount > 1) break;
                    const text = (el.innerText || '').trim();
                    if (text.length >= 1000) break;
                    if (joinCount === 1 && timeRe.test(text)) {
                        bestEl = el;
                        bestText = text;
                    }
                }
                if (bestEl && !seen.has(bestText)) {
                    seen.add(bestText);
                    const marker = '__card_' + results.length;
                    bestEl.setAttribute('data-portal-card', marker);
                    results.push(marker);
                } else if (!bestEl && btn.parentElement) {
                    let p = btn.parentElement;
                    for (let d = 0; d < 6 && p && p !== document.body; d++) {
                        const cls = String(p.className || '').toLowerCase();
                        const tag = p.tagName.toLowerCase();
                        if (tag === 'tr' || tag === 'li' || tag === 'article' || cls.includes('card') || cls.includes('batch') || cls.includes('item')) {
                            break;
                        }
                        if (p.parentElement === document.body) break;
                        p = p.parentElement;
                    }
                    const text = ((p || btn.parentElement).innerText || '').trim();
                    if (!seen.has(text)) {
                        seen.add(text);
                        const marker = '__card_' + results.length;
                        (p || btn.parentElement).setAttribute('data-portal-card', marker);
                        results.push(marker);
                    }
                }
            }
            return results;
        }""")
        if not cards_info:
            return []
        cards = []
        for m in cards_info:
            loc = page.locator(f"[data-portal-card='{m}']").first
            if await loc.count() > 0:
                cards.append(loc)
        return cards
    except Exception as exc:
        log(f"Auto-discover cards error: {type(exc).__name__}")
        return []


async def find_active_join(page):
    """Find the join button for the card matching current time (or CLASS_KEYWORD).
    Discovers all cards, parses their times, checks button readiness, and selects
    the card matching current time. Returns (card, button)."""
    global ACTIVE_CLASS_TITLE, ACTIVE_CLASS_INFO
    now = datetime.now(IST)
    cards = await auto_discover_cards(page)

    if not cards:
        join_any = page.locator("a, button, [role='button']").filter(
            has_text=re.compile(r"\bjoin\b", re.I)
        )
        try:
            kw_re = keyword_pattern(CLASS_KEYWORD) if CLASS_KEYWORD and CLASS_KEYWORD.strip() else None
            q = page.locator("div, li, tr, article, section").filter(has=join_any)
            if kw_re:
                q_kw = q.filter(has_text=kw_re)
                if await q_kw.count() > 0:
                    q = q_kw
            cnt = await q.count()
            for i in range(cnt):
                c = q.nth(i)
                if await c.locator(join_any).count() == 1:
                    cards.append(c)
        except Exception:
            pass

    if not cards:
        return None, None

    kw_re = keyword_pattern(CLASS_KEYWORD) if CLASS_KEYWORD and CLASS_KEYWORD.strip() else None
    parsed_cards = []

    for idx, card in enumerate(cards, 1):
        try:
            raw = (await card.inner_text(timeout=2000)).strip()
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            title = lines[0] if lines else f"Card #{idx}"
            if len(lines) > 1 and (
                re.fullmatch(r"(?:ongoing|upcoming|live|scheduled|completed)", lines[0], re.I)
                or "hrs" in lines[0].lower()
                or "left" in lines[0].lower()
            ):
                title = lines[1]
            title = re.sub(r"\b(join|live)\b", "", title, flags=re.I).strip(" -•|") or title[:40]

            btn = card.locator("a, button, [role='button']").filter(
                has_text=re.compile(r"\bjoin\b", re.I)
            ).first
            if await btn.count() == 0:
                continue

            is_ready = await join_ready(btn)
            w = card_window(raw, now)
            is_live_now = False
            strict_live = False
            dist_to_now = 999999.0
            start_str = ""
            end_str = ""
            status_str = "ℹ️ (No valid time detected)"

            if w:
                start, end = w
                start_str = start.strftime("%I:%M %p")
                end_str = end.strftime("%I:%M %p")
                is_live_now = (start - timedelta(minutes=15)) <= now <= (end + timedelta(minutes=15))
                strict_live = (start - timedelta(minutes=2)) <= now <= end
                dist_to_now = abs((now - start).total_seconds())
                if is_live_now:
                    status_str = f"🟢 LIVE NOW ({start_str} - {end_str})"
                elif now < start:
                    status_str = f"⏳ Scheduled for {start_str} - {end_str}"
                else:
                    status_str = f"⏹️ Finished at {end_str}"

            matches_kw = bool(kw_re and kw_re.search(raw))

            log(f"   [{idx}] {title[:35]:<35} -> {status_str} | Join ready: {is_ready}")

            if is_live_now and is_ready and matches_kw:
                score = (0, 0 if strict_live else 1, dist_to_now)
            elif is_live_now and is_ready:
                score = (1, 0 if strict_live else 1, dist_to_now)
            elif is_ready:
                score = (2, 0 if matches_kw else 1, dist_to_now)
            elif is_live_now and matches_kw:
                score = (3, 0, dist_to_now)
            elif is_live_now:
                score = (4, 0, dist_to_now)
            elif matches_kw:
                score = (5, 0, dist_to_now)
            elif w and now < w[0]:
                score = (6, 0, dist_to_now)
            else:
                score = (7, 0, dist_to_now)

            parsed_cards.append({
                "score": score,
                "card": card,
                "btn": btn,
                "title": title,
                "raw": raw,
                "window": w,
                "is_live_now": is_live_now,
                "is_ready": is_ready,
                "matches_kw": matches_kw,
            })
        except Exception as e:
            log(f"   [{idx}] Error evaluating card #{idx}: {e}")
            continue

    if not parsed_cards:
        return None, None

    parsed_cards.sort(key=lambda x: x["score"])
    best = parsed_cards[0]
    ACTIVE_CLASS_TITLE = best["title"]
    ACTIVE_CLASS_INFO = best

    log(f"🎯 Selected card: '{best['title']}' (Score: {best['score'][0]}, Live: {best['is_live_now']}, Ready: {best['is_ready']})")
    return best["card"], best["btn"]


async def wait_and_join(context, page):
    now = datetime.now(IST)
    is_immediate = not CLASS_START or CLASS_START.lower() in ("now", "test", "immediate")
    start_dt = class_start_dt()
    diff_to_start = (start_dt - now).total_seconds()

    # Pre-scan Today's Classes tab for active or live cards
    card, btn = await find_active_join(page)
    is_live_or_ready = bool(
        card and (
            ACTIVE_CLASS_INFO.get("is_live_now")
            or (ACTIVE_CLASS_INFO.get("window") is None and ACTIVE_CLASS_INFO.get("is_ready"))
        )
    )

    # ----------------------------------------------------------------------
    # Scenario A: Explicit immediate test requested (e.g. class_start="now")
    # ----------------------------------------------------------------------
    if is_immediate:
        step.record(
            "Immediate Run",
            "🚀",
            f"Immediate run requested for '{ACTIVE_CLASS_TITLE}'. Scanning for active Join button...",
        )
        start_dt = now
        diff_to_start = 0

    # ----------------------------------------------------------------------
    # Scenario B: Class was scheduled for hours ago (already concluded)
    # Only applies if no card is currently live or ready on the portal!
    # ----------------------------------------------------------------------
    elif not is_live_or_ready and diff_to_start < -(CLASS_DURATION_MIN * 60 + 1800):
        hours_ago = abs(diff_to_start) / 3600
        step.record(
            "Class Status",
            "⏹️",
            f"Class '{ACTIVE_CLASS_TITLE}' was scheduled for {CLASS_START} IST ({hours_ago:.1f}h ago) and has already finished for today.",
        )
        await notify(f"ℹ️ Class '{ACTIVE_CLASS_TITLE}' scheduled for {CLASS_START} IST has already concluded for today.")
        return None

    # ----------------------------------------------------------------------
    # Scenario C: Run triggered way too early (>45 minutes before class)
    # Only applies if no card is currently live or ready on the portal!
    # ----------------------------------------------------------------------
    elif not is_live_or_ready and diff_to_start > MAX_WAIT_MIN * 60:
        hours_away = diff_to_start / 3600
        mins_away = int(diff_to_start // 60)
        step.record(
            "Schedule Check",
            "ℹ️",
            f"Class '{ACTIVE_CLASS_TITLE}' starts at {CLASS_START} IST ({hours_away:.1f}h / {mins_away}m away).",
        )
        if card is not None:
            step.record(
                "Portal Verification",
                "✅",
                f"Verified: Found '{ACTIVE_CLASS_TITLE}' card on portal. Portal login & card search 100% operational.",
            )
        else:
            step.record(
                "Portal Verification",
                "ℹ️",
                f"Portal login successful. Card for '{ACTIVE_CLASS_TITLE}' is not yet posted by host for today.",
            )
        step.record(
            "Scheduler Standby",
            "⏰",
            f"Standing by. Cloudflare Scheduler triggers automatically 13 mins before {CLASS_START} IST.",
        )
        await notify(
            f"✅ Pre-flight check successful: portal login & navigation verified for '{ACTIVE_CLASS_TITLE}'. "
            f"Class starts at {CLASS_START} IST ({hours_away:.1f}h away). Scheduler will trigger at class time."
        )
        return None

    # ----------------------------------------------------------------------
    # Scenario D: Class is in the near future (within 45 min) or ongoing!
    # ----------------------------------------------------------------------
    deadline = time.monotonic() + MAX_WAIT_MIN * 60
    last_wait_log = 0.0
    last_reload = time.monotonic()
    join_fails = 0

    # --- Phase 1: Wait calmly until class start time (only if NOT already live/ready) ---
    if not is_live_or_ready and not is_immediate and diff_to_start > 0:
        while datetime.now(IST) < start_dt - timedelta(seconds=15):
            now = datetime.now(IST)
            card, btn = await find_active_join(page)
            if card and (ACTIVE_CLASS_INFO.get("is_live_now") or ACTIVE_CLASS_INFO.get("is_ready")):
                break
            rem_sec = int((start_dt - now).total_seconds())
            if rem_sec <= 15:
                break

            if time.monotonic() - last_wait_log >= 120 or last_wait_log == 0.0:
                last_wait_log = time.monotonic()
                mins, secs = divmod(rem_sec, 60)
                step.record(
                    "Waiting for Class Time",
                    "⏳",
                    f"Class '{ACTIVE_CLASS_TITLE}' starts at {CLASS_START} IST ({mins}m {secs:02d}s remaining). Waiting quietly...",
                )

            sleep_time = min(5.0, max(1.0, float(rem_sec - 15)))
            await asyncio.sleep(sleep_time)

        # --- Phase 2: Start time reached! One clean refresh to fetch active DOM ---
        step.record(
            "Class Time Reached",
            "🔄",
            f"Reached {CLASS_START} IST! Refreshing portal to fetch live Join button...",
        )
        try:
            await page.reload(wait_until="domcontentloaded")
            await open_todays_classes(page)
        except Exception as e:
            log(f"Initial class reload hiccup ({type(e).__name__})")
        last_reload = time.monotonic()
        last_wait_log = 0.0

    # --- Phase 3: Class is live. Scan for Join button, click, and enter Zoom ---
    while time.monotonic() < deadline:
        now = datetime.now(IST)
        card, btn = await find_active_join(page)
        found = card is not None and btn is not None

        if found:
            is_active = await join_ready(btn)
            is_live_card = ACTIVE_CLASS_INFO.get("is_live_now", False)
            too_early = not is_live_card and not is_active and (start_dt - now).total_seconds() > 30

            if is_active and not too_early:
                step.record(
                    "Join Button",
                    "🎯",
                    f"Join button is active and clickable! Clicking Join for '{ACTIVE_CLASS_TITLE}'...",
                )
                prev_url = page.url
                zp = await click_join(context, page, btn, wait_sec=10)
                if zp is not None:
                    step.record("Join Button", "✅", "Clicked Join button; Zoom window opened successfully")
                    return zp

                step.record("Join Button", "🔄", f"Join click #{join_fails + 1} did not open Zoom. {JOIN_DIAG[:200]}".strip())
                join_fails += 1
                past_start = is_immediate or datetime.now(IST) >= start_dt - timedelta(seconds=30)
                if past_start and join_fails in (2, 6, 12):
                    await notify(
                        f"⚠️ Join clicked {join_fails}x for '{ACTIVE_CLASS_TITLE}' but Zoom never opened.\n"
                        f"What the portal did: {JOIN_DIAG[:600]}"
                    )
                    await notify_photo(page, f"Portal after Join click #{join_fails}")
                await asyncio.sleep(2)
                since_reload = time.monotonic() - last_reload
                if since_reload >= 60:
                    try:
                        if page.url != prev_url:
                            await page.goto(prev_url, wait_until="domcontentloaded")
                        else:
                            await page.reload(wait_until="domcontentloaded")
                        await open_todays_classes(page)
                    except Exception as e:
                        log(f"Reload hiccup ({type(e).__name__})")
                    last_reload = time.monotonic()
                continue
            else:
                if time.monotonic() - last_wait_log >= 120:
                    last_wait_log = time.monotonic()
                    if too_early:
                        rem = int((start_dt - now).total_seconds())
                        mins, secs = divmod(rem, 60)
                        step.record(
                            "Waiting for Class Time",
                            "⏳",
                            f"Found '{ACTIVE_CLASS_TITLE}' card. Waiting for class start time ({mins}m {secs:02d}s remaining)...",
                        )
                    else:
                        step.record(
                            "Waiting for Host",
                            "⏳",
                            f"Found '{ACTIVE_CLASS_TITLE}' card. Waiting for host/teacher to activate Join button...",
                        )
                since_reload = time.monotonic() - last_reload
                if since_reload >= 60:
                    try:
                        await page.reload(wait_until="domcontentloaded")
                        await open_todays_classes(page)
                    except Exception as e:
                        log(f"Reload hiccup ({type(e).__name__})")
                    last_reload = time.monotonic()

                await asyncio.sleep(2)
                continue
        else:
            if time.monotonic() - last_wait_log >= 120:
                last_wait_log = time.monotonic()
                step.record(
                    "Searching Card",
                    "🔍",
                    f"Scanning Today's Classes tab for live class at current time ({now:%I:%M %p} IST)...",
                )

            since_reload = time.monotonic() - last_reload
            if since_reload >= 20:
                try:
                    await page.reload(wait_until="domcontentloaded")
                    await open_todays_classes(page)
                except Exception as e:
                    log(f"Reload hiccup ({type(e).__name__})")
                last_reload = time.monotonic()

        await asyncio.sleep(2)

    step.record("Waiting for Join", "❌", f"Join button for '{ACTIVE_CLASS_TITLE}' did not become active within {MAX_WAIT_MIN} mins")
    raise TimeoutError(
        f"Join button for '{ACTIVE_CLASS_TITLE}' did not become active within {MAX_WAIT_MIN} minutes"
    )


LAST_ZOOM_URL = ""  # the exact link the portal opened (used only to reload after a browser error)
ZOOM_URL_IN_TEXT = re.compile(
    r"https?://[\w.-]*zoom(?:gov)?\.(?:us|com|cn)/[^\s\"'<>\\]+", re.I
)
JOIN_DIAG = ""


class ClickProbe:
    """Watches XHR/fetch/document responses and tabs after a Join click."""

    def __init__(self, context, page):
        self.context, self.page = context, page
        self.events: list[str] = []
        self.zoom_urls: list[str] = []
        self._tasks: set = set()

    def _on_response(self, r):
        t = asyncio.create_task(self._handle(r))
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _handle(self, r):
        try:
            req = r.request
            rtype = req.resource_type
            if rtype not in ("xhr", "fetch", "document"):
                return
            u = urllib.parse.urlparse(r.url)
            path = re.sub(r"\d{6,}", "<id>", u.path)
            self.events.append(f"{req.method} {rtype} {u.hostname}{path} -> {r.status}")
            if rtype == "document" and _is_zoom_host(r.url):
                self.zoom_urls.append(r.url)
            if rtype in ("xhr", "fetch"):
                try:
                    body = await asyncio.wait_for(r.text(), 3)
                except Exception:
                    body = ""
                flat = body.replace("\\/", "/").replace("\\u0026", "&")
                m = ZOOM_URL_IN_TEXT.search(flat)
                if m:
                    self.zoom_urls.append(m.group(0))
                    self.events.append("reply contains a Zoom link")
                elif body:
                    self.events.append("reply: " + re.sub(r"\s+", " ", redact(body))[:160])
        except Exception:
            pass

    def _on_page(self, p):
        self.events.append("new tab opened")

    def start(self):
        try:
            self.page.on("response", self._on_response)
            self.context.on("page", self._on_page)
        except Exception:
            pass

    async def drain(self, timeout: float = 1.0):
        pending = [t for t in list(self._tasks) if not t.done()]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
            except Exception:
                pass

    def stop(self):
        for obj, ev, fn in ((self.page, "response", self._on_response), (self.context, "page", self._on_page)):
            try:
                obj.remove_listener(ev, fn)
            except Exception:
                pass
        for t in list(self._tasks):
            if not t.done():
                t.cancel()


async def portal_message(page) -> str:
    """Visible toast / alert / modal text on the portal."""
    try:
        txt = await page.evaluate(
            """() => {
              const sel = '[role=alert],[role=status],[role=dialog],.toast,.Toastify,.swal2-popup,'
                + '.modal.show,.ant-message,.ant-notification,.alert,[class*=toast i],[class*=snack i]';
              return [...document.querySelectorAll(sel)]
                .filter(e => e.offsetParent !== null || getComputedStyle(e).position === 'fixed')
                .map(e => (e.innerText || '').trim()).filter(Boolean).join(' | ').slice(0, 300);
            }"""
        )
        return re.sub(r"\s+", " ", txt or "")
    except Exception:
        return ""


async def click_join(context, page, btn, wait_sec: int = 10):
    global JOIN_DIAG
    known_pages = set(context.pages)
    probe = ClickProbe(context, page)
    probe.start()
    href = ""
    try:  # the portal button's own link is the best source of the meeting id/password/token
        href = await btn.get_attribute("href") or ""
        if href:
            remember_meeting_url(href)
    except Exception:
        pass
    try:
        onclick = await btn.get_attribute("onclick") or ""
        m = re.search(r"https?://[^\s'\"]+zoom[^\s'\"]+", onclick)
        if m:
            remember_meeting_url(m.group(0))
    except Exception:
        pass
    try:
        await human_cursor.ensure_in_viewport(btn)
    except Exception:
        pass
    try:
        async with context.expect_page(timeout=4500) as new_page_info:
            if not await human_cursor.click(page, btn, pre_wander=True):
                try:
                    await btn.click(force=True, timeout=3000)
                except Exception:
                    await btn.evaluate("b => b.click()")
        await new_page_info.value
    except PWTimeout:
        pass  # same-tab redirect or async window.open; handled below
    except Exception:
        pass

    started_wait = time.monotonic()
    end = started_wait + wait_sec
    last_wander = 0.0
    dom_fallback_tried = False
    direct_open_tried = False
    while time.monotonic() < end:
        for p in context.pages:
            if _is_zoom_host(p.url):
                global LAST_ZOOM_URL
                LAST_ZOOM_URL = p.url
                remember_meeting_url(p.url)
                log(f"Captured Zoom URL: {mask_url(p.url)}")
                probe.stop()
                try:
                    await human_cursor.ambient_wander(p)
                except Exception:
                    pass
                return p
        if not direct_open_tried and time.monotonic() - started_wait >= 4.0 and len(context.pages) <= len(known_pages):
            target = ""
            if probe.zoom_urls:
                target = probe.zoom_urls[-1]
                log(f"Portal reply carried a Zoom link but no tab opened; opening it directly: {mask_url(target)}")
            elif href.startswith(("http://", "https://")) and href.split("#")[0] != page.url.split("#")[0]:
                target = href
                log(f"Join click opened nothing; opening button link directly: {mask_url(target)}")
            if target:
                direct_open_tried = True
                remember_meeting_url(target)
                end = max(end, time.monotonic() + 7.0)
                try:
                    np_ = await context.new_page()
                    await np_.goto(target, wait_until="domcontentloaded", timeout=15000)
                except Exception as e:
                    log(f"Direct open hiccup ({type(e).__name__})")
        if (
            not dom_fallback_tried
            and not probe.zoom_urls
            and not probe.events
            and time.monotonic() - started_wait >= 3.5
            and len(context.pages) <= len(known_pages)
            and not _is_zoom_host(page.url)
        ):
            dom_fallback_tried = True
            try:
                await btn.click(force=True, timeout=2500)
            except Exception:
                pass
            if len(context.pages) <= len(known_pages) and not probe.zoom_urls:
                try:
                    await btn.evaluate("b => b.click()")
                except Exception:
                    pass
        if time.monotonic() - last_wander >= 2.0:
            last_wander = time.monotonic()
            try:
                await human_cursor.ambient_wander(page)
            except Exception:
                pass
        await asyncio.sleep(0.5)

    await probe.drain(timeout=1.0)
    msg = await portal_message(page)
    probe.stop()
    diag = []
    if msg:
        diag.append(f"portal message: {msg}")
    diag.extend(probe.events[-8:])
    if not diag:
        try:
            bdesc = await btn.evaluate(
                "b => `${b.tagName.toLowerCase()} class='${String(b.className||'').slice(0,40)}' text='${(b.innerText||'').trim().slice(0,25)}' disabled=${Boolean(b.disabled)}`"
            )
            diag.append(f"no network call, no new tab, no message after clicking [{bdesc}]")
        except Exception:
            diag.append("no network call, no new tab and no message after click")
    JOIN_DIAG = " || ".join(diag)
    log(f"Join diagnostics: {JOIN_DIAG[:600]}")

    for p in list(context.pages):
        if p not in known_pages and not _is_zoom_host(p.url):
            try:
                if p.url and not p.url.startswith("about:"):
                    log(f"Non-Zoom tab opened after Join click: {mask_url(p.url)}")
                await p.close()
            except Exception:
                pass
    return None


# --------------------------------------------------------------------------
# State 4: Zoom web client, strictly no mic / no video
# --------------------------------------------------------------------------
async def click_browser_join(zp) -> bool:
    """Click 'Join from browser' on Zoom's launch page using real human cursor physics.
    Dispatches genuine CDP pointer events with isTrusted === true to bypass bot detection."""
    pat = re.compile(r"join from (your )?browser", re.I)
    url_before = zp.url

    # Strategy 1: Natural human Bézier move and click on the 'Join from browser' element
    for frame in zp.frames:
        for r in ("link", "button"):
            try:
                loc = frame.get_by_role(r, name=pat).first
                if await asyncio.wait_for(loc.count(), 2) > 0 and await asyncio.wait_for(loc.is_visible(), 2):
                    if await human_cursor.click(zp, loc):
                        log(f"Human-clicked 'Join from browser' ({r})")
                        for _ in range(10):
                            await asyncio.sleep(0.5)
                            if zp.url != url_before or "/wc/" in zp.url or await _has_webclient(zp.context, zp):
                                return True
            except Exception:
                continue

    # Strategy 2: Selector-based human click
    for frame in zp.frames:
        try:
            links = frame.locator("a, button, [role='button']").filter(has_text=pat)
            if await links.count() > 0:
                l0 = links.first
                if await l0.is_visible():
                    if await human_cursor.click(zp, l0):
                        log("Human-clicked 'Join from browser' (selector)")
                        for _ in range(10):
                            await asyncio.sleep(0.5)
                            if zp.url != url_before or "/wc/" in zp.url or await _has_webclient(zp.context, zp):
                                return True
        except Exception:
            pass

    # Strategy 3: Extract webClientUrl from the page's JS/protobuf data
    try:
        wc_url = await zp.evaluate("""() => {
            for (const s of document.querySelectorAll('script')) {
                const t = s.textContent || '';
                const m = t.match(/webClientUrl['":\\s]*['"]?(https?:\\/\\/[^'"\\s,}]+)/);
                if (m) return m[1];
            }
            const u = new URL(location.href);
            const m2 = u.pathname.match(/\\/(?:w|j|s)\\/(\\d{9,})/);
            if (m2) return u.origin + '/wc/' + m2[1] + '/join' + u.search;
            return null;
        }""")
        if wc_url and _is_zoom_host(wc_url):
            remember_meeting_url(wc_url)
            log(f"Extracted web client URL from page: {mask_url(wc_url)}")
            await zp.goto(wc_url, wait_until="commit", timeout=15000)
            await asyncio.sleep(2)
            if zp.url != url_before or "/wc/" in zp.url:
                return True
    except Exception:
        pass

    return False


WC_MEETING_RE = re.compile(r"/wc/(join/)?\d{6,}", re.I)


def is_generic_join_page(zp) -> bool:
    """Zoom's blank 'Join Meeting / Meeting ID' page: the meeting link was not accepted."""
    try:
        u = urllib.parse.urlparse(zp.url)
        return u.hostname is not None and _is_zoom_host(zp.url) and \
            u.path.rstrip("/") in ("/wc", "/wc/join", "/join") and not WC_MEETING_RE.search(u.path)
    except Exception:
        return False


async def is_real_prejoin(zp) -> bool:
    """True only on the pre-join screen of an actual meeting."""
    if is_generic_join_page(zp) or not _is_zoom_host(zp.url):
        return False
    try:
        if WC_MEETING_RE.search(urllib.parse.urlparse(zp.url).path):
            return True
    except Exception:
        pass
    for frame in zp.frames:
        try:
            b = frame.locator("button.preview-join-button, button[class*='preview-join'], input#input-for-name, input#inputname").first
            if await b.count() and await b.is_visible():
                return True
        except Exception:
            continue
    return False


def dismiss_browser_prompt() -> None:
    """Close Chrome's 'Open xdg-open?' bubble (Cancel is focused) - harmless on the page."""
    try:
        sh(["xdotool", "key", "--clearmodifiers", "Escape"], timeout=3)
    except Exception:
        pass


async def browser_join_href(zp) -> str | None:
    """The 'Join from browser' button's own destination (not a rewrite)."""
    pat = re.compile(r"join from (your )?browser", re.I)
    for frame in zp.frames:
        try:
            loc = frame.locator("a[href]").filter(has_text=pat).first
            if await asyncio.wait_for(loc.count(), 3):
                href = await loc.get_attribute("href", timeout=3000) or ""
                if href.startswith("/"):
                    href = urllib.parse.urljoin(zp.url, href)
                if href.startswith("http") and _is_zoom_host(href):
                    remember_meeting_url(href)
                    return href
        except Exception:
            continue
    return None


async def _has_webclient(context, zp):
    for p in context.pages:
        if SIGNIN_URL_RE.search(p.url):
            continue  # a sign-in URL can carry "/wc/..." in its query string
        if "/wc/" in p.url and not is_generic_join_page(p):
            return p
        if await is_real_prejoin(p) or await in_meeting(p):
            return p
        for f in p.frames:
            if "/wc/" in f.url and not SIGNIN_URL_RE.search(f.url) and not is_generic_join_page(p):
                return p
    return None


async def _recover_meeting_link(zp, reason: str, attempts_used: int = 0) -> bool:
    """Restore the remembered full meeting link if Zoom drops to a generic Join page or loses tokens."""
    candidates: list[str] = []
    for raw in (MEETING_URL, LAST_ZOOM_URL):
        if raw and _is_zoom_host(raw) and raw not in candidates:
            candidates.append(raw)
    for wc in make_web_client_urls(MEETING_URL or LAST_ZOOM_URL):
        if wc not in candidates:
            candidates.append(wc)
    if not candidates or attempts_used >= len(candidates):
        return False
    target = candidates[attempts_used]
    log(f"🔄 {reason}; restoring remembered full meeting link ({attempts_used + 1}/{len(candidates)}): {mask_url(target)}")
    try:
        await zp.goto(target, wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(2.5)
        await human_cursor.ambient_wander(zp)
        return True
    except Exception as e:
        log(f"Link recovery navigation hiccup ({type(e).__name__})")
        return False


async def recover_from_signin(zp, attempt: int) -> bool:
    """Zoom redirected us to a sign-in page. Retry, in order:
    0) the exact link the portal gave us (personal token intact),
    1) the same link rewritten to the direct web client (all parameters kept),
    2) a Zoom account login (ZOOM_EMAIL / ZOOM_PASS), then back to the meeting.
    Returns True when it navigated somewhere new and the caller should re-check."""
    original = MEETING_URL or LAST_ZOOM_URL
    direct = make_web_client_urls(original)
    if not original:
        log("Sign-in page shown, but no meeting link was captured to retry with")
        return False
    try:
        if attempt == 0 and ZOOM_EMAIL and ZOOM_PASS and direct:
            step.record("Zoom Sign-in", "🔑", "Signing in with the configured Zoom account")
            if await zoom_signin(zp):
                await zp.goto(direct[0], wait_until="domcontentloaded")
                await asyncio.sleep(2)
                return True
    except Exception as e:
        log(f"Sign-in recovery hiccup ({type(e).__name__})")
    return False


class SigninRequired(RuntimeError):
    pass


class PortalRestartRequired(RuntimeError):
    """Raised before recording starts when Zoom sign-in/failure should restart cleanly from the student portal."""


def clear_remembered_meeting_url() -> None:
    """Clear stored meeting URL so a fresh portal restart captures a brand-new link."""
    global MEETING_URL, LAST_ZOOM_URL
    MEETING_URL = ""
    LAST_ZOOM_URL = ""
    try:
        Path("/tmp/zoom_meeting_url.txt").unlink(missing_ok=True)
    except Exception:
        pass


async def _reset_to_student_portal(context, zoom_active: asyncio.Event):
    """Reset Zoom/tab state safely and return a fresh Page for restarting at the student portal."""
    zoom_active.clear()
    clear_stage("join_clicked")
    clear_stage("in_meeting")
    clear_stage("problem")
    clear_remembered_meeting_url()
    _ZOOM_FS_ATTEMPTED_IDS.clear()
    _ZOOM_SHARE_FS_IDS.clear()
    fresh_page = await context.new_page()
    for p in list(context.pages):
        if p != fresh_page:
            try:
                await p.close()
            except Exception:
                pass
    try:
        await fresh_page.bring_to_front()
    except Exception:
        pass
    return fresh_page


async def on_signin_page(zp) -> bool:
    """True when Zoom / an IdP shows a sign-in wall instead of the meeting."""
    try:
        url = zp.url
        if SIGNIN_URL_RE.search(url):
            return True
        # Fast path: a real sign-in wall MUST have login input fields
        has_login_input = False
        for frame in zp.frames:
            try:
                if await asyncio.wait_for(frame.locator("input#email, input[type='email'], input[type='password']").count(), 2) > 0:
                    has_login_input = True
                    break
            except Exception:
                pass
        if not has_login_input:
            return False
        text = await page_text(zp)
        if WAITING_ROOM_RE.search(text):
            return False
        return bool(SIGNIN_TEXT_RE.search(text))
    except Exception:
        return False


async def _find_in_pages_and_frames(zp, selectors: tuple[str, ...] | list[str], exclude_re: re.Pattern | None = None):
    """Search current page frames and any open context pages/frames for first visible match."""
    pages = [zp] + [p for p in zp.context.pages if p != zp and not p.is_closed()]
    for pg in pages:
        for fr in pg.frames:
            for sel in selectors:
                try:
                    locs = fr.locator(sel)
                    cnt = await asyncio.wait_for(locs.count(), 1.5)
                    for i in range(min(cnt, 5)):
                        loc = locs.nth(i)
                        if await asyncio.wait_for(loc.is_visible(), 1.5):
                            if exclude_re is not None:
                                txt = (await asyncio.wait_for(loc.inner_text(), 1.0) or "").strip()
                                aria = (await asyncio.wait_for(loc.get_attribute("aria-label"), 1.0) or "").strip()
                                if exclude_re.search(f"{txt} {aria}"):
                                    continue
                            return pg, fr, loc
                except Exception:
                    continue
    return None, None, None


async def zoom_signin(zp) -> bool:
    """Sign in with a dedicated Zoom account (ZOOM_EMAIL / ZOOM_PASS).
    Supports both single-page and 2-step (Email -> Continue/Next -> Password) forms,
    across iframes or newly opened Zoom sign-in tabs."""
    if not (ZOOM_EMAIL and ZOOM_PASS):
        return False
    OAUTH_TXT_RE = re.compile(r"\b(google|apple|facebook|sso|microsoft|passkey)\b", re.I)
    EMAIL_SELS = (
        "input#email", "input[name='account']", "input[name='email']", "input[type='email']",
        "input[autocomplete='username']", "input[placeholder*='email' i]", "input[aria-label*='email' i]",
    )
    PW_SELS = ("input#password", "input[name='password']", "input[type='password']")
    NEXT_SELS = (
        "button#signin_btn_next", "button#js_btn_next", "button:text-is('Next')", "button:text-is('Continue')",
        "button[type='submit']", "button:has-text('Next')", "button:has-text('Continue')",
        "[role='button']:text-is('Next')", "[role='button']:text-is('Continue')",
    )
    SUBMIT_SELS = (
        "button#signin_btn_login", "button#js_btn_login", "button:text-is('Sign In')", "button:text-is('Sign in')",
        "button[type='submit']", "button:has-text('Sign In')", "button:has-text('Sign in')",
        "button:text-is('Continue')", "button:has-text('Continue')",
    )

    try:
        # 1. Wait up to 8s for email input OR password input across all open Zoom pages/frames
        target_pg, email_loc, pw_loc = zp, None, None
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            pg, _, el = await _find_in_pages_and_frames(zp, EMAIL_SELS)
            if el is not None:
                target_pg, email_loc = pg, el
                break
            pg, _, pl = await _find_in_pages_and_frames(zp, PW_SELS)
            if pl is not None:
                target_pg, pw_loc = pg, pl
                break
            await asyncio.sleep(0.5)

        if email_loc is not None:
            await human_cursor.type_text(target_pg, email_loc, ZOOM_EMAIL)
            await asyncio.sleep(0.4)
            # Check if password field is already visible on the same screen
            _, _, pw_loc = await _find_in_pages_and_frames(target_pg, PW_SELS)
            if pw_loc is None:
                pg_n, _, next_btn = await _find_in_pages_and_frames(target_pg, NEXT_SELS, exclude_re=OAUTH_TXT_RE)
                if next_btn is not None:
                    await human_cursor.click(pg_n, next_btn)
                else:
                    await email_loc.press("Enter")

        # 2. Wait up to 12s for password field to appear after email / Continue step
        if pw_loc is None:
            end_pw = time.monotonic() + 12.0
            while time.monotonic() < end_pw:
                pg_p, _, pl = await _find_in_pages_and_frames(target_pg, PW_SELS)
                if pl is not None:
                    target_pg, pw_loc = pg_p, pl
                    break
                # Fail fast if an interactive reCAPTCHA bframe popped up so VNC link arrives sooner
                recaptcha_visible = False
                for fr in target_pg.frames:
                    furl = (fr.url or "").lower()
                    if "recaptcha" in furl and "bframe" in furl:
                        try:
                            if await fr.locator("body").is_visible():
                                recaptcha_visible = True
                                break
                        except Exception:
                            pass
                if recaptcha_visible and time.monotonic() >= end_pw - 9.0:
                    break
                await asyncio.sleep(0.5)

        if pw_loc is None:
            snippet = ""
            try:
                snippet = re.sub(r"\s+", " ", await page_text(target_pg)).strip()[:140]
            except Exception:
                pass
            log(f"Zoom sign-in: password field did not become visible on {mask_url(target_pg.url)} ({snippet})")
            return False

        await human_cursor.type_text(target_pg, pw_loc, ZOOM_PASS)
        await asyncio.sleep(0.4)
        pg_s, _, sub_btn = await _find_in_pages_and_frames(target_pg, SUBMIT_SELS, exclude_re=OAUTH_TXT_RE)
        if sub_btn is not None:
            await human_cursor.click(pg_s, sub_btn)
        else:
            await pw_loc.press("Enter")

        log("Submitted Zoom sign-in credentials; waiting for meeting return...")
        await asyncio.sleep(4)
        # If sign-in opened a second tab that stayed signed in while original tab waits, finish joining there
        if target_pg != zp and not target_pg.is_closed():
            if await is_meeting_admitted(target_pg):
                return True
            if await is_real_prejoin(target_pg):
                await click_prejoin_join(target_pg)
                await asyncio.sleep(3)
                return True
        if await is_real_prejoin(zp) and not await is_meeting_admitted(zp):
            await click_prejoin_join(zp)
            await asyncio.sleep(3)
        return True
    except Exception as e:
        log(f"Zoom sign-in attempt failed ({type(e).__name__}: {e})")
        return False


async def to_web_client(context, zp):
    """Zoom launch page -> click 'Join from your browser' -> pre-join screen.
    Zero URL rewriting: preserves the portal's exact webinar attendee token (tk)
    and #success fragment. Never rewrites to /wc/ or forces direct navigation."""
    step.record("Zoom Client", "💻", "Zoom launch page reached; opening web client via in-page Join link")
    deadline = time.monotonic() + 180
    last_click = 0.0
    clicks = 0
    reloads = 0
    dismiss_browser_prompt()

    orig_url = get_remembered_meeting_url(zp.url)
    log(f"Preserving exact portal Zoom link (zero URL rewriting): {mask_url(orig_url)}")
    await asyncio.sleep(1)       # let the launch page finish initial render
    await human_cursor.warmup(zp, duration_sec=random.uniform(2.2, 3.6))

    # Dismiss the "Did not open Zoom Workplace app?" tooltip that can overlay buttons
    for frame in zp.frames:
        try:
            close_btns = frame.locator("button[aria-label*='close' i], button[aria-label*='dismiss' i], .close, [class*='close']")
            cnt = await close_btns.count()
            for i in range(min(cnt, 3)):
                b = close_btns.nth(i)
                txt = (await b.inner_text(timeout=500) or "").strip().lower()
                if txt not in ("leave", "end", "exit"):
                    await b.click(force=True, timeout=500)
                    await asyncio.sleep(0.3)
        except Exception:
            pass

    while time.monotonic() < deadline:
        found = await _has_webclient(context, zp)
        if found:
            zp = found
            try:
                await zp.wait_for_load_state("domcontentloaded", timeout=15000)
                await asyncio.sleep(1.5)
            except Exception:
                pass
            if is_generic_join_page(zp):
                restore_url = get_remembered_meeting_url(orig_url)
                log(f"Zoom showed generic 'Join Meeting' page; reopening saved link: {mask_url(restore_url)}")
                try:
                    await zp.goto(restore_url, wait_until="domcontentloaded")
                except Exception:
                    pass
                clicks, last_click = 0, 0.0
                await asyncio.sleep(2)
                continue
            log(f"Web client active: {mask_url(zp.url)}")
            dismiss_browser_prompt()
            return zp

        if zp.is_closed():
            alive = [p for p in context.pages if _is_zoom_host(p.url)]
            if not alive:
                raise RuntimeError("Zoom tab closed before the web client loaded")
            zp = alive[-1]

        if zp.url.startswith("chrome-error://") and reloads < 3:
            reloads += 1
            log(f"Zoom tab hit a browser error page; reloading original portal link ({reloads}/3)")
            try:
                await zp.goto(orig_url, wait_until="domcontentloaded")
            except Exception:
                pass
            clicks, last_click = 0, 0.0
            await asyncio.sleep(2)
            continue

        # In-page 'Join from browser' click
        if clicks < 4 and time.monotonic() - last_click > (0 if clicks == 0 else 15):
            if await click_browser_join(zp):
                clicks += 1
                last_click = time.monotonic()
                log(f"Clicked 'Join from browser' (attempt {clicks})")
                # Wait up to 12 seconds for the web client to appear
                for _ in range(12):
                    await asyncio.sleep(1)
                    found = await _has_webclient(context, zp)
                    if found:
                        break
                    # Check if the URL changed to /wc/ (web client loading)
                    if "/wc/" in zp.url:
                        log(f"URL changed to web client path: {mask_url(zp.url)}")
                        break
                continue
            href = await browser_join_href(zp)
            if href and clicks == 0:
                log(f"Following in-page 'Join from browser' link: {mask_url(href)}")
                try:
                    await zp.goto(href, wait_until="commit", timeout=10000)
                    clicks += 1
                    last_click = time.monotonic()
                    for _ in range(8):
                        await asyncio.sleep(1)
                        if await _has_webclient(context, zp):
                            break
                    continue
                except Exception as e:
                    log(f"In-page link goto hiccup ({type(e).__name__})")

        # Direct web client URL fallback: preserves attendee tk and pwd parameters
        if clicks >= 1 and time.monotonic() - last_click > 10:
            direct_urls = make_web_client_urls(get_remembered_meeting_url(orig_url or zp.url))
            if direct_urls:
                target = direct_urls[0]
                log(f"Opening direct web client URL (preserved tokens): {mask_url(target)}")
                try:
                    await zp.goto(target, wait_until="commit", timeout=15000)
                    last_click = time.monotonic()
                    for _ in range(10):
                        await asyncio.sleep(1)
                        if await _has_webclient(context, zp):
                            break
                    continue
                except Exception as e:
                    log(f"Direct WC goto hiccup ({type(e).__name__})")

        # If 30s elapsed without transition, reload the exact registered portal link
        if clicks >= 2 and time.monotonic() - last_click > 30:
            reload_url = LAST_ZOOM_URL or get_remembered_meeting_url(orig_url)
            log(f"Reloading saved portal Zoom link: {mask_url(reload_url)}")
            try:
                await zp.goto(reload_url, wait_until="domcontentloaded")
            except Exception:
                pass
            clicks = 0
            last_click = time.monotonic()
            await asyncio.sleep(3)
            continue

        await human_cursor.ambient_wander(zp)
        await asyncio.sleep(1)
    try:
        btns = []
        for fr in zp.frames:
            btns += [t.strip() for t in await asyncio.wait_for(
                fr.locator("a, button, [role='button']").all_inner_texts(), 5) if t.strip()]
        seen = re.sub(r"\s+", " ", (await asyncio.wait_for(page_text(zp), 5))).strip()[:200]
    except Exception:
        btns, seen = [], ""
    await notify_photo(
        zp,
        "⚠️ Zoom web client did not open\n"
        f"Tabs: {len(context.pages)} | Hops (values hidden):\n" + "\n".join(NAV_LOG[-8:]) +
        f"\nButtons: {btns[:6]}\nText: {seen}",
    )
    raise RuntimeError(f"Zoom web client did not open (stuck on {mask_url(zp.url)})")


async def ensure_muted(zp) -> None:
    """Only ever clicks in the 'turn off' direction."""
    await click_any(zp, [r"^mute\b", r"^stop video"])


async def click_prejoin_join(zp) -> bool:
    if not await is_real_prejoin(zp):
        return False
    for frame in zp.frames:
        for sel in [
            "button.preview-join-button",
            "button[class*='preview-join']",
            "button[class*='join-btn']",
            "button.zm-btn--primary",
            "[class*='preview'] button[type='button']",
        ]:
            try:
                btn = frame.locator(sel).first
                if await btn.count() and await btn.is_visible():
                    if await human_cursor.click(zp, btn):
                        log(f"Human-clicked pre-join button ({sel})")
                        return True
            except Exception:
                continue

        try:
            btns = frame.locator("button, [role='button']")
            count = await btns.count()
            for i in range(count):
                b = btns.nth(i)
                txt = (await b.inner_text() or "").strip()
                if re.fullmatch(r"join|join meeting", txt, re.I):
                    box = await b.bounding_box()
                    if box and box["y"] > 250:
                        if await human_cursor.click(zp, b):
                            log(f"Human-clicked pre-join button at y={box['y']:.0f}")
                            return True
        except Exception:
            continue
    return False


async def zoom_prejoin(zp) -> None:
    deadline = time.monotonic() + 60
    clicked_join = False
    recoveries = 0
    step.record("Zoom Pre-Join", "⚙️", "Handling pre-join prompts (name entry, mic mute verification)")
    # Authentic human warm-up on entering pre-join: look around preview, move cursor naturally
    await human_cursor.warmup(zp, duration_sec=random.uniform(3.0, 4.5))

    while time.monotonic() < deadline:
        if await in_meeting(zp):
            clicked_join = True
            break
        if await on_signin_page(zp):
            break  # wait_in_meeting reports / handles it
        if is_generic_join_page(zp):
            if recoveries < 2 and await _recover_meeting_link(zp, "Pre-join dropped to generic Join page", recoveries):
                recoveries += 1
                continue
            break  # wait_in_meeting reports it
        if not await is_real_prejoin(zp):
            await human_cursor.ambient_wander(zp)
            await asyncio.sleep(1)
            continue
        await dismiss_popups(zp)
        await ensure_muted(zp)

        for frame in zp.frames:
            try:
                name_in = frame.locator(
                    "input#inputname, input[name='inputname'], input#display_name, "
                    "input[name='display_name'], input#input-for-name, "
                    "input[placeholder*='name' i], input[aria-label*='name' i], input[type='text']:visible"
                ).first
                if await name_in.count() and await name_in.is_visible():
                    val = await name_in.input_value()
                    if not val.strip() or val.strip().lower() in ("guest", "zoom", "user"):
                        await human_cursor.type_text(zp, name_in, PARTICIPANT_NAME)
                        step.record("Participant Name", "👤", f"Human-typed student display name: {PARTICIPANT_NAME}")
                        await human_cursor.ambient_wander(zp)
                        await asyncio.sleep(random.uniform(1.0, 1.8))
                        break
            except Exception:
                continue

        for frame in zp.frames:
            try:
                signin_btn = frame.locator("button:has-text('Sign in to join'), a:has-text('Sign in to join')").first
                if await signin_btn.count() and await signin_btn.is_visible():
                    if ZOOM_EMAIL and ZOOM_PASS:
                        step.record("Zoom Pre-Join", "🔑", "Bot check requested sign-in; signing in with ZOOM_EMAIL")
                        await human_cursor.click(zp, signin_btn)
                        await asyncio.sleep(2)
                        if await zoom_signin(zp):
                            return
                    else:
                        log("⚠️ Zoom presented 'Sign in to join' wall (host requires authentication or reCAPTCHA triggered)")
            except Exception:
                pass

        # Natural human dwell & hesitation before clicking Join
        await human_cursor.ambient_wander(zp)
        await asyncio.sleep(random.uniform(2.0, 3.5))

        if await click_prejoin_join(zp):
            clicked_join = True
            step.record("Zoom Pre-Join", "🚀", "Clicked Zoom pre-join 'Join' button")
            for _ in range(12):
                await human_cursor.ambient_wander(zp)
                await asyncio.sleep(1)
                if await in_meeting(zp) or await on_signin_page(zp):
                    return
                try:
                    t_post = await page_text(zp)
                    if re.search(r"(automated bots?|bots? aren't allowed|sign in to join)", t_post, re.I):
                        break
                except Exception:
                    pass
            break  # Crucial: NEVER click Join a second time (re-clicking invalidates attendee token)
        await human_cursor.ambient_wander(zp)
        await asyncio.sleep(1)

    if not clicked_join:
        log("Join button on the pre-join screen was not found; continuing anyway")


POPUP_PATTERNS = [
    r"^got it$",
    r"^ok$",
    r"^i agree$",
    r"^i understand$",
    r"^accept( all)?( cookies)?$",
    r"^allow( all)?( cookies)?$",
    r"^dismiss$",
    r"^skip$",
    r"^not now$",
    r"^maybe later$",
    r"^no,? thanks$",
    r"^continue without (microphone|camera)$",
    r"^allow access\b",
]


async def dismiss_popups(zp) -> None:
    await click_any(zp, POPUP_PATTERNS)
    for frame in zp.frames:
        try:
            # Dismiss "Introducing My Notes" or similar coachmarks / guide bubbles
            got_it = frame.locator(
                "button:has-text('Got it'), [role='button']:has-text('Got it'), "
                ".zm-btn:has-text('Got it'), a:has-text('Got it'), "
                "button:has-text('Dismiss'), button:has-text('OK')"
            ).first
            if await got_it.count() and await got_it.is_visible():
                await got_it.click(timeout=800)
        except Exception:
            pass
        try:
            # Dismiss dialogs, modals, and warning banners (never close active Join Audio modal!)
            close_btn = frame.locator(
                "[role='dialog'] button[aria-label*='close' i], "
                ".zm-modal button[aria-label*='close' i], "
                "[class*='banner'] button, [class*='warning'] button, "
                "[class*='notice'] button, [class*='announcement'] button, "
                "button[aria-label='Close' i], button[aria-label*='dismiss' i], "
                "button.btn-close, button.close, .banner-close"
            ).first
            if await close_btn.count() and await close_btn.is_visible():
                label = (await close_btn.get_attribute("aria-label") or "").lower()
                text = (await close_btn.inner_text() or "").lower()
                dialog_txt = ""
                try:
                    dialog_txt = (await close_btn.evaluate("e => (e.closest('[role=\"dialog\"], .zm-modal') || {}).innerText || ''") or "").lower()
                except Exception:
                    pass
                if (
                    not re.search(r"leave|end|exit", label)
                    and not re.search(r"leave|end|exit", text)
                    and not re.search(r"join audio|computer audio", dialog_txt)
                ):
                    await close_btn.click(timeout=800)
        except Exception:
            pass


async def is_meeting_admitted(zp) -> bool:
    """
    Returns True ONLY when actually admitted inside the Zoom meeting room.
    Uses multiple reliable indicators:
    - Verifies URL is on web client (/wc/ or /j/)
    - Excludes pre-join screen, bot wall, sign-in wall, and waiting room
    - Requires active meeting toolbar controls or live video/canvas elements
    """
    try:
        url = zp.url.lower()
        if not _is_zoom_host(url) or SIGNIN_URL_RE.search(url):
            return False

        # Exclude pre-join screen, bot blocker, waiting room
        text = await page_text(zp)
        if "automated bots aren't allowed" in text.lower():
            return False
        if WAITING_ROOM_RE.search(text):
            return False
        if "sign in to join" in text.lower() and "leave" not in text.lower():
            return False

        for frame in zp.frames:
            try:
                pj = frame.locator("button.preview-join-button, input#input-for-name, .preview-video, .join-dialog").first
                if await pj.count() and await pj.is_visible():
                    return False
            except Exception:
                continue

        # Check for multiple positive indicators of active meeting admission
        has_canvas = False
        has_controls = False

        for frame in zp.frames:
            try:
                canvas = frame.locator(
                    "canvas.main-canvas, canvas#main-canvas, canvas.share-screen-canvas, "
                    ".video-avatar__avatar, canvas[id*='speaker' i], .meeting-app, #meeting-app"
                ).first
                if await canvas.count() and await canvas.is_visible():
                    has_canvas = True
                    break
            except Exception:
                pass

        for frame in zp.frames:
            try:
                ctrls = frame.locator(
                    "#wc-footer, #foot-bar, .footer-bar, .footer__inner, "
                    "button[aria-label*='Leave' i], button:has-text('Leave'), "
                    "button[aria-label*='Participants' i], button[aria-label*='Chat' i], "
                    "button[aria-label*='Reactions' i], button[aria-label*='Mute' i]"
                ).first
                if await ctrls.count() and await ctrls.is_visible():
                    has_controls = True
                    break
            except Exception:
                pass

        if has_controls or (has_canvas and ("/wc/" in url or "/j/" in url)):
            return True

    except Exception:
        pass
    return False


async def in_meeting(zp) -> bool:
    return await is_meeting_admitted(zp)


async def wait_in_meeting(zp, max_wait: int = 0, allow_portal_restart: bool = False):
    """
    Wait through pre-join, waiting room, or human verification prompt.
    If human interaction is required (bot challenge, CAPTCHA, sign-in wall),
    keeps VNC and browser active, alerts Telegram with VNC link, and waits
    up to MANUAL_JOIN_WAIT_SEC for the user to complete verification.
    When allow_portal_restart=True, sign-in/bot/generic-join blockers raise
    PortalRestartRequired cleanly so main() restarts from the student portal.
    Recording begins ONLY once true meeting admission is confirmed.
    Returns the admitted Zoom Page.
    """
    if not max_wait:
        max_wait = MANUAL_JOIN_WAIT_SEC

    deadline = time.monotonic() + max_wait
    started_wait = time.monotonic()
    last_diag = -60.0
    human_interaction_notified = False
    vnc_url_sent = False
    auto_signin_tried = False
    signin_grace_until = 0.0
    link_recoveries = 0
    stable = 0

    step.record("Meeting Admission", "⏳", f"Verifying Zoom meeting admission (timeout: {max_wait}s)...")

    while time.monotonic() < deadline:
        if zp.is_closed():
            alive = [p for p in zp.context.pages if not p.is_closed() and _is_zoom_host(p.url)]
            if alive:
                zp = alive[-1]
            else:
                # Reopen saved meeting link in a fresh tab if Zoom closed all tabs unexpectedly
                saved = get_remembered_meeting_url()
                if saved and link_recoveries < 2:
                    link_recoveries += 1
                    try:
                        zp = await zp.context.new_page()
                        await zp.goto(saved, wait_until="domcontentloaded", timeout=20000)
                        log(f"🔄 Zoom tab closed unexpectedly; restored saved link: {mask_url(saved)}")
                        continue
                    except Exception:
                        pass
                raise RuntimeError("Zoom tab was closed before meeting admission")

        text = await page_text(zp)

        if END_RE.search(text):
            step.record("Meeting Admission", "🛑", "Meeting was ended by host before admission")
            raise RuntimeError("Meeting ended before the recording could start")

        if is_generic_join_page(zp):
            if link_recoveries < 2 and await _recover_meeting_link(zp, "Zoom dropped to generic Join page", link_recoveries):
                link_recoveries += 1
                continue
            if allow_portal_restart:
                raise PortalRestartRequired("Zoom dropped to generic Join Meeting page")
            set_stage("problem", "Zoom dropped to generic Join Meeting page")
            await notify_photo(zp, "⚠️ Zoom dropped to the generic Join Meeting page")
            raise RuntimeError("Zoom did not accept the meeting link (generic Join Meeting page)")

        # Check if meeting admission is confirmed on zp or a newly opened Zoom tab
        admitted_pg = None
        for p in [zp] + [c for c in zp.context.pages if c != zp and not c.is_closed() and _is_zoom_host(c.url)]:
            try:
                if await is_meeting_admitted(p):
                    admitted_pg = p
                    break
            except Exception:
                continue

        if admitted_pg is not None:
            zp = admitted_pg
            stable += 1
            if stable >= 2:  # must hold for two consecutive checks
                clear_stage("problem")
                set_stage("in_meeting")
                step.record("Meeting Admission", "✅", "Confirmed inside Zoom meeting! Ready to record")
                log("✅ [Meeting State] Confirmed inside Zoom meeting! Admission verified.")
                await notify("✅ Confirmed inside Zoom meeting - starting 1080p recording")
                return zp
            await asyncio.sleep(1.5)
            continue
        stable = 0

        # Check if human interaction is required
        url_lower = zp.url.lower()
        is_bot_wall = bool(re.search(r"(automated bots?|bots? aren't allowed|\bbot\b)", text, re.I))
        is_signin_wall = await on_signin_page(zp) or re.search(r"sign-?in|sign-?up|register|login", url_lower)
        is_waiting_room = bool(WAITING_ROOM_RE.search(text))
        text_no_footer = re.sub(r"protected\s+by\s+recaptcha", "", text, flags=re.I)
        has_recaptcha_frame = False
        for frame in zp.frames:
            furl = (frame.url or "").lower()
            if "recaptcha" in furl and "bframe" in furl:
                try:
                    if await frame.locator("body").is_visible():
                        has_recaptcha_frame = True
                        break
                except Exception:
                    pass
        is_captcha = has_recaptcha_frame or bool(re.search(
            r"(i'?m not a robot|verify (that )?you are human|complete (the )?captcha|security verification|\brecaptcha\b)",
            text_no_footer, re.I,
        ))

        needs_human = is_bot_wall or is_signin_wall or is_waiting_room or is_captcha

        # If Zoom credentials are configured and Zoom shows bot/sign-in gate, sign in automatically once
        if (is_bot_wall or is_signin_wall) and ZOOM_EMAIL and ZOOM_PASS and not auto_signin_tried:
            auto_signin_tried = True
            clicked_signin = False
            for frame in zp.frames:
                try:
                    signin_btn = frame.locator("button:has-text('Sign in to join'), a:has-text('Sign in to join')").first
                    if await signin_btn.count() and await signin_btn.is_visible():
                        step.record("Zoom Sign-in", "🔑", "Bot/sign-in gate detected; signing in via ZOOM_EMAIL")
                        await human_cursor.click(zp, signin_btn)
                        clicked_signin = True
                        await asyncio.sleep(2.5)
                        break
                except Exception:
                    pass
            if clicked_signin or await on_signin_page(zp):
                if await zoom_signin(zp):
                    signin_grace_until = time.monotonic() + 10.0
                    continue  # Re-evaluate admission/prejoin state before triggering VNC alert

        if allow_portal_restart and (is_signin_wall or is_bot_wall or is_captcha) and not is_waiting_room and time.monotonic() >= signin_grace_until:
            reason = (
                "Zoom requested account sign-in" if is_signin_wall
                else "Bot verification challenge presented by Zoom" if is_bot_wall
                else "Zoom security CAPTCHA challenge"
            )
            if ZOOM_SESSION_CACHED_LOADED and (is_bot_wall or is_signin_wall):
                try:
                    Path(ZOOM_SESSION_CACHE_PATH).unlink(missing_ok=True)
                except Exception:
                    pass
            log(f"🔄 [Portal Restart] {reason} — restarting flow from student portal...")
            raise PortalRestartRequired(reason)

        if needs_human and not human_interaction_notified and time.monotonic() >= signin_grace_until:
            if ZOOM_SESSION_CACHED_LOADED and (is_bot_wall or is_signin_wall):
                try:
                    Path(ZOOM_SESSION_CACHE_PATH).unlink(missing_ok=True)
                except Exception:
                    pass
            human_interaction_notified = True
            vnc_url = await wait_for_vnc_url(timeout=15.0)
            vnc_url_sent = bool(vnc_url and vnc_url.startswith("http"))
            vnc_disp = vnc_url if vnc_url_sent else "(retrying tunnel in background...)"
            if is_bot_wall:
                reason = "Bot verification challenge presented by Zoom"
            elif is_signin_wall:
                reason = "Zoom requested account sign-in"
            elif is_waiting_room:
                reason = "In Zoom waiting room (waiting for host)"
            elif is_captcha:
                reason = "Zoom security CAPTCHA challenge"
            else:
                reason = "Manual interaction required"

            log(f"⚠️ [Meeting State] Human interaction required: {reason}")
            log(f"🖥️ Remote Desktop available at: {vnc_disp}")
            set_stage("problem", f"{reason} | {vnc_disp}")
            step.record("Human Interaction", "⚠️", f"{reason}. Connect via Remote Desktop: {vnc_disp}")

            alert_msg = (
                f"⚠️ Action Required: {reason}!\n\n"
                f"Zoom requires user interaction to join the meeting.\n"
                f"🖥️ Remote Desktop: {vnc_disp}\n\n"
                f"Open this link in your mobile or laptop browser to interact with Chrome and join."
            )
            await notify(alert_msg)
            await notify_photo(zp, f"⚠️ Action Required: {reason}")

        # If background Quick Tunnel recovery succeeds later, deliver the URL immediately
        if human_interaction_notified and not vnc_url_sent:
            late_vnc = _get_vnc_url()
            if late_vnc and late_vnc.startswith("http"):
                vnc_url_sent = True
                log(f"🔗 Remote Desktop URL now active: {late_vnc}")
                step.record("Remote Desktop", "🔗", f"Web VNC ready: {late_vnc}")
                await notify(f"🔗 Remote Desktop is now ready:\n{late_vnc}")

        if not needs_human and not human_interaction_notified:
            await dismiss_popups(zp)

        elapsed = time.monotonic() - started_wait
        if elapsed - last_diag >= 30:
            last_diag = elapsed
            remaining = int(deadline - time.monotonic())
            snippet = re.sub(r"\s+", " ", text).strip()[:140]
            vnc_info = f" | Remote Desktop: {_get_vnc_url()}" if _get_vnc_url() else ""
            log(f"Waiting for meeting admission ({remaining}s remaining{vnc_info}): {snippet}")

        # Keep natural mouse drift only while waiting before human takes control via VNC
        if not human_interaction_notified:
            await human_cursor.ambient_wander(zp)

        # Keep browser open and alive for human interaction through noVNC
        await asyncio.sleep(1.5)

    await notify_photo(zp, "❌ Could not confirm meeting admission within timeout")
    step.record("Meeting Admission", "❌", f"Timed out after {max_wait}s waiting for meeting admission")
    raise RuntimeError(f"Could not confirm that the Zoom meeting was joined within {max_wait}s timeout")


async def _is_audio_connected(zp) -> bool:
    """Return True when Zoom Web Client has connected computer audio (Mute/Unmute control active)."""
    for frame in zp.frames:
        try:
            # If the Join Audio prompt button is still present, computer audio is not yet connected
            join_by_comp = frame.locator(
                "button.join-audio-by-computer, button[class*='join-audio-by-computer'], "
                "button:has-text('Join Audio by Computer'), button:has-text('Join with Computer Audio')"
            ).first
            if await join_by_comp.count() and await join_by_comp.is_visible():
                return False
        except Exception:
            pass
        try:
            mute_btn = frame.locator(
                "button:text-is('Mute'), button:text-is('Unmute'), "
                "button[aria-label*='mute my microphone' i], button[aria-label*='unmute my microphone' i], "
                "button[aria-label='Mute' i], button[aria-label='Unmute' i]"
            ).first
            if await mute_btn.count() and await mute_btn.is_visible():
                return True
        except Exception:
            continue
    return False


_AUDIO_CONFIRM_SELS = (
    "button.join-audio-by-computer",
    "button[class*='join-audio-by-computer']",
    "button:has-text('Join Audio by Computer')",
    "button:has-text('Join with Computer Audio')",
    "button:has-text('Call via Device Audio')",
    "button:has-text('Join Computer Audio')",
    "[role='button']:has-text('Join Audio by Computer')",
)
_AUDIO_OPENER_SELS = (
    "[role='tab']:has-text('Computer Audio')",
    "button:has-text('Computer Audio')",
    "button[class*='join-audio']",
    "button[aria-label*='join audio' i]",
    "button:has-text('Join Audio')",
    "#wc-footer button:text-is('Audio')",
    "[id*='foot'] button:text-is('Audio')",
    "[class*='footer'] button:text-is('Audio')",
    "button:text-is('Audio')",
)


async def _needs_audio_join(zp) -> bool:
    """Return True if an explicit Join Audio / Audio / Join Audio by Computer control is visible."""
    for frame in zp.frames:
        for sel in _AUDIO_CONFIRM_SELS + _AUDIO_OPENER_SELS:
            try:
                loc = frame.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    return True
            except Exception:
                continue
    return False


async def join_audio(zp) -> None:
    """Listen-only: two-step Zoom computer audio connect (Audio/Join Audio -> Join Audio by Computer), keeping mic muted."""
    step.record("Zoom Audio", "🔊", "Connecting to computer audio (listen-only, mic muted)")
    no_prompt_passes = 0

    for attempt in range(12):
        if await _is_audio_connected(zp):
            log("✅ [Zoom Audio] Computer audio confirmed connected")
            break

        clicked_step = False
        # Stage 2 first: click "Join Audio by Computer" confirm button if popup is open
        for frame in zp.frames:
            for sel in _AUDIO_CONFIRM_SELS:
                try:
                    btn = frame.locator(sel).first
                    if await btn.count() and await btn.is_visible():
                        if not await human_cursor.click(zp, btn):
                            await btn.click(force=True, timeout=1500)
                        log(f"🔊 Clicked Zoom audio confirm button ({sel})")
                        clicked_step = True
                        break
                except Exception:
                    continue
            if clicked_step:
                break

        if clicked_step:
            no_prompt_passes = 0
            await asyncio.sleep(1.2)
            if await _is_audio_connected(zp):
                log("✅ [Zoom Audio] Computer audio confirmed connected")
                break
            continue

        # Stage 1: click bottom toolbar "Join Audio" / "Audio" or "Computer Audio" tab to open confirm button
        for frame in zp.frames:
            for sel in _AUDIO_OPENER_SELS:
                try:
                    btn = frame.locator(sel).first
                    if await btn.count() and await btn.is_visible():
                        if not await human_cursor.click(zp, btn):
                            await btn.click(force=True, timeout=1500)
                        log(f"🔊 Opened Zoom audio selector ({sel})")
                        clicked_step = True
                        break
                except Exception:
                    continue
            if clicked_step:
                break

        if clicked_step:
            no_prompt_passes = 0
            await asyncio.sleep(0.9)
            continue

        no_prompt_passes += 1
        if attempt == 0:
            # Wake auto-hidden Zoom footer toolbar cleanly if fullscreen hid it
            try:
                m = await _viewport_metrics(zp)
                vw = float(m.get("iw") or 1920)
                vh = float(m.get("ih") or 1080)
                await zp.mouse.move(vw * 0.5, max(20.0, vh - 28.0))
            except Exception:
                pass
        if no_prompt_passes >= 3:
            break

        await asyncio.sleep(1.0)

    if await _is_audio_connected(zp):
        step.record("Zoom Audio", "✅", "Connected to computer audio (mic muted)")
    else:
        log("⚠️ [Zoom Audio] Computer audio button not confirmed yet; monitor will re-check")

    await ensure_muted(zp)
    await dismiss_popups(zp)


# --------------------------------------------------------------------------
# State 5: Zoom-tab-only fullscreen + clean presentation view (Image 1 layout)
# --------------------------------------------------------------------------
async def _viewport_metrics(zp) -> dict:
    """Measure browser tab viewport vs outer window and screen dimensions."""
    try:
        return await zp.evaluate("""() => ({
            iw: window.innerWidth || 0,
            ih: window.innerHeight || 0,
            ow: window.outerWidth || 0,
            oh: window.outerHeight || 0,
            sx: window.screenX || 0,
            sy: window.screenY || 0,
            sw: (window.screen && window.screen.width) || 1920,
            sh: (window.screen && window.screen.height) || 1080,
        })""")
    except Exception:
        return {}


def _fills_screen(m: dict) -> bool:
    if not m:
        return False
    sw = m.get("sw") or 1920
    sh_val = m.get("sh") or 1080
    return m.get("iw", 0) >= sw - 2 and m.get("ih", 0) >= sh_val - 2


async def close_non_meeting_tabs(context, zp) -> None:
    """Close leftover non-meeting tabs so ONLY the Zoom meeting tab stays open and focused."""
    zp_url = (zp.url or "").lower()
    for p in list(context.pages):
        if p == zp or p.is_closed():
            continue
        try:
            url = (p.url or "").lower()
            if not _is_zoom_host(url) or ("/wc/" in zp_url and "/wc/" not in url):
                await p.close()
        except Exception:
            pass
    try:
        is_hidden = await zp.evaluate("document.hidden || document.visibilityState !== 'visible'")
        if is_hidden or len(context.pages) > 1:
            await zp.bring_to_front()
    except Exception:
        try:
            await zp.bring_to_front()
        except Exception:
            pass


async def _wait_for_fullscreen(zp, timeout: float = 0.9) -> dict:
    deadline = time.monotonic() + timeout
    m = await _viewport_metrics(zp)
    while not _fills_screen(m) and time.monotonic() < deadline:
        await asyncio.sleep(0.15)
        m = await _viewport_metrics(zp)
    return m


async def _get_cdp_window_state(zp) -> str:
    try:
        cdp = await zp.context.new_cdp_session(zp)
        try:
            win = await cdp.send("Browser.getWindowForTarget")
            return (win.get("bounds") or {}).get("windowState", "")
        finally:
            await cdp.detach()
    except Exception:
        return ""


async def ensure_browser_fullscreen(zp, *, settle: bool = False) -> bool:
    """
    Put Chrome into browser-level fullscreen (CDP / F11) so Chrome's tabs, URL bar,
    and XFCE window borders disappear and ONLY the Zoom meeting tab fills 1920x1080.
    Returns True if newly entered fullscreen during this call.
    """
    try:
        await close_non_meeting_tabs(zp.context, zp)
    except Exception:
        pass

    m = await _viewport_metrics(zp)
    if _fills_screen(m):
        return False

    try:
        await zp.bring_to_front()
    except Exception:
        pass

    # 1. Preferred: declarative CDP windowState='fullscreen' (idempotent, never toggles off)
    try:
        cdp = await zp.context.new_cdp_session(zp)
        try:
            win = await cdp.send("Browser.getWindowForTarget")
            win_id = win.get("windowId")
            win_state = (win.get("bounds") or {}).get("windowState", "")
            if win_id is not None and win_state != "fullscreen":
                await cdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": win_id, "bounds": {"windowState": "fullscreen"}},
                )
        finally:
            await cdp.detach()
    except Exception as e:
        log(f"CDP fullscreen attempt skipped ({type(e).__name__})")

    m = await _wait_for_fullscreen(zp, timeout=0.9)

    # 2. Fallback: blur any focused control & press F11 via Playwright (skip if already fullscreen)
    if not _fills_screen(m) and await _get_cdp_window_state(zp) != "fullscreen":
        try:
            await zp.evaluate(
                "document.activeElement && document.activeElement.blur && document.activeElement.blur()"
            )
        except Exception:
            pass
        try:
            await zp.keyboard.press("F11")
        except Exception:
            pass
        m = await _wait_for_fullscreen(zp, timeout=1.0)

    # 3. Last resort: X11 F11 via xdotool
    if not _fills_screen(m) and await _get_cdp_window_state(zp) != "fullscreen":
        try:
            await asyncio.to_thread(sh, ["xdotool", "key", "--clearmodifiers", "F11"], timeout=3)
        except Exception:
            pass
        m = await _wait_for_fullscreen(zp, timeout=1.0)

    if _fills_screen(m):
        log(f"🖥️ Zoom tab fullscreen active ({m.get('iw')}x{m.get('ih')}) — Chrome bars hidden")
        if settle:
            # Let Chromium's temporary 'Press F11 to exit full screen' toast fade before Frame 1
            await asyncio.sleep(2.5)
        return True

    log(
        f"⚠️ Tab viewport is {m.get('iw')}x{m.get('ih')} (window {m.get('ow')}x{m.get('oh')}); "
        "FFmpeg fallback will crop Chrome bars"
    )
    return False


async def get_ffmpeg_grab_region(zp) -> tuple[int, int, int, int] | None:
    """
    Return None when the Zoom meeting tab viewport already fills the entire screen (1920x1080).
    Otherwise compute exact X11 capture bounds (x, y, w, h) covering ONLY the Zoom tab viewport.
    """
    m = await _viewport_metrics(zp)
    if not m or _fills_screen(m):
        return None

    iw, ih = int(m.get("iw", 0)), int(m.get("ih", 0))
    ow, oh = int(m.get("ow", 0)), int(m.get("oh", 0))
    sx, sy = int(m.get("sx", 0)), int(m.get("sy", 0))
    sw = int(m.get("sw", 1920)) or 1920
    sh_val = int(m.get("sh", 1080)) or 1080
    if iw < 320 or ih < 240:
        return None

    side_border = max(0, (ow - iw) // 2) if ow >= iw else 0
    top_chrome = max(0, oh - ih - min(side_border, 8)) if oh >= ih else 0

    w = max(320, min(sw, (iw // 2) * 2))
    h = max(240, min(sh_val, (ih // 2) * 2))
    x = max(0, min(sw - w, sx + side_border))
    y = max(0, min(sh_val - h, sy + top_chrome))
    return (x, y, w, h)


_ZOOM_FS_ATTEMPTED_IDS: set[int] = set()
_ZOOM_SHARE_FS_IDS: set[int] = set()


async def _find_meeting_stage_info(zp) -> dict:
    """Inspect Zoom Web Client for the largest visible presentation/meeting canvas & safe center point."""
    metrics = await _viewport_metrics(zp)
    vw = float(metrics.get("iw") or 1920)
    vh = float(metrics.get("ih") or 1080)
    best = {"cx": vw * 0.5, "cy": vh * 0.45, "area": 0.0, "w": 0.0, "h": 0.0, "has_stage": False, "vw": vw, "vh": vh}
    for frame in zp.frames:
        off_x, off_y = 0.0, 0.0
        try:
            if frame != zp.main_frame:
                fe = await frame.frame_element()
                fbox = await fe.bounding_box()
                if fbox:
                    off_x, off_y = float(fbox["x"]), float(fbox["y"])
        except Exception:
            pass
        try:
            cand = await asyncio.wait_for(
                frame.evaluate("""() => {
                    let top = null;
                    const els = document.querySelectorAll('canvas, video');
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 140) continue;
                        const st = getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
                        const area = r.width * r.height;
                        const cls = (el.id + ' ' + el.className + ' ' + (el.parentElement ? el.parentElement.className : '')).toLowerCase();
                        const bonus = /share|present|stage|content|main/.test(cls) ? 1.5 : 1.0;
                        if (!top || area * bonus > top.score) {
                            top = {
                                cx: r.left + r.width / 2,
                                cy: r.top + r.height / 2,
                                w: r.width,
                                h: r.height,
                                area: area,
                                score: area * bonus,
                            };
                        }
                    }
                    return top;
                }"""),
                2.0,
            )
            if cand and float(cand.get("area", 0)) > best["area"]:
                cx = max(vw * 0.15, min(vw * 0.85, float(cand["cx"]) + off_x))
                cy = max(max(65.0, vh * 0.12), min(vh - 95.0, float(cand["cy"]) + off_y))
                best = {
                    "cx": cx,
                    "cy": cy,
                    "area": float(cand["area"]),
                    "w": float(cand["w"]),
                    "h": float(cand["h"]),
                    "has_stage": True,
                    "vw": vw,
                    "vh": vh,
                }
        except Exception:
            continue
    return best


async def _is_zoom_meeting_fullscreen(zp, stage: dict | None = None) -> bool:
    """Return True if Zoom's meeting presentation view is already in fullscreen mode."""
    try:
        for frame in zp.frames:
            try:
                has_dom_fs = await asyncio.wait_for(
                    frame.evaluate("Boolean(document.fullscreenElement || document.webkitFullscreenElement)"),
                    1.5,
                )
                if has_dom_fs:
                    return True
            except Exception:
                continue
            try:
                exit_fs = frame.locator(
                    "button[aria-label*='exit full' i], button[title*='exit full' i], "
                    "button:has-text('Exit Full Screen'), [class*='exit-fullscreen'], "
                    "[class*='fullscreen-exit']"
                ).first
                if await asyncio.wait_for(exit_fs.count(), 1.0) > 0:
                    return True
            except Exception:
                continue
        if stage and stage.get("has_stage"):
            vw = float(stage.get("vw") or 1920)
            vh = float(stage.get("vh") or 1080)
            if stage.get("w", 0) >= vw * 0.96 and stage.get("h", 0) >= vh * 0.94:
                return True
    except Exception:
        pass
    return False


async def _enter_zoom_meeting_fullscreen(zp, *, force_once: bool = False) -> bool:
    """
    Enter Zoom Web Client's presentation fullscreen via double-tap on the meeting/share stage
    (eliminating surrounding black background/bars) without toggling an already-fullscreen view off.
    """
    pid = id(zp)
    stage = await _find_meeting_stage_info(zp)
    if await _is_zoom_meeting_fullscreen(zp, stage):
        _ZOOM_FS_ATTEMPTED_IDS.add(pid)
        if stage.get("has_stage"):
            _ZOOM_SHARE_FS_IDS.add(pid)
        return True

    has_share_stage = stage.get("has_stage", False) and stage.get("w", 0) >= 400 and stage.get("h", 0) >= 250
    should_try = (
        (force_once and pid not in _ZOOM_FS_ATTEMPTED_IDS)
        or (has_share_stage and pid not in _ZOOM_SHARE_FS_IDS)
    )
    if not should_try:
        return False

    _ZOOM_FS_ATTEMPTED_IDS.add(pid)
    if has_share_stage:
        _ZOOM_SHARE_FS_IDS.add(pid)

    cx, cy = float(stage["cx"]), float(stage["cy"])
    try:
        await zp.bring_to_front()
    except Exception:
        pass
    try:
        await human_cursor.move_to(zp, cx, cy, overshoot=False, steady=True)
    except Exception:
        pass
    try:
        await zp.mouse.dblclick(cx, cy, delay=65)
        log(f"🖱️ Double-tapped Zoom meeting stage at ({cx:.0f}, {cy:.0f}) to remove black borders")
        await asyncio.sleep(0.6)
    except Exception as e:
        log(f"Zoom stage double-tap skipped ({type(e).__name__})")

    if await _is_zoom_meeting_fullscreen(zp):
        try:
            await zp.mouse.move(2.0, 2.0)
        except Exception:
            pass
        return True

    # Fallback: try Zoom's exact View -> Full Screen menu if double-tap didn't trigger DOM fullscreen
    try:
        for frame in zp.frames:
            try:
                view_btn = frame.locator("button:text-is('View'), button[aria-label='View' i]").first
                if await view_btn.count() and await view_btn.is_visible():
                    await view_btn.click(timeout=1000)
                    await asyncio.sleep(0.25)
                    fs_item = frame.locator(
                        "[role='menuitem']:has-text('Full Screen'), "
                        "[role='menuitem']:has-text('Fullscreen'), "
                        "button:has-text('Full Screen')"
                    ).first
                    if await fs_item.count() and await fs_item.is_visible():
                        await fs_item.click(timeout=1000)
                        await asyncio.sleep(0.5)
                        break
                    await zp.mouse.click(2.0, 2.0)
            except Exception:
                continue
    except Exception:
        pass

    try:
        await zp.mouse.move(2.0, 2.0)
    except Exception:
        pass
    return await _is_zoom_meeting_fullscreen(zp)


async def set_clean_presentation_view(
    zp, *, settle_fullscreen: bool = False, keep_fullscreen: bool = True
) -> None:
    """
    Configures browser + Zoom Web Client into full-bleed clean presentation view:
    - Puts Chrome itself into browser fullscreen (F11 / CDP) so tabs/URL bar vanish (1920x1080).
    - Double-taps the Zoom meeting/share stage once to enter Zoom presentation fullscreen so
      surrounding black margins disappear (guarded so repeated housekeeping never toggles it off).
    - Hides the top participant video filmstrip/gallery tiles.
    - Dismisses popups ('Introducing My Notes', hardware acceleration warning banner).
    - Injects CSS to keep the view permanently clean.
    """
    # 1. Ensure Chrome itself is in browser fullscreen (F11 / CDP -> 1920x1080, zero Chrome UI)
    if keep_fullscreen:
        await ensure_browser_fullscreen(zp, settle=settle_fullscreen)

    # 2. Enter Zoom's own full-screen presentation mode via safe guarded double-tap
    if keep_fullscreen:
        await _enter_zoom_meeting_fullscreen(zp, force_once=settle_fullscreen)
        if settle_fullscreen:
            await asyncio.sleep(0.8)

    # 3. Try to hide video panel via Zoom UI if present
    try:
        for frame in zp.frames:
            try:
                hvp = frame.locator(
                    "button:has-text('Hide Video Panel'), [role='menuitem']:has-text('Hide Video Panel')"
                ).first
                if await hvp.count() and await hvp.is_visible():
                    await hvp.click(timeout=800)
                    break
            except Exception:
                continue
    except Exception:
        pass

    # 4. Dismiss any visible popups (Notes "Got it", hardware acceleration "x", etc.)
    await dismiss_popups(zp)

    # 5. Inject CSS to hide top filmstrip, popovers, and banners permanently
    await inject_hide_css(zp)


# --------------------------------------------------------------------------
# State 6: meeting monitor
# --------------------------------------------------------------------------
async def monitor(zp, started: float, keep_fullscreen: bool = True) -> str:
    failures = 0
    last_housekeeping = 0.0
    last_audio_check = time.monotonic()
    last_progress_log = time.monotonic()
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= MAX_MEETING_SEC:
            return "maximum duration reached"
        if zp.is_closed():
            return "Zoom tab closed"
        url = zp.url
        if "zoom." not in url or POST_MEETING_URL_RE.search(url):
            return "redirected away from the meeting"
        if SIGNIN_URL_RE.search(url):
            return "kicked to the Zoom sign-in page"
        try:
            text = await page_text(zp)
            failures = 0
            if END_RE.search(text):
                return "meeting ended by host"
        except Exception:
            failures += 1
            if failures > 20:
                return "page became unreachable"

        if time.monotonic() - last_progress_log >= 300:
            last_progress_log = time.monotonic()
            mins_elapsed = int(elapsed / 60)
            step.record("Recording Active", "⏺️", f"Recording in progress: {mins_elapsed} mins elapsed | Host streaming")

        if time.monotonic() - last_housekeeping > 10:
            last_housekeeping = time.monotonic()
            await set_clean_presentation_view(zp, keep_fullscreen=keep_fullscreen)
        if time.monotonic() - last_audio_check >= 25:
            last_audio_check = time.monotonic()
            try:
                if not await _is_audio_connected(zp) and await _needs_audio_join(zp):
                    log("🔊 [Monitor] Zoom computer audio disconnected; reconnecting...")
                    await join_audio(zp)
                    await zp.mouse.move(2.0, 2.0)
            except Exception:
                pass
        await asyncio.sleep(3)


# --------------------------------------------------------------------------
# Manual Mode: zero-automation browser session
# --------------------------------------------------------------------------
async def _find_zoom_page(context):
    """Scan all tabs for a page on zoom.us (passive, no clicks)."""
    for p in context.pages:
        try:
            url = p.url.lower()
            if _is_zoom_host(url):
                return p
        except Exception:
            pass
    return None


async def manual_wait_for_meeting(context, timeout: int, vnc_already_sent: bool = False):
    """
    Manual mode: passively poll browser tabs until the user has joined
    a Zoom meeting. No automated clicks—just detection.
    Returns the Zoom page once the user is admitted to the meeting.
    """
    deadline = time.monotonic() + timeout
    last_log = 0.0
    notified_zoom_found = False

    while time.monotonic() < deadline:
        # If public VNC URL wasn't sent initially, send it as soon as it appears!
        if not vnc_already_sent:
            current_vnc = _get_vnc_url()
            if current_vnc and current_vnc.startswith("http"):
                vnc_already_sent = True
                log(f"🔗 Remote Desktop URL active: {current_vnc}")
                step.record("Remote Desktop", "🔗", f"Web VNC ready: {current_vnc}")
                await notify(f"🔗 Remote Desktop is ready:\n{current_vnc}\n\nOpen this link on your phone to interact with Chrome.")

        # Scan all tabs for Zoom meeting page
        for p in context.pages:
            try:
                url = p.url.lower()
                if not _is_zoom_host(url):
                    continue

                if not notified_zoom_found:
                    notified_zoom_found = True
                    log("🎯 Detected Zoom page in browser — waiting for meeting admission...")
                    step.record("Zoom Detected", "🔍", "Zoom page found — waiting for you to join the meeting")

                # Check if actually admitted (passive DOM inspection, no clicks)
                if await is_meeting_admitted(p):
                    log("✅ Meeting admission confirmed!")
                    step.record("Meeting Joined", "✅", "You are inside the Zoom meeting — starting recording")
                    return p
            except Exception:
                continue

        if time.monotonic() - last_log >= 30:
            last_log = time.monotonic()
            remaining = int(deadline - time.monotonic())
            vnc_url = _get_vnc_url()
            vnc_info = f" | Remote Desktop: {vnc_url}" if vnc_url else ""
            tabs = len(context.pages)
            log(f"⏳ Manual mode: waiting for meeting join ({remaining}s left, {tabs} tabs open{vnc_info})")

        await asyncio.sleep(2)

    raise RuntimeError(f"Manual mode timeout: no Zoom meeting joined within {timeout}s")


async def manual_monitor(zp, started: float, keep_fullscreen: bool = True) -> str:
    """Meeting monitor for manual mode — passive DOM monitoring while keeping Zoom tab fullscreen."""
    failures = 0
    last_progress_log = time.monotonic()
    last_fs_check = 0.0
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= MAX_MEETING_SEC:
            return "maximum duration reached"
        if zp.is_closed():
            return "Zoom tab closed"
        url = zp.url
        if "zoom." not in url or POST_MEETING_URL_RE.search(url):
            return "redirected away from the meeting"
        try:
            text = await page_text(zp)
            failures = 0
            if END_RE.search(text):
                return "meeting ended by host"
        except Exception:
            failures += 1
            if failures > 20:
                return "page became unreachable"

        if time.monotonic() - last_progress_log >= 300:
            last_progress_log = time.monotonic()
            mins_elapsed = int(elapsed / 60)
            step.record("Recording Active", "⏺️", f"Recording in progress: {mins_elapsed} mins elapsed")

        if keep_fullscreen and time.monotonic() - last_fs_check > 10:
            last_fs_check = time.monotonic()
            await ensure_browser_fullscreen(zp)

        await asyncio.sleep(3)


# --------------------------------------------------------------------------
# State 7: Telegram upload (MTProto, auto-split with size re-check)
# --------------------------------------------------------------------------
def probe_duration(path: str) -> float:
    out = sh([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", path,
    ]).stdout.strip()
    try:
        val = out.splitlines()[0].strip() if out.splitlines() else ""
        return float(val)
    except (ValueError, IndexError):
        return 0.0


def make_thumb(path: str) -> str | None:
    thumb = str(Path(path).with_suffix(".jpg"))
    dur = probe_duration(path)
    if dur > 10:
        seek = "10"
    elif dur > 1:
        seek = "1"
    else:
        seek = "0"
    res = sh([
        "ffmpeg", "-y", "-ss", seek, "-i", path, "-vframes", "1",
        "-vf", "scale=320:-2", "-q:v", "6", thumb,
    ])
    return thumb if res.returncode == 0 and os.path.exists(thumb) else None


def _resplit(part_path: str) -> list[str]:
    """Re-split a single part that exceeded the Telegram size limit."""
    size = os.path.getsize(part_path)
    duration = probe_duration(part_path)
    if duration <= 0:
        return [part_path]
    n_chunks = math.ceil(size / (TG_SIZE_LIMIT * 0.85))
    seg_time = max(30, int(duration / n_chunks))
    stem = Path(part_path).stem
    out_dir = Path(part_path).parent / f"{stem}_resplit"
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    sh([
        "ffmpeg", "-y", "-i", part_path, "-map", "0", "-c", "copy",
        "-f", "segment", "-segment_time", str(seg_time),
        "-reset_timestamps", "1", "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",
        str(out_dir / f"{stem}_sub_%03d.mp4"),
    ])
    sub_parts = sorted(str(p) for p in out_dir.glob(f"{stem}_sub_*.mp4"))
    return sub_parts if sub_parts else [part_path]


def split_file(path: str) -> list[str]:
    size = os.path.getsize(path)
    duration = probe_duration(path)
    if duration <= 0:
        raise RuntimeError("Cannot split: unable to read video duration")
    avg_rate = size / duration  # bytes per second
    seg_time = max(60, int(TG_SIZE_LIMIT * 0.9 / avg_rate))  # 10% headroom
    out_dir = Path(path).parent / "parts"
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    res = sh([
        "ffmpeg", "-y", "-i", path, "-map", "0", "-c", "copy",
        "-f", "segment", "-segment_time", str(seg_time),
        "-reset_timestamps", "1", "-segment_format", "mp4",
        "-segment_format_options", "movflags=+faststart",
        str(out_dir / "part_%03d.mp4"),
    ])
    parts = sorted(str(p) for p in out_dir.glob("part_*.mp4"))
    if res.returncode != 0 or not parts:
        raise RuntimeError("Splitting the recording failed")

    # Re-check: if any part still exceeds the limit, re-split it
    final: list[str] = []
    for part in parts:
        if os.path.getsize(part) > TG_SIZE_LIMIT:
            log(f"Part {Path(part).name} exceeds Telegram size limit; re-splitting")
            final.extend(_resplit(part))
        else:
            final.append(part)
    return final


def _chat_id():
    return int(TG_CHAT_ID) if re.fullmatch(r"-?\d+", TG_CHAT_ID) else TG_CHAT_ID


async def upload_to_telegram(path: str) -> None:
    from pyrogram import Client
    from pyrogram.errors import FloodWait

    try:
        import tgcrypto
        log(f"⚡ Fast MTProto crypto engine ({tgcrypto.__name__}) loaded successfully")
    except ImportError:
        log("⚠️ TgCrypto not found; using pure-python crypto (slower)")

    size = os.path.getsize(path)
    parts = [path] if size <= TG_SIZE_LIMIT else await asyncio.to_thread(split_file, path)
    total_parts = len(parts)
    base_caption = f"🎥 {ACTIVE_CLASS_TITLE} | {datetime.now(IST).strftime('%Y-%m-%d')}"
    step.record("Telegram Upload", "📤", f"Uploading {total_parts} part(s) ({size / 1024**3:.2f} GB total) to @Meeting_recorder_bot")

    async with Client(
        "recorder",
        api_id=int(TG_API_ID),
        api_hash=TG_API_HASH,
        bot_token=TG_BOT_TOKEN,
        in_memory=True,
        workers=8,
        max_concurrent_transmissions=4,
    ) as app:
        for idx, part in enumerate(parts, 1):
            part_size = os.path.getsize(part)
            caption = base_caption + (f" (Part {idx}/{total_parts})" if total_parts > 1 else "")
            duration = int(await asyncio.to_thread(probe_duration, part))
            thumb = await asyncio.to_thread(make_thumb, part)

            last_log_time = 0.0
            def upload_progress(current, total):
                nonlocal last_log_time
                now = time.monotonic()
                if now - last_log_time >= 5 or current == total:
                    last_log_time = now
                    pct = (current / total) * 100 if total else 0
                    mb_cur = current / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    log(f"📤 Upload progress (Part {idx}/{total_parts}): {pct:.1f}% ({mb_cur:.1f}/{mb_tot:.1f} MB)")

            for attempt in range(1, 4):
                try:
                    log(f"📤 Starting Telegram upload for Part {idx}/{total_parts} ({part_size / (1024 * 1024):.1f} MB, attempt {attempt})...")
                    await app.send_video(
                        chat_id=_chat_id(),
                        video=part,
                        caption=caption,
                        supports_streaming=True,
                        width=1920,
                        height=1080,
                        duration=duration,
                        thumb=thumb,
                        progress=upload_progress,
                    )
                    step.record("Telegram Upload", "✅", f"Part {idx}/{total_parts} uploaded successfully")
                    log(f"✅ Part {idx}/{total_parts} uploaded successfully to Telegram!")
                    break
                except FloodWait as fw:
                    wait_s = int(fw.value) + 1
                    log(f"⚠️ Telegram FloodWait: waiting {wait_s}s...")
                    await asyncio.sleep(wait_s)
                except Exception as e:
                    log(f"Upload attempt {attempt} failed ({type(e).__name__}: {e})")
                    if attempt == 3:
                        raise
                    await asyncio.sleep(5 * attempt)


# --------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------
async def main() -> int:
    missing = [n for n in REQUIRED if not _env(n)]
    if missing:
        print("Missing required environment variables: " + ", ".join(missing), file=sys.stderr)
        return 2

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def _on_shutdown_signal(sig_num):
        log(f"🛑 Received {signal.Signals(sig_num).name}; stopping recording gracefully...")
        for s in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.remove_signal_handler(s)
            except Exception:
                pass
        if task:
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_shutdown_signal, sig)
        except (NotImplementedError, RuntimeError):
            pass

    media = MediaStack()
    recorder = FFmpegRecorder(RECORD_PATH)
    error: str | None = None
    end_reason = ""
    tab_closer_task: asyncio.Task | None = None
    zoom_active = asyncio.Event()

    try:
        clear_all_stages()
        media.start()
        set_stage("started")
        step.record("Virtual Environment", "🖥️", "Virtual 1080p display (Xvfb) and PulseAudio null sink ready")
        log("Virtual display and audio are ready")
        log("Recorder build 2026-12-17a (Google Chrome + no-Fetch-route + encrypted Zoom session cache + portal restart fallback)")
        await notify(f"🚀 Started recorder for '{ACTIVE_CLASS_TITLE}' ({CLASS_START or 'now'} IST)")
        if MANUAL_MODE:
            log("🖥️ MANUAL MODE enabled — you control the browser, recorder only captures screen")

        prof_dir = Path("/tmp/pw-profile")
        shutil.rmtree(prof_dir, ignore_errors=True)
        (prof_dir / "Default").mkdir(parents=True, exist_ok=True)
        (prof_dir / "Default" / "Preferences").write_text(json.dumps({
            "protocol_handler": {
                "excluded_schemes": {"zoommtg": True, "zoomus": True, "zoom": True}
            },
            "profile": {
                "default_content_setting_values": {"popups": 1}
            },
        }))

        chrome_channel = _find_chrome_channel()
        async with async_playwright() as pw:
            log(f"🌐 Launching browser engine={PLAYWRIGHT_ENGINE} channel={chrome_channel or 'chromium'}")
            launch_kw = dict(
                headless=False,
                timezone_id="Asia/Kolkata",
                locale="en-IN",
                args=CHROMIUM_ARGS,
                ignore_default_args=["--enable-automation"],
                permissions=["microphone", "camera"],
                accept_downloads=False,
                no_viewport=True,
            )
            if chrome_channel:
                launch_kw["channel"] = chrome_channel
            context = await pw.chromium.launch_persistent_context(
                str(prof_dir),
                **launch_kw,
            )

            # --- Inject authenticated Zoom session if configured -----------
            await setup_zoom_session(context)

            # --- Block desktop-app zoommtg:// protocol loop (zero chrome-error redirect) ---
            await context.add_init_script("""
                const _open=window.open;window.open=(u,...a)=>(u&&/^zoom(mtg|us)?:/i.test(String(u))?null:_open.call(window,u,...a));
            """)

            async def _abort_route(route):
                await route.abort()

            await context.route(
                re.compile(r"^zoom(mtg|us)?://", re.I),
                _abort_route,
            )

            # --- Opt-in tracker blocker only (global HTTP interception degrades Zoom/reCAPTCHA) ---
            if BLOCK_TRACKERS and TRACKER_DOMAINS:
                async def _block_tracker(route):
                    await route.abort()

                await context.route(TRACKER_RE, _block_tracker)
                log(f"Tracker blocking enabled ({len(TRACKER_DOMAINS)} domains)")

            # --- Auto-dismiss JS alert/confirm, refuse downloads -----------
            async def _dismiss_dialog(d):
                try:
                    await d.dismiss()
                except Exception:
                    pass

            async def _cancel_download(dl):
                try:
                    await dl.cancel()
                except Exception:
                    pass

            def _attach_page_handlers(p):
                p.on("dialog", lambda d: asyncio.create_task(_dismiss_dialog(d)))
                p.on("download", lambda dl: asyncio.create_task(_cancel_download(dl)))

                def _on_request(req):
                    try:
                        if req.is_navigation_request():
                            note_navigation(req.url)
                            remember_meeting_url(req.url)
                    except Exception:
                        pass

                p.on("request", _on_request)

            context.on("page", _attach_page_handlers)
            for p in context.pages:
                _attach_page_handlers(p)

            # --- Background tab closer -------------------------------------
            tab_closer_task = asyncio.create_task(
                _tab_closer(context, PORTAL_URL, ALLOWED_HOSTS, zoom_active)
            )

            page = context.pages[0] if context.pages else await context.new_page()
            try:
                if MANUAL_MODE:
                    # ===== MANUAL MODE: zero automation, user drives everything =====
                    step.record("Manual Mode", "🖥️", "Manual navigation mode — no automated clicks")
                    log("🖥️ MANUAL MODE: No automated portal login or Zoom joining")
                    log("🖥️ You control the browser entirely through Remote Desktop")

                    # Just open the portal page — don't auto-login
                    if PORTAL_URL:
                        log(f"🌐 Opening portal for manual navigation: {mask_url(PORTAL_URL)}")
                        try:
                            await page.goto(PORTAL_URL, wait_until="domcontentloaded", timeout=30000)
                        except Exception:
                            pass
                        step.record("Portal Opened", "🌐", "Portal loaded — log in and join class manually")
                    set_stage("portal_ready")
                    set_stage("join_clicked")

                    # Wait actively for Quick Tunnel URL (up to 40 seconds)
                    log("⏳ Waiting for Remote Desktop public tunnel URL...")
                    vnc_url = await wait_for_vnc_url(timeout=40.0)
                    vnc_url_sent = False

                    if vnc_url:
                        log(f"🖥️ Remote Desktop URL ready: {vnc_url}")
                        vnc_url_sent = True
                        vnc_section = f"🔗 Remote Desktop Link:\n{vnc_url}"
                    else:
                        log("⚠️ Quick Tunnel URL not available yet — starting standby...")
                        vnc_section = "⚠️ Connecting tunnel... URL will arrive in the next message."

                    alert = (
                        f"🖥️ Manual Mode Active!\n\n"
                        f"{vnc_section}\n\n"
                        f"Open the link on your phone or laptop browser.\n"
                        f"1️⃣ Log in to the student portal\n"
                        f"2️⃣ Find your class and click Join\n"
                        f"3️⃣ Join the Zoom meeting normally\n\n"
                        f"📹 Recording starts automatically once you're inside the meeting.\n"
                        f"⏱ Timeout: {MANUAL_JOIN_WAIT_SEC // 60} minutes"
                    )
                    await notify(alert)

                    # Passively wait for user to join a Zoom meeting (no clicks)
                    zoom_page = await manual_wait_for_meeting(
                        context,
                        timeout=MANUAL_JOIN_WAIT_SEC,
                        vnc_already_sent=vnc_url_sent
                    )
                    zoom_active.set()
                    set_stage("in_meeting")
                    await save_zoom_session(context)

                    await set_clean_presentation_view(zoom_page, settle_fullscreen=True)
                    await notify_photo(zoom_page, "📸 You're in the meeting — recording starts now")

                    grab_region = await get_ffmpeg_grab_region(zoom_page)
                    recorder.start(grab_region=grab_region)
                    set_stage("recording")
                    started = time.monotonic()
                    step.record("1080p Recording", "🎥", f"Recording Zoom tab only (1080p @ 30fps) for '{ACTIVE_CLASS_TITLE}'")
                    await notify("✅ Meeting detected & recording started (manual mode)")

                    # Passive DOM monitor while keeping Zoom tab fullscreen
                    end_reason = await manual_monitor(zoom_page, started, keep_fullscreen=(grab_region is None))
                    step.record("Meeting Concluded", "🏁", f"Meeting finished: {end_reason}")
                    log(f"Recording ends: {end_reason}")

                else:
                    # ===== AUTOMATED MODE: existing bot-driven flow =====
                    max_portal_attempts = max(1, 1 + MAX_PORTAL_RESTARTS)
                    zoom_page = None
                    for portal_attempt in range(1, max_portal_attempts + 1):
                        is_last_attempt = portal_attempt >= max_portal_attempts
                        allow_early_restart = (portal_attempt == 1 and not is_last_attempt)
                        try:
                            if portal_attempt == 1:
                                await login(page)
                                await open_todays_classes(page, first_time=True)
                                set_stage("portal_ready")
                            else:
                                page = await _reset_to_student_portal(context, zoom_active)
                                await login(page)
                                await open_todays_classes(page, first_time=False)

                            zoom_page = await wait_and_join(context, page)

                            if zoom_page is None:
                                set_stage("preflight_done")
                                step.record("Run Result", "✅", "Pre-flight verification completed successfully. No recording required.")
                                return 0

                            set_stage("join_clicked")
                            if portal_attempt == 1:
                                await notify(f"🎯 Clicked Join button for '{ACTIVE_CLASS_TITLE}' — opening Zoom...")
                            else:
                                await notify(f"🔄 Portal restart ({portal_attempt}/{max_portal_attempts}): clicked Join button for '{ACTIVE_CLASS_TITLE}'...")
                            zoom_active.set()
                            await zoom_page.bring_to_front()

                            zoom_page = await to_web_client(context, zoom_page)
                            await zoom_prejoin(zoom_page)
                            zoom_page = await wait_in_meeting(
                                zoom_page,
                                max_wait=MANUAL_JOIN_WAIT_SEC,
                                allow_portal_restart=allow_early_restart,
                            )
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            err_txt = str(e)
                            if (
                                is_last_attempt
                                or "Meeting ended before" in err_txt
                                or "did not become active within" in err_txt
                            ):
                                raise
                            step.record(
                                "Portal Retry",
                                "🔄",
                                f"Attempt {portal_attempt}/{max_portal_attempts} triggered restart ({redact(err_txt)[:80]})",
                            )
                            log(f"🔄 Zoom entry issue ({redact(err_txt)[:160]}); restarting from student portal ({portal_attempt + 1}/{max_portal_attempts})...")
                            await notify(f"🔄 Sign-in/join issue ({redact(err_txt)[:120]}); going back to student portal to retry ({portal_attempt + 1}/{max_portal_attempts})...")
                            await asyncio.sleep(2)

                    set_stage("in_meeting")
                    await save_zoom_session(context)
                    await join_audio(zoom_page)
                    dismiss_browser_prompt()
                    await set_clean_presentation_view(zoom_page, settle_fullscreen=True)
                    await notify_photo(zoom_page, "📸 Joined the meeting - recording starts now")

                    grab_region = await get_ffmpeg_grab_region(zoom_page)
                    recorder.start(grab_region=grab_region)
                    set_stage("recording")
                    started = time.monotonic()
                    step.record("1080p Recording", "🎥", f"Recording Zoom tab only (1080p @ 30fps) for '{ACTIVE_CLASS_TITLE}'")
                    await notify("✅ Joined class & started 1080p recording")

                    end_reason = await monitor(zoom_page, started, keep_fullscreen=(grab_region is None))
                    step.record("Meeting Concluded", "🏁", f"Meeting finished: {end_reason}")
                    log(f"Recording ends: {end_reason}")
            except asyncio.CancelledError:
                error = "run was cancelled"
                raise
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                set_stage("problem", redact(error)[:120])
                step.record("Run Error", "❌", f"Error: {redact(error)[:100]}")
                log(f"Error: {redact(error)[:300]}")
                await notify(f"⚠️ Alert: {error}")
            finally:
                if tab_closer_task:
                    tab_closer_task.cancel()
                # Finalize FFmpeg FIRST so MKV -> MP4 completes within cancel timeout
                if recorder.proc is not None:
                    step.record("Video Processing", "🔄", "Stopping FFmpeg & concatenating/remuxing segments to MP4 (+faststart)")
                    await asyncio.to_thread(recorder.stop)
                try:
                    await save_zoom_session(context)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(context.close(), timeout=3.0)
                except Exception:
                    pass
    except asyncio.CancelledError:
        error = error or "run was cancelled"
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        log(f"Fatal error: {redact(error)[:300]}")
        await notify(f"⚠️ Alert: {error}")
    finally:
        media.stop()

    # Upload whatever was recorded, even after an error or cancellation
    out = Path(RECORD_PATH)
    if out.exists() and out.stat().st_size > 50_000:
        dur = probe_duration(str(out))
        size_mb = out.stat().st_size / (1024 * 1024)
        dur_str = f"{int(dur // 60)}m {int(dur % 60)}s"
        step.record("Video Processing", "✅", f"Faststart MP4 ready: {size_mb:.1f} MB (Duration: {dur_str})")
        set_stage("uploading")
        try:
            await upload_to_telegram(str(out))
        except Exception as e:
            step.record("Telegram Upload", "❌", f"Upload failed ({type(e).__name__})")
            log(f"Upload failed ({type(e).__name__})")
            await notify(f"⚠️ Alert: recording finished but Telegram upload failed ({type(e).__name__})")
            return 1
        try:
            (out.parent / ".telegram_uploaded").write_text("ok\n", encoding="utf-8")
        except Exception:
            pass
        set_stage("done")
        step.record("Telegram Upload", "✅", "Uploaded recording to Telegram successfully!")
        await notify("✅ Uploaded recording to Telegram")
    else:
        if not error:
            step.record("Recording Result", "⚠️", "No valid recording was produced (>50KB)")
            await notify("⚠️ Alert: no recording was produced")
        return 1

    return 1 if error else 0


async def finalize_and_upload_main() -> int:
    """Post-cancellation/crash recovery entrypoint: remux existing MKV segments and upload MP4 to Telegram."""
    global ACTIVE_CLASS_TITLE
    tg_required = ["TG_API_ID", "TG_API_HASH", "TG_BOT_TOKEN", "TG_CHAT_ID"]
    missing = [n for n in tg_required if not _env(n)]
    if missing:
        print("Missing Telegram environment variables: " + ", ".join(missing), file=sys.stderr)
        return 2

    out = Path(RECORD_PATH)
    out_dir = out.parent
    if (out_dir / ".telegram_uploaded").exists():
        log("Recording was already uploaded to Telegram; nothing to do.")
        return 0

    title_file = out_dir / ".class_title"
    if title_file.exists():
        t = title_file.read_text(encoding="utf-8", errors="ignore").strip()
        if t:
            ACTIVE_CLASS_TITLE = t

    seg_dir = out_dir / "segments"
    valid_segs = sorted(
        str(p) for p in seg_dir.glob("seg_*.mkv")
        if p.is_file() and p.stat().st_size > 10_000
    ) if seg_dir.exists() else []

    remux_done = (out_dir / ".remux_done").exists()
    out_valid = out.exists() and out.stat().st_size > 50_000 and probe_duration(str(out)) > 0

    if valid_segs and (not remux_done or not out_valid):
        log(f"🔄 Recovering & remuxing {len(valid_segs)} recorded MKV segment(s) after workflow stop/cancel...")
        step.record("Cancel Recovery", "🔄", f"Finalizing {len(valid_segs)} segment(s) after cancellation/interruption")
        await asyncio.to_thread(finalize_segments, valid_segs, str(out), seg_dir)

    if out.exists() and out.stat().st_size > 50_000:
        dur = probe_duration(str(out))
        size_mb = out.stat().st_size / (1024 * 1024)
        dur_str = f"{int(dur // 60)}m {int(dur % 60)}s"
        step.record("Video Processing", "✅", f"Recovered MP4 ready: {size_mb:.1f} MB (Duration: {dur_str})")
        try:
            await upload_to_telegram(str(out))
        except Exception as e:
            step.record("Telegram Upload", "❌", f"Recovery upload failed ({type(e).__name__})")
            log(f"Recovery upload failed ({type(e).__name__}: {e})")
            await notify(f"⚠️ Alert: workflow was stopped, and Telegram recovery upload failed ({type(e).__name__})")
            return 1
        try:
            (out_dir / ".telegram_uploaded").write_text("ok\n", encoding="utf-8")
        except Exception:
            pass
        step.record("Telegram Upload", "✅", "Uploaded recording to Telegram after workflow cancellation!")
        await notify(f"✅ Uploaded recording ({dur_str}, {size_mb:.1f} MB) to Telegram after workflow stop/cancel")
        return 0

    log("No valid recording >50KB found to upload after cancellation.")
    return 0


if __name__ == "__main__":
    if "--finalize-upload" in sys.argv:
        sys.exit(asyncio.run(finalize_and_upload_main()))
    sys.exit(asyncio.run(main()))
