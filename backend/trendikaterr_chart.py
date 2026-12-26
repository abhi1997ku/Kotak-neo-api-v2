"""Read the chart's rendered Table View using a dedicated, signed-in Chrome profile."""

from datetime import datetime, time, timedelta
import logging
from math import isfinite
import os
from urllib.parse import urlsplit
from uuid import uuid4

from backend.supertrend_options import IST
from backend.trendikaterr_paper import (
    CUTOFF, START, ChartReadDelay, Frame, Label, MINUTE, PUBLISH_GRACE, PUBLISHING,
)

URL = "https://indmoney.com/indstocks/app/tv"
DASHBOARD_URL = "http://localhost:5174/?workspace=strategy"
PANES = {
    "NIFTY": ("NIFTY 50", "INDI00012"),
    "BANKNIFTY": ("BANK NIFTY", "INDI00024"),
}
ROW_CELLS = """rows => rows.map(row => Array.from(
    row.querySelectorAll('[role=rowheader],[role=gridcell],td'),
    cell => cell.textContent.trim()
)).filter(cells => cells.length > 0)"""
SCROLL = """(cell, distance) => {
    for (let node = cell.parentElement; node; node = node.parentElement) {
        if (node.scrollHeight > node.clientHeight + 100) {
            const oldTop = node.scrollTop;
            node.scrollBy({top: distance, behavior: 'instant'});
            return [oldTop, node.scrollTop];
        }
    }
    throw Error('Table rows are not scrollable');
}"""
CHART_CLICK_POINT = """pane => {
    const box = pane.getBoundingClientRect();
    for (const [x, y] of [[0.40, 0.45], [0.60, 0.55], [0.25, 0.60], [0.62, 0.30]]) {
        const offset = {x: box.width * x, y: box.height * y};
        const hit = pane.ownerDocument.elementFromPoint(box.left + offset.x, box.top + offset.y);
        if (hit === pane || (hit && pane.contains(hit))) return offset;
    }
    return null;
}"""


def decode_row(cells, columns):
    def value(key):
        return cells[columns[key]]

    stamp = datetime.fromtimestamp(int(float(value("t_bar_time").replace(",", ""))), IST)
    shown = datetime.strptime(" ".join(cells[0].split()), "%a %d %b '%y %H:%M")
    if (shown != stamp.replace(tzinfo=None) or stamp.second
            or float(value("t_period_seconds")) != 60):
        raise ValueError("Table timestamp, IST timezone or candle interval does not match")
    buy, sell = value("Buy"), value("Sell")
    if buy not in {"∅", "1.00", "1"} or sell not in {"∅", "1.00", "1"}:
        raise ValueError("Unexpected TRENDIKATERR plot encoding")
    if buy != "∅" and sell != "∅":
        raise ValueError("Conflicting BUY and SELL on the same candle")
    side = "BUY" if buy != "∅" else "SELL" if sell != "∅" else None
    return stamp, (float(value("Close").replace(",", "")), side)


class UnpublishedCandle(ChartReadDelay):
    """A verified table has not yet published the next closed row."""


