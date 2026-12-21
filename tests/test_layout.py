"""Titles and chrome stay inside the viewport on phone and desktop widths."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
import websockets

from tests.conftest import DATA_DIR, REPO_ROOT

CSS = (REPO_ROOT / "src" / "stone_estimator" / "web" / "static" / "app.css").read_text(
    encoding="utf-8"
)

LAYOUT_WIDTHS = (360, 375, 390, 1280)
LAYOUT_PATHS = (
    "/",
    "/estimate",
    "/login",
    "/signup",
    "/forgot-password",
    "/reset-password",
    "/quotes",
    "/quotes/1",
    "/privacy",
    "/billing",
)
LEGEND_INSET_PX = 8

_MEASURE_JS = """
(() => {
  const visible = (el) => {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return style.display !== "none"
      && style.visibility !== "hidden"
      && rect.width > 0
      && rect.height > 0;
  };
  const legends = [];
  for (const legend of document.querySelectorAll("legend")) {
    if (!visible(legend)) continue;
    const fieldset = legend.closest("fieldset");
    const legendRect = legend.getBoundingClientRect();
    const fieldsetRect = fieldset ? fieldset.getBoundingClientRect() : null;
    legends.push({
      text: (legend.textContent || "").trim(),
      legend: {
        top: legendRect.top,
        left: legendRect.left,
        right: legendRect.right,
        bottom: legendRect.bottom,
      },
      fieldset: fieldsetRect && {
        top: fieldsetRect.top,
        left: fieldsetRect.left,
        right: fieldsetRect.right,
        bottom: fieldsetRect.bottom,
      },
    });
  }
  const header = document.querySelector(".site-header");
  const progress = document.getElementById("wizard-progress");
  const lockup = document.querySelector(".wordmark .lockup");
  const toggle = document.querySelector("[data-nav-toggle]");
  const headerRect = header ? header.getBoundingClientRect() : null;
  const progressRect = progress && visible(progress) ? progress.getBoundingClientRect() : null;
  const lockupRect = lockup && visible(lockup) ? lockup.getBoundingClientRect() : null;
  const toggleRect = toggle && visible(toggle) ? toggle.getBoundingClientRect() : null;
  return {
    path: location.pathname,
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    legends,
    headerBottom: headerRect ? headerRect.bottom : 0,
    progressTop: progressRect ? progressRect.top : null,
    lockup: lockupRect && {
      left: lockupRect.left,
      right: lockupRect.right,
      width: lockupRect.width,
      height: lockupRect.height,
    },
    toggle: toggleRect && {
      left: toggleRect.left,
      right: toggleRect.right,
      width: toggleRect.width,
      height: toggleRect.height,
    },
    lockupAlt: lockup ? lockup.getAttribute("alt") : "",
  };
})()
"""


def test_css_keeps_titles_inside_the_frame() -> None:
    assert "box-sizing: border-box" in CSS
    assert "overflow-wrap: anywhere" in CSS
    assert "word-break: break-word" in CSS
    assert "min-width: 0" in CSS
    assert "clamp(" in CSS
    assert "h1 { font-size: clamp(" in CSS
    assert "h2 { font-size: clamp(" in CSS
    assert "overflow-x: clip" in CSS
    assert ".hero" in CSS
    assert ".onboard-card" in CSS
    assert ".onboard-steps" in CSS
    assert ".quote-card" in CSS
    assert "float: left" in CSS
    assert "legend + *" in CSS
    assert "clear: both" in CSS


def test_templates_do_not_use_fixed_wide_titles() -> None:
    templates = Path(REPO_ROOT / "src" / "stone_estimator" / "web" / "templates")
    for path in templates.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "white-space: nowrap" not in text
        assert "width: 100vw" not in text
        assert "<fieldset>" in text or path.name != "estimate.html"
        if "<legend>" in text:
            assert "<fieldset>" in text


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _chrome_binary() -> str:
    candidates = [
        os.environ.get("CHROME_PATH", ""),
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = shutil.which(candidate) if "/" not in candidate else candidate
        if path and Path(path).exists():
            return path
    raise AssertionError("headless Chrome is required for layout tests")


def _wait_http(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    last_error = "not started"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status < 500:
                    return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = str(exc)
        time.sleep(0.1)
    raise AssertionError(f"{url} did not become ready: {last_error}")


@pytest.fixture(scope="module")
def live_app() -> Iterator[str]:
    port = _free_port()
    env = os.environ.copy()
    env["STONE_ESTIMATOR_DATA_DIR"] = str(DATA_DIR)
    env["STONE_ESTIMATOR_ENVIRONMENT"] = "development"
    env["STONE_ESTIMATOR_DEFAULT_TENANT"] = "example"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "stone_estimator.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_http(f"{base}/health")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


class _ChromePage:
    def __init__(self, websocket_url: str) -> None:
        self._websocket_url = websocket_url
        self._ws = None
        self._next_id = 0

    async def __aenter__(self) -> _ChromePage:
        self._ws = await websockets.connect(self._websocket_url, max_size=20_000_000)
        await self.call("Page.enable")
        await self.call("Runtime.enable")
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._ws is not None:
            await self._ws.close()

    async def call(self, method: str, params: dict | None = None) -> dict:
        assert self._ws is not None
        self._next_id += 1
        message_id = self._next_id
        await self._ws.send(
            json.dumps({"id": message_id, "method": method, "params": params or {}})
        )
        while True:
            payload = json.loads(await self._ws.recv())
            if payload.get("id") == message_id:
                if "error" in payload:
                    raise AssertionError(f"Chrome {method} failed: {payload['error']}")
                return payload.get("result") or {}

    async def set_width(self, width: int, height: int = 900) -> None:
        await self.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": 1,
                "mobile": width < 800,
            },
        )

    async def set_page_script(self, enabled: bool) -> None:
        await self.call("Emulation.setScriptExecutionDisabled", {"value": not enabled})

    async def open(self, url: str) -> None:
        await self.call("Page.navigate", {"url": url})
        deadline = time.time() + 10
        while time.time() < deadline:
            ready = await self.evaluate("document.readyState")
            if ready == "complete":
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out loading {url}")

    async def evaluate(self, expression: str) -> object:
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        inner = result.get("result") or {}
        if inner.get("subtype") == "error":
            raise AssertionError(inner.get("description") or "Chrome evaluation failed")
        return inner.get("value")

    async def measure(self) -> dict:
        value = await self.evaluate(_MEASURE_JS)
        assert isinstance(value, dict)
        return value


@pytest.fixture(scope="module")
def chrome_debugger() -> Iterator[str]:
    port = _free_port()
    user_dir = Path("/tmp") / f"stone-estimator-chrome-{port}"
    user_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            _chrome_binary(),
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_http(f"http://127.0.0.1:{port}/json/version")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
            pages = json.load(response)
        websocket_url = pages[0]["webSocketDebuggerUrl"]
        yield websocket_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(user_dir, ignore_errors=True)


def _assert_layout(measurement: dict, width: int) -> None:
    assert measurement["scrollWidth"] <= measurement["innerWidth"], (
        f"{measurement['path']} at {width}px overflowed: "
        f"scrollWidth={measurement['scrollWidth']} innerWidth={measurement['innerWidth']}"
    )
    for item in measurement["legends"]:
        fieldset = item["fieldset"]
        legend = item["legend"]
        assert fieldset is not None, item["text"]
        assert legend["top"] >= fieldset["top"] + LEGEND_INSET_PX, item
        assert legend["left"] >= fieldset["left"] + LEGEND_INSET_PX, item
        assert legend["right"] <= fieldset["right"] - LEGEND_INSET_PX, item
        assert legend["bottom"] <= fieldset["bottom"] - LEGEND_INSET_PX, item
    if measurement["path"] == "/estimate" and measurement["progressTop"] is not None:
        assert measurement["progressTop"] >= measurement["headerBottom"] + 8, measurement
    lockup = measurement.get("lockup")
    toggle = measurement.get("toggle")
    assert lockup is not None, measurement
    assert measurement.get("lockupAlt") == "INCHQUOTE"
    assert lockup["width"] >= 120, lockup
    assert lockup["height"] >= 28, lockup
    assert lockup["left"] >= 0, lockup
    assert lockup["right"] <= measurement["innerWidth"], lockup
    if toggle is not None:
        assert toggle["width"] >= 44, toggle
        assert toggle["height"] >= 44, toggle
        assert toggle["right"] <= measurement["innerWidth"], toggle
        assert toggle["left"] >= lockup["right"], (lockup, toggle)


def test_legends_sit_inside_fieldset_cards(live_app: str, chrome_debugger: str) -> None:
    async def run() -> None:
        async with _ChromePage(chrome_debugger) as page:
            for width in LAYOUT_WIDTHS:
                await page.set_width(width)
                await page.set_page_script(True)
                for path in LAYOUT_PATHS:
                    await page.open(f"{live_app}{path}")
                    _assert_layout(await page.measure(), width)

                await page.set_page_script(False)
                await page.open(f"{live_app}/estimate")
                measurement = await page.measure()
                texts = {item["text"] for item in measurement["legends"]}
                assert texts == {
                    "Pieces, in inches",
                    "Material",
                    "Job",
                    "Edges, sinks, and extras",
                    "Customer",
                }
                _assert_layout(measurement, width)

                await page.set_page_script(True)
                await page.open(f"{live_app}/estimate")
                await page.evaluate(
                    """
                    (() => {
                      const length = document.querySelector("[name=piece_length_in]");
                      if (length) length.value = "120";
                      const next = document.querySelector("[data-next-step]");
                      if (next) next.click();
                      return true;
                    })()
                    """
                )
                step_two = await page.measure()
                assert {item["text"] for item in step_two["legends"]} == {
                    "Material",
                    "Job",
                    "Edges, sinks, and extras",
                }
                _assert_layout(step_two, width)

                await page.open(f"{live_app}/estimate")
                collapsed = await page.evaluate(
                    """
                    (() => {
                      const length = document.querySelector("[name=piece_length_in]");
                      const depth = document.querySelector("[name=piece_depth_in]");
                      if (length) length.value = "90";
                      if (depth) depth.value = "36.5";
                      length.dispatchEvent(new Event("input", { bubbles: true }));
                      document.getElementById("add-piece").click();
                      const rows = [...document.querySelectorAll("[data-piece]")];
                      const summary = rows[0].querySelector("[data-piece-summary]");
                      const editors = rows.map((row) => {
                        const editor = row.querySelector("[data-piece-editor]");
                        return editor && getComputedStyle(editor).display !== "none";
                      });
                      return {
                        count: rows.length,
                        collapsed: rows[0].classList.contains("is-collapsed"),
                        summary: summary ? summary.textContent : "",
                        editors,
                        draftLength: rows[1]
                          ? rows[1].querySelector("[name=piece_length_in]").value
                          : null,
                      };
                    })()
                    """
                )
                assert collapsed["count"] == 2
                assert collapsed["collapsed"] is True
                assert "90 × 36.5 in" in collapsed["summary"]
                assert collapsed["editors"] == [False, True]
                await page.evaluate(
                    """
                    (() => {
                      document.querySelector("[data-next-step]").click();
                      return true;
                    })()
                    """
                )
                continued = await page.measure()
                assert {item["text"] for item in continued["legends"]} == {
                    "Material",
                    "Job",
                    "Edges, sinks, and extras",
                }
                _assert_layout(continued, width)

    asyncio.run(run())


def test_quartz_disclosure_modal_fits_phone_viewports(live_app: str, chrome_debugger: str) -> None:
    async def run() -> None:
        async with _ChromePage(chrome_debugger) as page:
            for width, height in ((375, 667), (375, 520), (360, 640)):
                await page.set_width(width, height)
                await page.set_page_script(True)
                await page.open(f"{live_app}/estimate")
                opened = await page.evaluate(
                    """
                    (() => {
                      const length = document.querySelector("[name=piece_length_in]");
                      if (length) length.value = "120";
                      const next = document.querySelector("[data-next-step]");
                      if (next) next.click();
                      return new Promise((resolve) => {
                        window.setTimeout(() => {
                          const modal = document.getElementById("quartz-disclosure-modal");
                          const title = document.getElementById("quartz-disclosure-title");
                          const switchBtn = document.getElementById("quartz-switch-natural");
                          const continueBtn = document.getElementById("quartz-continue");
                          const box = (el) => {
                            const rect = el.getBoundingClientRect();
                            return {
                              top: rect.top,
                              left: rect.left,
                              right: rect.right,
                              bottom: rect.bottom,
                              width: rect.width,
                              height: rect.height,
                            };
                          };
                          resolve({
                            open: Boolean(modal && modal.open),
                            innerWidth: window.innerWidth,
                            innerHeight: window.innerHeight,
                            scrollWidth: document.documentElement.scrollWidth,
                            title: title ? box(title) : null,
                            switchBtn: switchBtn ? box(switchBtn) : null,
                            continueBtn: continueBtn ? box(continueBtn) : null,
                            titleText: title ? title.textContent.trim() : "",
                          });
                        }, 50);
                      });
                    })()
                    """
                )
                assert isinstance(opened, dict)
                assert opened["open"] is True
                assert opened["titleText"] == "Quartz disclosure"
                assert opened["scrollWidth"] <= opened["innerWidth"]
                for key in ("title", "switchBtn", "continueBtn"):
                    rect = opened[key]
                    assert rect is not None, key
                    assert rect["top"] >= 0, (key, height, rect)
                    assert rect["left"] >= 0, (key, rect)
                    assert rect["right"] <= opened["innerWidth"], (key, rect)
                    assert rect["bottom"] <= opened["innerHeight"], (key, height, rect)
                    assert rect["height"] > 0, (key, rect)

    asyncio.run(run())


def _assert_box_in_view(box: dict | None, measurement: dict, name: str) -> None:
    assert box is not None, name
    assert box["width"] > 0 and box["height"] > 0, (name, box)
    assert box["top"] >= -1, (name, box)
    assert box["left"] >= -1, (name, box)
    assert box["right"] <= measurement["innerWidth"] + 1, (name, box)
    assert box["bottom"] <= measurement["innerHeight"] + 1, (name, box)


_WELCOME_FIT_JS = """
(async () => {
  if (document.fonts && document.fonts.ready) await document.fonts.ready;
  const box = (el) => {
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    return {
      top: rect.top,
      left: rect.left,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height,
    };
  };
  const active = document.querySelector(".welcome-dot.is-active");
  const idle = document.querySelector(".welcome-dot:not(.is-active)");
  const before = (el) => (el ? getComputedStyle(el, "::before") : null);
  const signup = document.querySelector('.welcome-dock a[href="/signup"]');
  const login = document.querySelector('.welcome-dock a[href="/login"]');
  const lockup = document.querySelector(".wordmark .lockup");
  return {
    innerWidth: window.innerWidth,
    innerHeight: window.innerHeight,
    scrollWidth: document.documentElement.scrollWidth,
    scrollHeight: document.documentElement.scrollHeight,
    js: document.documentElement.classList.contains("js"),
    slides: document.querySelectorAll("[data-deck-slide]").length,
    index: document.querySelector("[data-welcome]").dataset.deckIndex || "",
    activeWidth: before(active) ? parseFloat(before(active).width) : 0,
    idleWidth: before(idle) ? parseFloat(before(idle).width) : 0,
    activeColor: before(active) ? before(active).backgroundColor : "",
    track: box(document.querySelector("[data-deck-track]")),
    art: box(document.querySelector(".welcome-art")),
    heading: box(document.querySelector(".welcome-slide h1")),
    dots: box(document.querySelector(".welcome-dots")),
    prev: box(document.querySelector("[data-deck-prev]")),
    next: box(document.querySelector("[data-deck-next]")),
    signup: box(signup),
    login: box(login),
    lockup: box(lockup),
    toggle: box(document.querySelector("[data-nav-toggle]")),
    privacy: box(document.querySelector('.site-footer a[href="/privacy"]')),
    skip: box(document.querySelector("[data-deck-skip]")),
    signupText: signup ? signup.textContent.trim() : "",
    loginText: login ? login.textContent.trim() : "",
    lockupAlt: lockup ? lockup.getAttribute("alt") : "",
    violations: window.__cspViolations || [],
    errors: window.__pageErrors || [],
  };
})()
"""


_WELCOME_DRIVE_JS = """
(async () => {
  const waitFor = async (pred) => {
    const start = performance.now();
    while (performance.now() - start < 2000) {
      if (pred()) return true;
      await new Promise((resolve) => requestAnimationFrame(resolve));
    }
    return false;
  };
  const root = document.querySelector("[data-welcome]");
  const track = document.querySelector("[data-deck-track]");
  const index = () => root.dataset.deckIndex;
  const active = () => {
    const dot = document.querySelector(".welcome-dot.is-active");
    return dot ? dot.getAttribute("data-deck-dot") : "";
  };
  const origin = () => track.getBoundingClientRect().left;
  const aligned = (n) => {
    const slide = document.querySelectorAll("[data-deck-slide]")[n];
    return Math.abs(slide.getBoundingClientRect().left - origin()) < 4;
  };
  const box = (el) => {
    const rect = el.getBoundingClientRect();
    return {
      top: rect.top,
      left: rect.left,
      right: rect.right,
      bottom: rect.bottom,
      width: rect.width,
      height: rect.height,
    };
  };
  document.querySelector("[data-deck-next]").click();
  const nextOk = await waitFor(() => index() === "1" && aligned(1) && active() === "1");
  document.querySelector('[data-deck-dot="3"]').click();
  const dotOk = await waitFor(() => index() === "3" && aligned(3) && active() === "3");
  const slide = document.querySelectorAll("[data-deck-slide]")[3];
  const tall = {
    art: box(slide.querySelector(".welcome-art")),
    heading: box(slide.querySelector("h1")),
    sub: box(slide.querySelector(".welcome-sub")),
    plans: box(slide.querySelector(".welcome-plans")),
    dots: box(document.querySelector(".welcome-dots")),
    signup: box(document.querySelector('.welcome-dock a[href="/signup"]')),
    login: box(document.querySelector('.welcome-dock a[href="/login"]')),
  };
  track.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
  track.scrollTo({ left: track.clientWidth * 2, behavior: "auto" });
  const swipeOk = await waitFor(() => index() === "2" && aligned(2) && active() === "2");
  document.querySelector('[data-deck-dot="0"]').click();
  await waitFor(() => index() === "0" && aligned(0));
  document.querySelector("[data-deck-skip]").click();
  const skipOk = await waitFor(() => index() === "3" && aligned(3) && active() === "3");
  document.dispatchEvent(
    new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })
  );
  const keyOk = await waitFor(() => index() === "2" && aligned(2));
  const pill = document.querySelector(".welcome-dot.is-active");
  const idle = document.querySelector(".welcome-dot:not(.is-active)");
  return {
    nextOk,
    dotOk,
    swipeOk,
    skipOk,
    keyOk,
    index: index(),
    active: active(),
    tall,
    activeWidth: parseFloat(getComputedStyle(pill, "::before").width),
    idleWidth: parseFloat(getComputedStyle(idle, "::before").width),
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
    innerHeight: window.innerHeight,
    violations: window.__cspViolations || [],
    errors: window.__pageErrors || [],
  };
})()
"""


def _assert_welcome_fit(measurement: dict, width: int, height: int) -> None:
    assert measurement["js"] is True
    assert measurement["slides"] == 4
    assert measurement["index"] == "0"
    assert measurement["signupText"] == "Create account"
    assert measurement["loginText"] == "Log in"
    assert measurement["lockupAlt"] == "INCHQUOTE"
    assert measurement["violations"] == [], measurement["violations"]
    assert measurement["errors"] == [], measurement["errors"]
    assert measurement["scrollWidth"] <= measurement["innerWidth"], measurement
    assert measurement["scrollHeight"] <= measurement["innerHeight"] + 1, measurement
    assert measurement["innerWidth"] == width
    assert measurement["innerHeight"] == height
    assert measurement["activeWidth"] > measurement["idleWidth"] + 8
    assert measurement["activeColor"] == "rgb(194, 98, 45)"
    assert measurement["track"]["width"] <= 520.5
    center = (measurement["track"]["left"] + measurement["track"]["right"]) / 2
    assert abs(center - width / 2) < 24, measurement["track"]
    names = (
        "art",
        "heading",
        "dots",
        "signup",
        "login",
        "lockup",
        "toggle",
        "privacy",
        "skip",
        "prev",
        "next",
    )
    for name in names:
        _assert_box_in_view(measurement[name], measurement, name)
    assert measurement["art"]["bottom"] <= measurement["heading"]["top"] + 1
    assert measurement["heading"]["bottom"] <= measurement["dots"]["top"]
    assert measurement["dots"]["bottom"] <= measurement["signup"]["top"] + 1
    assert measurement["signup"]["bottom"] <= measurement["login"]["top"] + 1
    assert measurement["login"]["bottom"] <= measurement["privacy"]["top"] + 1
    assert measurement["lockup"]["width"] >= 120
    assert measurement["lockup"]["height"] >= 28
    assert measurement["toggle"]["width"] >= 44
    assert measurement["toggle"]["height"] >= 44
    assert measurement["toggle"]["left"] >= measurement["lockup"]["right"] - 1
    assert measurement["signup"]["width"] > 280
    assert abs(measurement["signup"]["width"] - measurement["login"]["width"]) < 2
    if width >= 960:
        assert measurement["prev"]["right"] < measurement["track"]["left"]
        assert measurement["next"]["left"] > measurement["track"]["right"]
    else:
        assert measurement["prev"]["right"] <= measurement["dots"]["left"] + 1
        assert measurement["next"]["left"] >= measurement["dots"]["right"] - 1


def test_welcome_carousel_fits_and_advances(live_app: str, chrome_debugger: str) -> None:
    async def run() -> None:
        async with _ChromePage(chrome_debugger) as page:
            await page.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "window.__cspViolations = [];"
                        "window.__pageErrors = [];"
                        "document.addEventListener('securitypolicyviolation', (event) => {"
                        "window.__cspViolations.push("
                        "event.violatedDirective + ' ' + event.blockedURI);"
                        "});"
                        "window.addEventListener('error', (event) => {"
                        "window.__pageErrors.push(String(event.message || 'error'));"
                        "});"
                    )
                },
            )
            for width, height in ((375, 812), (1280, 800)):
                await page.set_width(width, height)
                await page.set_page_script(True)
                await page.open(f"{live_app}/")
                fit = await page.evaluate(_WELCOME_FIT_JS)
                assert isinstance(fit, dict)
                _assert_welcome_fit(fit, width, height)
                driven = await page.evaluate(_WELCOME_DRIVE_JS)
                assert isinstance(driven, dict)
                assert driven["nextOk"] is True, driven
                assert driven["dotOk"] is True, driven
                assert driven["swipeOk"] is True, driven
                assert driven["skipOk"] is True, driven
                assert driven["keyOk"] is True, driven
                assert driven["index"] == "2"
                assert driven["active"] == "2"
                assert driven["activeWidth"] > driven["idleWidth"] + 8
                assert driven["scrollWidth"] <= driven["innerWidth"]
                assert driven["violations"] == []
                assert driven["errors"] == []
                tall = driven["tall"]
                for name in ("art", "heading", "sub", "plans", "dots", "signup", "login"):
                    _assert_box_in_view(tall[name], driven, name)
                assert tall["plans"]["bottom"] <= tall["dots"]["top"] + 1
                assert tall["heading"]["bottom"] <= tall["sub"]["top"] + 1
                assert tall["login"]["bottom"] <= driven["innerHeight"]

    asyncio.run(run())
