# AGENTS.md — Guida al Progetto `auto-clipper`

Questo documento fornisce agli agenti AI e agli sviluppatori il contesto architetturale, la mappa dei file, le dipendenze e le regole di sviluppo necessarie per lavorare in modo sicuro e coerente su **`auto-clipper`**.

---

## 1. Panoramica del Progetto

`auto-clipper` è una pipeline CLI Python locale che trasforma video o VOD orizzontali (`16:9`, da YouTube, Twitch o file locali) in clip verticali `9:16` (`1080x1920`) pronte per TikTok, Instagram Reels e YouTube Shorts, complete di sottotitoli dinamici `.ass` impressi a video (word-by-word highlight), copertina personalizzata `.jpg` (salvata su disco e incorporata nei metadati MP4 come `attached_pic`) e file `.txt` / `.post.json` con titolo, descrizione e hashtag per la pubblicazione.

La pipeline è suddivisa in **5 step sequenziali** orchestrati da `main.py` (più lo step `cover`, utilizzabili anche dalla GUI desktop `gui.py`) e disaccoppiati tramite file su disco nella cartella `workspace/`:

1. **`download`** (`downloader.py`) — Scarica il sorgente fino a 1080p (`source.mp4`) o collega/remuxa un file locale, ed estrae l'audio mono PCM 16-bit a 16 kHz (`audio.wav`).
2. **`transcribe`** (`transcriber.py`) — Trascrive localmente l'audio con `faster-whisper` producendo timestamp a livello di singola parola (`words.json`) e righe leggibili al secondo (`transcript.txt`).
3. **`find`** (`clip_finder.py`) — Individua, valida, deduplica e classifica (score `1–10`) i momenti virali salvandoli in `clips.json` (inclusi `post_title`, `description` e `hashtags`), tramite analisi multimodale locale (`auto`), ibrida (`hybrid`), LLM locale (`ollama`) o prompt manuali (`manual`).
4. **`render`** (`renderer.py` + `reframer.py` + `cover.py`) — Genera i sottotitoli dinamici `.ass`, applica il reframing `16:9 -> 9:16` con il layout scelto, codifica gli MP4 finali in `output/`, genera/incorpora la copertina personalizzata e scrive i file `.txt` / `.post.json` con titolo, descrizione e hashtag.
5. **`publish`** (`tiktok.py`, opzionale / schedulabile) — Collega un account TikTok tramite OAuth 2.0 + PKCE (Content Posting API v2) e pubblica o programma in coda le clip renderizzate all'intervallo desiderato (`--publish-every`).

---

## 2. Regole Tassative di Protezione TikTok — Zero Regressioni e Zero Riconfigurazione

> **ATTENZIONE — VINCOLO PRIORITARIO ASSOLUTO**
> La pubblicazione automatica su TikTok è già configurata e funzionante. **Qualsiasi aggiornamento, refactoring, fix o nuova feature in qualsiasi parte del repository NON deve mai alterare, resettare, invalidare o rompere la configurazione, l'autenticazione o il flusso di pubblicazione TikTok**, evitando all'utente di dover riconfigurare app, credenziali o account ad ogni modifica.

### 2.1 Configurazione `config.json` -> `"tiktok"` intoccabile
- **Divieto di sovrascrittura/reset**: non sovrascrivere, svuotare, azzerare, rinominare o rimuovere alcuna chiave del blocco `"tiktok"` in `config.json` (`client_key`, `client_secret`, `redirect_uri`, `post_mode`, `privacy_level`, `auto_fallback_self_only`, `disable_comment`, `disable_duet`, `disable_stitch`, `publish_interval_minutes`, `auto_post_after_render`, `censor_profanity_in_caption`, `max_hashtags`, `default_hashtags`).
- **Modifiche solo chirurgiche**: qualsiasi aggiornamento a `config.json` (da parte di agenti, script automatici o GUI) deve seguire un pattern **read-modify-write** che preserva integralmente e bit-per-bit l'oggetto `"tiktok"` esistente, salvo richiesta esplicita dell'utente di cambiare impostazioni TikTok.
- **Parametri OAuth fissi**: non modificare mai il valore di default di `redirect_uri` (`http://127.0.0.1:8765/callback/`) né la costante `SCOPES` (`user.info.basic,video.publish,video.upload`) senza richiesta esplicita dell'utente. Devono coincidere esattamente con quanto registrato nel TikTok Developer Portal; cambiarli invalida il flusso OAuth e costringe a riconnettere l'account.
- **Protezione segreti**: non stampare nei log, non hardcodare nel codice o nella documentazione e non committare mai `client_key`, `client_secret` o token OAuth.

