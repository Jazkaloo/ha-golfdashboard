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


# Losse stukjes tekst van de pagina, in volgorde, zonder vensters
STUKJES = """() => {
  const uit = [];
  for (const vak of document.querySelectorAll('article')) {
    if (vak.parentElement.closest('article')) continue;
    const loop = document.createTreeWalker(vak, NodeFilter.SHOW_TEXT);
    while (loop.nextNode()) {
      const tekst = loop.currentNode.textContent.replace(/\\s+/g, ' ').trim();
      if (tekst && !loop.currentNode.parentElement.closest('[role=dialog],dialog,.modal,script,style')) uit.push(tekst);
    }
  }
  return uit;
}"""


# Kaarten in de wedstrijdkalender. Merkt de titel van elke kaart, zodat die later zonder twijfel is aan te klikken
KAARTEN = r"""() => {
  document.querySelectorAll('[data-golf-nr]').forEach(e => e.removeAttribute('data-golf-nr'));
  const blok = n => { let e = n.parentElement;
    while (e.parentElement && getComputedStyle(e).display === 'inline') e = e.parentElement; return e; };
  const st = [];
  for (const vak of document.querySelectorAll('article')) {
    if (vak.parentElement.closest('article')) continue;
    const loop = document.createTreeWalker(vak, NodeFilter.SHOW_TEXT);
    while (loop.nextNode()) {
      const n = loop.currentNode;
      if (n.parentElement.closest('[role=dialog],dialog,.modal,script,style')) continue;
      const b = blok(n), v = st[st.length - 1];
      if (v && v.b === b) v.t += n.textContent; else st.push({b, t: n.textContent});
    }
  }
  const s = st.map(x => ({b: x.b, t: x.t.replace(/\s+/g, ' ').trim()})).filter(x => x.t);
  const start = i => i + 4 < s.length && /^(ma|di|wo|do|vr|za|zo)$/i.test(s[i].t) && /^\d{1,2}$/.test(s[i + 1].t)
    && /^(jan|feb|mrt|maa|apr|mei|jun|jul|aug|sep|okt|nov|dec)$/i.test(s[i + 2].t) && /^\d{1,2}:\d{2}$/.test(s[i + 3].t);
  const uit = [];
  for (let i = 0; i < s.length; i++) {
    if (!start(i)) continue;
    let j = i + 4;
    if (s[j].t === 'Qualifying') j++;
    if (j >= s.length) break;
    let k = j + 1; const rest = [];
    while (k < s.length && !start(k)) rest.push(s[k++].t);
    s[j].b.setAttribute('data-golf-nr', uit.length);
    uit.push({weekdag: s[i].t.toLowerCase(), dag: +s[i + 1].t, maand: s[i + 2].t.toLowerCase(), tijd: s[i + 3].t,
      titel: s[j].t.replace(/^Qualifying\s*/, ''), ingeschreven: /\bIngeschreven\b/.test(rest.slice(0, 4).join(' ')),
      geannuleerd: rest.slice(0, 4).includes('Geannuleerd'),
      bezetting: (rest.slice(0, 6).find(r => /^\d+\/\d+$/.test(r)) || '')});
    i = k - 1;
  }
  return uit;
}"""
# De labels boven de kalender, zoals Selectie: Actueel
LABELS = """() => Object.fromEntries([...document.querySelectorAll('article strong')].map(e =>
  [e.parentElement.textContent.replace(e.textContent, '').replace(/\\s+/g, ' ').trim(), e.textContent.trim()]))"""
ONGEFILTERD = {"Selectie": "Actueel"}
# De kalender toont steeds een deel van de lijst; geeft de som van de scrollstanden terug
SCHUIF = """(naar) => {
  const alle = [document.scrollingElement, ...document.querySelectorAll('*')];
  let som = 0;
  for (const e of new Set(alle)) {
    if (!e || e.scrollHeight <= e.clientHeight + 20) continue;
    if (e !== document.scrollingElement && !/auto|scroll/.test(getComputedStyle(e).overflowY)) continue;
    if (naar !== 'meet') e.scrollTop = naar === 'begin' ? 0 : e.scrollTop + Math.max(100, e.clientHeight * (naar === 'terug' ? -0.3 : 0.5));
    som += e.scrollTop;
  }
  return Math.round(som);
}"""


