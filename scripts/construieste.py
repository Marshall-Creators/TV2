r"""Construiește lista de posturi românești: descarcă sursele, le unește, testează fiecare link
(imagine, sunet, stabilitate), păstrează doar ce merge (sursa cea mai stabilă, plus cel mult două
de rezervă) și scrie în rădăcina depozitului:

    lista.json      lista pentru pagina web (posturi, surse, numere de canal)
    romania.m3u     playlistul pentru aplicații IPTV
    <local>/raport.txt   ce a mers, ce nu și de ce

Rulare:
    python scripts/construieste.py                 # test complet, 2 runde (vreo 15 minute)
    python scripts/construieste.py --doar-lista    # doar unește sursele, fără teste
    python scripts/construieste.py --refa          # fără teste: reface fișierele din lista.json

În GitHub Actions (auto-reparare zilnică): --ci. Un post care nu merge din serverele GitHub, dar a
mers în ultimele 7 zile, rămâne în listă (poate fi blocat doar în afara României / Europei).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:  # antivirusul (ex. Norton) poate intercepta HTTPS; truststore folosește certificatele Windows
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

RADACINA = Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
ORIGINE = "https://exemplu.github.io"
SECUNDE_TEST = 10
PARALEL = 10
PE_SERVER = 3
ZILE_PASTRARE = 7


# ----------------------------------------------------------------------------- utilitare
def descarca(url: str, timp: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timp) as r:
        return r.read().decode("utf-8", "replace")


def fara_diacritice(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def curata_nume(nume: str) -> str:
    nume = re.sub(r"[①-⓿]", "", nume)                    # Ⓖ, Ⓨ (marcaje din Free-TV)
    nume = re.sub(r"\s*\[[^\]]*\]", "", nume)
    nume = re.sub(r"\s*\((\d+[pi]|\d+K)\)", "", nume, flags=re.I)
    return re.sub(r"\s+", " ", nume).strip()


def cheie_din(nume: str, tvg_id: str, aliasuri: dict) -> str:
    sursa = tvg_id.split("@")[0] if tvg_id else re.sub(r"[①-⓿]", "", nume)
    sursa = re.sub(r"\.[a-z]{2}$", "", sursa, flags=re.I)        # sufixul de țară din tvg-id
    flux = tvg_id.split("@")[1] if "@" in tvg_id else ""
    if flux and flux.upper() not in ("SD", "HD", "FHD", "UHD", "4K", "HEVC"):
        sursa += flux                                               # alt flux (altă limbă), ex. MISATV@English
    if not tvg_id:
        sursa = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", sursa)        # [Geo-blocked], (1080p), (Romania)
    s = fara_diacritice(sursa).lower()
    s = re.sub(r"(?<=[a-z0-9])(?=hd\b)", " ", s)
    s = re.sub(r"\b(hd|fhd|uhd|sd|4k|hevc|h265|romania|ro|live|plus hd)\b", " ", s)
    s = re.sub(r"[^a-z0-9+]", "", s).replace("+", "plus")
    return aliasuri.get(s, s)


def potriveste(text: str, cuvinte: list[str]) -> bool:
    return any(re.search(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])", text) for c in cuvinte)


# ----------------------------------------------------------------------------- citire playlisturi
RE_ATTR = re.compile(r'([\w-]+)="([^"]*)"')


def imparte_extinf(linie: str) -> tuple[str, str]:
    in_ghilimele = False
    for i, c in enumerate(linie):
        if c == '"':
            in_ghilimele = not in_ghilimele
        elif c == "," and not in_ghilimele:
            return linie[:i], linie[i + 1:]
    return linie, ""


def citeste_m3u(text: str, sursa: dict) -> list[dict]:
    intrari, curent = [], None
    for linie in text.splitlines():
        linie = linie.strip()
        if linie.startswith("#EXTINF"):
            antet, nume = imparte_extinf(linie)
            a = dict(RE_ATTR.findall(antet))
            curent = {"nume": nume.strip(), "tvg_id": a.get("tvg-id", ""), "logo": a.get("tvg-logo", ""),
                      "grup": a.get("group-title", ""), "ua": a.get("http-user-agent") or None,
                      "ref": a.get("http-referrer") or None}
        elif linie.startswith("#EXTVLCOPT") and curent is not None:
            k, _, v = linie.partition(":")[2].partition("=")
            if k == "http-user-agent" and v:
                curent["ua"] = v
            elif k == "http-referrer" and v:
                curent["ref"] = v
        elif linie and not linie.startswith("#") and curent is not None:
            if linie.startswith(("http://", "https://")):
                curent.update(url=linie, sursa=sursa["id"], prioritate=sursa["prioritate"])
                intrari.append(curent)
            curent = None
    if sursa.get("doar_ro"):
        intrari = [e for e in intrari if re.search(r"\.ro$", e["tvg_id"].split("@")[0], re.I)]
    return intrari


# ----------------------------------------------------------------------------- teste
_semafoare: dict[str, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(PE_SERVER))
_blocaj = threading.Lock()


def semafor(url: str) -> threading.Semaphore:
    with _blocaj:
        return _semafoare[urllib.parse.urlsplit(url).hostname or ""]


def testeaza_flux(s: dict) -> dict:
    """Citește SECUNDE_TEST secunde din flux: imagine, sunet (volum), viteză."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-rw_timeout", "15000000", "-user_agent", s.get("ua") or UA]
    if s.get("ref"):
        cmd += ["-headers", f"Referer: {s['ref']}\r\n"]
    cmd += ["-i", s["url"], "-t", str(SECUNDE_TEST), "-map", "0:v:0?", "-map", "0:a:0?",
            "-c:v", "copy", "-af", "volumedetect", "-f", "null", "-"]
    start = time.time()
    with semafor(s["url"]):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=SECUNDE_TEST + 35,
                               encoding="utf-8", errors="replace")
            err = p.stderr
        except subprocess.TimeoutExpired:
            return {"ok": False, "motiv": "timp depășit"}
    durata = time.time() - start
    video = re.findall(r"Stream #\d+:\d+.*?: Video: (\w+).*?, (\d{2,5})x(\d{2,5})", err)
    audio = re.findall(r"Stream #\d+:\d+.*?: Audio: (\w+)", err)
    timpi = re.findall(r"time=(\d+):(\d+):([\d.]+)", err)
    citit = 0.0
    if timpi:
        h, m, sec = timpi[-1]
        citit = int(h) * 3600 + int(m) * 60 + float(sec)
    vol = re.findall(r"max_volume: (-?[\d.]+|-inf) dB", err)
    max_vol = float(vol[-1]) if vol and vol[-1] != "-inf" else (-999.0 if vol else None)
    if not video:
        ultima = [l for l in err.strip().splitlines() if l.strip()][-1:] or ["fără imagine"]
        return {"ok": False, "motiv": ("fără imagine" if audio else ultima[0][-110:])}
    if citit < SECUNDE_TEST * 0.7:
        return {"ok": False, "motiv": f"s-a oprit după {citit:.1f} s"}
    inaltime = max(int(v[2]) for v in video)
    return {
        "ok": True,
        "inaltime": inaltime,
        "codec": video[0][0],
        "audio": bool(audio),
        "volum": max_vol,
        "sunet": bool(audio) and max_vol is not None and max_vol > -50,
        "viteza": round(citit / max(durata, 0.1), 2),
    }