### 2.2 Stato locale persistente in `workspace/` protetto
- **File intoccabili**:
  - `workspace/tiktok_auth.json` — Contiene `access_token`, `refresh_token`, `open_id` e metadati creator (permessi `0600`).
  - `workspace/tiktok_queue.json` — Contiene lo storico delle clip già pubblicate (`history`) e la coda schedulata (`schedule`).
  Questi due file **non devono mai essere eliminati, svuotati, spostati o sovrascritti** durante esecuzioni della pipeline, refactoring, debug o pulizie di `workspace/`.
- **Divieto di wipe totale di `workspace/`**: non eseguire mai `rm -rf workspace/`, `shutil.rmtree(workspace)` o script di reset ciechi della cartella. Qualsiasi funzione o comando di pulizia/reset di `workspace/` (in `downloader.py`, `main.py`, `gui.py` o da terminale) deve **escludere esplicitamente** `tiktok_auth.json` e `tiktok_queue.json`.
- **Stabilità dei nomi e percorsi**: non rinominare `AUTH_FILENAME` (`"tiktok_auth.json"`) o `QUEUE_FILENAME` (`"tiktok_queue.json"`) né cambiarne la directory senza una migrazione automatica retrocompatibile dei file esistenti.
- **Divieto di disconnessione accidentale**: non eseguire mai `--tiktok-disconnect` né chiamare `tiktok.disconnect_account()` durante test, verifiche o troubleshooting.

### 2.3 Isolamento e compatibilità di `tiktok.py`
- Non modificare `tiktok.py` a meno che l'utente non richieda esplicitamente un intervento sulla pubblicazione TikTok.
- Preservare invariate tutte le firme pubbliche, costanti e dataclass importate da `main.py` e `gui.py`:
  - Costanti: `POST_MODES`, `PRIVACY_LEVELS`, `SCOPES`, `AUTH_FILENAME`, `QUEUE_FILENAME`
  - Dataclass: `TikTokAccount`, `PostItem`
  - Funzioni: `parse_interval_minutes`, `format_interval`, `auth_path`, `queue_path`, `load_auth`, `connect_account`, `disconnect_account`, `get_account_status`, `ensure_access_token`, `refresh_access_token`, `collect_post_items`, `publish_single_video`, `publish_clips`
- Preservare i comportamenti critici di runtime:
  - Flusso OAuth 2.0 + PKCE su callback HTTP locale (`_CallbackHandler` / `_ReusableHTTPServer`).
  - Rotazione automatica di `access_token` e `refresh_token` tramite `ensure_access_token` / `refresh_access_token`.
  - Fallback automatico a `privacy_level="SELF_ONLY"` per app developer non ancora sottoposte ad audit (`auto_fallback_self_only`).
  - Upload binario a chunk conformi alle specifiche TikTok (5–64 MB, `DEFAULT_CHUNK_BYTES = 10_000_000`, `MAX_SINGLE_CHUNK_BYTES = 64_000_000`) e rate-limit pacing (6 richieste/minuto su invii immediati consecutivi).

### 2.4 Contratti upstream che alimentano TikTok (da non rompere)
Quando si modificano gli altri moduli della pipeline, rispettare i seguenti contratti verso `tiktok.py`:
- **`clip_finder.py`**: mantenere esportate le funzioni usate da `tiktok.py` (`compose_tiktok_caption`, `enrich_clip_social`, `load_segments`, `normalize_hashtags`, `read_clips`) e continuare a popolare i campi social (`post_title`, `description`, `hashtags`) sulle clip.
- **`renderer.py`**: mantenere `write_post_files(output, stem, clip)`, la convenzione di naming `<NN>_<title>.mp4` accoppiata a `<NN>_<title>.post.json` e `<NN>_<title>.txt`, e lo schema JSON di `.post.json` (`stem`, `title`, `hook`, `post_title`, `description`, `hashtags`, `caption`). Preservare inoltre la compatibilità con `_clip_signature` (`<filename>:<byte_size>`) e i requisiti video TikTok (`1080x1920`, H.264 `yuv420p`, `setsar=1`, `-movflags +faststart`, audio AAC).
- **`main.py`**: mantenere lo step `--step publish`, l'attivazione automatica tramite `tiktok.auto_post_after_render` dopo `render`, e tutti i flag CLI TikTok (`--tiktok-connect`, `--tiktok-status`, `--tiktok-disconnect`, `--post-tiktok`, `--publish-every`, `--tiktok-mode`, `--tiktok-privacy`, `--dry-run-tiktok`).
- **`gui.py`**: mantenere `TikTokManagerWindow`, i controlli GUI di setup/stato/pubblicazione TikTok e il salvataggio chirurgico di `config.json`.

