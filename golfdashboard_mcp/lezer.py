"""Leest pagina's van Golfdashboard en Parrow in een browser, alleen lezen."""

import logging
import os
import re
from urllib.parse import urlparse

from playwright.async_api import TimeoutError as PwTimeout
from playwright.async_api import async_playwright

_LOG = logging.getLogger("golf.lezer")
TRACKERS = ("google-analytics.", "googletagmanager.", "doubleclick.", "hotjar.",
            "facebook.", "vimeo", "youtube", "whizzgolf", "clarity.ms")
GEEN_VENSTERS = """() => {
  const kloon = document.body.cloneNode(true);
  kloon.querySelectorAll('[role=dialog],dialog,.modal,script,style,noscript,iframe').forEach(e => e.remove());
  const houder = document.createElement('div');
  houder.style.cssText = 'position:absolute;left:-99999px;top:0;width:1200px';
  houder.append(...kloon.childNodes);
  document.body.append(houder);
  const tekst = houder.innerText;
  houder.remove();
  return tekst;
}"""
RESERVERINGEN = """() => [...document.querySelectorAll('main [title]')]
  .filter(e => /^\\d{4}-\\d{2}-\\d{2}$/.test(e.title))
  .map(e => ({datum: e.title, tekst: (e.nextElementSibling || e.parentElement).innerText}))"""


class LoginGeweigerd(Exception):
    """De website accepteert deze inloggegevens niet."""


class LeesFout(Exception):
    """De pagina zag er niet uit zoals verwacht."""


def netjes(tekst: str, maximum: int = 9000) -> str:
    regels = [re.sub(r"\s+", " ", r).strip() for r in tekst.splitlines()]
    return "\n".join(r for r in regels if r)[:maximum]