def cere(url: str, octeti: int | None = None):
    antete = {"User-Agent": UA, "Origin": ORIGINE}
    if octeti:
        antete["Range"] = f"bytes=0-{octeti}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=antete), timeout=12) as r:
        return r.geturl(), r.headers.get("Access-Control-Allow-Origin"), r.read(400_000 if octeti is None else octeti + 1)


def merge_in_browser(s: dict) -> bool:
    """HTTPS + CORS pe playlist, pe variantă și pe ultimul segment, fără antete speciale."""
    if s.get("ref") or s.get("ua"):
        return False
    try:
        url, cors, corp = cere(s["url"])
        for _ in range(3):
            if not url.startswith("https://") or cors not in ("*", ORIGINE):
                return False
            text = corp.decode("utf-8", "replace")
            if "#EXTM3U" not in text[:50]:
                return False
            uri = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
            if not uri:
                return False
            urm = urllib.parse.urljoin(url, uri[0] if "#EXT-X-STREAM-INF" in text else uri[-1])
            if "#EXT-X-STREAM-INF" in text:
                url, cors, corp = cere(urm)
            else:
                url, cors, _ = cere(urm, octeti=2047)
                return url.startswith("https://") and cors in ("*", ORIGINE)
    except Exception:  # noqa: BLE001
        return False
    return False


