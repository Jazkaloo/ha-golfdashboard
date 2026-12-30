"""MCP-server: golfgegevens voor aangemelde Home Assistant-gebruikers van een gezin."""

import asyncio
import datetime as dt
import json
import logging
import os
import re
import secrets
import urllib.request
from zoneinfo import ZoneInfo

import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations
from starlette.responses import JSONResponse

from lezer import Bezoek, LoginGeweigerd, plat, voornaam_eerst

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for stil in ("uvicorn.access", "mcp", "httpx"):
    logging.getLogger(stil).setLevel(logging.WARNING)
_LOG = logging.getLogger("golf")
DATA = os.environ.get("DATA_DIR", "/data")
POORT = 8099
TZ = ZoneInfo("Europe/Amsterdam")
GEBRUIKER = "io.home-assistant/user_id"
WACHT = 25  # Home Assistant breekt een gereedschap na 30 seconden af
IEDEREEN = "gezin"
OPVRAAGBAAR = ("wedstrijden", "handicap", "baanagenda", "nieuws")


def nu() -> dt.datetime:
    return dt.datetime.now(TZ)


def lees_json(naam: str, anders):
    try:
        with open(os.path.join(DATA, naam), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return anders


def schrijf(naam: str, inhoud) -> None:
    pad = os.path.join(DATA, naam)
    fd = os.open(pad + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(inhoud, f, ensure_ascii=False)
    os.replace(pad + ".tmp", pad)


class Golf:
    def __init__(self, opties: dict) -> None:
        self.website = (opties.get("website") or "").strip()
        if self.website and not self.website.startswith(("https://", "http://127.0.0.1")):
            raise SystemExit("Website moet met https:// beginnen")
        self.tijden = []
        for t in (opties.get("ophaaltijden") or "").split(","):
            if t.strip():
                self.tijden.append(dt.time.fromisoformat(t.strip()))
        self.leden, self.gebruikers, self.namen = {}, {}, {}
        for naam in ("lid1", "lid2", "lid3"):
            self.namen[naam] = (opties.get(f"{naam}_naam") or "").strip() or naam
            email, ww = (opties.get(f"{naam}_email") or "").strip(), opties.get(f"{naam}_wachtwoord") or ""
            if email and ww and self.website:
                self.leden[naam] = (email, ww)
            if uid := (opties.get(f"{naam}_gebruiker_id") or "").strip():
                if uid in self.gebruikers:
                    raise SystemExit("Hetzelfde gebruiker-ID staat bij twee personen")
                self.gebruikers[uid] = naam
        namen = [n.casefold() for n in self.namen.values()]
        if len(set(namen)) < len(namen) or IEDEREEN in namen:
            raise SystemExit("Elk lid moet een eigen naam hebben, anders dan 'gezin'")
        self.delers = {n for n in self.namen if opties.get(f"{n}_delen") is True}
        self.uitslagnamen = {n: {w for x in re.split(r"[\s,().]+", opties.get(f"{n}_uitslagnaam") or "") if (w := plat(x))}
                             for n in self.namen}
        self.cache = lees_json("cache.json", {})
        self.geweigerd: set[str] = set()
        self.slot = asyncio.Lock()
        self.taken: dict[tuple[str, str], asyncio.Task] = {}
        self.mislukt: dict[tuple[str, str], dt.datetime] = {}

    def bewaard(self, lid: str, wat: str, max_uren: float | None):
        item = self.cache.get(lid, {}).get(wat)
        # Na een ander e-mailadres telt oude informatie niet meer
        if not item or lid not in self.leden or item.get("account") != self.leden[lid][0]:
            return None
        oud = nu() - dt.datetime.fromisoformat(item["opgehaald"])
        return None if max_uren is not None and oud > dt.timedelta(hours=max_uren) else item

    async def _haal(self, lid: str, wat: str) -> None:
        async with self.slot:  # nooit twee browsers tegelijk
            if lid in self.geweigerd:
                raise LoginGeweigerd("eerder geweigerd")
            email, ww = self.leden[lid]
            sessie = os.path.join(DATA, f"sessie_{lid}.json")
            merk = lees_json(f"sessie_{lid}.account.json", None)
            if merk != email and os.path.exists(sessie):
                os.remove(sessie)
            begin = asyncio.get_running_loop().time()
            try:
                async with asyncio.timeout(150):
                    async with Bezoek(self.website, email, ww, sessie) as b:
                        onderdeel, *vraag = wat.split("|")
                        gegevens = await getattr(b, onderdeel)(*vraag)
            except LoginGeweigerd:
                self.geweigerd.add(lid)
                raise
            if onderdeel == "uitslag" and "rijen" in gegevens:
                gegevens = self.samenvatting(lid, gegevens)
            schrijf(f"sessie_{lid}.account.json", email)
            self.cache.setdefault(lid, {})[wat] = {
                "account": email, "opgehaald": nu().isoformat(timespec="minutes"), "gegevens": gegevens}
            for oud in [k for k in self.cache[lid] if "|" in k and not self.bewaard(lid, k, 24)]:
                del self.cache[lid][oud]
            schrijf("cache.json", self.cache)
            _LOG.info("%s voor %s opgehaald in %.0f s", wat, self.namen[lid], asyncio.get_running_loop().time() - begin)

    def samenvatting(self, vrager: str, gegevens: dict) -> dict:
        """Houdt alleen de top 3 en de eigen gezinsleden over; de andere deelnemers worden niet bewaard."""
        rijen = gegevens.pop("rijen")
        gegevens["deelnemers"] = len(rijen)
        gegevens["top_3"] = [r for r in rijen if (m := re.fullmatch(r"T?(\d+)", r["plaats"])) and int(m[1]) <= 3]
        gezin = {}
        for lid, woorden in self.uitslagnamen.items():
            if lid != vrager and lid not in self.delers:
                continue
            if not woorden:
                if lid in self.leden:
                    gezin[self.namen[lid]] = "onbekend: naam in uitslagen is niet ingevuld bij de app Golfdashboard MCP"
                continue
            raak = [r for r in rijen if any(woorden <= {plat(w) for w in re.split(r"[\s,().]+", naam)}
                                            for naam in r["naam"].split(" / "))]
            gezin[self.namen[lid]] = (raak[0] if len(raak) == 1 else
                                      "staat niet in deze uitslag" if not raak else "naam past bij meer deelnemers")
        gegevens["gezin"] = gezin
        for r in {id(r): r for r in [*gegevens["top_3"], *gezin.values()] if isinstance(r, dict)}.values():
            r["naam"] = " / ".join(voornaam_eerst(n) for n in r["naam"].split(" / "))
        gegevens["toelichting"] = ("T voor de plaats betekent gedeeld. STB is stablefordpunten. Holes F is alle holes gespeeld. "
                                   "WD als plaats is teruggetrokken, DQ gediskwalificeerd, NR geen resultaat.")
        return gegevens

    def start(self, lid: str, wat: str) -> asyncio.Task:
        sleutel = (lid, wat)
        taak = self.taken.get(sleutel)
        if taak is None or taak.done():
            taak = self.taken[sleutel] = asyncio.create_task(self._haal(lid, wat))
            taak.add_done_callback(lambda t: self._klaar(sleutel, t))
        return taak

    def _klaar(self, sleutel, taak) -> None:
        if taak.cancelled():
            return
        if isinstance(fout := taak.exception(), LoginGeweigerd):
            _LOG.error("Login voor %s geweigerd (%s); geen nieuwe poging tot herstart",
                       self.namen[sleutel[0]], fout)
        elif fout:
            self.mislukt[sleutel] = nu()
            _LOG.error("%s voor %s mislukt: %s: %s", sleutel[1], self.namen[sleutel[0]], type(fout).__name__,
                       str(fout).splitlines()[0][:200] if str(fout) else "")

    async def geef(self, lid: str, wat: str, max_uren: float) -> str:
        if lid not in self.leden:
            return f"Voor {self.namen[lid]} zijn nog geen inloggegevens ingevuld bij de app Golfdashboard MCP."
        item = self.bewaard(lid, wat, max_uren)
        if not item:
            # Net mislukt: meld dat, in plaats van telkens stil opnieuw te beginnen
            laatst = self.mislukt.pop((lid, wat), None)
            if laatst and nu() - laatst < dt.timedelta(minutes=2):
                return "Het ophalen is zojuist mislukt. Zeg dat; verzin niets. Een volgende vraag probeert het opnieuw."
            taak = self.start(lid, wat)
            await asyncio.wait({taak}, timeout=WACHT)
            if not taak.done():
                return ("Het ophalen is nog bezig. Roep dit gereedschap nu meteen opnieuw aan met precies dezelfde gegevens, "
                        "zonder de gebruiker iets te vragen. Komt deze melding drie keer, vraag dan om het later te proberen.")
            fout = taak.exception()
            self.mislukt.pop((lid, wat), None)  # wordt hieronder al gemeld
            if isinstance(fout, LoginGeweigerd):
                return ("De golfwebsite weigert de inloggegevens. Ze moeten worden nagekeken bij de instellingen van "
                        "de app Golfdashboard MCP, daarna moet de app opnieuw starten.")
            item = self.bewaard(lid, wat, None)
            if fout and not item:
                return "Het ophalen is mislukt en er zijn geen eerdere gegevens. Zeg dat; verzin niets."
            if fout:
                return "Ophalen mislukt; dit zijn oudere gegevens. Meld dat erbij.\n" + self.tekst(lid, item)
        return self.tekst(lid, item)

    def tekst(self, lid: str, item: dict) -> str:
        return json.dumps({"lid": self.namen[lid], "opgehaald": item["opgehaald"], "gegevens": item["gegevens"]}, ensure_ascii=False)

    def zoek(self, vrager: str, persoon) -> list[str] | str:
        """De leden wier gegevens de vrager mag zien, of een uitleg waarom niet."""
        naam = str(persoon or "").strip().casefold()
        if not naam:
            return [vrager]
        if naam == IEDEREEN:
            return [n for n in self.leden if n == vrager or n in self.delers]
        for lid, bekend in self.namen.items():
            if bekend.casefold() == naam:
                if lid == vrager or lid in self.delers:
                    return [lid]
                return f"{bekend} deelt de golfgegevens niet met het gezin. Alleen {bekend} zelf kan ernaar vragen."
        return "Die persoon is niet bekend. Bekende namen: " + ", ".join(self.namen.values()) + "."

    async def rooster(self) -> None:
        for lid in self.leden:
            if not self.bewaard(lid, "reserveringen", 12):
                await asyncio.wait({self.start(lid, "reserveringen")})
        while self.tijden:
            moment = nu()
            volgende = min(
                k for d in (0, 1) for t in self.tijden
                if (k := dt.datetime.combine(moment.date() + dt.timedelta(days=d), t, TZ)) > moment)
            await asyncio.sleep((volgende.astimezone(dt.UTC) - moment.astimezone(dt.UTC)).total_seconds() + 1)
            for lid in self.leden:
                await asyncio.wait({self.start(lid, "reserveringen")})


LEZEN = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)


def gereedschap(golf: Golf) -> list[Tool]:
    namen = ", ".join(golf.namen.values())
    return [
        Tool(
            name="golf_reserveringen",
            description="Aankomende starttijden en reserveringen op de golfbaan. Zonder persoon: van degene die nu "
                        "praat. Antwoordt direct uit gegevens die drie keer per dag worden opgehaald; noem het tijdstip "
                        "van ophalen als dat ertoe doet. Zet vers op true als er net iets is geboekt of gewijzigd.",
            input_schema={"type": "object", "properties": {
                "persoon": {"type": "string", "description": f"Naam van een gezinslid ({namen}), of {IEDEREEN} voor "
                                                             "iedereen. Weglaten voor degene die praat."},
                "vers": {"type": "boolean", "description": "Nu opnieuw ophalen"}}},
            annotations=LEZEN),
        Tool(
            name="golf_opvragen",
            description="Haalt op verzoek andere golfgegevens op; duurt tot een minuut. Zonder persoon: van degene die "
                        "nu praat. wedstrijden: clubwedstrijden, inschrijvingen en starttijden van die persoon. handicap: "
                        "WHS-handicap en scorekaarten. baanagenda: wat er de komende tijd op de baan is. nieuws: "
                        "nieuwsberichten van de golfclub, zonder persoon.",
            input_schema={"type": "object", "properties": {
                "onderwerp": {"type": "string", "enum": list(OPVRAAGBAAR)},
                "persoon": {"type": "string", "description": f"Naam van een gezinslid ({namen}). Weglaten voor degene "
                                                             "die praat."}}, "required": ["onderwerp"]},
            annotations=LEZEN),
        Tool(
            name="golf_wedstrijd_details",
            description="Details van een clubwedstrijd: of inschrijven nog kan, of deze persoon is ingeschreven, "
                        "wie hem organiseert, inschrijfgeld, inschrijfperiode, spelvorm en tees. Duurt tot een minuut. Telefoonnummers en "
                        "persoonlijke mailadressen zijn weggelaten; die staan in Parrow. Dit schrijft niemand in.",
            input_schema={"type": "object", "properties": {
                "naam": {"type": "string", "description": "Naam van de wedstrijd of een deel ervan"},
                "datum": {"type": "string", "description": "Datum als JJJJ-MM-DD, als die bekend is"},
                "persoon": {"type": "string", "description": f"Naam van een gezinslid ({namen}). Weglaten voor degene "
                                                             "die praat."}},
                "required": ["naam"]},
            annotations=LEZEN),
        Tool(
            name="golf_uitslag",
            description="Uitslag van een gespeelde clubwedstrijd: de top 3 en de klassering van gezinsleden die meededen. "
                        "Zonder naam de laatst gespeelde wedstrijd. Zet meegedaan op true voor de laatste waaraan deze "
                        "persoon zelf meedeed. Zoekt zo nodig ook in dit en vorig jaar. Duurt tot een minuut.",
            input_schema={"type": "object", "properties": {
                "naam": {"type": "string", "description": "Naam van de wedstrijd of een deel ervan"},
                "datum": {"type": "string", "description": "Datum als JJJJ-MM-DD, als die bekend is"},
                "meegedaan": {"type": "boolean", "description": "Alleen wedstrijden waarvoor deze persoon was ingeschreven"},
                "persoon": {"type": "string", "description": f"Naam van een gezinslid ({namen}). Weglaten voor degene "
                                                             "die praat."}}},
            annotations=LEZEN),
        Tool(
            name="golf_geschiedenis",
            description="Telt clubwedstrijden in een jaar: hoe vaak een wedstrijd is gehouden en op welke data deze persoon "
                        "was ingeschreven. Voor vragen als: hoeveel Maandbekers speelde ik in 2025, wanneer voor het laatst. "
                        "Zonder naam alle wedstrijden van dat jaar waarvoor de persoon was ingeschreven. Geeft geen scores. "
                        "Duurt tot een minuut.",
            input_schema={"type": "object", "properties": {
                "naam": {"type": "string", "description": "Naam van de wedstrijd in enkelvoud, of een deel ervan"},
                "jaar": {"type": "integer", "description": "Jaartal; zonder jaar het huidige"},
                "persoon": {"type": "string", "description": f"Naam van een gezinslid ({namen}). Weglaten voor degene "
                                                             "die praat."}}},
            annotations=LEZEN),
    ]


def maak_server(golf: Golf) -> Server:
    async def lijst(ctx, params) -> ListToolsResult:
        return ListToolsResult(tools=gereedschap(golf))

    async def roep(ctx, params) -> CallToolResult:
        def antwoord(tekst: str, fout: bool = False) -> CallToolResult:
            return CallToolResult(content=[TextContent(type="text", text=tekst)], is_error=fout)

        vrager = golf.gebruikers.get((ctx.meta or {}).get(GEBRUIKER))
        if not vrager:
            return antwoord("Onbekend wie er praat, dus geen golfgegevens. Dit werkt alleen in de eigen app.", True)
        argumenten = params.arguments or {}
        leden = golf.zoek(vrager, argumenten.get("persoon"))
        if isinstance(leden, str):
            return antwoord(leden)
        if params.name == "golf_reserveringen":
            # vers: hooguit twee minuten oud, zodat herhalen de website niet belast
            uren = 1 / 30 if argumenten.get("vers") is True else 14
            delen = await asyncio.gather(*(golf.geef(lid, "reserveringen", uren) for lid in leden))
            tekst = "\n".join(f"{golf.namen[lid]}: {deel}" for lid, deel in zip(leden, delen))
            return antwoord(tekst or "Er zijn nog geen accounts ingevuld.")
        if params.name == "golf_opvragen" and argumenten.get("onderwerp") in OPVRAAGBAAR:
            if len(leden) != 1:
                return antwoord("Vraag dit per persoon op.")
            return antwoord(await golf.geef(leden[0], argumenten["onderwerp"], 1))
        if params.name in ("golf_wedstrijd_details", "golf_uitslag", "golf_geschiedenis"):
            if len(leden) != 1:
                return antwoord("Vraag dit per persoon op.")
            naam = " ".join(str(argumenten.get("naam") or "").replace("|", " ").split())[:80].lower()
            if params.name == "golf_geschiedenis":
                jaar = str(argumenten.get("jaar") or nu().year)
                if not re.fullmatch(r"20\d\d", jaar):
                    return antwoord("Geef het jaar als JJJJ.", True)
                return antwoord(await golf.geef(leden[0], f"geschiedenis|{naam}|{jaar}", 6))
            datum = str(argumenten.get("datum") or "")
            try:
                datum = dt.date.fromisoformat(datum).isoformat() if datum else ""
            except ValueError:
                return antwoord("Geef de datum als JJJJ-MM-DD.", True)
            if params.name == "golf_uitslag":
                mee = "1" if argumenten.get("meegedaan") is True else ""
                return antwoord(await golf.geef(leden[0], f"uitslag|{naam}|{datum}|{mee}", 1))
            if not naam:
                return antwoord("Geef de naam van de wedstrijd.", True)
            return antwoord(await golf.geef(leden[0], f"wedstrijd|{naam}|{datum}", 1))
        return antwoord("Onbekend gereedschap of onderwerp.", True)

    return Server("Golfdashboard", version="0.6.0", on_list_tools=lijst, on_call_tool=roep)


class Sleutel:
    """Laat alleen verzoeken met de sleutel van deze app door."""

    def __init__(self, app, token: str) -> None:
        self.app, self.verwacht = app, f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            kop = dict(scope["headers"]).get(b"authorization", b"")
            if not secrets.compare_digest(kop, self.verwacht):
                await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def meld_aan(token: str) -> None:
    supervisor = os.environ.get("SUPERVISOR_TOKEN")
    if not supervisor:
        return
    host = os.environ.get("HOSTNAME", "").replace("_", "-")
    verzoek = urllib.request.Request(
        "http://supervisor/discovery", method="POST",
        data=json.dumps({"service": "mcp", "config": {
            "url": f"http://{host}:{POORT}/mcp", "token": token}}).encode(),
        headers={"Authorization": f"Bearer {supervisor}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(verzoek, timeout=20) as r:
            _LOG.info("Aangemeld bij Home Assistant (status %s)", r.status)
    except OSError as fout:
        _LOG.error("Aanmelden bij Home Assistant mislukt: %s", fout)


async def main() -> None:
    os.umask(0o077)
    golf = Golf(lees_json("options.json", {}))
    _LOG.info("Accounts ingevuld: %s; bekende gebruikers: %s",
              ", ".join(golf.namen[x] for x in golf.leden) or "geen", ", ".join(golf.namen[x] for x in golf.gebruikers.values()) or "geen")
    token = lees_json("token.json", None)
    if not token:
        schrijf("token.json", token := secrets.token_urlsafe(32))
    app = maak_server(golf).streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    web = uvicorn.Server(uvicorn.Config(Sleutel(app, token), host="0.0.0.0", port=POORT, log_level="warning"))
    dienst = asyncio.create_task(web.serve())
    while not web.started and not dienst.done():
        await asyncio.sleep(0.1)
    await asyncio.to_thread(meld_aan, token)
    rooster = asyncio.create_task(golf.rooster())
    await dienst
    rooster.cancel()


if __name__ == "__main__":
    asyncio.run(main())