class Bezoek:
    """Een browsersessie voor een account; sluit de browser altijd weer."""

    def __init__(self, website: str, email: str, wachtwoord: str, sessie: str) -> None:
        self.website = website.rstrip("/")
        self.email, self.wachtwoord, self.sessie = email, wachtwoord, sessie

    async def __aenter__(self) -> "Bezoek":
        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.launch(
                executable_path=os.environ.get("CHROMIUM") or None,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                      "--disable-extensions", "--renderer-process-limit=1"],
            )
            self._context = await self._browser.new_context(
                locale="nl-NL", timezone_id="Europe/Amsterdam",
                viewport={"width": 1200, "height": 1600}, service_workers="block",
                storage_state=self.sessie if os.path.exists(self.sessie) else None,
            )
            self._context.set_default_timeout(30000)
            await self._context.route("**/*", self._poort)
            self._page = await self._context.new_page()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_) -> None:
        browser = getattr(self, "_browser", None)
        try:
            if browser:
                await browser.close()
        finally:
            await self._pw.stop()

    async def _poort(self, route) -> None:
        """Laat alleen leesverzoeken door, plus het openingsverzoek van Parrow."""
        verzoek = route.request
        host = urlparse(verzoek.url).hostname or ""
        # Parrow (Blazor) toont zijn pagina's pas na dit openingsverzoek. Daarna loopt alles over een
        # websocket die hier niet te filteren is; daarom klikt en typt de app op Parrow nooit iets.
        opening = (verzoek.method == "POST" and host.endswith(".parrow-golf.com")
                   and urlparse(verzoek.url).path == "/_blazor/negotiate")
        if verzoek.method not in ("GET", "HEAD", "OPTIONS") and not opening:
            if not any(t in host for t in TRACKERS):
                _LOG.info("Schrijfverzoek geblokkeerd: %s %s%s", verzoek.method, host,
                          re.sub(r"\d+|[0-9a-f-]{16,}", "*", urlparse(verzoek.url).path))
            await route.abort()
        elif verzoek.resource_type in ("image", "media", "font") or any(t in host for t in TRACKERS):
            await route.abort()
        else:
            await route.continue_()

    async def _rustig(self) -> None:
        try:
            await self._page.wait_for_load_state("networkidle", timeout=12000)
        except PwTimeout:
            pass
        await self._page.wait_for_timeout(700)

    async def _open(self, pad: str) -> None:
        await self._page.goto(self.website + pad, wait_until="domcontentloaded")
        await self._page.wait_for_selector("main h1, input#email", state="visible")
        if await self._page.locator("input#email").count():
            await self._login()
            await self._page.goto(self.website + pad, wait_until="domcontentloaded")
            await self._page.wait_for_selector("main h1")
        await self._rustig()

    async def _login(self) -> None:
        await self._page.fill("input#email", self.email)
        await self._page.fill("input#password", self.wachtwoord)
        async with self._page.expect_response(
            lambda r: r.url.endswith("/auth/token") and r.request.method == "GET"
        ) as wacht:
            await self._page.press("input#password", "Enter")
        antwoord = await wacht.value
        if antwoord.status in (400, 401, 403, 422):
            try:
                uitleg = str((await antwoord.json()).get("message", ""))
            except Exception:  # antwoord zonder leesbare uitleg
                uitleg = ""
            uitleg = re.sub(r"\S+@\S+", "***", uitleg).replace(self.wachtwoord, "***")[:120]
            raise LoginGeweigerd(f"status {antwoord.status} {uitleg}".strip())
        if not antwoord.ok:
            raise LeesFout(f"inloggen gaf status {antwoord.status}")
        await self._page.wait_for_selector("main h1")
        await self._bewaar()

    async def _bewaar(self) -> None:
        oud = os.umask(0o077)
        try:
            await self._context.storage_state(path=self.sessie)
        finally:
            os.umask(oud)

    async def _hoofdtekst(self) -> str:
        return netjes(await self._page.locator("main").inner_text())

    async def reserveringen(self) -> dict:
        await self._open("/reservations")
        kop = await self._page.locator("main h1").first.inner_text()
        if "reserver" not in kop.lower():
            raise LeesFout("reserveringenpagina niet herkend")
        lijst = [{"datum": r["datum"], "gegevens": netjes(r["tekst"]).replace("\n", ", ")}
                 for r in await self._page.evaluate(RESERVERINGEN)]
        uit = {"aantal": len(lijst), "reserveringen": lijst}
        if not lijst:
            uit["paginatekst"] = await self._hoofdtekst()
        return uit

    async def handicap(self) -> dict:
        await self._open("/scorecards")
        kaarten = await self._hoofdtekst()
        await self._open("/dashboard")
        blok = re.search(r"WHS\s+(-?\+?\d+[.,]\d)", await self._hoofdtekst())
        return {"handicap_whs": blok.group(1) if blok else "niet gevonden", "scorekaarten": kaarten}

    async def baanagenda(self) -> dict:
        await self._open("/course-calendar")
        return {"agenda": await self._hoofdtekst()}

    async def nieuws(self) -> dict:
        """Koppen van het clubnieuws, met de tekst van de nieuwste drie berichten."""
        await self._open("/news")
        kop = await self._page.locator("main h1").first.inner_text()
        if "nieuws" not in kop.lower():
            raise LeesFout("nieuwspagina niet herkend")
        items = self._page.locator("main .items-overview.articles .item")
        berichten = []
        for nr in range(min(await items.count(), 10)):
            info = items.nth(nr).locator(".info")
            titel = netjes(await info.locator(".title").inner_text())
            bericht = {"titel": titel, "datum": netjes(await info.locator(".date").inner_text())}
            if nr < 3:
                try:
                    # Openen is alleen bladeren; schrijfverzoeken houdt de poort hier tegen
                    await items.nth(nr).click(timeout=5000)
                    vak = self._page.locator("main .mobile-scroll-box.article").filter(has_text=titel)
                    await vak.first.wait_for(timeout=8000)
                    await self._page.wait_for_timeout(400)
                    bericht["tekst"] = netjes(await vak.first.inner_text(), 2500)
                except PwTimeout:
                    bericht["tekst"] = "kon niet worden geopend"
            berichten.append(bericht)
        return {"berichten": berichten}

    async def _stabiele_tekst(self) -> str:
        """Wacht tot de nageladen lijsten er staan: drie keer achter elkaar dezelfde tekst."""
        vorige, gelijk = "", 0
        for _ in range(25):
            await self._page.wait_for_timeout(1000)
            tekst = netjes(await self._page.evaluate(GEEN_VENSTERS))
            gelijk = gelijk + 1 if tekst == vorige else 0
            vorige = tekst
            if gelijk >= 3:
                return tekst
        raise LeesFout("wedstrijdpagina bleef veranderen")

    async def wedstrijden(self) -> dict:
        await self._open("/dashboard")
        await self._page.goto(self.website + "/redirect?to=tournament", wait_until="domcontentloaded")
        await self._page.wait_for_url(
            lambda u: (urlparse(u).hostname or "").endswith("parrow-golf.com"), timeout=40000)
        await self._page.wait_for_selector("text=Mijn inschrijvingen", state="attached")
        tekst = await self._stabiele_tekst()
        delen = re.split(r"(?m)^(Mijn wedstrijden|Mijn inschrijvingen|Wedstrijdkalender)$", tekst)
        uit: dict[str, str] = {}
        for naam, inhoud in zip(delen[1::2], delen[2::2]):
            uit[naam] = (uit.get(naam, "") + "\n" + inhoud).strip()
        if len(uit) < 3:  # indeling anders dan verwacht: geef de hele pagina
            uit = {"pagina": tekst}
        uit["toelichting"] = ("Mijn wedstrijden bevat de eigen starttijden (laatste 2), Mijn inschrijvingen de eigen "
                              "inschrijvingen (laatste 3), Wedstrijdkalender de eerstvolgende wedstrijden van de club "
                              "met de begintijd van de wedstrijd en de bezetting.")
        return uit