MAANDEN = ("jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec")
WEEKDAGEN = ("ma", "di", "wo", "do", "vr", "za", "zo")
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


def met_datum(kaart: dict, jaar: int | None) -> dict | None:
    """Zet de datum voluit. De weekdag bepaalt of het jaar klopt; anders None."""
    nr = 3 if kaart["maand"] == "maa" else MAANDEN.index(kaart["maand"]) + 1
    vandaag, raak = vandaag_nl(), []
    for j in [jaar] if jaar else (vandaag.year - 1, vandaag.year, vandaag.year + 1):
        try:
            dag = dt.date(j, nr, kaart["dag"])
        except ValueError:
            continue
        if WEEKDAGEN[dag.weekday()] == kaart["weekdag"]:
            raak.append(dag)
    if not raak:
        return None
    datum = min(raak, key=lambda d: abs((d - vandaag).days))
    uit = {"titel": kaart["titel"], "datum": datum.isoformat(), "tijd": kaart["tijd"], "ingeschreven": kaart["ingeschreven"]}
    if kaart["geannuleerd"]:
        uit["geannuleerd"] = True
    if kaart["bezetting"]:
        uit["bezetting"] = kaart["bezetting"]
    return uit


def kern(tekst: str) -> str:
    """Naam zonder cijfers en 'holes', om schrijfwijzen te vergelijken."""
    return re.sub(r"\d+|holes", "", plat(tekst))


def past(naam: str, titels) -> set[str]:
    """De titels die bij de gevraagde naam passen, ook als de club de naam wisselend schrijft."""
    titels = set(titels)
    woorden = [plat(w) for w in naam.split() if plat(w)]
    if not woorden:
        return titels

    def staat_in(woord: str, titel: str) -> bool:
        return woord in titel or (len(woord) > 4 and woord.endswith("s") and woord[:-1] in titel)

    raak = {t for t in titels if all(staat_in(w, plat(t)) for w in woorden) or plat(naam) in plat(t)}
    kernen = {t: kern(t) for t in titels}
    for grens in (0.85,) if raak else (0.85, 0.6):
        dicht = difflib.get_close_matches(kern(naam), set(kernen.values()), n=8, cutoff=grens) if kern(naam) else []
        # Andere cijfers in de naam (9 of 18 holes) zijn een andere wedstrijd
        getallen = set(re.findall(r"\d+", naam))
        raak |= {t for t in titels if kernen[t] in dicht and getallen <= set(re.findall(r"\d+", t))}
        if raak:
            break
    return raak


def zoekwoord(naam: str) -> str:
    """Kort begin van het langste woord: vindt ook andere schrijfwijzen; daarna wordt zelf vergeleken."""
    woorden = [w for w in naam.lower().split() if w not in ("holes", "hole", "wedstrijd") and not re.search(r"\d", w)]
    if not woorden:
        return ""
    begin = re.split(r"[^a-z\u00e0-\u00ff]", max(woorden, key=len))[0]
    return begin[:4] if len(begin) > 3 else begin[:2]


def voornaam_eerst(naam: str) -> str:
    """Maakt van 'Berg, van den P. (Piet)' 'Piet van den Berg'; een onbekende vorm blijft zoals hij is."""
    m = re.fullmatch(r"([^,]+),\s*(.*?)\s*((?:[^\W\d_]{1,3}\.\s?-?)*)\s*(?:\(([^()]+)\))?", naam.strip())
    if not m or not (m[4] or m[3]):
        return naam
    return " ".join(d for d in ((m[4] or m[3]).strip(), m[2], m[1].strip()) if d)


