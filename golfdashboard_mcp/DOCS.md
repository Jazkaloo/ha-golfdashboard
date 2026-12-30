# Golfdashboard MCP

1. Vul het adres van de website in, en per persoon het e-mailadres en wachtwoord.
   Een persoon zonder e-mailadres of wachtwoord wordt overgeslagen.
2. Start de app. Home Assistant meldt daarna een nieuwe MCP-server; voeg die toe.
   Gebruik de melding en geen handmatig adres: alleen dan weet de app wie iets vraagt.
3. Koppel de server aan de gewenste gespreksagent.
4. Voor klasseringen in uitslagen: vul per lid de naam in zoals die in de uitslag staat.

De app blokkeert schrijfverzoeken en klikt alleen nieuwsberichten en de titel
van een gevraagde wedstrijd open, en bedient het filtervenster van de wedstrijdkalender. Knoppen
bij een wedstrijd, zoals inschrijven, gebruikt hij nooit. Uitzondering is het openingsverzoek van
Parrow, zonder welk die site niets toont.

De app draait een browser alleen tijdens het ophalen. Iedereen krijgt de
gegevens van het account dat bij zijn eigen Home Assistant-gebruiker hoort. Staat bij een
lid "Delen met het gezin" aan, dan mogen de andere leden ook naar zijn gegevens vragen.
Wordt een login geweigerd, dan probeert de app het niet opnieuw tot een herstart.
Wachtwoorden staan in de app-instellingen en dus ook in back-ups van Home Assistant.
