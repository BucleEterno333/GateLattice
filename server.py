# server.py — v7.4 (modal-first, screenshot siempre, sin cooldown)
import os
import re
import time
import base64
import logging
import random
import threading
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

# Debug: screenshots a disco (opcional)
DEBUG_SCREENSHOTS_DIR = os.environ.get('DEBUG_SCREENSHOTS_DIR', './debug_screenshots')
ENABLE_DEBUG_SCREENSHOTS = os.environ.get('ENABLE_DEBUG_SCREENSHOTS', 'true').lower() == 'true'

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

checking_status = {
    'active': False, 'processed': 0, 'success': 0, 'error': 0,
    'current': '', 'results': [], 'thread': None
}

_check_lock = threading.Lock()
_session_lock = threading.Lock()

_active_session = {
    'checker': None, 'playwright': None, 'browser': None,
    'context': None, 'page': None,
    'account_email': None, 'account_password': None,
    'email_id': None, 'mailtm_password': None,
    'created_at': None, 'last_used_at': None,
}


def _url_is_auth(url):
    u = (url or "").lower()
    return any(x in u for x in ('/signin', '/login', '/auth', 'sessiontimeout'))


def _session_close_locked(reason="session_closed"):
    if _active_session['page']:
        email = _active_session['account_email']
        logger.info(f"🔒 Cerrando sesión de {email} (reason={reason})")
        try:
            if email:
                account_store.mark_ready(email, reason)
                logger.info(f"🔓 {email} → ready")
        except Exception as e:
            logger.warning(f"⚠️ No se pudo marcar ready: {e}")

    for key, closer in [
        ('page', lambda o: o.close()),
        ('context', lambda o: o.close()),
        ('browser', lambda o: o.close()),
        ('playwright', lambda o: o.stop()),
    ]:
        try:
            if _active_session[key]:
                closer(_active_session[key])
        except Exception:
            pass

    _active_session.update({
        'checker': None, 'playwright': None, 'browser': None,
        'context': None, 'page': None, 'account_email': None,
        'account_password': None, 'email_id': None, 'mailtm_password': None,
        'created_at': None, 'last_used_at': None,
    })


def _session_close(reason="session_closed"):
    with _session_lock:
        _session_close_locked(reason=reason)


def _session_alive():
    with _session_lock:
        if not _active_session['page']:
            return False
        try:
            url = _active_session['page'].url or ""
            if _url_is_auth(url):
                logger.warning(f"⚠️ Sesión expirada (URL={url[:90]})")
                _session_close_locked(reason="session_expired_signin")
                return False
            _ = _active_session['page'].url
            return True
        except Exception as e:
            logger.warning(f"⚠️ Sesión muerta: {e}")
            _session_close_locked(reason="browser_died")
            return False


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