---

## 3. Struttura del Progetto

```text
auto-clipper/
├── main.py              # Entry point CLI, parsing argomenti, orchestrazione step e preview
├── gui.py               # Interfaccia desktop dark-mode (CustomTkinter) + manager TikTok
├── downloader.py        # Step 1: download yt-dlp / ingest file locale + estrazione WAV 16 kHz
├── transcriber.py       # Step 2: trascrizione faster-whisper (CUDA con fallback CPU)
├── clip_finder.py       # Step 3: selezione clip, generazione titolo/descrizione/hashtag e validazione JSON
├── reframer.py          # Step 4a: reframing 16:9->9:16, face/shot tracking, filtri e pipe FFmpeg
├── renderer.py          # Step 4b: generazione sottotitoli .ass dinamici, copy social e batch rendering
├── cover.py             # Step 4c: copertine 9:16 personalizzate per mood/picco + MP4 attached_pic
├── tiktok.py            # Step 5: TikTok OAuth 2.0 PKCE, Content Posting API v2 e scheduler intervalli
├── config.json          # Configurazione centralizzata (path, Whisper, Ollama, auto, sub, cover, reframe, encode, tiktok)
├── requirements.txt     # Dipendenze Python del progetto
├── venv/                # Virtual environment Python locale (Python 3.12)
├── workspace/           # Artefatti intermedi e cache della pipeline (generati a runtime)
│   ├── source.mp4               # Video sorgente scaricato, remuxato o symlinkato
│   ├── audio.wav                # Traccia audio mono 16 kHz PCM s16le per Whisper e analisi volume
│   ├── words.json               # Lista ordinata di {"word", "start", "end"} con precisione al ms
│   ├── transcript.txt           # Righe "[HH:MM:SS - HH:MM:SS] testo" per LLM e validazione
│   ├── clips.json               # Clip selezionate e validate pronte per il rendering
│   ├── clips.previous.json      # Backup automatico del precedente clips.json
│   ├── tiktok_auth.json         # Token OAuth 2.0 TikTok salvati localmente (permessi 0600, PROTETTO)
│   ├── tiktok_queue.json        # Storico pubblicazioni e coda schedulata TikTok (PROTETTO)
│   ├── prompts/prompt_XX.txt    # Prompt divisi in chunk per la modalità --mode manual
│   ├── subs/<NN>_<title>.ass    # Sottotitoli ASS generati per ciascuna clip
│   ├── split_preview.png        # Anteprima layout split o contact sheet smart_split
│   └── split_preview_source.png # Frame sorgente con griglia normalizzata 0.0-1.0 e box crop
└── output/              # Output finali pronti per la pubblicazione (generati a runtime)
    ├── <NN>_<title>.mp4         # Clip verticale 1080x1920 H.264 + AAC con sottotitoli + cover attached_pic
    ├── <NN>_<title>.jpg         # Copertina 1080x1920 personalizzata per mood/frame della clip
    ├── <NN>_<title>.txt         # Titolo, descrizione, hashtag e caption TikTok leggibili
    └── <NN>_<title>.post.json   # Metadati social strutturati per lo scheduler TikTok e la GUI
```