# ----------------------------------------------------------------------------- ieșiri
def ordoneaza(lista: list[dict], conf: dict) -> None:
    """Întâi posturile care merg și în browser (numerele de pe pagină sunt 1..n, fără goluri), apoi cele
    doar pentru aplicații. În fiecare parte: principalele posturi, apoi pe categorii, alfabetic."""
    prima = {k: i for i, k in enumerate(conf["ordine"])}
    cat_ord = conf["categorii"]
    for p in lista:
        p["surse"].sort(key=lambda s: not s["browser"])     # sortare stabilă: în rest, ordinea după scor
        p["browser"] = any(s["browser"] for s in p["surse"])
    lista.sort(key=lambda p: (not p["browser"], prima.get(p["cheie"], 10_000),
                              cat_ord.index(p["cat"]) if p["cat"] in cat_ord else 99,
                              fara_diacritice(p["nume"]).lower()))
    for i, p in enumerate(lista, 1):
        p["nr"] = i
        p["principal"] = p["cheie"] in prima


def fa_m3u(lista: list[dict], conf: dict, acum: str) -> str:
    linii = [f'#EXTM3U x-tvg-url="{",".join(conf["epg"])}"',
             f"## TV România - {len(lista)} posturi, verificat la {acum}"]
    for p in lista:
        s = p["surse"][0]
        extra = (f' http-user-agent="{s["ua"]}"' if s.get("ua") else "") + \
                (f' http-referrer="{s["ref"]}"' if s.get("ref") else "")
        linii.append(f'#EXTINF:-1 tvg-id="{p["tvg_id"]}" tvg-chno="{p["nr"]}" tvg-name="{p["nume"]}" '
                     f'tvg-logo="{p["logo"]}" group-title="{p["cat"]}"{extra},{p["nume"]}')
        if s.get("ref"):
            linii.append(f"#EXTVLCOPT:http-referrer={s['ref']}")
        if s.get("ua"):
            linii.append(f"#EXTVLCOPT:http-user-agent={s['ua']}")
        linii.append(s["url"])
    return "\n".join(linii) + "\n"


def scrie_iesiri(lista: list[dict], conf: dict, acum: str, loc: str) -> None:
    """Scrie lista.json (pentru pagină) și romania.m3u (pentru aplicații) în rădăcina depozitului."""
    date_json = {"v": 2, "generat": acum, "loc": loc, "posturi": lista}
    (RADACINA / "lista.json").write_text(json.dumps(date_json, ensure_ascii=False, separators=(",", ":")),
                                         encoding="utf-8")
    (RADACINA / "romania.m3u").write_text(fa_m3u(lista, conf, acum), encoding="utf-8")


