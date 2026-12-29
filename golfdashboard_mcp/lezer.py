"""Leest pagina's van Golfdashboard en Parrow in een browser, alleen lezen."""

import datetime as dt
import difflib
import logging
import os
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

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


MAANDEN = ("jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec")
KAART = re.compile(r"\b(?:ma|di|wo|do|vr|za|zo)\s+(\d{1,2})\s+(" + "|".join(MAANDEN) + r"|maa)\s+(\d{1,2}:\d{2})\s+([^\n]+)", re.I)
MAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
TELEFOON = re.compile(r"\+?\(?\d(?:[ ()-]*\d){8,}")
PRIVEMAIL = re.compile(r"@(?:gmail|googlemail|outlook|hotmail|live|msn|icloud|me|mac|yahoo|ziggo|kpnmail|planet|home|"
                       r"hetnet|xs4all|upcmail|casema|chello|online|telfort|tele2|proton|protonmail|gmx)\.", re.I)


def zonder_contact(tekst: str) -> str:
    """Haalt telefoonnummers en persoonlijke mailadressen weg; het adres van de commissie blijft."""
    voor, scheiding, na = tekst.partition("Contactinformatie")
    voor = MAIL.sub(lambda m: "" if PRIVEMAIL.search(m.group()) else m.group(), voor)
    return netjes(TELEFOON.sub("", voor + scheiding + MAIL.sub("", na)))


def vandaag_nl() -> dt.date:
    return dt.datetime.now(ZoneInfo("Europe/Amsterdam")).date()


def plat(tekst: str) -> str:
    return re.sub(r"[^a-z0-9]", "", tekst.lower())


def kaarten(kalender: str) -> list[dict]:
    """De wedstrijden uit het overzicht, met een volledige datum."""
    vandaag, uit = vandaag_nl(), []
    for dag, maand, tijd, titel in KAART.findall(kalender):
        nr = 3 if maand.lower() == "maa" else MAANDEN.index(maand.lower()) + 1
        opties = []
        for jaar in (vandaag.year - 1, vandaag.year, vandaag.year + 1):
            try:
                opties.append(dt.date(jaar, nr, int(dag)))
            except ValueError:
                pass
        if opties:
            datum = min(opties, key=lambda d: abs((d - vandaag).days))
            uit.append({"titel": titel.strip(), "datum": datum.isoformat(), "tijd": tijd})
    return uit


def kies(lijst: list[dict], naam: str, datum: str) -> list[int]:
    """Plaatsen in de lijst die bij de vraag passen; komende wedstrijden eerst."""
    woorden = [plat(w) for w in naam.split() if plat(w)]
    raak = [i for i, k in enumerate(lijst)
            if woorden and (all(w in plat(k["titel"]) for w in woorden) or plat(naam) in plat(k["titel"]))]
    if not raak and woorden:
        namen = [re.sub(r"\d+|holes", "", plat(k["titel"])) for k in lijst]
        dicht = difflib.get_close_matches(re.sub(r"\d+|holes", "", plat(naam)), namen, n=5, cutoff=0.6)
        raak = [i for i, n in enumerate(namen) if n in dicht]
    if not woorden:
        raak = list(range(len(lijst)))
    if datum:
        raak = [i for i in raak if lijst[i]["datum"] == datum]
    vandaag = vandaag_nl().isoformat()
    return sorted(raak, key=lambda i: (lijst[i]["datum"] < vandaag, lijst[i]["datum"], lijst[i]["tijd"]))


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
        # websocket die hier niet te filteren is; daarom klikt de app op Parrow alleen op de titel van
        # een wedstrijd, nooit op een knop, en typt hij niets.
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

    async def _parrow(self) -> str:
        """Opent het wedstrijddashboard en geeft de tekst."""
        await self._open("/dashboard")
        await self._page.goto(self.website + "/redirect?to=tournament", wait_until="domcontentloaded")
        await self._page.wait_for_url(
            lambda u: (urlparse(u).hostname or "").endswith("parrow-golf.com"), timeout=40000)
        await self._page.wait_for_selector("text=Mijn inschrijvingen", state="attached")
        return await self._stabiele_tekst()

    async def wedstrijd(self, naam: str, datum: str) -> dict:
        """Details van een wedstrijd uit het overzicht. Klikt alleen op de titel, nooit op een knop."""
        kalender = (await self._parrow()).rpartition("Wedstrijdkalender")[2]
        lijst = kaarten(kalender)
        raak = kies(lijst, naam, datum)
        if not raak:
            return {"gevonden": False, "wedstrijden_in_overzicht": lijst}
        gekozen = lijst[raak[0]]
        # Dezelfde titel kan ook hoger op de pagina staan (eigen inschrijving); de kalender staat onderaan
        titels = self._page.locator("article").get_by_text(gekozen["titel"], exact=True)
        zelfde = [i for i, k in enumerate(lijst) if k["titel"] == gekozen["titel"]]
        plaats = await titels.count() - len(zelfde) + zelfde.index(raak[0])
        if plaats < 0:
            raise LeesFout("wedstrijd niet terug te vinden op de pagina")
        titel = titels.nth(plaats)
        if await titel.evaluate("e => !!e.closest('a,button,input,[role=button]')"):
            raise LeesFout("titel zit in een knop; niet aangeklikt")
        # Het welkomstvenster blijft staan: het klikje gaat rechtstreeks naar de titel
        await titel.dispatch_event("click")
        await self._page.wait_for_url(re.compile(r"/calendar/match/[0-9a-f-]{36}/information$"), timeout=15000)
        await self._page.wait_for_selector("text=Wedstrijdinformatie", state="attached", timeout=15000)
        tekst = await self._stabiele_tekst()
        if plat(gekozen["titel"]) not in plat(tekst):
            raise LeesFout("andere wedstrijd geopend dan gevraagd")
        return {"gevonden": True, "wedstrijd": gekozen, "details": zonder_contact(tekst),
                "ook_mogelijk": [lijst[i] for i in raak[1:]]}

    async def wedstrijden(self) -> dict:
        tekst = await self._parrow()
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