# =====================================================================
# CHECKER — v7.4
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

    # ── DEBUG HELPERS ─────────────────────────────────────────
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
            ss = page.screenshot(full_page=True)
            with open(path, 'wb') as f:
                f.write(ss)
            logger.info(f"📸 guardado: {path}")
        except Exception as e:
            logger.debug(f"debug_shot failed: {e}")

    def _capture_result_state(self, page, card_last4, reason):
        """Captura screenshot como base64 para el front (SIEMPRE, incluso si falla)."""
        try:
            ss = page.screenshot(full_page=True)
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
        except Exception as e:
            logger.warning(f"⚠️ No se pudo capturar screenshot: {e}")

    def _ensure_screenshot(self, page, reason="no_result"):
        """Si no hay screenshot capturado aún, capturar ahora (para que el front lo muestre)."""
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

    # ── DETECCIÓN DE ESTADO REAL ─────────────────────────────
    def _page_is_logged_in(self, page):
        try:
            url = (page.url or "").lower()
            if _url_is_auth(url):
                return False
            signals = [
                'button:has-text("Actualizar métodos de pago")',
                '[data-cy="payment-title"]',
                'p:has-text("Tarjeta de crédito o débito")',
                'text=Reemplazar el método de pago',
                'a[href*="/account"] >> text=Mi cuenta',
                'nav >> text=Mi cuenta',
                'button:has-text("Agregar método de pago")',
                'button:has-text("Add payment method")',
                'input#roku-pay-card-form-number',
            ]
            for sel in signals:
                try:
                    if page.locator(sel).first.is_visible(timeout=300):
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
            auth_signals = [
                'input[type="password"]',
                'input[type="email"]',
                'button:has-text("Iniciar sesión")',
                'button:has-text("Sign In")',
                'input#email',
                'input#password',
            ]
            for sel in auth_signals:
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
                if self._page_is_auth(page):
                    return 'auth'
                if self._page_is_logged_in(page):
                    return 'logged_in'
            except Exception:
                pass
            time.sleep(0.2)
        return 'unknown'

    # ── FAST FILL HELPERS ─────────────────────────────────────
    def _verify_fill(self, locator, value):
        try:
            current = locator.input_value() or ""
            value_digits = re.sub(r'\D', '', value)
            if value_digits and len(value_digits) >= 4:
                return re.sub(r'\D', '', current) == value_digits
            return current == value
        except Exception:
            return False

    def _human_type(self, page, locator, value, field_name):
        try:
            locator.scroll_into_view_if_needed(timeout=2000)
            locator.click()
            locator.fill("")
            locator.fill(value)
            if self._verify_fill(locator, value):
                logger.info(f"   ✅ {field_name} = '{locator.input_value()}'")
                return True
            return False
        except Exception as e:
            logger.debug(f"fast_fill {field_name}: {e}")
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
        for sel in selector_candidates:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                loc.click()
                loc.fill("")
                loc.fill(value)
                if self._verify_fill(loc, value):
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
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                loc.click()
                loc.fill("")
                loc.fill(card_number)
                current = loc.input_value()
                if re.sub(r'\D', '', current) == expected_digits:
                    logger.info(f"      ✅ Número reemplazado = '{current}'")
                    return True
            except Exception:
                pass
        return False

    def _fill_card_number_smart(self, page, card_number):
        """v7.4: si ya hay 16 dígitos → replace. Si vacío → fill. Si falla → False."""
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
            'input[autocomplete="cc-number"]',
        ]:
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
        """v7.4: varios selectores — importa detectar el panel que YA está abierto."""
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
            '[role="dialog"] input[id*="card" i]',
            '[data-cy*="card-form" i]',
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
        replace_clicked = False
        try:
            link = page.locator('[data-cy="roku-pay-mop-card-replace-link"]').first
            if link.count() > 0 and link.is_visible():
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

        self._human_delay(0.4, 0.8)
        if self._modal_is_open(page):
            logger.info("   ✅ Panel abierto (tras Reemplazar)")
            return True
        return self._open_card_panel_normal(page)

    def _open_panel_any(self, page):
        if self._page_is_auth(page):
            self._debug_shot(page, "panel_start_in_auth")
            logger.warning("   ⚠️ Ya estamos en auth al intentar abrir panel")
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

        logger.warning(f"   ⚠️ Sesión expirada tras reload → re-login mismo contexto")
        try:
            ok = self.login_existing_account(
                page,
                account_info['email'],
                account_info['password'],
                account_info.get('email_id'),
                account_info.get('mailtm_password'),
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
            logger.error("   ❌ Re-login falló")
            return False
        except Exception as e:
            logger.error(f"   ❌ Excepción re-login: {e}")
            return False

    def _navigate_to_payment_page(self, page, account_info=None):
        if self._page_is_auth(page):
            self._debug_shot(page, "nav_in_auth")
            logger.warning(f"   ⚠️ En signin → intentando re-login in-place")
            if account_info and account_info.get('password'):
                try:
                    ok = self.login_existing_account(
                        page,
                        account_info['email'],
                        account_info['password'],
                        account_info.get('email_id'),
                        account_info.get('mailtm_password'),
                    )
                    if ok:
                        logger.info("   ✅ Re-login OK")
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
            logger.error(f"   ❌ Sin relogin posible: {page.url[:90]}")
            return False

        if 'payment/account' in page.url.lower():
            st = self._wait_for_login_state(page, timeout_s=3)
            if st == 'logged_in':
                return True
            if st == 'auth':
                return False
            logger.info("   ℹ️ payment URL pero sin señales → re-goto")
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(0.5, 1.0)
                st = self._wait_for_login_state(page, timeout_s=4)
                return st == 'logged_in'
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
            return st == 'logged_in'

        if not clicked_payment:
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                self._human_delay(0.3, 0.6)
            except PlaywrightTimeout:
                pass

        st = self._wait_for_login_state(page, timeout_s=3)
        return st == 'logged_in'

    # ── v7.4: GARANTIZAR MODAL ABIERTO ───────────────────────
    def _ensure_modal_ready(self, page, account_info=None):
        """
        v7.4: lógica nueva:
        1. Si modal YA abierto → NO hacer nada, retornar True
        2. Sino → intentar abrir (normal / replace)
        3. Si falla → reload + check auth + relogin + reintentar
        4. Si sigue fallando → False
        """
        # 🔑 PASO 1: si modal YA está abierto, no tocar nada
        if self._modal_is_open(page):
            logger.info("   ✅ Modal YA abierto → reutilizando")
            return True

        # 🔑 PASO 2: navegar a payment si es necesario
        if not self._navigate_to_payment_page(page, account_info=account_info):
            logger.error("   ❌ No llegamos a payment")
            return False

        # Re-verificar por si navegar abrió modal (raro, pero por si)
        if self._modal_is_open(page):
            logger.info("   ✅ Modal abierto tras navegar")
            return True

        # 🔑 PASO 3: intentar abrir panel
        self._debug_shot(page, "panel_before_open")
        if self._open_panel_any(page):
            self._debug_shot(page, "panel_opened_first_try")
            return True

        # 🔑 PASO 4: reload + relogin + retry
        logger.warning("   ⚠️ Panel no se abre → reload + retry")
        try:
            page.reload(wait_until='domcontentloaded', timeout=15000)
            self._human_delay(0.8, 1.5)
        except Exception as e:
            logger.warning(f"   ⚠️ Reload falló: {e}")
        self._debug_shot(page, "panel_after_reload")

        # Si tras reload caemos en signin → relogin
        if self._page_is_auth(page):
            logger.warning("   ⚠️ Tras reload en signin → relogin")
            if account_info and not self._ensure_login_after_reload(page, account_info):
                logger.error("   ❌ Relogin falló")
                return False
            # Volver a payment
            if 'payment/account' not in page.url.lower():
                try:
                    page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=20000)
                    self._human_delay(0.5, 1.0)
                except Exception:
                    pass
            if self._modal_is_open(page):
                logger.info("   ✅ Modal abierto tras relogin")
                return True

        # Retry apertura
        if self._open_panel_any(page):
            self._debug_shot(page, "panel_opened_after_reload")
            return True

        logger.error("   ❌ Panel no se abre tras reload+retry")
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
        for btn_sel in ['button[data-cy*="submit" i]',
                        'button[data-cy*="save" i]',
                        'button[type="submit"]']:
            try:
                btn = page.locator(btn_sel).first
                if btn.count() > 0 and btn.is_visible():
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

    # ==================================================================
    # LOGIN
    # ==================================================================
    def _detect_otp_prompt(self, page):
        for kw in [
            'verification code', 'código de verificación', 'codigo de verificacion',
            'enter the code', 'ingresa el código', 'código enviado',
            'verifica tu identidad', 'verify it\'s you',
        ]:
            try:
                loc = page.get_by_text(re.compile(kw, re.IGNORECASE))
                if loc.count() > 0 and loc.first.is_visible(timeout=100):
                    return True
            except Exception:
                pass
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[inputmode="numeric"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:
                pass
        return False

    def _detect_otp_error(self, page):
        for pat in [
            r'c[oó]digo que ingresaste es incorrecto',
            r'c[oó]digo es incorrecto',
            r'c[oó]digo incorrecto',
            r'comprueba el c[oó]digo',
            r'c[oó]digo inv[áa]lido',
            r'invalid code',
            r'incorrect code',
        ]:
            if self._visible_text(page, pat):
                return True
        return False

    def _fill_otp(self, page, otp):
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[inputmode="numeric"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    loc.fill(otp)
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
        for txt in ['Reenviar código', 'Reenviar el código', 'Resend code', 'Resend', 'Reenviar']:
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
        start = time.time()
        otp_attempted = False
        otp_completed_at = None
        ignored_ids = set(initial_ignore_ids or [])
        otp_retry_count = 0
        MAX_OTP_RETRIES = 2

        while time.time() - start < timeout:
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
                    return False
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP")
                    return False
                otp_completed_at = time.time()
                continue

            if otp_completed_at and self._detect_otp_error(page):
                if otp_retry_count >= MAX_OTP_RETRIES:
                    logger.error("   ❌ Máximo OTP retries")
                    return False
                new_ignored = email_client.mark_all_seen()
                ignored_ids.update(new_ignored)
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
                return False

            time.sleep(0.5)

        logger.error(f"   ❌ Timeout login. URL: {page.url}")
        return False

    def _check_keep_logged_in(self, page):
        for txt in [
            r'mantener la sesi[oó]n iniciada',
            r'keep me signed in',
            r'keep me logged in',
            r'recordarme',
        ]:
            try:
                label = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if label.count() == 0 or not label.is_visible():
                    continue
                try:
                    inp = label.locator('xpath=ancestor-or-self::label').locator('input[type="checkbox"]').first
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

    def login_existing_account(self, page, email, password, email_id, mailtm_password=None):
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

        logger.info("   ⏳ Esperando estado real de la página...")
        state = self._wait_for_login_state(page, timeout_s=6)
        self._debug_shot(page, f"login_initial_{state}")
        logger.info(f"   📊 Estado inicial: {state}")

        if state == 'logged_in':
            logger.info(f"   ✅ Ya había sesión (señal DOM) → {page.url}")
            mark_done.wait(timeout=5)
            return True

        self._human_delay(0.2, 0.4)

        if not self._try_fill(
            page,
            ['input[type="email"]', 'input#email', 'input[name="email"]', 'input[name="username"]'],
            email, "EMAIL",
        ):
            self._debug_shot(page, "login_email_fill_failed")
            return False
        self._human_delay(0.15, 0.3)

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
                        self._human_delay(0.5, 1.0)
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
            self._debug_shot(page, "login_password_not_visible")
            logger.error("   ❌ No apareció password")
            return False

        if not self._try_fill(
            page,
            ['input[type="password"]', 'input#password', 'input[name="password"]'],
            password, "PASSWORD",
        ):
            return False
        self._human_delay(0.15, 0.3)

        self._check_keep_logged_in(page)

        logger.info("📧 Recuperando lista de emails leídos...")
        mark_done.wait(timeout=15)
        initial_ignored = mark_result['ids']
        logger.info(f"📧 {len(initial_ignored)} mensajes ignorados")

        submitted = False
        for txt in ['Sign In', 'Iniciar sesión', 'Iniciar Sesión', 'Log In', 'Login',
                    'Continuar', 'Submit']:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    submitted = True
                    break
            except Exception:
                continue

        if not submitted:
            try:
                page.keyboard.press("Enter")
                submitted = True
            except Exception:
                pass

        if not submitted:
            self._debug_shot(page, "login_submit_failed")
            return False

        return self._wait_login_outcome(
            page, email_client,
            timeout=OTP_WAIT + 30,
            initial_ignore_ids=initial_ignored,
        )

    # ==================================================================
    # PAYMENT FLOW v7.4
    # ==================================================================
    def _process_payment(self, page, cards, account_info=None):
        PP = self.PAYMENT_PAUSE
        logger.info(f"💰 Iniciando pago ({len(cards)} tarjeta(s))...")

        # 🔑 Resetear screenshot previo
        self._last_result_screenshot = None

        # 🔑 v7.4: GARANTIZAR modal abierto (reutiliza si ya lo está)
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
                    # v7.4: si modal se cerró entre iteraciones → re-garantizar
                    if not self._modal_is_open(page):
                        logger.info("   📂 Modal cerrado → reabriendo...")
                        if not self._ensure_modal_ready(page, account_info=account_info):
                            final_reason = 'panel_reopen_failed'
                            break
                        self._human_delay(PP * 0.5, PP)

                    # Rellenar tarjeta (replace si ya hay 16 dígitos)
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
                        # modal se queda abierto si sigue visible (decline inline)
                        if not self._modal_is_open(page):
                            logger.info("   ℹ️ Modal se cerró tras DEAD")
                        break

                    elif status == 'ERROR_TEMP':
                        logger.info("   ⚠️ ERROR_TEMP → cerrar modal, reload")
                        self._close_modal_x(page)

                        try:
                            page.reload(wait_until='domcontentloaded', timeout=20000)
                        except Exception as e:
                            logger.warning(f"   ⚠️ Reload falló: {e}")
                        self._human_delay(0.6, 1.2)

                        if account_info and self._page_is_auth(page):
                            if not self._ensure_login_after_reload(page, account_info):
                                logger.error("   ❌ No se pudo recuperar sesión")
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
                    remaining = len(cards) - (idx + 1)
                    logger.warning(f"🚪 {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP → cerrar sesión")
                    if remaining > 0:
                        logger.warning(f"   ⏭️ {remaining} tarjeta(s) pendientes")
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

        # 🔑 v7.4: SIEMPRE garantizar screenshot para el front
        if not self._last_result_screenshot:
            self._ensure_screenshot(page, close_reason or "batch_done_no_screenshot")
        return results, close_reason


# =====================================================================
# CREAR SESIÓN
# =====================================================================
def _create_new_session():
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

            context = browser.new_context(
                user_agent=ua, viewport=vp, locale='es-MX',
                timezone_id='America/Mexico_City',
                extra_http_headers={
                    'Accept-Language': 'es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7',
                    'DNT': '1',
                },
                ignore_https_errors=True,
            )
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

            with _session_lock:
                _active_session.update({
                    'checker': checker,
                    'playwright': playwright,
                    'browser': browser,
                    'context': context,
                    'page': page,
                    'account_email': email,
                    'account_password': account['password'],
                    'email_id': email_id,
                    'mailtm_password': mailtm_password,
                    'created_at': datetime.now(),
                    'last_used_at': datetime.now(),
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


# ================================================================
# ENDPOINTS
# ================================================================
@app.route('/')
def index():
    return jsonify({
        "status": "online", "version": "7.4", "mode": "checker-only",
        "headless": HEADLESS,
        "session_active": _active_session['page'] is not None,
        "session_account": _active_session['account_email'],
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
        'status': 'online', 'version': '7.4', 'headless': HEADLESS,
        'session_active': _active_session['page'] is not None,
        'session_account': _active_session['account_email'],
        'account_stats': account_store.stats(),
        'timestamp': datetime.now().isoformat(),
    })


@app.route('/api/session-status', methods=['GET'])
def session_status_endpoint():
    alive = _session_alive()
    return jsonify({
        'active': alive,
        'account': _active_session['account_email'] if alive else None,
        'created_at': _active_session['created_at'].isoformat() if _active_session['created_at'] else None,
        'last_used_at': _active_session['last_used_at'].isoformat() if _active_session['last_used_at'] else None,
    })


@app.route('/api/end-session', methods=['POST'])
def end_session_endpoint():
    _session_close(reason="manual_end_session")
    return jsonify({
        'success': True, 'session_active': False,
        'message': 'Sesión cerrada',
        'stats': account_store.stats(),
    })


@app.route('/api/status', methods=['GET'])
def get_status():
    return jsonify({
        'active': checking_status['active'],
        'processed': checking_status['processed'],
        'success': checking_status['success'],
        'error': checking_status['error'],
        'current': checking_status['current'],
        'total': len(checking_status['results']),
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
    n = account_store.reset_in_use()
    return jsonify({'success': True, 'reset': n})


@app.route('/api/accounts/recover-stale', methods=['POST'])
def recover_stale_endpoint():
    data = request.json or {}
    minutes = int(data.get('minutes', 0))
    n = account_store.recover_stale_in_use(minutes=minutes)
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
            'next_ready': account_store.get_next_ready(exclude_emails=[]),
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
        if _session_alive():
            return jsonify({
                'success': True, 'status': 'ALREADY_ACTIVE',
                'session_account': _active_session['account_email'],
            })
        email, page = _create_new_session()
        if not page:
            return jsonify({
                'success': False, 'status': 'NO_ACCOUNTS',
                'stats': account_store.stats(),
            }), 503
        return jsonify({
            'success': True, 'status': 'SESSION_READY',
            'email': email, 'url': page.url,
        })
    finally:
        _check_lock.release()


# ================================================================
# ENDPOINT PRINCIPAL
# ================================================================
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
        _session_close(reason="batch_end")
        return jsonify({
            'success': True, 'status': 'SESSION_CLOSED',
            'session_active': False, 'card_results': [],
        })

    if not _check_lock.acquire(blocking=False):
        resp = jsonify({
            'success': False, 'status': 'BUSY',
            'message': 'Ya hay verificación en progreso.',
        })
        resp.headers['Retry-After'] = '10'
        return resp, 429

    try:
        if not _session_alive():
            if _active_session['page'] or _active_session['account_email']:
                _session_close(reason="browser_died_preflight")

            logger.info("🆕 Creando nueva sesión")
            account_email, page = _create_new_session()
            if not page:
                stats = account_store.stats()
                resp = jsonify({
                    'success': False, 'status': 'NO_ACCOUNTS',
                    'message': 'No hay cuentas ready.',
                    'stats': stats,
                })
                resp.headers['Retry-After'] = '60'
                return resp, 503
        else:
            logger.info(f"♻️ Reusando sesión ({_active_session['account_email']})")
            account_email = _active_session['account_email']
            page = _active_session['page']

        with _session_lock:
            checker = _active_session['checker']
            _active_session['last_used_at'] = datetime.now()
            account_info = {
                'email': _active_session['account_email'],
                'password': _active_session.get('account_password'),
                'email_id': _active_session.get('email_id'),
                'mailtm_password': _active_session.get('mailtm_password'),
            }

        logger.info(f"🌐 [check-card] {len(cards_to_process)} tarjeta(s)")

        try:
            card_results, close_reason = checker._process_payment(
                page, cards_to_process, account_info=account_info
            )
        except Exception as e:
            logger.error(f"❌ Error en payment: {e}")
            # capturar screenshot final antes de cerrar
            try:
                checker._ensure_screenshot(page, f"exception_{str(e)[:30]}")
            except Exception:
                pass
            _session_close(reason=f"process_payment_exception: {str(e)[:60]}")
            return jsonify({
                'success': False, 'status': 'ERROR',
                'reason': f'exception: {str(e)[:100]}',
                'response': {
                    'screenshot': checker._last_result_screenshot,
                    'screenshot_reason': checker._last_result_reason,
                    'screenshot_card': checker._last_result_card,
                },
            }), 500

        # 🔑 v7.4: garantizar screenshot ANTES de decidir si cerrar sesión
        try:
            checker._ensure_screenshot(page, close_reason or "batch_end")
        except Exception:
            pass

        # Decidir si cerrar sesión
        if close_reason:
            _session_close(reason=close_reason)
        else:
            ended_in_auth = False
            try:
                ended_in_auth = checker._page_is_auth(page)
            except Exception:
                ended_in_auth = True
            if ended_in_auth:
                logger.warning("🚪 check-card terminó en signin/página muerta → cerrando sesión")
                _session_close(reason="ended_in_signin")
                close_reason = "ended_in_signin"
            else:
                with _session_lock:
                    _active_session['last_used_at'] = datetime.now()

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

        unprocessed_count = len(cards_to_process) - len(card_results)
        response_data = {
            'success': resp_status in ('LIVE', 'DEAD'),
            'status': resp_status,
            'reason': resp_reason,
            'message': f'{len(card_results)}/{len(cards_to_process)} procesada(s) en {account_email}',
            'email': account_email,
            'card_results': card_results,
            'session_active': _session_alive(),
            'session_closed': close_reason is not None,
            'session_close_reason': close_reason,
            'processed_count': len(card_results),
            'total_count': len(cards_to_process),
            'unprocessed_count': unprocessed_count,
            'response': {
                # 🔑 v7.4: screenshot SIEMPRE presente (aunque sea de error)
                'screenshot': checker._last_result_screenshot,
                'screenshot_reason': checker._last_result_reason,
                'screenshot_card': checker._last_result_card,
            },
        }
        return jsonify(response_data)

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
    logger.info("🔍 v7.4 — MODAL-FIRST + SCREENSHOT SIEMPRE + SIN COOLDOWN")
    logger.info(f"   HEADLESS: {HEADLESS}")
    logger.info(f"   DEBUG_SCREENSHOTS: {ENABLE_DEBUG_SCREENSHOTS} → {DEBUG_SCREENSHOTS_DIR}")
    logger.info("=" * 70)

    try:
        recovered = account_store.recover_stale_in_use(minutes=0)
        if recovered:
            logger.warning(f"🔄 Liberadas {recovered} cuentas in_use")
    except Exception:
        pass

    _force_all_ready_on_boot()

    logger.info(f"📊 Stats: {account_store.stats()}")
    logger.info(f"🚀 v7.4 puerto {port}")
    app.run(host='0.0.0.0', port=port, threaded=True)