# ----------------------------------------------------------------------------- program
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runde", type=int, default=2, help="de câte ori se testează fiecare link (stabilitate)")
    ap.add_argument("--local", default=str(RADACINA.parent / "local"), help="dosar pentru raport.txt")
    ap.add_argument("--ci", action="store_true", help="rulare în GitHub Actions (păstrează posturile căzute 7 zile)")
    ap.add_argument("--doar-lista", action="store_true", help="doar unește sursele și afișează gruparea")
    ap.add_argument("--surse-locale", help="dosar cu fișiere m3u deja descărcate, numite <id>.m3u")
    ap.add_argument("--refa", action="store_true",
                    help="fără teste: reface lista.json și romania.m3u (ordine, nume, categorii din config)")
    ap.add_argument("--min-stabil", type=int, default=0, help="cu --refa: păstrează doar sursele care au trecut atâtea teste")
    ap.add_argument("--din", help="cu --refa: citește lista din alt fișier JSON în loc de lista.json")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    conf = json.loads((RADACINA / "config" / "canale.json").read_text(encoding="utf-8-sig"))
    surse_conf = json.loads((RADACINA / "config" / "surse.json").read_text(encoding="utf-8-sig"))["surse"]
    aliasuri = conf["aliasuri"]

    # 1. lista anterioară: linkurile care au mers deja intră din nou la test, primele
    fisier = Path(args.din) if args.din else RADACINA / "lista.json"
    anterior = None
    if fisier.exists():
        try:
            anterior = json.loads(fisier.read_text(encoding="utf-8-sig"))
        except ValueError:
            print(f"!! {fisier.name} e stricat: îl ignor.")

    if args.refa:
        if anterior is None:
            sys.exit(f"Nu găsesc {fisier}.")
        lista = []
        for p in anterior["posturi"]:
            p["surse"] = [s for s in p["surse"] if s.get("stabil", 0) >= args.min_stabil]
            if p["surse"] and p["cheie"] not in conf["exclus"]:
                p["nume"] = conf["nume"].get(p["cheie"], p["nume"])
                lista.append(p)
        if args.min_stabil:
            print(f"Scoase (nicio sursă care să fi trecut {args.min_stabil} teste): {len(anterior['posturi']) - len(lista)}")
        ordoneaza(lista, conf)
        scrie_iesiri(lista, conf, anterior["generat"], anterior.get("loc", "local"))
        print(f"Refăcut: {len(lista)} posturi ({sum(p['browser'] for p in lista)} merg și în browser).")
        return 0

    # 2. sursele
    candidati: list[dict] = []
    for s in surse_conf:
        if not s.get("activ"):
            continue
        try:
            if args.surse_locale and (Path(args.surse_locale) / f"{s['id']}.m3u").exists():
                text = (Path(args.surse_locale) / f"{s['id']}.m3u").read_text(encoding="utf-8")
            else:
                text = descarca(s["url"])
        except Exception as ex:  # noqa: BLE001
            print(f"!! Sursa {s['id']} nu s-a descărcat: {ex}")
            continue
        e = citeste_m3u(text, s)
        print(f"Sursa {s['id']}: {len(e)} intrări")
        candidati += e
    if anterior:
        for p in anterior["posturi"]:
            for src in p["surse"]:
                candidati.append({"nume": p["nume"], "tvg_id": p.get("tvg_id", ""), "logo": p.get("logo", ""),
                                  "grup": p.get("cat", ""), "url": src["url"], "ua": src.get("ua"),
                                  "ref": src.get("ref"), "sursa": "anterior", "prioritate": 5,
                                  "ok_anterior": src.get("ok"), "cheie_fixa": p["cheie"]})

    # 3. grupare pe post, fără linkuri duplicate
    posturi: dict[str, dict] = {}
    for c in candidati:
        k = c.get("cheie_fixa") or cheie_din(c["nume"], c["tvg_id"], aliasuri)
        if not k or k in conf["exclus"]:
            continue
        p = posturi.setdefault(k, {"cheie": k, "intrari": [], "surse": {}})
        p["intrari"].append(c)
        u = c["url"]
        if u not in p["surse"] or c["prioritate"] < p["surse"][u]["prioritate"]:
            vechi = p["surse"].get(u, {})
            p["surse"][u] = {**c, "ok_anterior": c.get("ok_anterior") or vechi.get("ok_anterior")}
    # același link sub două nume = același post: le unesc (păstrez cheia din „ordine” sau cea mai scurtă)
    prima_ord = {k: i for i, k in enumerate(conf["ordine"])}
    parinte = {k: k for k in posturi}
    def radacina(k: str) -> str:
        while parinte[k] != k:
            parinte[k] = parinte[parinte[k]]
            k = parinte[k]
        return k
    pe_url: dict[str, str] = {}
    for k, p in posturi.items():
        for u in p["surse"]:
            if u in pe_url:
                a, b = radacina(pe_url[u]), radacina(k)
                if a != b:
                    pastrez = min((a, b), key=lambda x: (prima_ord.get(x, 10_000), len(x), x))
                    parinte[a if pastrez == b else b] = pastrez
            else:
                pe_url[u] = k
    for k in list(posturi):
        r = radacina(k)
        if r != k:
            posturi[r]["intrari"] += posturi[k]["intrari"]
            for u, s in posturi[k]["surse"].items():
                posturi[r]["surse"].setdefault(u, s)
            del posturi[k]
    print(f"{len(candidati)} intrări -> {len(posturi)} posturi, "
          f"{sum(len(p['surse']) for p in posturi.values())} linkuri unice")
    if args.doar_lista:
        for k in sorted(posturi):
            nume = sorted({curata_nume(i['nume']) for i in posturi[k]['intrari']})
            print(f"{k:28} {len(posturi[k]['surse'])}  {' | '.join(nume)[:110]}")
        return 0

    # 4. teste: fiecare link, de --runde ori
    toate = [s for p in posturi.values() for s in p["surse"].values()]
    for s in toate:
        s["runde"] = []
    t0 = time.time()
    for r in range(args.runde):
        print(f"\nRunda {r + 1}/{args.runde}: {len(toate)} linkuri...", flush=True)
        with ThreadPoolExecutor(PARALEL) as ex:
            for i, (s, rez) in enumerate(zip(toate, ex.map(testeaza_flux, toate)), 1):
                s["runde"].append(rez)
                if i % 25 == 0:
                    print(f"  {i}/{len(toate)}  ({time.time() - t0:.0f} s)", flush=True)
    bune = [s for s in toate if any(x["ok"] for x in s["runde"])]
    print(f"\nVerific redarea în browser pentru {len(bune)} linkuri...", flush=True)
    with ThreadPoolExecutor(PARALEL) as ex:
        for s, b in zip(bune, ex.map(merge_in_browser, bune)):
            s["browser"] = b

    # 5. alegerea: cea mai stabilă sursă cu sunet
    azi = date.today().isoformat()
    rezultat, fara_sunet, cazute, pastrate, instabile = [], [], [], [], []
    for k, p in posturi.items():
        evaluate, partial = [], False
        for s in p["surse"].values():
            ok = [x for x in s["runde"] if x["ok"]]
            if len(ok) < args.runde:          # a picat măcar o dată: nu e de încredere
                partial = partial or bool(ok)
                continue
            stabil = len(ok)
            sunet = any(x["sunet"] for x in ok)
            inaltime = max(x["inaltime"] for x in ok)
            viteza = min(x["viteza"] for x in ok)
            scor = (stabil * 1000 + sunet * 400 + min(viteza, 4) * 25 + min(inaltime, 1080) / 10
                    + (40 - s["prioritate"]) + s.get("browser", False) * 15)
            evaluate.append({**s, "stabil": stabil, "sunet": sunet, "inaltime": inaltime,
                             "viteza": viteza, "scor": scor, "ok": azi})
        cu_sunet = [s for s in evaluate if s["sunet"]]
        if evaluate and not cu_sunet:
            fara_sunet.append((k, p))
            continue
        if not cu_sunet:
            # nimic nu merge acum; în CI păstrăm ultima sursă care a mers recent
            vechi = [s for s in p["surse"].values() if s.get("ok_anterior")
                     and date.fromisoformat(s["ok_anterior"]) >= date.today() - timedelta(days=ZILE_PASTRARE)]
            if args.ci and vechi:
                pastrate.append(k)
                cu_sunet = [{**vechi[0], "stabil": 0, "sunet": True, "inaltime": 0, "viteza": 0, "scor": 0,
                             "browser": False, "ok": vechi[0]["ok_anterior"]}]
            else:
                (instabile if partial else cazute).append((k, p))
                continue
        cu_sunet.sort(key=lambda s: -s["scor"])
        rezultat.append((k, p, cu_sunet))

    # 6. nume, logo, categorie, ordine
    cat_ord = conf["categorii"]
    def descrie(k: str, p: dict) -> dict:
        intrari = sorted(p["intrari"], key=lambda i: i["prioritate"])
        nume = conf["nume"].get(k) or curata_nume(next((i["nume"] for i in intrari if i["sursa"] != "anterior"),
                                                       intrari[0]["nume"]))
        logouri = [i["logo"] for i in intrari if i["logo"]]
        logo = next((l for l in logouri if "imgur.com" not in l), logouri[0] if logouri else "")
        text = fara_diacritice(f"{nume} {' '.join(i['nume'] for i in intrari)}").lower()
        cat = None
        for c in ("Regionale", "Religie", "Știri", "Sport", "Copii", "Documentare", "Muzică", "Filme și seriale"):
            if potriveste(text, conf["reguli"].get(c, [])):
                cat = c
                break
        if not cat:
            for i in intrari:
                g = i["grup"].split(";")[0]
                if i["sursa"] == "anterior" and g in cat_ord:
                    cat = g
                    break
                if g in conf["grup_sursa"]:
                    cat = conf["grup_sursa"][g]
                    break
        tvg = next((i["tvg_id"].split("@")[0] for i in intrari if i["tvg_id"]), "")
        return {"nume": nume, "logo": logo, "cat": cat or "Generale", "tvg_id": tvg}

    lista = []
    for k, p, surse in rezultat:
        d = descrie(k, p)
        lista.append({"cheie": k, **d, "surse": [
            {"url": s["url"], "ua": s.get("ua"), "ref": s.get("ref"),
             "calitate": f"{s['inaltime']}p" if s["inaltime"] else "", "browser": bool(s.get("browser")),
             "stabil": s["stabil"], "ok": s["ok"]}
            for s in surse[:3]]})
    ordoneaza(lista, conf)

    # 7. fișierele
    acum = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    local = Path(args.local)
    scrie_iesiri(lista, conf, acum, "github" if args.ci else "local")
    local.mkdir(parents=True, exist_ok=True)

    rap = [f"Verificat la {acum}, {args.runde} runde x {SECUNDE_TEST} s pe link, în {time.time() - t0:.0f} s",
           f"Linkuri testate: {len(toate)} | posturi în listă: {len(lista)} "
           f"(în browser: {sum(any(s['browser'] for s in p['surse']) for p in lista)})",
           ""]
    rap.append("=== ÎN LISTĂ (sursa aleasă: stabilitate, sunet, viteză, calitate) ===")
    for p in lista:
        s = p["surse"][0]
        rap.append(f"{p['nr']:3}. {p['nume'][:32]:32} {p['cat'][:16]:16} {s['calitate']:>6} "
                   f"stabil {s['stabil']}/{args.runde}{'  browser' if s['browser'] else ''}"
                   f"{'  (+' + str(len(p['surse']) - 1) + ' rezervă)' if len(p['surse']) > 1 else ''}  {s['url'][:70]}")
    if pastrate:
        rap += ["", "=== PĂSTRATE DIN LISTA ANTERIOARĂ (nu au mers acum, au mers recent) ===", ", ".join(pastrate)]
    rap += ["", "=== SCOASE: instabile (au picat la cel puțin un test) ==="]
    for k, p in sorted(instabile):
        rap.append(f"{k:28} {curata_nume(p['intrari'][0]['nume'])}")
    rap += ["", "=== SCOASE: imagine fără sunet ==="]
    for k, p in fara_sunet:
        rap.append(f"{k:28} {curata_nume(p['intrari'][0]['nume'])}")
    rap += ["", "=== SCOASE: niciun link nu merge ==="]
    for k, p in sorted(cazute):
        motive = {x["motiv"] for s in p["surse"].values() for x in s["runde"] if not x["ok"]}
        rap.append(f"{k:28} {curata_nume(p['intrari'][0]['nume'])[:30]:30} {'; '.join(sorted(motive))[:90]}")
    (local / "raport.txt").write_text("\n".join(rap) + "\n", encoding="utf-8")
    print("\n".join(rap[:2]))
    print(f"Scoase: instabile {len(instabile)}, fără sunet {len(fara_sunet)}, fără niciun link bun {len(cazute)}; "
          f"păstrate din lista anterioară: {len(pastrate)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
