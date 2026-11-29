# mailtm_email.py
import re
import time
import html
import logging
import random
import string
import requests

logger = logging.getLogger(__name__)


class MailTMEmail:
    """
    Cliente Mail.tm con soporte para:
      - Marcar emails como leídos (para ignorar OTPs viejos)
      - wait_for_otp(ignore_ids=...) para excluir mensajes ya vistos
    """

    BASE = "https://api.mail.tm"

    def __init__(self, api_key=None, email_id=None, email_addr=None, password=None):
        self.email_id = email_id
        self.email_addr = email_addr
        self.password = password
        self.token = None
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "RokuProd/6.2-mailtm",
        })

    # ----------------------------------------------------------
    # Internos
    # ----------------------------------------------------------
    @staticmethod
    def _rand_password(n=14):
        alphabet = string.ascii_letters + string.digits
        return "".join(random.choices(alphabet, k=n))

    def _get_domains(self):
        try:
            r = self.session.get(f"{self.BASE}/domains", timeout=20)
            r.raise_for_status()
            data = r.json()
            members = data.get("hydra:member") if isinstance(data, dict) else data
            if not members:
                return []
            return [d["domain"] for d in members if d.get("isActive", True)]
        except Exception as e:
            logger.warning(f"Mail.tm domains error: {e}")
            return []

    def _login(self, address, password):
        try:
            r = self.session.post(
                f"{self.BASE}/token",
                json={"address": address, "password": password},
                timeout=20,
            )
            if not r.ok:
                logger.warning(f"Mail.tm login HTTP {r.status_code}: {r.text[:200]}")
                return None
            token = r.json().get("token")
            if token:
                self.token = token
                self.session.headers["Authorization"] = f"Bearer {token}"
            return token
        except Exception as e:
            logger.warning(f"Mail.tm login excepción: {e}")
            return None

    def _ensure_logged(self):
        if self.token:
            return True
        if not self.email_addr or not self.password:
            return False
        return bool(self._login(self.email_addr, self.password))

    # ----------------------------------------------------------
    # Creación de correo
    # ----------------------------------------------------------
    def create(self, time_option=None, custom_username=None):
        domains = self._get_domains()
        if not domains:
            logger.error("Mail.tm: no se pudo obtener dominio")
            return None, None

        for attempt in range(1, 5):
            domain = random.choice(domains)
            if custom_username:
                username = custom_username
            else:
                username = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
            address = f"{username}@{domain}"
            password = self._rand_password()

            try:
                r = self.session.post(
                    f"{self.BASE}/accounts",
                    json={"address": address, "password": password},
                    timeout=25,
                )
            except Exception as e:
                logger.warning(f"Mail.tm create excepción (intento {attempt}): {e}")
                continue

            if r.status_code == 422:
                logger.info("Mail.tm 422 (address ocupada), reintentando...")
                continue
            if not r.ok:
                logger.warning(f"Mail.tm create HTTP {r.status_code}: {r.text[:200]}")
                continue

            data = r.json()
            email_id = data.get("id") or address
            email_addr = data.get("address") or address

            self.email_id = email_id
            self.email_addr = email_addr
            self.password = password

            if not self._login(email_addr, password):
                logger.error("Mail.tm: cuenta creada pero login falló")
                continue

            logger.info(f"📧 Mail.tm: {email_addr} (id={email_id})")
            return email_addr, email_id

        logger.error("Mail.tm: no se pudo crear cuenta tras reintentos")
        return None, None

    # ----------------------------------------------------------
    # Lectura de mensajes
    # ----------------------------------------------------------
    def get_messages(self, limit=20, offset=0):
        if not self._ensure_logged():
            return []
        try:
            r = self.session.get(
                f"{self.BASE}/messages",
                params={"page": 1},
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            members = data.get("hydra:member") if isinstance(data, dict) else data
            return members or []
        except Exception as e:
            logger.debug(f"Mail.tm get_messages: {e}")
            return []

    def _get_message_detail(self, msg_id):
        try:
            r = self.session.get(f"{self.BASE}/messages/{msg_id}", timeout=20)
            if r.ok:
                return r.json()
        except Exception as e:
            logger.debug(f"Mail.tm detail {msg_id}: {e}")
        return {}

    # ----------------------------------------------------------
    # 🔥 NUEVO: marcar como leídos para ignorar OTPs viejos
    # ----------------------------------------------------------
    def mark_all_seen(self) -> set:
        """
        Marca TODOS los mensajes actuales como leídos y retorna sus IDs.
        Útil para:
          - Antes del login: excluir emails viejos
          - Tras un OTP fallido: excluir el que ya intentamos

        Returns:
            set de IDs de los mensajes marcados
        """
        seen_ids = set()
        if not self._ensure_logged():
            return seen_ids

        try:
            r = self.session.get(
                f"{self.BASE}/messages",
                params={"page": 1},
                timeout=20,
            )
            if not r.ok:
                return seen_ids
            data = r.json()
            members = data.get("hydra:member") if isinstance(data, dict) else data
            for msg in members or []:
                mid = msg.get("id")
                if not mid:
                    continue
                seen_ids.add(mid)
                try:
                    self.session.patch(
                        f"{self.BASE}/messages/{mid}",
                        json={"seen": True},
                        timeout=10,
                    )
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"mark_all_seen: {e}")

        logger.info(f"📧 mark_all_seen: {len(seen_ids)} mensajes marcados como leídos")
        return seen_ids

    # ----------------------------------------------------------
    # Parsing de OTP
    # ----------------------------------------------------------
    @staticmethod
    def _strip_html(text):
        if not text:
            return ""
        text = re.sub(r'<style[^>]*>.*?</style>', ' ', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<script[^>]*>.*?</script>', ' ', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<[^>]+>', ' ', text)
        text = html.unescape(text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    @staticmethod
    def _is_bad_code(code):
        if not code or len(code) < 4:
            return True
        if len(set(code)) == 1:
            return True
        return False

    @classmethod
    def extract_otp(cls, text):
        if not text:
            return None
        clean = cls._strip_html(text)
        patterns = [
            r'(?:c[oó]digo|code|verificaci[oó]n|verification|otp|pin|clave)\D{0,60}(\d{6})',
            r'(\d{6})\D{0,60}(?:es tu c[oó]digo|is your code|fue tu c[oó]digo|to sign in|para iniciar)',
        ]
        for p in patterns:
            for m in re.finditer(p, clean, re.IGNORECASE):
                code = m.group(1)
                if not cls._is_bad_code(code):
                    return code
        for m in re.finditer(r'(?<![#\w])(\d{6})(?!\w)', clean):
            code = m.group(1)
            if not cls._is_bad_code(code):
                return code
        return None

    # ----------------------------------------------------------
    # 🔥 MODIFICADO: wait_for_otp con ignore_ids
    # ----------------------------------------------------------
    def wait_for_otp(self, timeout=120, poll_interval=4, ignore_ids=None):
        """
        Espera un OTP nuevo.

        Args:
            timeout: segundos máximos
            poll_interval: segundos entre polls
            ignore_ids: set de IDs a ignorar (emails ya vistos/usados)
        """
        ignore_ids = ignore_ids or set()
        start = time.time()
        processed_ids = set(ignore_ids)  # 🔥 arrancamos con los ya vistos
        seen_info = []

        logger.info(
            f"📬 Esperando OTP en Mail.tm (timeout {timeout}s, "
            f"ignorando {len(ignore_ids)} msgs previos)..."
        )

        while time.time() - start < timeout:
            for msg in self.get_messages(limit=20):
                mid = msg.get("id")
                if not mid or mid in processed_ids:
                    continue
                processed_ids.add(mid)

                detail = self._get_message_detail(mid) or msg
                subject = (detail.get("subject") or "").lower()

                body_text = detail.get("text") or ""
                body_html = ""
                if isinstance(detail.get("html"), list):
                    body_html = " ".join(detail["html"])
                elif isinstance(detail.get("html"), str):
                    body_html = detail["html"]

                from_addr = ""
                from_obj = detail.get("from") or {}
                if isinstance(from_obj, dict):
                    from_addr = (from_obj.get("address") or "").lower()

                body = body_text + " " + body_html
                otp = self.extract_otp(body)
                if otp:
                    logger.info(f"   ✅ OTP encontrado: {otp}")
                    logger.info(f"      from: {from_addr[:60]}")
                    logger.info(f"      subject: {subject[:80]}")
                    return otp, detail

                info_key = (from_addr, subject)
                if info_key not in seen_info:
                    seen_info.append(info_key)
                    logger.info(
                        f"   ⏭️ Email sin código: from='{from_addr[:40]}' subj='{subject[:70]}'"
                    )

            time.sleep(poll_interval)

        logger.warning(f"   ⚠️ OTP no llegó en {timeout}s")
        for f, s in seen_info:
            logger.warning(f"      - from='{f[:40]}' subj='{s[:80]}'")
        return None, None


# Alias por compatibilidad
BoomlifyEmail = MailTMEmail