### Dettaglio dei Moduli Principali
- **`main.py`**: definisce la CLI (`--url`, `--lang`, `--mode`, `--max-clips`, `--layout`, `--step`, `--split-preset`, `--preview-split`, `--preview-at`, `--only`, `--no-cover`, `--force`, `--config`, oltre ai flag TikTok `--tiktok-connect`, `--tiktok-status`, `--tiktok-disconnect`, `--post-tiktok`, `--publish-every`, `--tiktok-mode`, `--tiktok-privacy`, `--dry-run-tiktok`), valida in anticipo i preset split e mappa le eccezioni note in codici di uscita puliti (`0` successo, `1` errore, `130` `SIGINT`).
- **`clip_finder.py`**:
  - `auto` (default): analizza `audio.wav` a blocchi di ~60s (`AudioProfile`: dBFS, z-score robusto su mediana/MAD, salti dinamici in dB) e combina eccitazione audio, velocità di parlato (`words/s`) e hook linguistici su finestre ancorate ai confini di frase (`_Engine`), estendendo la coda su risate/urla finali (`extend_reaction`).
  - `hybrid`: esegue `auto` e, se Ollama risponde, rifinisce `title`, `hook`, `cover` e il copy social TikTok senza mai bloccare la pipeline in caso di errore.
  - `ollama`: divide `transcript.txt` in chunk sovrapposti annotati con tag acustici (`[SHOUTING]`, `[LOUD REACTION]`, `[SUDDEN BURST]`), interroga Ollama in formato JSON e aggancia (`snap=True`) i timestamp ai segmenti reali.
  - `manual`: scrive `workspace/prompts/prompt_XX.txt` per l'uso su Claude Web e valida/unisce le risposte incollate in `workspace/clips.json`.
- **`reframer.py`**:
  - Layout basati su OpenCV + MediaPipe (`smart_face`, `smart_split`): eseguono un **pre-cut frame-accurate** ad alta qualità (`workspace/temp_clip_<id>.mp4`), analizzano i frame in Python (`FaceCamera` con deadzone, smoothing EMA normalizzato sul framerate e backfill sui tagli scena; oppure segmentazione in `Shot` e voto `FULLSCREEN_SPEAKER` / `SPLIT_CORNER_CAM` / `NO_CAM_CONTENT` con `SplitComposer`) e inviano frame `bgr24` via `stdin` (`rawvideo`) a un singolo processo `ffmpeg` che incide anche i `.ass` e muxa l'audio.
  - Layout puri FFmpeg (`split`, `center`, `blur_bg`): eseguono seek, filtro `-filter_complex`, burn-in sottotitoli ed encoding in un unico passaggio senza file intermedio.
- **`renderer.py`**: raggruppa le parole della finestra clip in piccoli blocchi (`min_words..max_words`), applica effetto pop-in iniziale e cambio colore parola per parola in formato ASS v4.00+, posizionando il testo appena sotto la giunzione webcam/gameplay per `--layout split` o nella safe-zone inferiore per tutti gli altri layout, e coordina la generazione batch di video, copertine, `.txt` e `.post.json`.
- **`cover.py`**: seleziona il miglior frame pulito intorno ai picchi audio/emotivi della clip (nitidezza, esposizione, espressività del volto), applica il reframing `1080x1920` coerente con `--layout` senza sottotitoli bruciati, classifica il mood (`rage`, `hype`, `shock`, `funny`, `drama`), posiziona un titolo punchy di 2–6 parole con power-word evidenziata evitando i volti rilevati e incorpora la cover nell'MP4 tramite remux lossless `-disposition:v:1 attached_pic`.
- **`tiktok.py`**: gestisce l'autenticazione OAuth 2.0 + PKCE con callback locale, il refresh automatico dei token in `workspace/tiktok_auth.json`, la raccolta delle clip pronte e dei relativi metadati `.post.json`, l'upload a chunk verso Content Posting API v2 (`direct` con fallback `SELF_ONLY`, oppure `inbox`) e lo scheduler resumable basato su `workspace/tiktok_queue.json`.
- **`gui.py`**: interfaccia desktop dark-mode in CustomTkinter che lancia la pipeline in subprocess, consente di ispezionare l'anteprima split e integra `TikTokManagerWindow` per configurazione API, collegamento account e modifica del copy social delle singole clip.

---

## 4. Dipendenze e Requisiti

### Ambiente Python
- **Versione Python**: `>= 3.10` (il codice usa la sintassi union `X | Y` PEP 604; il `venv/` locale utilizza **Python 3.12**).
- **Virtual Environment**: usare sempre `./venv/bin/python` e `./venv/bin/pip` per eseguire script o gestire pacchetti.

