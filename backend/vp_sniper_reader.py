"""Read-only VP Financials browser and verified signal-card parser."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from dotenv import dotenv_values
from backend.supertrend_options import IST

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
URL = "https://www.vpfinancials.in/strategy"
LOGIN_URL = "https://www.vpfinancials.in/login"
SYMBOLS = {"NIFTY": "NIFTY 50", "BANKNIFTY": "BANKNIFTY"}


@dataclass(frozen=True)
class Signal:
    side: str
    active: bool
    at: datetime
    entry: float
    stop: float | None

    def identity(self):
        return [self.at.isoformat(), self.side, self.entry]


def parse_card(body: str, index: str) -> Signal:
    """Parse only the labeled detail card, never the overview refresh clock."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if SYMBOLS[index] not in lines or f"{index}1!" not in lines:
        raise ValueError("Signal card symbol could not be verified")
    states = [(i, line) for i, line in enumerate(lines) if line in {"Active Signal", "Trade Exited"}]
    if len(states) != 1 or states[0][0] == 0:
        raise ValueError("No unambiguous signal card")
    i, state = states[0]
    active = state == "Active Signal"
    side = lines[i - 1]
    if side not in {"BUY", "SELL"}:
        raise ValueError("Signal direction could not be verified")
    prefix = "Active Since: " if active else "Exited: "
    timestamps = [line[len(prefix):] for line in lines if line.startswith(prefix)]
    if len(timestamps) != 1:
        raise ValueError("Signal timestamp could not be verified")
    at = datetime.strptime(timestamps[0], "%b %d, %Y - %I:%M %p").replace(tzinfo=IST)

    def price(label):
        if lines.count(label) != 1 or lines.index(label) + 1 >= len(lines):
            raise ValueError("Signal price could not be verified")
        value = float(lines[lines.index(label) + 1].replace(",", ""))
        if not isfinite(value) or value <= 0:
            raise ValueError("Signal price is invalid")
        return value

    return Signal(side, active, at, price("Entry Price"), price("Stop Loss (SL)") if active else None)


