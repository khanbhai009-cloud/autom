// Pinteresto wake-on-pin trigger — Cloudflare Worker Cron.
//
// Har 5 minute chalta hai (Worker ka kharcha ~zero hai), America/New_York
// time dekhta hai, aur jab koi pin slot due ho tabhi Render ko jagata hai:
//   POST {AUTOM_URL}/run-slot  {"slot_id": "2026-12-16:a1_1"}
// Feeder ke liye din me 2 wake alag hain (vision + trend, /run-feeder).
//
// Secrets/vars (wrangler.toml + `wrangler secret put RUN_SLOT_SECRET`):
//   AUTOM_URL       — https://autom-a6tl.onrender.com
//   RUN_SLOT_SECRET — Render env wala hi secret, yaha bhi wahi.
//
// Slot table wake_on_pin.py SLOT_TABLE se match rakho — dono jagah
// ek jaisi honi chahiye, warna slot_id server par invalid hoga.

const SLOT_TABLE = [
  ["a1_1", "00:10"],
  ["a1_2", "02:22"],
  ["a1_3", "04:34"],
  ["a1_4", "06:46"],
  ["a1_5", "08:58"],
  ["a2_1", "10:04"],
  ["a1_6", "11:10"],
  ["a1_7", "13:22"],
  ["a1_8", "15:34"],
  ["a1_9", "17:46"],
  ["a1_10", "19:58"],
];

// Feeder wakes (NY time). Pin slots se takraav nahi rakha hai.
const FEEDER_TABLE = [
  ["vision", "12:30"],
  ["trend", "12:45"],
  ["vision", "23:30"],
  ["trend", "23:45"],
];

function nyNow(date) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/New_York",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const get = (t) => parts.find((p) => p.type === t).value;
  return {
    day: `${get("year")}-${get("month")}-${get("day")}`,
    minutes: Number(get("hour")) * 60 + Number(get("minute")),
  };
}

function dueEntries(table, nowMinutes) {
  // Cron har 5 min hai; slot apne minute ke [0, +4] window me due hai.
  // Duplicate trigger server ledger rokta hai, isliye overlap safe hai.
  return table.filter(([, hhmm]) => {
    const [h, m] = hhmm.split(":").map(Number);
    const slotMinutes = h * 60 + m;
    return nowMinutes >= slotMinutes && nowMinutes < slotMinutes + 5;
  });
}

async function callAutom(env, path, body) {
  const url = env.AUTOM_URL.replace(/\/$/, "") + path;
  // Cold start ~43s + jitter + pin pipeline: call lambi chalegi, wait karo.
  // 503/timeout par 2 retry — slot_id wahi rehta hai, server ledger
  // duplicate ko rokta hai, double pin nahi hoga.
  let lastError = null;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Run-Secret": env.RUN_SLOT_SECRET,
        },
        body: JSON.stringify(body),
      });
      const text = await resp.text();
      console.log(path, JSON.stringify(body), "->", resp.status, text.slice(0, 200));
      if (resp.status === 503 && attempt < 3) {
        await new Promise((r) => setTimeout(r, 20000));
        continue;
      }
      return resp.status;
    } catch (e) {
      lastError = e;
      console.log(path, "attempt", attempt, "error", String(e));
      if (attempt < 3) await new Promise((r) => setTimeout(r, 20000));
    }
  }
  console.log(path, "sab retry fail:", String(lastError));
  return 0;
}

export default {
  async scheduled(event, env, ctx) {
    const now = nyNow(new Date(event.scheduledTime));

    for (const [slotName] of dueEntries(SLOT_TABLE, now.minutes)) {
      const slotId = `${now.day}:${slotName}`;
      ctx.waitUntil(callAutom(env, "/run-slot", { slot_id: slotId }));
    }
    for (const [kind] of dueEntries(FEEDER_TABLE, now.minutes)) {
      ctx.waitUntil(callAutom(env, "/run-feeder", { kind }));
    }
  },

  // Browser se kholo toh sirf ye dikhega — koi secret, koi trigger nahi.
  async fetch() {
    return new Response("pinteresto wake-on-pin trigger: cron only", {
      status: 200,
    });
  },
};