class ChromeTableReader:
    def __init__(self, profile):
        self.profile = profile
        self.driver = self.context = self.page = self.cdp = None
        self.bank_page = None
        self.dashboard_tab = None
        self.dashboard_loaded = False
        self.crashed_pages = set()
        self.chart_navigation_pending = False
        self.errors = {}
        self.frames = {}
        self.verified_pages = {}
        self.generation = uuid4().hex
        self.next_launch = None
        self.launch_error = None
        self.preflight = {}

    def close(self):
        try:
            if self.context:
                self.context.close()
        finally:
            if self.driver:
                self.driver.stop()
            self.driver = self.context = self.page = self.cdp = None
            self.bank_page = None
            self.dashboard_tab = None
            self.dashboard_loaded = False
            self.crashed_pages.clear()
            self.chart_navigation_pending = False
            self.frames.clear()
            self.verified_pages.clear()
            self.preflight.clear()
            self.generation = uuid4().hex

    def open(self, now):
        if self.context and self.adopt_chart():
            self.load_dashboard()
            return
        if self.page and not self.page.is_closed() and self.page not in self.crashed_pages and self.cdp:
            self.load_dashboard()
            if self.chart_navigation_pending:
                self.navigate_chart()
            return
        if self.next_launch and now < self.next_launch:
            raise RuntimeError(f"Waiting to reconnect to Chrome: {self.launch_error or 'startup incomplete'}")
        self.next_launch = now + timedelta(seconds=30)
        from playwright.sync_api import sync_playwright

        self.close()
        self.driver = sync_playwright().start()
        self.context = self.driver.chromium.launch_persistent_context(
            str(self.profile), channel="chrome", headless=False, no_viewport=True,
        )
        initial_pages = list(self.context.pages)
        if os.getenv("TRENDIKATERR_NO_DASHBOARD_TAB") != "1":
            self.dashboard_tab = next((tab for tab in initial_pages if urlsplit(tab.url).netloc == urlsplit(DASHBOARD_URL).netloc), None)
            if self.dashboard_tab is None:
                self.dashboard_tab = self.context.new_page()
        self.page = self.context.new_page()
        self.page.on("crash", self.mark_crashed)
        for initial in initial_pages:
            if initial.url.split("?")[0].rstrip("/") in {"about:blank", "chrome://newtab", URL}:
                initial.close()
        self.page.set_default_timeout(2200)
        self.cdp = self.context.new_cdp_session(self.page)
        self.load_dashboard()
        self.chart_navigation_pending = True
        self.navigate_chart()

    def mark_crashed(self, page):
        self.crashed_pages.add(page)

    def navigate_chart(self):
        self.page.goto(URL, wait_until="domcontentloaded", timeout=10000)
        self.chart_navigation_pending = False

    @staticmethod
    def is_chart(page):
        current = urlsplit(page.url)
        if current.scheme != "https":
            return False
        path = current.path.rstrip("/")
        return (
            current.hostname in {"www.indstocks.com", "indstocks.com"} and path == "/app/tv"
            or current.hostname in {"www.indmoney.com", "indmoney.com"} and path == "/indstocks/app/tv"
        )

    @staticmethod
    def has_pane(page, index):
        code = PANES[index][1]
        chart = page.frame_locator("iframe").first
        back = chart.get_by_role("button", name="Back to chart", exact=True)
        if back.is_visible():
            return True  # table() validates the exact symbol and timeframe.
        return chart.locator(f'[aria-label="Chart for {code}, 1 minute"]').count() == 1

    def adopt_chart(self):
        candidates = [tab for tab in self.context.pages
                      if tab is not self.bank_page and not tab.is_closed()
                      and tab not in self.crashed_pages and self.is_chart(tab)]
        if self.page in candidates and self.cdp and any(self.has_pane(self.page, index) for index in PANES):
            return True
        for tab in reversed(candidates):
            if not any(self.has_pane(tab, index) for index in PANES):
                continue
            if tab is not self.page or self.cdp is None:
                if self.cdp:
                    self.cdp.detach()
                self.page = tab
                tab.on("crash", self.mark_crashed)
                self.page.set_default_timeout(2200)
                self.cdp = self.context.new_cdp_session(tab)
                self.chart_navigation_pending = False
                self.frames.clear()
                self.preflight.clear()
                self.generation = uuid4().hex
            return True
        return False

    def load_dashboard(self):
        tab = self.dashboard_tab
        if tab is None or tab.is_closed() or self.dashboard_loaded:
            return
        from playwright.sync_api import Error

        try:
            response = tab.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=1800)
            self.dashboard_loaded = bool(response and response.ok)
        except Error:
            # The frontend starts independently; retry without blocking chart reads.
            pass

    def verify_chart(self):
        if not self.is_chart(self.page):
            raise ValueError("Sign in to INDstocks in the paper Chrome window and open the chart")
        if self.cdp.send("Browser.getWindowForTarget")["bounds"]["windowState"] == "minimized":
            raise ValueError("Paper chart is minimized. Restore it; another window can cover it")

    def page_for(self, index):
        if index == "NIFTY":
            return self.page
        page = self.bank_page
        if page is None or page.is_closed() or page in self.crashed_pages:
            if page is not None and not page.is_closed():
                page.close()
            page = self.context.new_page()
            self.bank_page = page
            page.on("crash", self.mark_crashed)
            page.set_default_timeout(2200)
            self.frames.pop(index, None)
        if page.url == "about:blank" or page.url.startswith("chrome-error:"):
            page.goto(URL, wait_until="domcontentloaded", timeout=10000)
        if not self.is_chart(page):
            raise ValueError("Sign in to INDstocks in the dedicated BANK NIFTY tab")
        return page

    def table(self, index):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        name, code = PANES[index]
        page = self.page if index == "NIFTY" else self.bank_page
        # A manually opened table can be in either of the signed-in chart
        # tabs. Match its verified instrument header rather than tab order.
        table_name = f"{name} · NSE"
        chart = None
        for tab in (page, *(p for p in self.context.pages if p is not page)):
            if tab is None or tab.is_closed() or tab in self.crashed_pages or not self.is_chart(tab):
                continue
            for candidate in tab.frames:
                if candidate.get_by_role("grid", name="Table view", exact=True).get_by_role(
                        "columnheader", name=table_name, exact=True).is_visible():
                    page, chart = tab, candidate
                    break
            if chart is not None:
                break
        if chart is None:
            page = self.page_for(index)
            chart = page.frame_locator("iframe").first
        back = chart.get_by_role("button", name="Back to chart", exact=True)
        grid = chart.get_by_role("grid", name="Table view", exact=True)
        active = grid.get_by_role("columnheader", name=f"{name} · NSE", exact=True)
        step = "checking the active Table View"
        try:
            if not active.is_visible():
                if back.is_visible():
                    step = "returning from Table View to the chart"
                    back.click()
                step = "finding the 1-minute chart pane"
                pane = chart.locator(f'[aria-label="Chart for {code}, 1 minute"]')
                point = pane.evaluate(CHART_CLICK_POINT)
                if not point:
                    raise ChartReadDelay(f"{name}: no clickable chart region is visible")
                step = "opening the chart context menu"
                pane.click(button="right", position=point)
                step = "opening Table View from the menu"
                menu = chart.get_by_role("cell", name="Table view", exact=True)
                menu.click()
            header = grid.get_by_role("row").first
            step = "verifying the Table View symbol"
            header.get_by_role("columnheader", name=f"{name} · NSE", exact=True).wait_for()
            step = "verifying the 1-minute Table View timeframe"
            header.get_by_role("columnheader", name="Date · 1m", exact=True).wait_for()
            step = "finding the TRENDIKATERR columns"
            header.get_by_role("columnheader", name="TRENDIKATERR", exact=False).wait_for()
            names = grid.get_by_role("row").nth(1).get_by_role("columnheader").all_text_contents()
        except BrowserTimeout as exc:
            raise ChartReadDelay(f"{name}: timed out {step}") from exc
        required = {"Open", "High", "Low", "Close", "t_bar_time", "t_period_seconds", "Buy", "Sell"}
        if any(names.count(key) != 1 for key in required):
            raise ValueError("Missing or ambiguous TRENDIKATERR table columns; enable TTC and TRENDIKATERR")
        return page, grid, {key: names.index(key) + 1 for key in required}

    @staticmethod
    def scroll(page, headers, distance):
        before = headers.all_text_contents()
        old_top, new_top = headers.first.evaluate(SCROLL, distance)
        if old_top != new_top:
            for _ in range(15):
                page.wait_for_timeout(100)
                if headers.all_text_contents() != before:
                    break
            else:
                raise ChartReadDelay("Table View did not update after scrolling")
        return old_top != new_top

    def snapshot(self, index, through):
        page, grid, columns = self.table(index)
        headers = grid.get_by_role("rowheader")
        opening = through.replace(hour=9, minute=15)
        cache = self.frames.get(index)
        if cache and cache.closed_through.date() != through.date():
            cache = None
        prior = cache.closed_through if cache else opening
        lower = max(opening, prior)
        expected = through - MINUTE
        rows = grid.get_by_role("row").evaluate_all(ROW_CELLS)
        stamps = {decode_row(row, columns)[0] for row in rows}
        # A newly opened table often already renders the most recent rows in
        # its overscan buffer, even when the scroll position is not zero.
        if expected not in stamps:
            self.scroll(page, headers, -1000000)
            rows = grid.get_by_role("row").evaluate_all(ROW_CELLS)
            stamps = {decode_row(row, columns)[0] for row in rows}
        if expected not in stamps:
            if expected - MINUTE in stamps or (through.time() == START and stamps
                                               and max(stamps).date() < through.date()):
                raise UnpublishedCandle(f"Missing closed candle at {expected:%H:%M} IST")
            raise ChartReadDelay(f"Cannot verify the latest closed candle at {expected:%H:%M} IST")
        collected = {}
        research = {}
        for _ in range(45):
            for row in rows:
                stamp, data = decode_row(row, columns)
                if stamp < through:
                    if stamp in collected and collected[stamp] != data:
                        raise ValueError("Inconsistent closed candle in overlapping table rows")
                    collected[stamp] = data
                    try:
                        o, h, l = (float(row[columns[key]].replace(",", ""))
                                   for key in ("Open", "High", "Low"))
                        close, side = data
                        if all(isfinite(x) and x > 0 for x in (o, h, l, close)) and l <= min(o, close) <= max(o, close) <= h:
                            research[stamp] = (o, h, l, close, side)
                    except (ValueError, TypeError, IndexError):
                        pass  # An unusable OHLC research row is not invented.
            if not collected:
                raise ValueError("Waiting for chart to publish the latest closed candle")
            oldest = min(collected)
            previous_label = any(stamp < opening and side for stamp, (_, side) in collected.items())
            opening_label = collected.get(opening, (None, None))[1]
            if oldest <= lower and (cache or previous_label or opening_label):
                break
            if not self.scroll(page, headers, 650):
                raise ValueError("Table View has no more candle history")
            rows = grid.get_by_role("row").evaluate_all(ROW_CELLS)
        else:
            raise ValueError("Could not verify the opening signal and continuous table history")

        stamp = lower
        while stamp < through:
            if stamp not in collected:
                raise ChartReadDelay(f"Missing closed candle at {stamp:%H:%M} IST")
            stamp += MINUTE
        if not cache and not opening_label:
            # Continue minute-by-minute backwards until the first prior plot.
            for stamp in sorted((t for t in collected if t < opening), reverse=True):
                if stamp.date() != opening.date():
                    last_date = stamp.date()
                    break
            else:
                raise ValueError("Previous session is not available")
            dated = sorted({stamp.date() for stamp in collected if stamp.date() <= last_date},
                           reverse=True)
            for day in dated:
                stamp = datetime.combine(day, time(15, 29), IST)
                if collected.get(stamp + MINUTE, (None, None))[1]:
                    stamp += MINUTE
                while stamp in collected and not collected[stamp][1]:
                    stamp -= MINUTE
                if stamp in collected:
                    break
                if stamp.time() != time(9, 14):
                    raise ValueError("Gap before the previous session's last signal")
            else:
                raise ValueError("No recent confirmed signal")
        self.verify_chart()
        grid.get_by_role("columnheader", name=f"{PANES[index][0]} · NSE", exact=True).wait_for()
        labels = {label.candle_at: label for label in cache.labels} if cache else {}
        for stamp, (spot, side) in collected.items():
            if stamp in labels and (labels[stamp].side != side or labels[stamp].spot != spot):
                raise ValueError("Previously confirmed chart data changed")
        labels.update({stamp: Label(stamp, side, spot)
                       for stamp, (spot, side) in collected.items() if side})
        self.verified_pages[index] = page
        return Frame(index, self.generation, datetime.now(IST), through, tuple(labels.values()),
                     cache.opening_spot if cache else collected[opening][0],
                     collected[through - MINUTE][0], tuple(sorted(research.items())))

    def read(self, on_pane=None, on_history=None):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        now = datetime.now(IST)
        try:
            self.open(now)
            self.verify_chart()
        except Exception as exc:
            reason = str(exc).splitlines()[0]
            if not self.cdp and not reason.startswith("Waiting to reconnect to Chrome:"):
                self.launch_error = reason
                logging.getLogger(__name__).warning("Paper chart startup: %s", reason)
            self.frames.clear()
            self.preflight.clear()
            self.generation = uuid4().hex
            self.errors = {index: f"Chrome reader: {reason}" for index in PANES}
            return {}
        self.launch_error = None
        if now.weekday() >= 5 or not START <= now.time() < CUTOFF:
            self.frames.clear()
            self.errors = {index: "Waiting for 09:16–15:15 IST session" for index in PANES}
            if now.weekday() < 5 and now.time() < START:
                for index, (name, _) in PANES.items():
                    self.errors[index] = (
                        "Chart pane found; waiting for the first closed candle at 09:16 IST"
                        if self.has_pane(self.page, index)
                        else f"{name} 1-minute pane not found in the agent's chart tab"
                    )
            if now.weekday() < 5 and now.time() >= time(15, 30):
                through = now.replace(hour=15, minute=30, second=0, microsecond=0)
                for index in PANES:
                    if self.preflight.get(index) != through:
                        try:
                            frame = self.snapshot(index, through)
                            if on_history:
                                on_history(frame)
                            self.preflight[index] = through
                        except Exception as exc:
                            self.errors[index] = f"Chart preflight: {str(exc).splitlines()[0]}"
                    if self.preflight.get(index) == through:
                        self.errors[index] = "Chart history verified; waiting for the next session"
            return {}

        results = {}
        for index in PANES:
            through = datetime.now(IST).replace(second=0, microsecond=0)
            try:
                cache = self.frames.get(index)
                source = self.verified_pages.get(index)
                if (cache and cache.closed_through == through and source is not None
                        and not source.is_closed() and source not in self.crashed_pages and self.is_chart(source)):
                    self.verify_chart()
                    frame = Frame(index, self.generation, datetime.now(IST), through,
                                  cache.labels, cache.opening_spot, cache.latest_spot)
                else:
                    frame = self.snapshot(index, through)
                self.frames[index] = results[index] = frame
                self.errors.pop(index, None)
            except UnpublishedCandle as exc:
                if datetime.now(IST) - through < PUBLISH_GRACE:
                    self.errors[index] = PUBLISHING
                else:
                    self.errors[index] = exc
            except (ChartReadDelay, BrowserTimeout) as exc:
                self.errors[index] = ChartReadDelay(str(exc).splitlines()[0])
            except Exception as exc:
                self.frames.pop(index, None)
                self.errors[index] = f"Chart reader: {str(exc).splitlines()[0]}"
            if on_pane:
                on_pane(index, results.get(index), self.errors.get(index))
        return results
