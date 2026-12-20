"""Kör: python test_poddkoder.py"""
import tempfile
from datetime import date
from pathlib import Path

import json

import poddkoder
from poddkoder import aktuella, generera, importera, slug, spara_erbjudande, tolka_flode

FLODE = b"""<?xml version="1.0"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<title>Testpodden</title>
<item><title>Avsnitt 1</title><guid>g1</guid><pubDate>Mon, 07 Dec 2026 05:00:00 +0100</pubDate>
<description>Kort</description>
<content:encoded><![CDATA[<p>Koden TEST20 ger 20 % hos <a href="https://butik.se/test">Butik</a> &amp; mer</p>]]></content:encoded></item>
<item><title>Utan datum</title><guid>g2</guid></item>
</channel></rss>"""


def test_tolka_flode():
    podd, avsnitt = tolka_flode(FLODE)
    assert podd == "Testpodden"
    assert len(avsnitt) == 1  # avsnitt utan datum hoppas över
    a = avsnitt[0]
    assert (a["guid"], a["datum"]) == ("g1", "2026-12-07")
    assert a["text"] == "Koden TEST20 ger 20 % hos Butik (https://butik.se/test) & mer"


YOUTUBE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
<title>Testkanalen</title>
<entry><id>yt:video:abc</id><title>Video 1</title><published>2026-12-17T20:00:13+00:00</published>
<media:group><media:description>Anv\xc3\xa4nd koden KANAL15 f\xc3\xb6r 15 % hos Butik &amp; Co</media:description></media:group></entry>
</feed>"""


def test_tolka_youtube():
    kanal, videor = tolka_flode(YOUTUBE)
    assert kanal == "Testkanalen"
    assert [(v["guid"], v["titel"], v["datum"]) for v in videor] == [("yt:video:abc", "Video 1", "2026-12-17")]
    assert videor[0]["text"] == "Anv\xe4nd koden KANAL15 f\xf6r 15 % hos Butik & Co"


def test_samma_kod_dubbleras_inte():
    koder = {}
    e = {"kod": "TEST20", "butik": "Butik", "rabatt": "20 %", "giltig_till": None, "lank": None}
    spara_erbjudande(koder, "Testpodden", {"datum": "2026-12-01", "titel": "Ny"}, e)
    spara_erbjudande(koder, "Testpodden", {"datum": "2026-11-01", "titel": "Gammal"}, {**e, "kod": "test20"})
    assert len(koder) == 1
    post = next(iter(koder.values()))
    assert (post["forst_sedd"], post["senast_sedd"], post["senaste_avsnitt"]) == ("2026-11-01", "2026-12-01", "Ny")
    assert post["kod"] == "TEST20"  # äldre avsnitt skriver inte över nyare uppgifter


def _kod(**andra):
    return {"podd": "Å & Ö", "butik": "Butik", "kod": "K1", "rabatt": "10 %", "giltig_till": None, "lank": None,
            "eget": False,
            "forst_sedd": "2026-12-01", "senast_sedd": "2026-12-01", "senaste_avsnitt": "Avsnitt", **andra}


def test_gamla_och_utgangna_koder_visas_inte():
    koder = {
        "ny": _kod(),
        "gammal": _kod(senast_sedd="2026-09-01"),
        "utgangen": _kod(giltig_till="2026-12-07"),
        "galler_idag": _kod(kod="K2", giltig_till="2026-12-08"),
    }
    assert sorted(k["kod"] for k in aktuella(koder, date(2026, 12, 8))) == ["K1", "K2"]


def test_sajten_escapar_och_filtrerar_lankar():
    data = {"poddar": ["Å & Ö", "Tom podd"], "koder": {
        "a": _kod(butik="<script>x</script>", lank="javascript:alert(1)"),
        "b": _kod(kod="K2", lank="https://butik.se/?a=1&b=2"),
    }}
    with tempfile.TemporaryDirectory() as tmp:
        generera(data, date(2026, 12, 8), Path(tmp))
        start = (Path(tmp) / "index.html").read_text()
        podd = (Path(tmp) / "podd" / slug("Å & Ö") / "index.html").read_text()
        tom = (Path(tmp) / "podd" / "tom-podd" / "index.html").read_text()
    assert slug("Å & Ö") == "a-o"
    assert "<script>x" not in start and "&lt;script&gt;" in start
    assert "javascript:" not in start
    assert 'href="https://butik.se/?a=1&amp;b=2"' in start
    assert "<title>Rabattkoder från Å &amp; Ö</title>" in podd and "K2" in podd
    assert "Inga aktuella koder." in tom
    assert 'data-sok="butik å &amp; ö' in start and " k2 " in start  # sökbar på företag, podd och kod


def test_land_markeras_och_filtreras():
    data = {"poddar": ["Svensk", "Usa"], "land": {"Usa": "en"}, "koder": {
        "a": _kod(podd="Svensk"), "b": _kod(podd="Usa", kod="US1"),
    }}
    with tempfile.TemporaryDirectory() as tmp:
        generera(data, date(2026, 12, 8), Path(tmp))
        start = (Path(tmp) / "index.html").read_text()
    assert 'data-land="se"' in start and 'data-land="en"' in start
    assert start.count('class="tagg land"') == 1  # bara den utländska får landetikett
    assert 'aria-pressed="true">Sverige' in start


def test_importera_markerar_bara_utplockade_avsnitt():
    with tempfile.TemporaryDirectory() as tmp:
        poddkoder.NYAFIL, poddkoder.UTFIL, poddkoder.DATAFIL = (Path(tmp) / n for n in ("n.json", "u.json", "k.json"))
        idag = date.today().isoformat()
        poddkoder.NYAFIL.write_text(json.dumps([{"podd": "P", "guid": g, "titel": g, "datum": idag, "text": ""} for g in ("a", "b")]))
        poddkoder.UTFIL.write_text(json.dumps([{"guid": "a", "erbjudanden": [
            {"kod": "K1", "butik": "Butik", "rabatt": "10 %", "giltig_till": None, "lank": None, "eget": False}]}]))
        data = {"avsnitt": {}, "koder": {}}
        importera(data)
    assert list(data["avsnitt"]) == ["a"]  # b fanns inte i utplock.json och provas igen nästa vecka
    assert [k["kod"] for k in data["koder"].values()] == ["K1"]


if __name__ == "__main__":
    test_tolka_flode()
    test_tolka_youtube()
    test_samma_kod_dubbleras_inte()
    test_gamla_och_utgangna_koder_visas_inte()
    test_sajten_escapar_och_filtrerar_lankar()
    test_land_markeras_och_filtreras()
    test_importera_markerar_bara_utplockade_avsnitt()
    print("ok")
