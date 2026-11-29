# account_store.py
import os
import json
import threading
from datetime import datetime, timedelta
from typing import Optional, List, Dict

STORE_FILE = os.environ.get('ACCOUNT_STORE_FILE', 'accounts.json')
_lock = threading.Lock()

VERSION = 2


def _load() -> Dict:
    if not os.path.exists(STORE_FILE):
        return {"accounts": [], "version": VERSION}
    try:
        with open(STORE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            if "accounts" not in data:
                data["accounts"] = []
            if "version" not in data:
                data["version"] = VERSION
            return data
    except Exception:
        return {"accounts": [], "version": VERSION}


def _save(data: Dict):
    tmp = STORE_FILE + ".tmp"
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STORE_FILE)


def add_account(
    email: str,
    email_id: str,
    password: str,
    extra: Optional[Dict] = None,
    mailtm_password: Optional[str] = None,
    email_provider: str = "mailtm",
) -> Dict:
    with _lock:
        data = _load()
        now = datetime.now().isoformat()

        for acc in data["accounts"]:
            if acc["email"] == email:
                acc.update({
                    "email_id": email_id,
                    "password": password,
                    "status": "ready",
                    "updated_at": now,
                    "email_provider": email_provider,
                })
                if mailtm_password:
                    acc["mailtm_password"] = mailtm_password
                if extra:
                    acc.update(extra)
                _save(data)
                return acc

        acc = {
            "email": email,
            "email_id": email_id,
            "password": password,
            "mailtm_password": mailtm_password or "",
            "email_provider": email_provider,
            "status": "ready",
            "created_at": now,
            "updated_at": now,
            "last_used_at": None,
            "notes": "",
        }
        if extra:
            acc.update(extra)
        data["accounts"].append(acc)
        _save(data)
        return acc


def get_next_ready(exclude_emails: Optional[List[str]] = None) -> Optional[Dict]:
    exclude_emails = exclude_emails or []
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["status"] == "ready" and acc["email"] not in exclude_emails:
                acc["status"] = "in_use"
                acc["last_used_at"] = datetime.now().isoformat()
                _save(data)
                return dict(acc)
    return None


def mark_used(email: str, success: bool = True, notes: str = ""):
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["email"] == email:
                acc["status"] = "used" if success else "ready"
                acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                _save(data)
                return


def mark_expired(email: str, notes: str = ""):
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["email"] == email:
                acc["status"] = "expired"
                acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                _save(data)
                return


def mark_ready(email: str, notes: str = ""):
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["email"] == email:
                acc["status"] = "ready"
                if notes:
                    acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                _save(data)
                return


def stats() -> Dict:
    with _lock:
        data = _load()
    counts = {}
    for acc in data["accounts"]:
        s = acc.get("status", "unknown")
        counts[s] = counts.get(s, 0) + 1
    return {"total": len(data["accounts"]), "by_status": counts}


def list_accounts(status: Optional[str] = None) -> List[Dict]:
    with _lock:
        data = _load()
    if status:
        return [a for a in data["accounts"] if a.get("status") == status]
    return data["accounts"]


def export_ready() -> Dict:
    with _lock:
        data = _load()
    return {
        "accounts": [a for a in data["accounts"] if a.get("status") == "ready"],
        "version": data.get("version", VERSION),
        "exported_at": datetime.now().isoformat(),
    }


def import_accounts(accounts: List[Dict]) -> Dict:
    added = updated = 0
    with _lock:
        data = _load()
        existing = {a["email"]: a for a in data["accounts"]}
        for incoming in accounts:
            email = incoming.get("email")
            if not email:
                continue
            incoming.setdefault("email_provider", "unknown")
            incoming.setdefault("mailtm_password", "")
            if email in existing:
                existing[email].update(incoming)
                updated += 1
            else:
                data["accounts"].append(incoming)
                added += 1
        _save(data)
    return {"added": added, "updated": updated}


def reset_in_use(notes: str = "manual reset") -> int:
    count = 0
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["status"] == "in_use":
                acc["status"] = "ready"
                acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                count += 1
        _save(data)
    return count


def reset_expired(notes: str = "manual reset") -> int:
    count = 0
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["status"] == "expired":
                acc["status"] = "ready"
                acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                count += 1
        _save(data)
    return count


def recover_stale_in_use(minutes: int = 10, notes: str = "auto_recovered_stale") -> int:
    """
    Devuelve a 'ready' las cuentas en 'in_use' cuyo last_used_at tenga
    más de `minutes` minutos. Recupera cuentas colgadas cuando un proceso
    murió mid-check o el pod se reinició.
    """
    cutoff = (datetime.now() - timedelta(minutes=minutes)).isoformat()
    count = 0
    with _lock:
        data = _load()
        for acc in data["accounts"]:
            if acc["status"] != "in_use":
                continue
            last = acc.get("last_used_at") or acc.get("updated_at") or ""
            if last and last < cutoff:
                acc["status"] = "ready"
                acc["notes"] = notes
                acc["updated_at"] = datetime.now().isoformat()
                count += 1
        if count:
            _save(data)
    return count