"""
LectureAI — Flask backend
- In locale: avvia Flask + icona nel system tray + apre il browser
- Su Render (o altri hosting cloud): avvia solo Flask (niente tray)
- La rilevazione avviene automaticamente tramite variabili d'ambiente
"""

from flask import Flask, render_template, request, jsonify, Response
import requests
import base64
import hashlib
import hmac
import re
import tempfile
import threading
import webbrowser
import time
import os
import sys
import uuid

app = Flask(__name__, static_folder='static', static_url_path='/static')

# ── Rileva se stiamo girando in cloud ─────────────────────────────────────────
# Render imposta RENDER=true; altri provider hanno variabili simili.
# Se siamo in cloud, NON carichiamo pystray/PIL (che richiedono un display).
IS_CLOUD = bool(
    os.environ.get('RENDER') or
    os.environ.get('DYNO') or           # Heroku
    os.environ.get('FLY_APP_NAME') or   # Fly.io
    os.environ.get('RAILWAY_ENVIRONMENT')  # Railway
)

# ── Import tray (solo se siamo in locale) ─────────────────────────────────────
if not IS_CLOUD:
    try:
        import pystray
        from PIL import Image, ImageDraw
        HAS_TRAY = True
    except ImportError:
        HAS_TRAY = False
        print("[LectureAI] pystray/PIL non installati — avvio senza icona tray.")
else:
    HAS_TRAY = False

