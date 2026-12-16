# TV România

Pagină pentru televizor cu posturi românești, plus un playlist (`romania.m3u`) pentru aplicații IPTV.
Totul se verifică și se repară singur, zilnic.

## Cum funcționează

- `scripts/construieste.py` descarcă sursele publice din `config/surse.json` (iptv-org, Free-TV,
  romania-iptv-list), unește posturile și scoate dublurile. Apoi testează fiecare link: imagine, sunet
  (volumul măsurat), viteză, de mai multe ori.
- Rămân doar posturile care au mers la toate testele și au sunet. Pentru fiecare post se păstrează
  sursa cea mai stabilă, plus cel mult două de rezervă, pe care pagina le încearcă singură dacă prima
  nu pornește.
- Rezultatul: `lista.json` (o citește pagina) și `romania.m3u` (pentru aplicații).
- **Auto-reparare:** acțiunea `.github/workflows/actualizare.yml` rulează zilnic. Retestează tot,
  înlocuiește linkurile căzute cu unele care merg și republică pagina. Un post care nu merge de pe
  serverele GitHub (din SUA), dar a mers în ultimele 7 zile, rămâne în listă.

## Configurare (o singură dată)

1. **Settings → Pages → Build and deployment → Source: GitHub Actions**.
2. **Actions → Actualizare zilnică (auto-reparare) → Run workflow**. Durează 10–15 minute.
3. Pagina: `https://NUMELE-TĂU.github.io/NUMELE-DEPOZITULUI/`
   Playlistul: `https://NUMELE-TĂU.github.io/NUMELE-DEPOZITULUI/romania.m3u`

## Pagina, pe televizor

Posturile care pornesc direct în browser sunt pe categorii. Cele care merg doar în aplicații
(link http sau antete speciale) au fila lor separată, **Doar în aplicații**. Acolo vezi linkul fiecăruia,
îl poți copia sau deschide în VLC.

| Tasta | În listă | În timpul emisiunii |
|---|---|---|
| Săgeți | Te miști printre posturi și categorii | ▲ ▼ schimbă postul |
| OK | Pornește postul | Arată numele; pornește sunetul dacă a pornit mut |
| Înapoi | – | Revine la listă |
| CH+ / CH− | Derulează lista | Schimbă postul |
| Cifre | Sari direct la postul cu acel număr | La fel |
| Tasta galbenă (sau F) | Adaugă/scoate de la favorite | La fel |

## Rulare pe calculator (opțional)

Testul de pe calculatorul tău vede posturile exact ca televizorul tău (aceeași țară, aceeași rețea).
Ai nevoie de Python 3.10+ și ffmpeg.

```
python scripts/construieste.py
```

Durează vreo 15 minute. Urci apoi pe GitHub fișierele `lista.json` și `romania.m3u`.
Dacă antivirusul interceptează HTTPS (ex. Norton), instalează întâi `pip install truststore`.
Pentru schimbări fără retestare (ordinea posturilor, nume, categorii, din `config/canale.json`):
`python scripts/construieste.py --refa`.

## Notă

Aici nu e găzduit niciun conținut video, doar linkuri publice adunate de alte proiecte.
