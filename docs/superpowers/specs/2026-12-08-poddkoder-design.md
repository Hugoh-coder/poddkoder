# Poddkoder – design

Datum: 2026-12-08

## Mål

En statisk sajt som samlar rabattkoder från svenska poddar. Koderna hämtas
automatiskt ur poddarnas RSS-flöden. Projektet är ett hobby- och lärprojekt
och ska vara så enkelt som möjligt. På sikt ska sajten kunna tjäna pengar på
affiliatelänkar via sökmotortrafik, men det byggs inte nu.

## Avgränsningar

Byggs inte i den här versionen:

- affiliatelänkar
- sök och filtrering
- konton, användartips och röstning
- transkribering av ljud
- test av koder mot butikerna
- databas eller server

## Översikt

Ett Python-skript, `poddkoder.py`, körs en gång per dygn. Det läser en lista
med RSS-flöden, skickar nya avsnittsbeskrivningar till Claude Haiku, sparar
koderna i en JSON-fil och genererar statiska HTML-sidor.

```
poddar.txt  ->  hämta RSS  ->  nya avsnitt  ->  Haiku  ->  koder.json  ->  HTML i site/
```

## Filer

| Fil | Innehåll |
|---|---|
| `poddkoder.py` | Hela skriptet |
| `poddar.txt` | En RSS-adress per rad, väljs för hand (cirka 50 poddar till att börja med) |
| `koder.json` | All sparad data, checkas in i repot |
| `test_poddkoder.py` | Ett fåtal kontroller, se Test |
| `site/` | Genererad sajt, checkas inte in |
| `.github/workflows/nightly.yml` | Nattlig körning och publicering |

## Steg i skriptet

### 1. Hämta flöden

- Läs `poddar.txt`.
- Hämta varje flöde med `urllib` och tolka med `xml.etree.ElementTree`
  (standardbiblioteket).
- Ur flödet tas poddens titel och för varje avsnitt: `guid`, titel,
  publiceringsdatum och beskrivning.
- Bara avsnitt från de senaste 60 dagarna behandlas.
- Avsnitt vars `guid` redan finns i `koder.json` hoppas över.

### 2. Plocka ut koder

- Varje nytt avsnitt skickas till `claude-haiku-5-5` med strukturerad utdata.
- Indata: poddens namn, avsnittets titel och beskrivningen (HTML-taggar
  borttagna).
- Utdata: en lista, tom om inga koder finns. Varje post har:
  - `kod` (sträng)
  - `butik` (sträng)
  - `rabatt` (sträng, t.ex. "20 %" eller "2 månader gratis", kan vara tom)
  - `giltig_till` (ISO-datum eller null)
  - `lank` (kampanjlänk ur beskrivningen eller null)
- Erbjudanden som bara har en kampanjlänk och ingen kod tas med, då med
  `kod` satt till null.
- API-nyckeln läses från miljövariabeln `ANTHROPIC_API_KEY`.

### 3. Spara

`koder.json` har två delar:

- `avsnitt`: behandlade `guid` med datum, så att inget avsnitt skickas till
  Haiku två gånger. Poster äldre än 90 dagar rensas.
- `koder`: en post per kombination av podd, butik och kod, med fälten ovan
  plus `podd`, `forst_sedd`, `senast_sedd` och `senaste_avsnitt` (titel).
  Om samma kod dyker upp igen uppdateras `senast_sedd` och `senaste_avsnitt`.

### 4. Generera sajten

- En kod är aktuell om `senast_sedd` är högst 60 dagar gammal och
  `giltig_till` inte har passerat.
- `site/index.html`: alla aktuella koder, nyast först, grupperade per podd.
- `site/podd/<slug>/index.html`: en sida per podd med poddens aktuella koder.
  Sidtiteln är "Rabattkoder från <poddnamn>". Sidan genereras även om podden
  saknar aktuella koder, då med texten "Inga aktuella koder".
- Varje kod visas med butik, rabatt, kod, eventuell länk och raden
  "Senast sedd i avsnittet <titel>, <datum>".
- HTML byggs med vanliga strängmallar i skriptet. En liten inbäddad CSS,
  inget JavaScript.
- All text från flöden och från Haiku HTML-escapas. Länkar tas bara med om
  de börjar med `http://` eller `https://`.

## Felhantering

- Ett flöde som inte går att hämta eller tolka hoppas över den körningen.
  Gamla data för podden ligger kvar. Felet skrivs ut.
- Ett misslyckat Haiku-anrop gör att avsnittet inte markeras som behandlat,
  så att det provas igen nästa natt.
- Skriptet avslutas med felkod bara om inget flöde alls gick att hämta.
  Då publiceras ingen ny sajt.

## Drift

- Repot ligger på GitHub. Sajten publiceras med GitHub Pages.
- GitHub Actions kör skriptet varje natt, checkar in ändrad `koder.json`
  och publicerar `site/`.
- `ANTHROPIC_API_KEY` ligger som hemlighet i repot.
- Väntad kostnad: några kronor i månaden för 50 poddar.

## Test

`test_poddkoder.py` kontrollerar den logik som inte kräver nätverk:

- att ett sparat exempel på ett RSS-flöde tolkas till rätt avsnitt
- att en kod som ses igen uppdaterar `senast_sedd` i stället för att dubbleras
- att koder äldre än 60 dagar eller med passerat `giltig_till` inte visas
- att text med HTML-tecken escapas på sidan

Uttolkningen med Haiku kontrolleras för hand i byggsteg 1.

## Byggordning

1. **Validering.** Skriptet gör steg 1–3 och skriver ut koderna som en tabell
   i terminalen. Beslutspunkt: om för få poddar ger användbara koder stannar
   projektet här.
2. **Sajtgenerering.** Steg 4 och testerna.
3. **Publicering.** GitHub-repo, Pages och nattlig körning.

## Kända begränsningar

- Poddar med dynamiskt inklippt reklam har ofta inga koder i beskrivningen.
  De ger få eller inga träffar.
- Koder som bara sägs i ljudet hittas inte.
- Sajten vet inte om en kod faktiskt fungerar, bara när den senast nämndes.

## Ändringar efter första bygget (2026-12-08)

- **Poddlistan** är inte topplistan utan de poddar som hade koder i
  avsnittsbeskrivningarna när Apples svenska kategorilistor söktes igenom.
  Topp 50 gav 2 koder på 1 072 avsnitt.
- **Poddens egna erbjudanden** (Patreon, premium, merch, egna kurser och
  butiker) tas med och märks med fältet `eget`. De visas med etiketten
  "Poddens eget" och sorteras efter sponsorerbjudandena.
- **Sajten har lite JavaScript**: en knapp som kopierar koden och ett sökfält
  på startsidan. Sidorna fungerar utan JavaScript, men utan de två funktionerna.
- **Startsidan listar alla poddar** längst ner, även de utan aktuella koder.
- **Första innehållet** i `koder.json` tolkades för hand i en Claude-session,
  inte av skriptet. `avsnitt` är därför tomt, och första körningen med
  API-nyckel läser om alla avsnitt från de senaste 60 dagarna.