class BrowserReader:
    def __init__(self, driver, profile):
        self.context = driver.chromium.launch_persistent_context(
            str(profile), channel="chrome", headless=False, no_viewport=True,
        )
        self.page = self.find_authenticated_tab() or next(iter(self.context.pages), None)
        self.attempted_credentials = None
        self.last_login_attempt = None
        self.login_notice = None
        if self.page is None:
            self.page = self.context.new_page()
        if self.page.url in {"about:blank", "chrome://newtab/"}:
            self.navigate(URL)

    @staticmethod
    def at_path(page, path):
        url = urlsplit(page.url)
        return (url.scheme == "https" and url.hostname in {"www.vpfinancials.in", "vpfinancials.in"}
                and url.path.rstrip("/") == path)

    def navigate(self, url):
        from playwright.sync_api import TimeoutError

        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=6000)
        except TimeoutError:
            pass  # Do not create another tab if this navigation is still loading.

    def sync_navigation(self):
        # Page.url and context.pages are cached by synchronous Playwright.
        # Pump its event loop even when waiting on the operator's login.
        if not self.page.is_closed():
            self.page.locator("body").count()

    def find_authenticated_tab(self):
        for tab in self.context.pages:
            if self.at_path(tab, "/strategy") and (
                tab.get_by_role("link", name="Dashboard", exact=True).count()
                or tab.locator('a[href="/strategy/nifty"]').count()
            ):
                return tab
            for index, heading in SYMBOLS.items():
                if (self.at_path(tab, f"/strategy/{index.lower()}")
                        and tab.get_by_role("heading", name=heading, exact=True).count()):
                    return tab
        return None

    def waiting_reason(self):
        for tab in self.context.pages:
            if self.at_path(tab, "/strategy"):
                if tab.get_by_role("link", name="Login", exact=True).count():
                    return self.login_notice or "VP Strategy shows Login in the worker tab"
                return "VP Strategy loaded without its signed-in controls or signal cards"
            if self.at_path(tab, "/member/videos"):
                return "VP member dashboard is open; click Sniper Strategy"
            if self.at_path(tab, "/login"):
                return self.login_notice or "VP login is open in the worker tab"
        return "Open VP Strategy in the Sniper Chrome window"

    def maybe_sign_in(self):
        self.sync_navigation()
        if self.find_authenticated_tab() is not None:
            self.attempted_credentials = None
            self.login_notice = None
            return
        for tab in self.context.pages:
            if self.at_path(tab, "/member/videos"):
                self.page = tab
                self.navigate(URL)
                return
        if self.page.is_closed():
            return
        values = dotenv_values(ENV_FILE, interpolate=False) if ENV_FILE.is_file() else {}
        email = values.get("VP_FINANCIALS_EMAIL")
        password = values.get("VP_FINANCIALS_PASSWORD")
        if not email or not password:
            return
        credentials = (email, password)
        if self.attempted_credentials == credentials:
            return
        if self.last_login_attempt is not None and monotonic() - self.last_login_attempt < 60:
            return
        if (self.at_path(self.page, "/strategy")
                and self.page.get_by_role("link", name="Login", exact=True).count()):
            self.navigate(LOGIN_URL)
        location = urlsplit(self.page.url)
        if (location.scheme, location.netloc, location.path.rstrip("/")) != (
            "https", "www.vpfinancials.in", "/login",
        ):
            return
        form = self.page.locator("form").filter(has=self.page.locator('input[name="email"]'))
        if form.count() != 1:
            return
        # VP server-renders a GET form. Never fill it until the application's
        # submit handler is attached; a native submit would reload the login page.
        ready = form.evaluate("""form => Object.getOwnPropertyNames(form).some(
            key => key.startsWith('__reactProps') && typeof form[key]?.onSubmit === 'function'
        )""")
        if not ready:
            self.login_notice = "Waiting for the VP login form to finish loading."
            return
        email_input = form.locator('input[name="email"]')
        password_input = form.locator('input[type="password"][name="password"]')
        community = form.locator('select[name="community"]')
        submit = form.get_by_role("button", name="Login", exact=True)
        if not all(field.count() == 1 for field in (email_input, password_input, community, submit)):
            return
        # Resume Chrome autofill or an interrupted automated fill. Do not
        # overwrite a different account or a manual password.
        if email_input.input_value() not in ("", email) or password_input.input_value() not in ("", password):
            return
        self.last_login_attempt = monotonic()
        self.login_notice = "VP automatic sign-in did not reach Strategy. Check your credentials or complete verification in Chrome."
        community.select_option("stock", timeout=3000)
        email_input.fill(email, timeout=3000)
        password_input.fill(password, timeout=3000)
        if urlsplit(self.page.url)[:3] == location[:3]:
            from playwright.sync_api import TimeoutError
            try:
                submit.click(timeout=8000)
            except TimeoutError:
                self.login_notice = "VP Login was not confirmed; waiting to retry."
                return
            self.attempted_credentials = credentials
            # The site can redirect asynchronously after the click completes.
            try:
                self.page.wait_for_url("**/member/videos*", timeout=5000)
            except TimeoutError:
                pass
            if self.at_path(self.page, "/member/videos"):
                self.navigate(URL)

    def show_overview(self):
        self.sync_navigation()
        authenticated = self.find_authenticated_tab()
        if authenticated is not None:
            self.page = authenticated
        if self.page.is_closed():
            raise ValueError("VP Chrome was closed; click Open worker sign-in to reopen it")
        self.page.bring_to_front()
        if authenticated is None and (self.at_path(self.page, "/strategy")
                                      or self.page.url in {"about:blank", "chrome://newtab/"}):
            self.navigate(LOGIN_URL)

    def read(self, index):
        from playwright.sync_api import Error

        self.sync_navigation()
        authenticated = self.find_authenticated_tab()
        if authenticated is None:
            raise ValueError(self.waiting_reason())
        self.page = authenticated
        try:
            return self.read_detail(index)
        except Error:
            # One retry for a transient navigation or render failure. Keep the
            # same tab and never retry into a login page or an unrelated site.
            if self.page.is_closed() or not (
                self.at_path(self.page, "/strategy")
                or any(self.at_path(self.page, f"/strategy/{name.lower()}") for name in SYMBOLS)
            ):
                raise
            return self.read_detail(index)

    def read_detail(self, index):
        path = f"/strategy/{index.lower()}"
        if not self.at_path(self.page, path):
            # Keep the same origin and tab; a new tab need not inherit session state.
            self.navigate(urlsplit(self.page.url)._replace(path=path, query="", fragment="").geturl())
        if not self.at_path(self.page, path):
            raise ValueError("VP Financials redirected the signal page; waiting for sign-in")
        self.page.get_by_role("heading", name=SYMBOLS[index], exact=True).wait_for(timeout=3000)
        card = self.page.get_by_text("Active Signal", exact=True).or_(
            self.page.get_by_text("Trade Exited", exact=True))
        card.wait_for(timeout=3000)
        return parse_card(self.page.locator("body").inner_text(timeout=3000), index)


