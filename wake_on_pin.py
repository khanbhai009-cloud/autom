"""
wake_on_pin.py — Wake-on-pin mode (Render free-hours fix).

Purana model: APScheduler Render ke andar 24x7 chalta tha, cron-job.org
har 10 min ping karke instance jagaye rakhta tha. Burn ~22-24 h/day,
750 free hours mahina khatm hone se pehle khatm, service band.

Naya model (WAKE_ON_PIN_MODE=1):
  Cloudflare Worker Cron (har 5 min, Worker ka apna kharcha ~zero)
    -> NY time check: koi pin slot due hai?
    -> POST /run-slot {"slot_id": "2026-12-16:a1_1"}  (X-Run-Secret header)
       Render jagta hai (~43s cold start), Sheets ledger me slot CLAIM
       hota hai (idempotency — duplicate trigger = double pin nahi),
       chhota random jitter, ek pin post, response, khatm.
    -> 15 min idle ke baad Render khud so jata hai.
  Feeder (vision + trend) ke liye alag POST /run-feeder, din me 2 baar.
  Pin wake par feeder loops START NAHI hote (lifespan gate main.py me).

Slot table purane 20-slot train ka deterministic roop hai: A1 ke 10 slots
~2h12m apart (00:10 se 19:58 NY), A2 ka ek slot beech me (10:04 NY).
Random gap ki jagah har slot par 0..WAKE_JITTER_MAX_SECONDS ka jitter
lagta hai, taaki posting minute roz ek jaisa na lage.

Ye module jaan-bujh kar heavy imports (sheets/agent/fastapi) se free hai
taaki tests bare Python par chalein. Ledger aur runner bahar se inject
hote hain (main.py asli wale deta hai, tests fake).
"""
import os
import re
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# (slot_name, account, "HH:MM" America/New_York)
SLOT_TABLE = [
    ("a1_1", 1, "00:10"),
    ("a1_2", 1, "02:22"),
    ("a1_3", 1, "04:34"),
    ("a1_4", 1, "06:46"),
    ("a1_5", 1, "08:58"),
    ("a2_1", 2, "10:04"),
    ("a1_6", 1, "11:10"),
    ("a1_7", 1, "13:22"),
    ("a1_8", 1, "15:34"),
    ("a1_9", 1, "17:46"),
    ("a1_10", 1, "19:58"),
]

_SLOTS_BY_NAME = {name: (account, hhmm) for name, account, hhmm in SLOT_TABLE}
_SLOT_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}):([a-z0-9_]+)$")


def wake_mode_enabled() -> bool:
    """WAKE_ON_PIN_MODE=1 ho tabhi naya model. Default OFF = purana
    behaviour bilkul waisa ka waisa, taaki deploy kabhi system na tode.
    Worker ready hone ke baad Render env me 1 karna hai."""
    return os.getenv("WAKE_ON_PIN_MODE", "").strip() in ("1", "true", "yes")


def jitter_max_seconds() -> int:
    try:
        return max(0, int(os.getenv("WAKE_JITTER_MAX_SECONDS", "480")))
    except ValueError:
        return 480


def verify_run_secret(candidate) -> bool:
    """Fail-closed auth: RUN_SLOT_SECRET set nahi hai toh sab reject.
    (Dashboard lock se ulta hai — woh owner ko lock-out na kare isliye
    open rehta hai; ye endpoint pin post karta hai, ye kabhi open nahi
    rehna chahiye.)"""
    expected = os.getenv("RUN_SLOT_SECRET", "").strip()
    if not expected or not candidate:
        return False
    return secrets.compare_digest(str(candidate).strip(), expected)


def parse_slot_id(slot_id):
    """'2026-12-16:a1_1' -> (date_str, slot_name, account) ya None."""
    if not slot_id or not isinstance(slot_id, str):
        return None
    m = _SLOT_ID_RE.match(slot_id.strip())
    if not m:
        return None
    day, name = m.group(1), m.group(2)
    if name not in _SLOTS_BY_NAME:
        return None
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    account, _hhmm = _SLOTS_BY_NAME[name]
    return day, name, account


def slot_id_is_current(day, now=None):
    """Slot aaj (NY) ka ho, ya kal ka (late retry / cold-start der).
    Usse purana ya future ka slot reject — galat clock wala trigger
    purane slot dobara na chalaye."""
    now = now or datetime.now(NY)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    return day in (today, yesterday)


def trigger_for_account(account):
    """Mastermind trigger string — purane scheduler wala hi format."""
    return "scheduled-account" + str(account) + "-VIRAL_PIN"


async def execute_slot(slot_id, ledger, runner, sleep, jitter_seconds=0):
    """
    Ek slot chalao, idempotency ke saath.

    ledger: object with claim(slot_id) -> bool (False = pehle se claimed/
            done) aur finish(slot_id, status, detail) -> None.
    runner: async callable(trigger) -> summary str.
    sleep:  async callable(seconds) (tests me fake, asli me asyncio.sleep).

    Claim POST se PEHLE hota hai (at-most-once): agar beech me crash ho
    jaye toh us din ka woh slot gaya, lekin double pin kabhi nahi hoga.
    Double pin account ke liye slot miss se zyada bura hai.
    """
    parsed = parse_slot_id(slot_id)
    if parsed is None:
        return {"status": "invalid_slot", "slot_id": slot_id}
    day, name, account = parsed
    if not slot_id_is_current(day):
        return {"status": "stale_slot", "slot_id": slot_id}

    if not ledger.claim(slot_id):
        return {"status": "duplicate", "slot_id": slot_id}

    try:
        if jitter_seconds > 0:
            await sleep(jitter_seconds)
        summary = await runner(trigger_for_account(account))
    except Exception as e:
        # Claim wapas NAHI khulta — pin aadha post hua ho sakta hai.
        ledger.finish(slot_id, "error", type(e).__name__ + ": " + str(e))
        raise

    ledger.finish(slot_id, "done", str(summary)[:300])
    return {
        "status": "done",
        "slot_id": slot_id,
        "account": account,
        "summary": str(summary)[:300],
    }