### Dipendenze Python (`requirements.txt`)
| Pacchetto | Vincolo | Utilizzo nel progetto |
| :--- | :--- | :--- |
| `yt-dlp` | `>=2025.1.1` | Download video/VOD da YouTube, Twitch e altre piattaforme |
| `faster-whisper` | `>=1.1.0` | Trascrizione speech-to-text locale basata su CTranslate2 |
| `av` | `<19` | Decoding multimediale richiesto da `faster-whisper` |
| `nvidia-cublas-cu12` | latest | Runtime cuBLAS CUDA 12 caricato via `ctypes` da `transcriber.py` |
| `nvidia-cudnn-cu12` | `==9.*` | Runtime cuDNN 9 per CUDA 12 senza necessità di CUDA Toolkit di sistema |
| `opencv-python-headless` | `>=4.9` | Analisi video, istogrammi, crop/resize Lanczos/Area e generazione preview |
| `mediapipe` | `==0.10.21` | Face detection (`mp.solutions.face_detection`); versione fissata |
| `numpy` | `<2` | Calcolo vettoriale audio/video; mantenuto `<2` per compatibilità MediaPipe/OpenCV |
| `requests` | `>=2.31` | Chiamate HTTP verso Ollama locale e TikTok Content Posting API v2 |
| `Pillow` | `>=10.0` | Tipografia multi-livello, glow/ombre, filtri colore ed export JPEG 4:4:4 delle copertine |
| `customtkinter` | `>=5.2.2` | Interfaccia desktop dark-mode (`gui.py`) e `TikTokManagerWindow` |

> **Nota sui vincoli di versione**: non rimuovere i pin `numpy<2`, `av<19` e `mediapipe==0.10.21` senza verificare la compatibilità binaria con CTranslate2 e la presenza di `mp.solutions.face_detection`.

### Dipendenze di Sistema ed Esterne
- **`ffmpeg` e `ffprobe`** *(obbligatori nel `PATH`)*: devono includere `libass` (filtro `ass=`), `libx264` e opzionalmente `h264_nvenc`.
- **GPU NVIDIA** *(opzionale ma consigliata)*: sfruttata automaticamente sia in `transcriber.py` (`cuda` `int8_float16`) sia in `reframer.py` (`h264_nvenc`, verificato con un test encode reale tramite `_nvenc_works()`), entrambi con fallback trasparente su CPU / `libx264`.
- **Ollama** *(opzionale)*: necessario solo per `--mode ollama` e sfruttato se attivo in `--mode hybrid` (`ollama serve` su `http://localhost:11434`, modello predefinito `qwen2.5:7b` configurabile in `config.json`).
- **Font Sottotitoli**: `config.json` richiede `"Montserrat ExtraBold"`; se assente nel sistema, `libass` ripiega automaticamente sul font sans-serif di default.

---

## 5. Comandi Utili di Riferimento

```bash
# Pipeline completa (modalità auto + layout smart_face di default)
./venv/bin/python main.py --url "https://www.youtube.com/watch?v=..."

# Pipeline per stream/reaction con split-screen adattivo e rifinitura titoli via Ollama
./venv/bin/python main.py --url "https://www.twitch.tv/videos/..." --mode hybrid --layout smart_split

# Calibrazione visuale del layout split o smart_split (scrive workspace/split_preview*.png ed esce)
./venv/bin/python main.py --layout split --split-preset cam_bottom_left --preview-split
./venv/bin/python main.py --layout smart_split --only 1 --preview-split

# Esecuzione di un singolo step o re-rendering mirato di alcune clip / sole copertine
./venv/bin/python main.py --step find --mode auto --max-clips 6 --force
./venv/bin/python main.py --step render --layout smart_split --only 1,3-4
./venv/bin/python main.py --step cover --layout smart_split --only 1,2

# Collegamento account TikTok e pubblicazione automatica schedulata (es. 1 clip ogni 3 ore)
./venv/bin/python main.py --tiktok-connect
./venv/bin/python main.py --step publish --publish-every 3h --dry-run-tiktok
./venv/bin/python main.py --step publish --publish-every 3h
```

---

## 6. Invarianti Critiche e Contratti Dati

Quando si modifica la codebase, **non violare mai** i seguenti contratti interni:

1. **Sincronia Taglio Video / Sottotitoli / Copertine (`clip_finder.clip_bounds`)**
   - Sia il taglio video (`renderer.py` -> `reframer.render_clip`), sia l'estrazione delle parole `.ass` (`renderer.write_ass`), sia la selezione del frame copertina (`cover.generate_cover`) devono usare **esclusivamente** `clip_finder.clip_bounds(clip, cfg)`.
   - Regola di precisione dei timestamp: i timestamp al secondo intero (`"HH:MM:SS"`, prodotti da `ollama`/`manual`) ricevono automaticamente `+ clips.end_pad_seconds` (`0.8s`), mentre i timestamp sub-secondo (`"HH:MM:SS.cc"`, prodotti da `auto`) sono considerati esatti e **non** ricevono padding.
