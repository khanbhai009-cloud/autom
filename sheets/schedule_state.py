"""
sheets/schedule_state.py — Daily pin plan persistence (Schedule_State tab).

Problem this solves (owner's complaint, 30 Oct 2026): har server restart /
deploy par schedule_daily_pins() purana plan fenk kar NAYA 20-pin train
"abhi se 5-15 min baad" se shuru kar deta tha. Deploy-wali raaton me har
restart ek nayi burst ban jata tha — pins ghanto ki jagah andhadhundh
lagne lagte the.

Ab plan Sheets me rehta hai (key 'daily_plan' → JSON):
  {"day": "2026-10-30", "slots": [offset_min, ...], "created": "..."}
Restart par wahi plan wapas register hota hai — jo slots beet gaye woh
skip, jo bache hain woh apne asli time par. Naya plan sirf naye din
(midnight cron, force=True) par banta hai.
"""
import json
import logging
from sheets.base import _open_worksheet, _throttled_read, _throttled_write

logger = logging.getLogger(__name__)

_KEY = "daily_plan"


def load_daily_plan() -> dict | None:
    """Saved daily plan dict, ya None agar koi plan saved nahi / sheet down."""
    try:
        def _read():
            sheet = _open_worksheet("Schedule_State")
            return sheet.get_all_records()

        for row in _throttled_read(_read):
            if str(row.get("key", "")).strip() == _KEY:
                plan = json.loads(str(row.get("value", "")))
                return plan if isinstance(plan, dict) else None
    except Exception as e:
        logger.warning(f"Schedule_State load failed — {type(e).__name__}: {e}")
    return None


def save_daily_plan(plan: dict) -> None:
    """Plan ko Schedule_State tab me likho (key row update ya append)."""
    payload = json.dumps(plan)

    def _write():
        sheet = _open_worksheet("Schedule_State")
        records = sheet.get_all_records()
        for i, row in enumerate(records):
            if str(row.get("key", "")).strip() == _KEY:
                sheet.update(f"B{i + 2}", [[payload]])
                return
        sheet.append_row([_KEY, payload])

    try:
        _throttled_write(_write)
        logger.info(f"🗓️ Daily plan saved to Sheets (day={plan.get('day')}, slots={len(plan.get('slots', []))})")
    except Exception as e:
        logger.error(f"Schedule_State save failed — {type(e).__name__}: {e}")


# ── Wake-on-pin slot ledger ──────────────────────────────────────────────────
# Schedule_State me ek aur key: 'slot_ledger' -> JSON
#   {"2026-12-16:a1_1": {"status": "claimed|done|error", "ts": "...", "detail": "..."}}
# Cloudflare Worker ka duplicate trigger (retry / overlap) yahi dekh kar
# rukta hai — ek slot_id sirf ek baar claim hota hai, double pin nahi.
# Purane din (2 din se zyada) har write par prune ho jate hain, taaki
# ledger hamesha chhota rahe.

_LEDGER_KEY = "slot_ledger"


def _prune_ledger(ledger: dict, keep_days: int = 2) -> dict:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    cutoff = (
        datetime.now(ZoneInfo("America/New_York")) - timedelta(days=keep_days)
    ).strftime("%Y-%m-%d")
    return {
        slot_id: rec
        for slot_id, rec in ledger.items()
        if str(slot_id).split(":")[0] >= cutoff
    }


def load_slot_ledger() -> dict:
    """Saved slot ledger dict, ya {} agar kuch saved nahi / sheet down."""
    try:
        def _read():
            sheet = _open_worksheet("Schedule_State")
            return sheet.get_all_records()

        for row in _throttled_read(_read):
            if str(row.get("key", "")).strip() == _LEDGER_KEY:
                ledger = json.loads(str(row.get("value", "")))
                return ledger if isinstance(ledger, dict) else {}
    except Exception as e:
        logger.warning(f"Slot ledger load failed — {type(e).__name__}: {e}")
    return {}


def save_slot_ledger(ledger: dict) -> None:
    payload = json.dumps(_prune_ledger(ledger))

    def _write():
        sheet = _open_worksheet("Schedule_State")
        records = sheet.get_all_records()
        for i, row in enumerate(records):
            if str(row.get("key", "")).strip() == _LEDGER_KEY:
                sheet.update(f"B{i + 2}", [[payload]])
                return
        sheet.append_row([_LEDGER_KEY, payload])

    try:
        _throttled_write(_write)
    except Exception as e:
        logger.error(f"Slot ledger save failed — {type(e).__name__}: {e}")
        raise


class SheetsSlotLedger:
    """wake_on_pin.execute_slot ke liye ledger — Sheets-backed.

    claim() pehle padhta hai, phir likhta hai. Ek hi Render instance
    hai aur Worker ek samay par ek hi slot bhejta hai, isliye race ka
    asal khatra nahi hai; phir bhi main.py ek in-process lock rakhta hai.
    Sheets down ho toh claim fail (exception) — bina ledger ke pin post
    karna double-post ka risk hai, slot miss usse sasta hai.
    """

    def claim(self, slot_id: str) -> bool:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        ledger = load_slot_ledger()
        if slot_id in ledger:
            logger.info(f"⏭️ Slot {slot_id} pehle se claimed/done — duplicate skip.")
            return False
        ledger[slot_id] = {
            "status": "claimed",
            "ts": datetime.now(ZoneInfo("America/New_York")).isoformat(timespec="seconds"),
        }
        save_slot_ledger(ledger)
        return True

    def finish(self, slot_id: str, status: str, detail: str = "") -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            ledger = load_slot_ledger()
            rec = ledger.get(slot_id, {})
            rec["status"] = status
            rec["detail"] = detail[:300]
            rec["finished_ts"] = datetime.now(
                ZoneInfo("America/New_York")
            ).isoformat(timespec="seconds")
            ledger[slot_id] = rec
            save_slot_ledger(ledger)
        except Exception as e:
            # Pin post ho chuka hai; ledger update fail hona sirf record
            # ki baat hai, claim pehle se saved hai isliye double nahi hoga.
            logger.error(f"Slot ledger finish failed ({slot_id}) — {type(e).__name__}: {e}")
