# Auto-klipotājs (Twitch / Kick / YouTube → Telegram)

Ieraksta straumes, klausās čatu, un kad čata aktivitāte pēkšņi uzaug, izgriež klipu,
pārveido uz vertikālu 9:16 ar subtitriem un tavu logo, un nosūta uz Telegram.

## Ātrais starts (Windows)
1. Izpako visu mapi, piemēram, uz `C:\autoclip`.
2. Dubultklikšķis uz **`install_windows.bat`** (uzstāda Python, ffmpeg un bibliotēkas; ja prasa, aizver logu un palaid vēlreiz).
3. Atver **`config.yaml`** ar Notepad: vietā, kur rakstīts `IELIEC_SAVU_TOKENU_SEIT`, ieliec bota tokenu no BotFather. `chat_id` jau ir ierakstīts.
   - Labākais variants: tokeni neliek config.yaml, bet vides mainīgajā `TELEGRAM_TOKEN`, un config.yaml paliek `bot_token: "${TELEGRAM_TOKEN}"`.
4. Aizstāj **`logo.png`** ar savu logo (PNG, vēlams ar caurspīdīgu fonu).
5. Dubultklikšķis uz **`test_windows.bat`**: vispirms pārbauda Telegram, tad prasa straumētāju (piem. `twitch:kaicenat`), kas **šobrīd ir tiešraidē**, ieraksta ~40 s un nosūta testa klipu. Der jebkura spēle.
6. Ja testa klips atnāca, palaid īstajam darbam **`run_windows.bat`**.

## Linux / macOS
```bash
./install.sh          # vajag ffmpeg
python3 test_telegram.py
./test.sh twitch:kaicenat
python3 autoclip.py
```

## Testa režīms
`python autoclip.py --test twitch:nosaukums kick:nosaukums youtube:@handle`
Ieraksta straumi, pēc ~40 s uzreiz izveido un nosūta klipu (bez gaidīšanas uz čata pīķi), tad beidz darbu.
Straumētājam jābūt tiešraidē, citādi redzēsi "bufferī nav segmentu".

## Sliekšņi
`config.yaml` → `detection`. Lieliem kanāliem `min_messages: 40` un vairāk; mazākiem 8–15.
Ja klipu ir par daudz, palielini `multiplier` vai `cooldown_seconds`.

## Montāža
- Subtitri: `faster-whisper`; pirmajā reizē lejupielādē modeli (~500 MB `small`). `model: base` ir ātrāks.
- Logo ik pa 4 s maina stūri pašā video apgabalā (`montage.logo`).
- Ja subtitri vai logo neizdodas, klips tik un tā tiek nosūtīts, un žurnālā ir brīdinājums.
- Renderēšana aizņem apmēram vienu klipa garumu uz vidēja datora (vajag ~30–60 s).

## Montāžas ekstras (montage config.yaml)
- `loudnorm: true` - vienmērīgs skaļums visiem klipiem (TikTok/Shorts draudzīgs -14 LUFS).
- `hook` - liels uzraksts klipa pirmajās sekundēs (piem. "UZGAIDI BEIGĀS"), ar izbalēšanu.
- `progressbar` - progresa josla apakšā (skatītāji paliek līdz galam).
- `clip.keep_raw: true` - saglabā neapstrādātu ierakstu (*_raw.ts).

## Klipa pārrediģēšana (manuāli)
Ja nepatīk, kā klips izskatās, nomaini montāžas iestatījumus config.yaml (subtitri, hook,
progressbar, layout, cam) un pārrenderē bez jauna ieraksta:
```bash
python autoclip.py --reedit clips/twitch_kaicenat_1730000000_raw.ts
```
Jaunā versija nonāk Telegram ar parakstu "Pārrediģēts klips". Vajag `keep_raw: true`.

## Automātiskā GTA VI meklēšana (pēc izvēles)
`config.yaml` → `discovery.twitch`: `enabled: true` + Twitch dev `client_id`/`client_secret`
(https://dev.twitch.tv/console). Pievieno lielākos straumētājus kategorijā "Grand Theft Auto VI".

## Drošība
- `config.yaml` (ar tokenu) nedrīkst nonākt GitHub vai citiem - tas ir `.gitignore`.
- Ja tokens ir noplūdis: BotFather → `/revoke` un uzģenerē jaunu.
- Vari lietot vides mainīgo `TELEGRAM_TOKEN` un config.yaml rindiņu `bot_token: "${TELEGRAM_TOKEN}"`.

## Zināmie ierobežojumi
- Kick čats ir neoficiāls; ja `chatroom_id` netiek atrasts, ieliec to `config.yaml` (pārlūkā atver `https://kick.com/api/v2/channels/<nosaukums>` → `chatroom` → `id`).
- YouTube čats tiek lasīts caur `pytchat`, kas vairs netiek uzturēts - ja YouTube klipi neparādās, cēlonis visbiežāk tur.
- YouTube straumētājam jābūt tiešraidē.
- Vienlaikus montējamo klipu skaitu ierobežo `clip.max_concurrent_renders` (noklusējums 2), lai CPU nepārkarst.
- Katra straume = nepārtraukta lejupielāde (~2–6 Mbps). Sāc ar 3–4 straumētājiem.
- Datoram jāpaliek ieslēgtam; 24/7 darbam vajag serveri.
- Cita satura publicēšanai vajag atļauju, un YouTube monetizācijai jāpievieno sava vērtība (komentārs, montāža).
- Bota tokenu nekad nedrīkst rādīt citiem; ja noplūst, BotFather → `/revoke`.