2. **Schema di `workspace/clips.json`**
   - Formato atteso:
     ```json
     [
       {
         "title": "snake_case_slug",
         "start": "00:01:30.19",
         "end": "00:02:00.03",
         "hook": "Short English caption hook",
         "cover": "2-5 WORD THUMBNAIL TEXT",
         "score": 7.8,
         "post_title": "Catchy TikTok video title",
         "description": "Engaging 1-2 sentence description",
         "hashtags": ["#fyp", "#viral", "#foryou", "#clips"]
       }
     ]
     ```
   - I campi `"cover"`, `"mood"`, `"post_title"`, `"description"` e `"hashtags"` sono opzionali o arricchiti automaticamente: se assenti, `cover.py` deriva `cover`/`mood` e `clip_finder.enrich_clip_social` genera i metadati social per TikTok. `title` viene sanitizzato in `snake_case` (`[a-z0-9_]`) e reso univoco perché diventa parte del nome file `<NN>_<title>.mp4`. Prima di rigenerare `clips.json`, salvare sempre il file esistente come `clips.previous.json`.
3. **Colori Sottotitoli in Ordine BGR (Formato ASS)**
   - In `config.json -> subtitles`, i colori sono stringhe esadecimali a 6 cifre in ordine **BGR** (`BBGGRR`), **non** RGB: ad esempio `"00FFFF"` è giallo e `"FFFFFF"` è bianco. Non introdurre codici RGB standard senza conversione.
4. **Geometria Pari e Pixel Format in FFmpeg / OpenCV**
   - Ogni larghezza, altezza e offset di crop destinato a video `yuv420p` deve essere un **intero pari** (`val & ~1` in Python oppure `2*trunc(.../2)` nelle espressioni FFmpeg). Ogni output deve mantenere `setsar=1`, `-pix_fmt yuv420p` e `-movflags +faststart`, senza mai stirare l'aspect ratio.
5. **Path Sicuri per il Filtro `ass=` di FFmpeg**
   - Passare sempre per `reframer._prepare_subs()`: FFmpeg viene invocato con `cwd` impostato nella cartella del file `.ass` passando il solo filename sanitizzato (`SAFE_NAME`), evitando che `:`, spazi o caratteri speciali nei path assoluti rompano il parser di `-vf` / `-filter_complex`.
6. **Semantica di Cache e `--force`**
   - Gli step `download`, `transcribe` e `find` sono **idempotenti con cache**: se i loro output in `workspace/` esistono e `force=False`, saltano l'elaborazione.
   - Lo step `render` invece **sovrascrive sempre** i file target in `output/` per consentire iterazioni rapide su layout, preset e stile dei sottotitoli senza dover passare `--force`.
7. **Contratto `.post.json` e Persistenza Stato TikTok**
   - Ogni clip renderizzata deve avere `<NN>_<title>.post.json` coerente (`stem`, `title`, `hook`, `post_title`, `description`, `hashtags`, `caption`) prodotto da `renderer.write_post_files`.
   - `workspace/tiktok_auth.json` e `workspace/tiktok_queue.json` sono stato persistente utente fuori dal ciclo di cache della pipeline video: nessuna operazione di download, trascrizione, ricerca clip o rendering deve cancellarli o azzerarli.

---

## 7. Regole di Sviluppo e Convenzioni di Codice

- **Lingua della Codebase**: tutto il codice sorgente (identificatori, docstring, commenti inline, messaggi `--help`, prompt LLM e log a terminale) deve essere scritto in **inglese**, mantenendo piena coerenza con i moduli esistenti.
- **Stile Python e Tipizzazione**:
  - Usare type hint moderni (`Path | None`, `list[dict]`, `tuple[float, float]`), `pathlib.Path` al posto di manipolazioni stringa sui path, e `@dataclass` per i contenitori strutturati (`AudioProfile`, `Sentence`, `VideoInfo`, `CropGeom`, `Face`, `Shot`, `TikTokAccount`, `PostItem`).
  - Mantenere l'architettura piatta e snella: moduli focalizzati nella root, helper interni prefissati con `_`, costanti in `UPPER_SNAKE_CASE`, nessuna astrazione superflua o dipendenza non strettamente necessaria.