def lees_uitslag(stukjes: list[str]) -> dict:
    """Maakt van de losse teksten van de uitslagpagina rijen met plaats, naam en scores."""
    if "Spelers" not in stukjes:
        raise LeesFout("uitslag niet herkend")
    begin = stukjes.index("Spelers")
    rest = stukjes[begin:]

    def is_naam(tekst: str) -> bool:
        return bool(re.search(r"[^\W\d_]{2}", tekst)) and "," in tekst

    # Een rij is: plaats, initialen, naam (bij teams meer namen), scores
    starts = [i for i in range(2, len(rest)) if is_naam(rest[i]) and re.fullmatch(r"[^\W\d_]{1,4}", rest[i - 1])
              and rest[i - 1].isupper()]
    if not starts:
        raise LeesFout("geen spelers in de uitslag gevonden")
    kop = rest[1:starts[0] - 2]
    rijen = []
    for nr, i in enumerate(starts):
        eind = starts[nr + 1] - 2 if nr + 1 < len(starts) else len(rest)
        stuk = rest[i:eind]
        namen = [s for s in stuk if is_naam(s)]
        waarden = [s for s in stuk if not is_naam(s)][:len(kop)]
        plaats = rest[i - 2]
        if not re.fullmatch(r"T?\d+", plaats):
            # Teruggetrokken, gediskwalificeerd en dergelijke: geen klassering en vaak lege kolommen
            rijen.append({"plaats": plaats, "naam": " / ".join(namen), "score": "geen klassering"})
            continue
        if len(waarden) != len(kop):
            raise LeesFout("uitslag heeft een andere indeling dan verwacht")
        rijen.append({"plaats": plaats, "naam": " / ".join(namen), "score": dict(zip(kop, waarden))})
    if not re.fullmatch(r"T?1", rijen[0]["plaats"]):
        raise LeesFout("uitslag begint niet bij de eerste plaats")
    return {"rijen": rijen}


class LoginGeweigerd(Exception):
    """De website accepteert deze inloggegevens niet."""