# ── CORS headers su tutte le risposte ─────────────────────────────────────────
@app.after_request
def add_cors(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = (
        'Content-Type, Authorization, X-Api-Key, anthropic-version'
    )
    return response

@app.route('/api/<path:p>', methods=['OPTIONS'])
def options_handler(p):
    return '', 204

# ── Ping (keepalive) ──────────────────────────────────────────────────────────
@app.route('/api/ping', methods=['POST'])
def ping():
    return '', 204

# ── Proxy Gemini ──────────────────────────────────────────────────────────────
# La chiave arriva nell'header X-Api-Key (o, per compatibilità, in ?key=) e va a Google
# nell'header x-goog-api-key: funziona sia con le chiavi AIza... sia con le nuove AQ....
# e non finisce negli indirizzi (quindi neanche nei log del server).
def _gemini_key():
    return (request.headers.get('X-Api-Key', '') or request.args.get('key', '')).strip()

@app.route('/api/gemini/<path:model_path>', methods=['POST'])
def proxy_gemini(model_path):
    api_key = _gemini_key()
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{model_path}'
    try:
        resp = requests.post(url, json=request.get_json(), headers={'x-goog-api-key': api_key}, timeout=540)
        return Response(
            resp.content,
            status=resp.status_code,
            content_type=resp.headers.get('Content-Type', 'application/json')
        )
    except requests.exceptions.ConnectionError:
        return jsonify({'error': {'message': 'Nessuna connessione internet o host irraggiungibile.'}}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': {'message': 'Timeout: il server Gemini non ha risposto in tempo.'}}), 504
    except Exception as e:
        return jsonify({'error': {'message': str(e)}}), 500

@app.route('/api/gemini-models', methods=['GET'])
def proxy_gemini_models():
    api_key = _gemini_key()
    url = 'https://generativelanguage.googleapis.com/v1beta/models'
    try:
        resp = requests.get(url, params={'pageSize': 1000}, headers={'x-goog-api-key': api_key}, timeout=30)
        return Response(
            resp.content,
            status=resp.status_code,
            content_type=resp.headers.get('Content-Type', 'application/json')
        )
    except requests.exceptions.ConnectionError:
        return jsonify({'error': 'Nessuna connessione internet.'}), 503
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── Proxy Anthropic ───────────────────────────────────────────────────────────
@app.route('/api/anthropic/messages', methods=['POST'])
def proxy_anthropic():
    api_key = request.headers.get('X-Api-Key', '') or request.headers.get('x-api-key', '')
    headers = {
        'Content-Type': 'application/json',
        'x-api-key': api_key,
        'anthropic-version': '2023-06-01',
    }
    try:
        resp = requests.post(
            'https://api.anthropic.com/v1/messages',
            json=request.get_json(),
            headers=headers,
            timeout=540
        )
        return Response(
            resp.content,
            status=resp.status_code,
            content_type=resp.headers.get('Content-Type', 'application/json')
        )
    except requests.exceptions.ConnectionError:
        return jsonify({'error': {'message': 'Nessuna connessione internet o host irraggiungibile.'}}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': {'message': 'Timeout: il server Anthropic non ha risposto in tempo.'}}), 504
    except Exception as e:
        return jsonify({'error': {'message': str(e)}}), 500

# ── Proxy OpenAI ──────────────────────────────────────────────────────────────
@app.route('/api/openai/chat/completions', methods=['POST'])
def proxy_openai():
    auth = request.headers.get('Authorization', '')
    headers = {'Content-Type': 'application/json', 'Authorization': auth}
    try:
        resp = requests.post(
            'https://api.openai.com/v1/chat/completions',
            json=request.get_json(), headers=headers, timeout=120
        )
        return Response(resp.content, status=resp.status_code,
                        content_type=resp.headers.get('Content-Type', 'application/json'))
    except requests.exceptions.ConnectionError:
        return jsonify({'error': {'message': 'Nessuna connessione internet.'}}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': {'message': 'Timeout OpenAI.'}}), 504
    except Exception as e:
        return jsonify({'error': {'message': str(e)}}), 500

# ── Proxy DeepSeek ────────────────────────────────────────────────────────────
@app.route('/api/deepseek/chat/completions', methods=['POST'])
def proxy_deepseek():
    auth = request.headers.get('Authorization', '').strip()
    if not auth:
        key = request.headers.get('X-Api-Key', '').strip()
        if key:
            auth = f'Bearer {key}'
    if not auth:
        return jsonify({'error': {'message': 'API key DeepSeek mancante.'}}), 401

    headers = {'Content-Type': 'application/json', 'Authorization': auth}
    try:
        resp = requests.post(
            'https://api.deepseek.com/v1/chat/completions',
            json=request.get_json(), headers=headers, timeout=180
        )
        return Response(resp.content, status=resp.status_code,
                        content_type=resp.headers.get('Content-Type', 'application/json'))
    except requests.exceptions.ConnectionError:
        return jsonify({'error': {'message': 'Nessuna connessione internet o host irraggiungibile.'}}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': {'message': 'Timeout: DeepSeek non ha risposto in tempo.'}}), 504
    except Exception as e:
        return jsonify({'error': {'message': str(e)}}), 500

# ── Trascrizione Audio (Gemini) ───────────────────────────────────────────────
@app.route('/api/transcribe', methods=['POST'])
def transcribe_audio():
    if 'audio' not in request.files:
        return jsonify({'error': {'message': 'Nessun file audio caricato.'}}), 400

    file = request.files['audio']
    api_key = request.form.get('key', '')
    if not api_key:
        return jsonify({'error': {'message': 'API key mancante.'}}), 401

    # Modello scelto dal sito (alias "latest" o versione precisa); solo caratteri ammessi nei nomi dei modelli
    model = request.form.get('model', '') or 'gemini-flash-lite-latest'
    if not re.fullmatch(r'[a-z0-9.\-]{3,60}', model):
        return jsonify({'error': {'message': 'Nome del modello non valido.'}}), 400

    audio_data = file.read()

    # La richiesta a Gemini può essere al massimo 20 MB e il Base64 aumenta il file di un terzo:
    # oltre 14 MB il sito usa il caricamento tramite File API.
    if len(audio_data) > 14 * 1024 * 1024:
        return jsonify({'error': {'message': "File audio troppo grande per l'invio diretto (max 14 MB)."}}), 413

    audio_b64 = base64.b64encode(audio_data).decode('utf-8')
    mime_type = file.content_type or ''
    # Se il MIME type è vuoto o generico, deduciamolo dall'estensione
    if not mime_type or mime_type == 'application/octet-stream':
        filename = (file.filename or '').lower()
        if filename.endswith('.m4a'):
            mime_type = 'audio/x-m4a'
        elif filename.endswith('.mp3'):
            mime_type = 'audio/mpeg'
        elif filename.endswith('.wav'):
            mime_type = 'audio/wav'
        elif filename.endswith('.webm'):
            mime_type = 'audio/webm'
        else:
            mime_type = 'audio/mp4'

    body = {
        "contents": [{
            "role": "user",
            "parts": [
                {"text": "Trascrivi fedelmente questo audio. Restituisci SOLO il testo trascritto, niente commenti."},
                {"inlineData": {"mimeType": mime_type, "data": audio_b64}}
            ]
        }],
        "generationConfig": {"temperature": _gem_temp(model), "maxOutputTokens": 65536}
    }

    try:
        resp = requests.post(
            f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
            json=body, headers={'x-goog-api-key': api_key}, timeout=540
        )
        if not resp.ok:
            return Response(resp.content, status=resp.status_code, content_type='application/json')
        
        data = resp.json()
        parts = (data.get('candidates') or [{}])[0].get('content', {}).get('parts', [])
        text = ''.join(p.get('text', '') for p in parts if not p.get('thought'))
        return jsonify({'text': text.strip(), 'candidates': [{'finishReason': (data.get('candidates') or [{}])[0].get('finishReason', '')}],
                        'usageMetadata': data.get('usageMetadata', {}),
                        'modelVersion': data.get('modelVersion', '')})
    except requests.exceptions.Timeout:
        return jsonify({'error': {'message': 'Timeout: il server Gemini non ha risposto in tempo.'}}), 504
    except Exception as e:
        return jsonify({'error': {'message': str(e)}}), 500

# ── Audio: caricamento a pezzi e trascrizione in attesa sul server ────────────
# 1) il sito manda il file a pezzi piccoli (se il Wi-Fi cade si riparte dall'ultimo pezzo arrivato);
# 2) il server lo passa a Google in un lavoro in sottofondo e cancella la copia temporanea;
# 3) anche la trascrizione è un lavoro in sottofondo: il sito chiede ogni pochi secondi se è pronta,
#    quindi una connessione che cade o un tablet in pausa non fanno perdere il risultato.
# La chiave API non viene mai scritta su disco: resta in memoria solo finché il lavoro è in corso.
# Tutto vive nella memoria di un processo: gunicorn.conf.py imposta un solo worker.
GOOGLE_API = 'https://generativelanguage.googleapis.com'
AUDIO_DIR = os.path.join(tempfile.gettempdir(), 'lectureai_audio_' + uuid.uuid4().hex)
AUDIO_PIECE_MAX = 4 * 1024 * 1024
AUDIO_FILE_MAX = 500 * 1024 * 1024
AUDIO_DISK_MAX = 1500 * 1024 * 1024
AUDIO_UPLOAD_TTL = 2 * 3600     # caricamenti abbandonati
JOB_TTL = 2 * 3600              # risultati tenuti per chi torna dopo una pausa
JOB_MAX_RUNNING = 8
TRANSCRIBE_PROMPT = ("Trascrivi fedelmente questo audio, dall'inizio alla fine, senza riassumere e senza saltare "
                     "nulla. Restituisci SOLO il testo trascritto, niente commenti.")

_audio_lock = threading.Lock()
_uploads = {}   # id → {owner, size, received, mime, name, path, t, lock, job}
_jobs = {}      # id → {owner, status, http, data, t}
_owner_salt = os.urandom(16)


def _owner(api_key):
    return hmac.new(_owner_salt, api_key.encode('utf-8'), hashlib.sha256).hexdigest()


def _err(msg, http, **extra):
    return jsonify({'error': dict({'message': msg}, **extra)}), http


def _gem_temp(model):
    # I modelli Gemini 3 e gli alias "latest" vanno usati a 1.0, come consiglia Google
    return 1.0 if re.match(r'gemini-(3|flash-latest|flash-lite-latest|pro-latest)', model) else 0.2


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _audio_cleanup():
    now = time.time()
    with _audio_lock:
        for uid, u in list(_uploads.items()):
            job = _jobs.get(u['job'])
            if now - u['t'] > AUDIO_UPLOAD_TTL and not (job and job['status'] == 'running'):
                _uploads.pop(uid, None)
                _rm(u['path'])
        for jid, j in list(_jobs.items()):
            if j['status'] != 'running' and now - j['t'] > JOB_TTL:
                _jobs.pop(jid, None)


def _start_job(api_key, work):
    """Avvia work() in sottofondo; work restituisce (stato HTTP, dati JSON)."""
    _audio_cleanup()
    with _audio_lock:
        if sum(1 for j in _jobs.values() if j['status'] == 'running') >= JOB_MAX_RUNNING:
            return None
        jid = uuid.uuid4().hex
        job = _jobs[jid] = {'owner': _owner(api_key), 'status': 'running', 'http': 0, 'data': None, 't': time.time()}

    def run():
        try:
            http, data = work()
        except requests.exceptions.Timeout:
            http, data = 504, {'error': {'message': 'Timeout: il server Gemini non ha risposto in tempo.'}}
        except requests.exceptions.RequestException:
            http, data = 503, {'error': {'message': 'Connessione con Gemini interrotta.'}}
        except Exception as e:
            http, data = 500, {'error': {'message': type(e).__name__ + ' durante il lavoro sul server.'}}
        job.update(http=http, data=data, t=time.time())
        job['status'] = 'done'

    threading.Thread(target=run, daemon=True).start()
    return jid


def _json_of(resp):
    try:
        d = resp.json()
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {'error': {'message': f'HTTP {resp.status_code} da Gemini'}}


_MIME_RE = r'(audio|video)/[a-zA-Z0-9.+\-]{1,40}'


def _file_name_ok(name):
    return bool(re.fullmatch(r'files/[a-zA-Z0-9\-]{1,64}', name))


@app.route('/api/audio/start', methods=['POST'])
def audio_start():
    api_key = _gemini_key()
    if not api_key:
        return _err('API key mancante.', 401)
    d = request.get_json(silent=True) or {}
    try:
        size = int(d.get('size') or 0)
    except (TypeError, ValueError):
        size = 0
    mime = str(d.get('mime') or '')
    if not re.fullmatch(_MIME_RE, mime):
        return _err('Formato audio non valido.', 400)
    if size <= 0 or size > AUDIO_FILE_MAX:
        return _err('File audio vuoto o troppo grande (massimo 500 MB).', 413)
    _audio_cleanup()
    uid = uuid.uuid4().hex
    path = os.path.join(AUDIO_DIR, uid)
    with _audio_lock:
        if sum(u.get('size_disk', u['size']) for u in _uploads.values()) + size > AUDIO_DISK_MAX:
            return _err('Troppi caricamenti in corso sul server: riprova tra qualche minuto.', 503)
        os.makedirs(AUDIO_DIR, mode=0o700, exist_ok=True)
        open(path, 'wb').close()
        _uploads[uid] = {'owner': _owner(api_key), 'size': size, 'received': 0, 'mime': mime,
                         'name': str(d.get('name') or 'audio')[:120], 'path': path,
                         't': time.time(), 'lock': threading.Lock(), 'job': ''}
    return jsonify({'id': uid, 'received': 0})


def _find_upload(uid, api_key):
    with _audio_lock:
        u = _uploads.get(uid)
    return u if u and api_key and hmac.compare_digest(u['owner'], _owner(api_key)) else None


@app.route('/api/audio/<uid>', methods=['GET', 'POST'])
def audio_piece(uid):
    """GET: quanti byte sono arrivati. POST: un pezzo, che deve iniziare esattamente da lì."""
    u = _find_upload(uid, _gemini_key())
    if not u:
        return _err('Caricamento non trovato.', 404, status='UPLOAD_GONE')
    if request.method == 'GET':
        return jsonify({'received': u['received'], 'size': u['size']})
    if not request.content_length or request.content_length > AUDIO_PIECE_MAX:
        return _err('Pezzo vuoto o troppo grande.', 413)
    try:
        offset = int(request.args.get('offset', ''))
    except ValueError:
        return _err('Posizione non valida.', 400)
    data = request.get_data(cache=False)
    with u['lock']:
        if u['job'] or offset != u['received'] or offset + len(data) > u['size'] or len(data) != request.content_length:
            return jsonify({'received': u['received'], 'size': u['size']}), 409
        with open(u['path'], 'r+b') as f:
            f.seek(offset)
            f.write(data)
        u['received'] += len(data)
        u['t'] = time.time()
        return jsonify({'received': u['received'], 'size': u['size']})


@app.route('/api/audio/<uid>/finish', methods=['POST'])
def audio_finish(uid):
    """Passa il file a Google in sottofondo; richiamarla di nuovo restituisce lo stesso lavoro."""
    api_key = _gemini_key()
    u = _find_upload(uid, api_key)
    if not u:
        return _err('Caricamento non trovato.', 404, status='UPLOAD_GONE')
    with u['lock']:
        if u['received'] != u['size']:
            return jsonify({'received': u['received'], 'size': u['size']}), 409
        old = _jobs.get(u['job'])
        # Un invio a Google non riuscito si può ripetere senza ricaricare il file
        if old and (old['status'] == 'running' or old['http'] == 200):
            return jsonify({'job': u['job']})
        if not os.path.exists(u['path']):
            with _audio_lock:
                _uploads.pop(uid, None)
            return _err('Caricamento non trovato.', 404, status='UPLOAD_GONE')

        def work():
            init = requests.post(GOOGLE_API + '/upload/v1beta/files', headers={
                'x-goog-api-key': api_key, 'X-Goog-Upload-Protocol': 'resumable',
                'X-Goog-Upload-Command': 'start', 'X-Goog-Upload-Header-Content-Length': str(u['size']),
                'X-Goog-Upload-Header-Content-Type': u['mime'],
            }, json={'file': {'display_name': u['name']}}, timeout=60)
            if not init.ok:
                return init.status_code, _json_of(init)
            url = init.headers.get('X-Goog-Upload-URL', '')
            if not url.startswith(GOOGLE_API + '/'):
                return 502, {'error': {'message': 'Indirizzo di caricamento non ricevuto da Gemini.'}}
            with open(u['path'], 'rb') as f:
                up = requests.post(url, headers={
                    'X-Goog-Upload-Command': 'upload, finalize', 'X-Goog-Upload-Offset': '0',
                    'Content-Length': str(u['size']),
                }, data=f, timeout=540)
            if not up.ok:
                return up.status_code, _json_of(up)
            info = _json_of(up).get('file') or {}
            if not _file_name_ok(str(info.get('name') or '')):
                return 502, {'error': {'message': 'Risposta di caricamento non valida da Gemini.'}}
            # Il file locale non serve più; la voce resta (senza spazio) per chi richiede di nuovo il risultato
            _rm(u['path'])
            u['t'] = time.time()
            u['size_disk'] = 0
            return 200, {'file': {'name': info['name'], 'mime': info.get('mimeType') or u['mime']}}

        jid = _start_job(api_key, work)
        if not jid:
            return _err('Server occupato: riprova tra poco.', 503)
        u['job'] = jid
        u['t'] = time.time()
    return jsonify({'job': jid})


@app.route('/api/audio/forget', methods=['POST'])
def audio_forget():
    """Cancella da Google un file audio che non serve più."""
    api_key = _gemini_key()
    name = str((request.get_json(silent=True) or {}).get('name') or '')
    if not api_key or not _file_name_ok(name):
        return _err('Richiesta non valida.', 400)
    try:
        r = requests.delete(f'{GOOGLE_API}/v1beta/{name}', headers={'x-goog-api-key': api_key}, timeout=30)
    except requests.exceptions.RequestException:
        return _err('Connessione con Gemini interrotta.', 503)
    # 403/404: il file non esiste già più
    if r.ok or r.status_code in (403, 404):
        return jsonify({'ok': True})
    return _err('Non cancellato.', 502)


@app.route('/api/transcribe/start', methods=['POST'])
def transcribe_start():
    api_key = _gemini_key()
    if not api_key:
        return _err('API key mancante.', 401)
    d = request.get_json(silent=True) or {}
    model, name, mime = str(d.get('model') or ''), str(d.get('name') or ''), str(d.get('mime') or '')
    if not re.fullmatch(r'[a-z0-9.\-]{3,60}', model) or not _file_name_ok(name) or not re.fullmatch(_MIME_RE, mime):
        return _err('Richiesta non valida.', 400)
    headers = {'x-goog-api-key': api_key}

    def work():
        # Google prepara il file dopo il caricamento: si aspetta che sia pronto
        for _ in range(100):
            f = requests.get(f'{GOOGLE_API}/v1beta/{name}', headers=headers, timeout=30)
            if f.status_code in (403, 404):
                return 410, {'error': {'message': 'Il file audio non è più disponibile.', 'status': 'FILE_GONE'}}
            if not f.ok:
                return f.status_code, _json_of(f)
            state = _json_of(f).get('state')
            if state == 'FAILED':
                return 422, {'error': {'message': 'Gemini non riesce a leggere questo file audio.', 'status': 'FILE_BAD'}}
            if state != 'PROCESSING':
                break
            time.sleep(3)
        else:
            return 504, {'error': {'message': 'Timeout: il server Gemini non ha preparato il file in tempo.'}}
        r = requests.post(f'{GOOGLE_API}/v1beta/models/{model}:generateContent', headers=headers, timeout=(30, 900), json={
            'contents': [{'role': 'user', 'parts': [
                {'text': TRANSCRIBE_PROMPT},
                {'fileData': {'mimeType': mime, 'fileUri': f'{GOOGLE_API}/v1beta/{name}'}}]}],
            'generationConfig': {'temperature': _gem_temp(model), 'maxOutputTokens': 65536},
        })
        return r.status_code, _json_of(r)

    jid = _start_job(api_key, work)
    return jsonify({'job': jid}) if jid else _err('Server occupato: riprova tra poco.', 503)


@app.route('/api/job/<jid>', methods=['GET'])
def job_status(jid):
    api_key = _gemini_key()
    with _audio_lock:
        j = _jobs.get(jid)
    if not j or not api_key or not hmac.compare_digest(j['owner'], _owner(api_key)):
        return _err('Lavoro non trovato.', 404, status='JOB_GONE')
    if j['status'] == 'running':
        return jsonify({'status': 'running'})
    return jsonify({'status': 'done', 'http': j['http'], 'data': j['data']})


# ── Frontend ──────────────────────────────────────────────────────────────────
@app.route('/')
def index():
    return render_template('index.html')

# ── System Tray (solo in locale) ──────────────────────────────────────────────
def _load_icon_image():
    try:
        from PIL import Image
        base = os.path.dirname(os.path.abspath(__file__))
        for name in ('icon.png', 'icon_32.png', 'icon_256.png', 'icon.ico'):
            path = os.path.join(base, 'static', name)
            if os.path.exists(path):
                img = Image.open(path).convert('RGBA')
                img = img.resize((64, 64), Image.LANCZOS)
                return img
    except Exception:
        pass
    try:
        from PIL import Image, ImageDraw
        img = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse([2, 2, 62, 62], fill=(196, 68, 10, 255))
        draw.rectangle([20, 16, 28, 48], fill=(255, 255, 255, 255))
        draw.rectangle([20, 40, 44, 48], fill=(255, 255, 255, 255))
        return img
    except Exception:
        return None

def _run_flask_local():
    app.run(debug=False, host='localhost', port=5000, use_reloader=False)

def _open_browser():
    webbrowser.open('http://localhost:5000')

def _setup_tray():
    """Blocca il thread principale (richiesto da pystray su Windows)."""
    if not HAS_TRAY:
        # Nessun tray disponibile: mantieni vivo il processo
        threading.Event().wait()
        return

    icon_image = _load_icon_image()
    if icon_image is None:
        try:
            from PIL import Image
            icon_image = Image.new('RGBA', (64, 64), (196, 68, 10, 255))
        except Exception:
            threading.Event().wait()
            return

    def on_open(icon, item):
        _open_browser()

    def on_quit(icon, item):
        icon.stop()
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem('Apri LectureAI', on_open, default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem('Esci', on_quit),
    )

    tray = pystray.Icon(
        name='LectureAI',
        icon=icon_image,
        title='LectureAI — in esecuzione',
        menu=menu,
    )
    tray.run()

# ── Avvio ─────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    if IS_CLOUD:
        # Modalità server (Render, Railway, Fly.io, Heroku)
        # Gunicorn di solito importa `app` direttamente, questo blocco
        # viene eseguito solo se qualcuno lancia `python app.py` in cloud.
        port = int(os.environ.get('PORT', 5000))
        app.run(host='0.0.0.0', port=port, debug=False)
    else:
        # Modalità desktop: Flask in thread + browser + tray
        threading.Thread(target=_run_flask_local, daemon=True).start()

        # Aspetta che Flask sia pronto (max 6 secondi)
        for _ in range(20):
            time.sleep(0.3)
            try:
                requests.get('http://localhost:5000/', timeout=1)
                break
            except Exception:
                pass

        # Apri il browser
        threading.Thread(target=_open_browser, daemon=True).start()

        # Tray sul thread principale (obbligatorio su Windows con pystray)
        _setup_tray()