- **Formato dei Log**: usare `print()` con il prefisso del componente tra parentesi quadre: `[main]`, `[download]`, `[transcribe]`, `[find]`, `[reframe]`, `[render]`, `[cover]`, `[tiktok]`, `[gui]`. Per gli avanzamenti su singola riga usare `\r` con `end="", flush=True` seguito da `print()` finale.
- **Resilienza, Import Pigri e Fallback**:
  - Importare librerie pesanti o opzionali (`faster_whisper`, `ctranslate2`, `mediapipe`, `cv2`, `PIL`) in modo pigro o protetto (`try/except ImportError`), così che `main.py --help` e i layout puri FFmpeg funzionino istantaneamente anche in ambienti minimali.
  - Preservare sempre i meccanismi di fallback: `cuda -> cpu` in `transcriber.py`, `h264_nvenc -> libx264` (`_with_fallback`) in `reframer.py`, fallback silenzioso in `hybrid` se Ollama è irraggiungibile, e fallback `SELF_ONLY` in `tiktok.py` per app unaudited.
  - Nel rendering batch (`renderer.render_all`), un errore su una singola clip deve essere catturato, loggato e aggiunto alla lista `failed` senza interrompere il rendering delle clip successive.
  - Eliminare sempre i file temporanei (`temp_clip_*.mp4`, `_tmp_cover_*.mp4`, `_sub_*.ass`, `_preview_frame.png`) in blocchi `try ... finally` con `unlink(missing_ok=True)` e rimuovere eventuali file `.mp4` parziali se `ffmpeg` termina con errore.
- **Configurazione (`config.json`)**:
  - Nuovi parametri di tuning (soglie, pesi, dimensioni, preset) vanno aggiunti in `config.json` e letti nel codice tramite `.get("chiave", valore_default)` per non rompere file di configurazione preesistenti. Eventuali note esplicative nel JSON usano la chiave `"_note"`.
  - Qualsiasi modifica programmatica o manuale a `config.json` deve essere **chirurgica** e lasciare intatta l'intera sezione `"tiktok"`.
- **Igiene del Repository e Segreti**:
  - Non tracciare né includere in commit `venv/`, `__pycache__/`, `workspace/` (incluso `workspace/tiktok_auth.json`) o `output/`.
  - Non committare né esporre in log o snippet credenziali reali di `config.json` (`tiktok.client_key`, `tiktok.client_secret`) o token OAuth.

---

## 8. Verifica e Test delle Modifiche

Il progetto non utilizza attualmente una suite di unit test separata; prima di concludere qualsiasi modifica, verificare il lavoro con questi controlli nell'ordine indicato:

1. **Controllo sintattico e di importazione**:
   ```bash
   ./venv/bin/python -m py_compile main.py gui.py downloader.py transcriber.py clip_finder.py reframer.py cover.py renderer.py tiktok.py
   ```
2. **Smoke test della CLI (inclusi i flag TikTok)**:
   ```bash
   ./venv/bin/python main.py --help
   ```
3. **Controllo non distruttivo di protezione TikTok**:
   - Se `config.json` è stato toccato, verificare con uno snippet Python **read-only** che il file sia JSON valido e che `tiktok.client_key`, `tiktok.client_secret` e `tiktok.redirect_uri` siano ancora presenti e non vuoti (senza stamparne i valori).
   - Se si vuole verificare il flusso di pubblicazione dopo modifiche a `main.py`, `clip_finder.py`, `renderer.py` o `gui.py`, usare **esclusivamente** la modalità dry-run:
     ```bash
     ./venv/bin/python main.py --step publish --dry-run-tiktok
     ```
   - **Mai** eseguire upload reali, reset di `workspace/` o `--tiktok-disconnect` durante i test.
4. **Test rapido di layout/geometria (se si toccano `reframer.py` o `config.json`)**:
   ```bash
   ./venv/bin/python main.py --layout split --preview-split
   ./venv/bin/python main.py --layout smart_split --only 1 --preview-split
   ```
5. **Test end-to-end su singola clip e copertine (se `workspace/` è già popolato)**:
   ```bash
   ./venv/bin/python main.py --step cover --only 1 --layout smart_split
   ./venv/bin/python main.py --step render --only 1 --layout smart_face
   ```