class GeenJaar(Exception):
    """Dit jaar staat niet in de wedstrijdkalender."""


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
        # een wedstrijd en in het filtervenster van de kalender, nooit op een knop bij een wedstrijd.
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

    async def _stabiele_tekst(self, tussen: int = 1000, klaar: str = "") -> str:
        """Wacht tot de nageladen lijsten er staan: vier keer achter elkaar dezelfde tekst.

        Met klaar telt de tekst pas als dit patroon erin staat; zonder dat patroon geldt na 6 seconden de tekst zelf.
        """
        vorige, gelijk = "", 0
        for nr in range(25000 // tussen):
            await self._page.wait_for_timeout(tussen)
            tekst = netjes(await self._page.evaluate(GEEN_VENSTERS))
            gelijk = gelijk + 1 if tekst == vorige else 0
            vorige = tekst
            if gelijk >= 3 and (not klaar or nr * tussen >= 6000 or re.search(klaar, tekst)):
                return tekst
        raise LeesFout("wedstrijdpagina bleef veranderen")

    async def _parrow(self) -> None:
        """Gaat via het golfdashboard naar het wedstrijddashboard."""
        await self._open("/dashboard")
        await self._page.goto(self.website + "/redirect?to=tournament", wait_until="domcontentloaded")
        await self._page.wait_for_url(
            lambda u: (urlparse(u).hostname or "").endswith("parrow-golf.com"), timeout=40000)
        await self._page.wait_for_selector("text=Mijn inschrijvingen", state="attached")

    async def _naar_kalender(self) -> None:
        await self._page.set_viewport_size({"width": 1200, "height": 6000})
        deel = urlparse(self._page.url)
        await self._page.goto(f"{deel.scheme}://{deel.netloc}/calendar", wait_until="domcontentloaded")
        await self._page.wait_for_function(f"() => ({LABELS})().Selectie", timeout=20000)
        await self._vrij()

    async def _schone_kalender(self) -> None:
        await self._naar_kalender()
        if await self._page.evaluate(LABELS) != ONGEFILTERD:
            await self._filter_terug()

    async def _kalender(self) -> list[dict]:
        """De actuele wedstrijden uit de wedstrijdkalender."""
        await self._schone_kalender()
        return await self._lees_kaarten(None)

    async def _vrij(self) -> None:
        """Wacht tot het filter weer te bedienen is; tijdens het laden zet de site alles even uit."""
        knop = self._page.locator("article").get_by_role("button", name="Wedstrijdcommissie", exact=True)
        gelijk = 0
        for _ in range(100):
            await self._page.wait_for_timeout(150)
            gelijk = gelijk + 1 if await knop.count() == 1 and await knop.is_enabled() else 0
            if gelijk >= 3:
                return
        raise LeesFout("filter van de wedstrijdkalender niet te bedienen")

    async def _knop(self, naam: str, rol: str = "link") -> None:
        """Bedient alleen het filter naast de kalender; andere knoppen gebruikt de app niet."""
        if (naam, rol) not in (("Alle", "link"), ("Jaar", "button"), ("Reset filters", "link")):
            raise LeesFout("knop niet toegestaan")
        await self._vrij()
        knop = self._page.locator("article").get_by_role(rol, name=naam, exact=True)
        for _ in range(40):
            if await knop.count():
                break
            await self._page.wait_for_timeout(250)
        if (aantal := await knop.count()) != 1:
            raise LeesFout(f"filterknop {naam}: {aantal} gevonden")
        await knop.dispatch_event("click")

    async def _labels(self, klaar, melding: str) -> None:
        """Wacht tot de labels boven de kalender kloppen en de lijst geladen is."""
        for _ in range(60):
            if klaar(await self._page.evaluate(LABELS)):
                return await self._vrij()
            await self._page.wait_for_timeout(200)
        raise LeesFout(melding)

    async def _filter_terug(self) -> None:
        await self._knop("Reset filters")
        await self._labels(lambda x: x == ONGEFILTERD, "filter niet teruggezet")

    async def _alle(self, zoek: str, jaar: int) -> list[dict]:
        """Alle wedstrijden van een jaar waarvan de naam het zoekwoord bevat."""
        await self._vrij()
        self._gefilterd = True
        # De pagina heeft ook verborgen zoekvelden; op rol zoeken geeft alleen het zichtbare veld
        vak = self._page.locator("article").get_by_role("textbox").and_(self._page.get_by_placeholder("Zoeken ..."))
        if (aantal := await vak.count()) != 1:
            raise LeesFout(f"zoekveld: {aantal} gevonden")
        if (await vak.input_value()).lower() != zoek:
            await vak.fill("")
            await vak.press_sequentially(zoek, delay=40)
            await self._labels(lambda x: x.get("Zoeken", "").lower() == zoek, "zoekwoord niet overgenomen")
        if (await self._page.evaluate(LABELS)).get("Selectie") != "Alle":
            await self._knop("Alle")
            await self._labels(lambda x: x.get("Selectie") == "Alle", "selectie Alle niet overgenomen")
        knop = self._page.locator("article").get_by_role("button", name="Jaar", exact=True)
        await knop.wait_for(state="visible", timeout=10000)
        if (await knop.inner_text()).strip() != str(jaar):
            await self._knop("Jaar", "button")
            jaren = self._page.locator("article").get_by_role("list", name="Jaar", exact=True).get_by_role("listitem")
            await jaren.first.wait_for(state="visible", timeout=10000)
            namen = [(await jaren.nth(i).inner_text()).strip() for i in range(await jaren.count())]
            if str(jaar) not in namen:
                raise GeenJaar(namen)
            await jaren.nth(namen.index(str(jaar))).get_by_text(str(jaar), exact=True).last.dispatch_event("click")
            for _ in range(40):
                await self._page.wait_for_timeout(250)
                if await knop.count() == 1 and (await knop.inner_text()).strip() == str(jaar):
                    break
            else:
                raise LeesFout("jaar niet overgenomen in het filter")
        # Het lopende jaar heeft geen eigen label
        await self._labels(lambda x: x.get("Jaar", str(vandaag_nl().year)) == str(jaar), "jaar niet toegepast")
        for _ in range(12):  # staan er nog kaarten zonder het zoekwoord, dan is dat de oude lijst
            if all(zoek in k["titel"].lower() for k in await self._page.evaluate(KAARTEN)):
                break
            await self._page.wait_for_timeout(300)
        return await self._lees_kaarten(jaar)

    async def _kaarten_nu(self, jaar: int | None) -> list[dict]:
        """De zichtbare kaarten; wacht tot de lijst rustig is en bij het jaar past."""
        vorige = None
        for _ in range(30):
            ruw = await self._page.evaluate(KAARTEN)
            leeg = not ruw and await self._page.get_by_text("Geen wedstrijden gevonden").count()
            goed = [met_datum(k, jaar) for k in ruw]
            if ruw == vorige and (leeg or (ruw and all(goed))):
                return goed
            vorige = ruw
            await self._page.wait_for_timeout(250)
        raise LeesFout("wedstrijdkalender niet leesbaar")

    async def _ververst(self, oud: list[dict]) -> None:
        """Wacht na het schuiven kort tot het volgende deel geladen is."""
        for _ in range(15):
            if await self._page.evaluate(KAARTEN) != oud:
                return
            await self._page.wait_for_timeout(100)

    async def _loop(self, jaar: int | None):
        """Loopt de lijst door en geeft steeds de kaarten die er staan; de site laadt alleen het deel dat in beeld is.

        Opeenvolgende delen moeten overlappen. Is dat niet zo, dan is er een stuk gemist en gaat hij een stap terug.
        """
        await self._kaarten_nu(jaar)
        for _ in range(8):  # de site springt soms zelf nog naar vandaag
            await self._page.evaluate(SCHUIF, "begin")
            await self._page.wait_for_timeout(400)
            if await self._page.evaluate(SCHUIF, "meet") == 0:
                break
        else:
            raise LeesFout("wedstrijdkalender blijft verspringen")
        vorige, stand, gaten, einde = None, -1, 0, False
        for _ in range(200):
            nu = await self._kaarten_nu(jaar)
            sleutels = {(k["datum"], k["tijd"], k["titel"]) for k in nu}
            if vorige and sleutels and not vorige & sleutels:
                gaten += 1
                if gaten > 6:
                    raise LeesFout("wedstrijdkalender met gaten geladen")
                oud = await self._page.evaluate(KAARTEN)
                await self._page.evaluate(SCHUIF, "terug")
                await self._ververst(oud)
                stand, einde = -1, False
                continue
            vorige = sleutels
            yield nu
            if einde:
                return
            oud = await self._page.evaluate(KAARTEN)
            nieuw = await self._page.evaluate(SCHUIF, "verder")
            einde, stand = nieuw == stand, nieuw
            # Onderaan nog een keer rustig kijken, want het laatste deel kan later komen
            await self._page.wait_for_timeout(700 if einde else 100)
            if not einde:
                await self._ververst(oud)
        raise LeesFout("wedstrijdkalender te lang")

    async def _lees_kaarten(self, jaar: int | None) -> list[dict]:
        """Alle kaarten van de lijst, op datum."""
        gezien = {}
        async for nu in self._loop(jaar):
            for k in nu:
                gezien[(k["datum"], k["tijd"], k["titel"])] = k
        _LOG.info("Wedstrijdkalender%s: %d wedstrijden", f" {jaar}" if jaar else "", len(gezien))
        return [gezien[s] for s in sorted(gezien)]

    async def _terug(self) -> None:
        """Zet het filter terug, want de site onthoudt de keuze."""
        if getattr(self, "_gefilterd", False):
            try:
                if not self._page.url.endswith("/calendar"):
                    await self._naar_kalender()
                else:  # begin met een schone pagina, ook na een fout
                    await self._page.reload(wait_until="domcontentloaded")
                    await self._page.wait_for_function(f"() => ({LABELS})().Selectie", timeout=20000)
                if await self._page.evaluate(LABELS) != ONGEFILTERD:
                    await self._filter_terug()
            except Exception as fout:  # het antwoord zelf is al binnen
                _LOG.warning("Filter niet teruggezet: %s", type(fout).__name__)

    async def _zoek(self, naam: str, datum: str, houd) -> tuple[list[dict], list[dict], int | None]:
        """Passende wedstrijden: eerst in Actueel, dan in het jaar van de datum of het laatste en vorige jaar."""
        lijst = await self._kalender()
        vandaag = vandaag_nl()

        def kies(lijst: list[dict]) -> list[dict]:
            titels = past(naam, [k["titel"] for k in lijst])
            return [k for k in lijst if k["titel"] in titels and datum in ("", k["datum"]) and houd(k)]

        if raak := kies(lijst):
            return raak, lijst, None
        for jaar in [int(datum[:4])] if datum else [vandaag.year, vandaag.year - 1]:
            woord = zoekwoord(naam)
            gevonden = await self._alle(woord, jaar)
            if raak := kies(gevonden):
                return raak, lijst, jaar
        return [], lijst, None

    async def wedstrijd(self, naam: str, datum: str) -> dict:
        """Details van een wedstrijd; komende wedstrijden eerst."""
        await self._parrow()
        try:
            vandaag = vandaag_nl().isoformat()
            raak, lijst, jaar = await self._zoek(naam, datum, lambda k: True)
            if not raak:
                return {"gevonden": False, "actuele_wedstrijden": sorted({k["titel"] for k in lijst})}
            raak.sort(key=lambda k: (k["datum"] < vandaag, k["datum"] if k["datum"] >= vandaag else "", k["tijd"]))
            if raak[0]["datum"] < vandaag:
                raak.sort(key=lambda k: k["datum"], reverse=True)
            tekst = await self._open_wedstrijd(raak[0], jaar)
            return {"gevonden": True, "wedstrijd": raak[0],
                    "inschrijven_kan_nog": bool(re.search(r"(?m)^\W*Inschrijven\W*$", tekst)),
                    "uitslag_bekend": "Uitslag bekend" in tekst,
                    "details": zonder_contact(tekst), "ook_mogelijk": raak[1:8]}
        finally:
            await self._terug()

    async def uitslag(self, naam: str, datum: str, meegedaan: str) -> dict:
        """Uitslag van een gespeelde wedstrijd; zonder naam de laatst gespeelde."""
        await self._parrow()
        try:
            vandaag = vandaag_nl().isoformat()
            raak, lijst, jaar = await self._zoek(
                naam, datum, lambda k: k["datum"] <= vandaag and not k.get("geannuleerd") and (k["ingeschreven"] or not meegedaan))
            raak.sort(key=lambda k: k["datum"], reverse=True)
            if not raak:
                return {"gevonden": False, "pas_gespeeld": [k for k in lijst if k["datum"] <= vandaag]}
            uit = {"gevonden": True, "wedstrijd": raak[0], "ook_mogelijk": raak[1:8]}
            tekst = await self._open_wedstrijd(raak[0], jaar, vlot=True)
            if "Uitslag bekend" not in tekst:
                return uit | {"uitslag_bekend": False}
            # De uitslag heeft een eigen adres naast dat van de details; er wordt niets aangeklikt
            await self._page.set_viewport_size({"width": 1200, "height": 6000})
            await self._page.goto(self._page.url.removesuffix("/information") + "/results", wait_until="domcontentloaded")
            await self._page.wait_for_selector("article >> text=Spelers", state="attached")
            tekst = await self._stabiele_tekst(500)
            if plat(raak[0]["titel"]) not in plat(tekst):
                raise LeesFout("andere uitslag geopend dan gevraagd")
            return uit | {"uitslag_bekend": True} | lees_uitslag(await self._page.evaluate(STUKJES))
        finally:
            await self._terug()

    async def geschiedenis(self, naam: str, jaar: str) -> dict:
        """Hoe vaak een wedstrijd in een jaar is gehouden en wanneer dit lid was ingeschreven."""
        await self._parrow()
        try:
            await self._schone_kalender()
            try:
                lijst = await self._alle(zoekwoord(naam), int(jaar))
                if naam and not past(naam, [k["titel"] for k in lijst]):  # misschien verkeerd verstaan
                    lijst = await self._alle("", int(jaar))
            except GeenJaar as fout:
                return {"jaar": int(jaar), "gevonden": False, "beschikbare_jaren": fout.args[0]}
            titels = past(naam, [k["titel"] for k in lijst])
            vandaag, groepen = vandaag_nl().isoformat(), {}
            for k in lijst:
                if k["titel"] not in titels:
                    continue
                g = groepen.setdefault(plat(k["titel"]), {
                    "wedstrijd": k["titel"], "aantal_geweest": 0, "aantal_geannuleerd": 0, "aantal_nog_te_komen": 0,
                    "ingeschreven_geweest": [], "ingeschreven_komend": []})
                if k.get("geannuleerd"):
                    g["aantal_geannuleerd"] += 1
                    continue
                komt = k["datum"] > vandaag
                g["aantal_nog_te_komen" if komt else "aantal_geweest"] += 1
                if k["ingeschreven"]:
                    g["ingeschreven_komend" if komt else "ingeschreven_geweest"].append(k["datum"])
            lijst = sorted(groepen.values(), key=lambda g: (-len(g["ingeschreven_geweest"]), g["wedstrijd"]))
            uit = {"jaar": int(jaar), "gevonden": bool(lijst),
                   "totaal_ingeschreven_geweest": sum(len(g["ingeschreven_geweest"]) for g in lijst)}
            if not naam:  # hele jaar: alleen wedstrijden waarvoor is ingeschreven
                lijst = [g for g in lijst if g["ingeschreven_geweest"] or g["ingeschreven_komend"]]
            return uit | {"wedstrijden": lijst, "toelichting": (
                "Dit zijn inschrijvingen; ingeschreven is niet altijd ook gespeeld. Zeg dat erbij.")}
        finally:
            await self._terug()

    async def _open_wedstrijd(self, gekozen: dict, jaar: int | None, vlot: bool = False) -> str:
        """Opent de details en geeft de tekst. Klikt alleen op de titel, nooit op een knop."""
        async for nu in self._loop(jaar):
            if gekozen in nu:
                break
        else:
            raise LeesFout("wedstrijd niet terug te vinden op de pagina")
        titel = self._page.locator(f'[data-golf-nr="{nu.index(gekozen)}"]')
        if await titel.count() != 1 or plat(gekozen["titel"]) not in plat(await titel.inner_text()):
            raise LeesFout("titel van de wedstrijd niet eenduidig")
        if await titel.evaluate("e => !!e.closest('a,button,input,[role=button],[role=link]')"):
            raise LeesFout("titel zit in een knop; niet aangeklikt")
        await titel.dispatch_event("click")
        await self._page.wait_for_url(re.compile(r"/calendar/match/[0-9a-f-]{36}/information$"), timeout=15000)
        await self._page.wait_for_selector("text=Wedstrijdinformatie", state="attached", timeout=15000)
        tekst = await (self._stabiele_tekst(300, "Uitslag bekend") if vlot else self._stabiele_tekst(500))
        if plat(gekozen["titel"]) not in plat(tekst):
            raise LeesFout("andere wedstrijd geopend dan gevraagd")
        return tekst

    async def wedstrijden(self) -> dict:
        await self._parrow()
        tekst = await self._stabiele_tekst(500)
        delen = re.split(r"(?m)^(Mijn wedstrijden|Mijn inschrijvingen|Wedstrijdkalender)$", tekst)
        uit: dict = {}
        for naam, inhoud in zip(delen[1::2], delen[2::2]):
            uit[naam] = (uit.get(naam, "") + "\n" + inhoud).strip()
        if len(uit) < 3:  # indeling anders dan verwacht: geef de hele pagina
            uit = {"pagina": tekst}
        uit["Wedstrijdkalender"] = await self._kalender()
        uit["toelichting"] = ("Mijn wedstrijden bevat de eigen starttijden (laatste 2), Mijn inschrijvingen de eigen "
                              "inschrijvingen (laatste 3), Wedstrijdkalender de wedstrijden van de club van ongeveer tien "
                              "dagen terug tot drie weken vooruit, met de begintijd van de wedstrijd, de bezetting en of dit lid is ingeschreven.")
        return uit
