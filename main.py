import os, json, httpx, logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
app = FastAPI(title="Yonkomedia Call Agent Bridge")

CALENDLY_API_KEY        = os.environ["CALENDLY_API_KEY"]
CALENDLY_EVENT_TYPE_URI = os.environ["CALENDLY_EVENT_TYPE_URI"]
BREVO_API_KEY           = os.environ["BREVO_API_KEY"]
SENDER_EMAIL            = os.environ.get("SENDER_EMAIL", "mahipal@yonkomedia.com")
SENDER_NAME             = os.environ.get("SENDER_NAME", "Mahipal from Yonkomedia")
NOTIFY_EMAIL            = os.environ.get("NOTIFY_EMAIL", "mahipal@yonkomedia.com")

CALENDLY_HEADERS = {"Authorization": f"Bearer {CALENDLY_API_KEY}", "Content-Type": "application/json"}
BREVO_HEADERS    = {"api-key": BREVO_API_KEY, "Content-Type": "application/json"}
call_log = []

def parse_tz(s):
    m = {"eastern":"America/New_York","est":"America/New_York","edt":"America/New_York",
         "central":"America/Chicago","cst":"America/Chicago","mountain":"America/Denver",
         "mst":"America/Denver","pacific":"America/Los_Angeles","pst":"America/Los_Angeles","pdt":"America/Los_Angeles"}
    return m.get(s.lower().strip(), "America/New_York")

async def get_slots(tz_name, period="any"):
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    params = {"event_type": CALENDLY_EVENT_TYPE_URI,
              "start_time": now.astimezone(ZoneInfo("UTC")).isoformat(),
              "end_time": (now + timedelta(days=7)).isoformat()}
    async with httpx.AsyncClient() as c:
        r = await c.get("https://api.calendly.com/event_type_available_times", headers=CALENDLY_HEADERS, params=params, timeout=10)
        if r.status_code != 200: return []
        data = r.json()
    out = []
    for s in data.get("collection", []):
        dt = datetime.fromisoformat(s["start_time"]).astimezone(ZoneInfo(tz_name))
        h = dt.hour
        if period == "morning" and not (8 <= h < 12): continue
        if period == "afternoon" and not (12 <= h < 17): continue
        out.append({"start_time": s["start_time"], "dt": dt})
    return out[:5]

def fmt_slots(slots, tz_name):
    if not slots: return "No openings in that window — try a different time of day?"
    parts = [s["dt"].strftime("%A %B %-d at %-I:%M %p") for s in slots[:3]]
    abbr = slots[0]["dt"].strftime("%Z")
    return (", or ".join([", ".join(parts[:-1]), parts[-1]]) if len(parts)>1 else parts[0]) + f" {abbr}. Which works?"

async def create_calendly_link(name, email):
    async with httpx.AsyncClient() as c:
        r = await c.post("https://api.calendly.com/one_off_event_types", headers=CALENDLY_HEADERS,
                         json={"name": f"Discovery Call — {name}", "event_type_uri": CALENDLY_EVENT_TYPE_URI,
                               "duration": 20, "prefill": {"name": name, "email": email}}, timeout=10)
    if r.status_code in (200,201): return r.json()["resource"]["booking_url"]
    logger.error(f"Calendly link error: {r.text}")
    return "https://calendly.com/akshay-yonkomedia/30min"

async def send_booking_email(name, email, url):
    fn = name.split()[0]
    html = f"<p>Hi {fn},</p><p>Here is your free 20-min audit link with Mahipal:</p><p><a href='{url}' style='background:#1a1a2e;color:#fff;padding:12px 24px;border-radius:6px;text-decoration:none;font-weight:bold;'>Book Now</a></p><p>— Mahipal, Yonkomedia</p>"
    async with httpx.AsyncClient() as c:
        r = await c.post("https://api.brevo.com/v3/smtp/email", headers=BREVO_HEADERS,
                         json={"sender":{"name":SENDER_NAME,"email":SENDER_EMAIL},
                               "to":[{"email":email,"name":name}],
                               "subject":f"Your free audit booking — {fn}","htmlContent":html}, timeout=10)
    return r.status_code == 201

async def notify_owner(etype, details):
    if etype == "booked":
        subj = f"Booking sent — {details.get('prospect_name','?')}"
        body = f"<p><b>{details.get('prospect_name')}</b> ({details.get('prospect_email')}) agreed. Link sent.</p>"
    elif etype == "dnc":
        subj = f"DNC — {details.get('phone','?')}"
        body = "<p>Prospect asked to not be contacted.</p>"
    else: return
    async with httpx.AsyncClient() as c:
        await c.post("https://api.brevo.com/v3/smtp/email", headers=BREVO_HEADERS,
                     json={"sender":{"name":"Yonkomedia Bot","email":SENDER_EMAIL},
                           "to":[{"email":NOTIFY_EMAIL,"name":"Mahipal"}],
                           "subject":subj,"htmlContent":body}, timeout=10)

@app.post("/vapi-webhook")
async def vapi_webhook(req: Request):
    body = await req.json()
    msg = body.get("message", {})
    mtype = msg.get("type")
    logger.info(f"Vapi: {mtype}")
    if mtype == "tool-calls": return await handle_tools(msg)
    return JSONResponse({"status": "ok"})

async def handle_tools(msg):
    results = []
    for tc in msg.get("toolCallList", []):
        cid = tc["id"]
        fn = tc["function"]["name"]
        raw = tc["function"].get("arguments", "{}")
        try: args = json.loads(raw) if isinstance(raw, str) else raw
        except: args = {}
        try: res = await run_tool(fn, args, msg)
        except Exception as e: res = f"Error: {e}"
        results.append({"toolCallId": cid, "result": str(res)})
    return JSONResponse({"results": results})

async def run_tool(name, args, msg):
    phone = msg.get("call",{}).get("customer",{}).get("number","")
    if name == "get_available_slots":
        tz = parse_tz(args.get("timezone","eastern"))
        slots = await get_slots(tz, args.get("preferred_period","any"))
        return fmt_slots(slots, tz)
    elif name == "book_meeting":
        pname = args.get("prospect_name","")
        pemail = args.get("prospect_email","")
        company = args.get("company","")
        if not pemail: return "I need your email. Could you repeat that?"
        url = await create_calendly_link(pname, pemail)
        sent = await send_booking_email(pname, pemail, url)
        call_log.append({"timestamp":datetime.now().isoformat(),"outcome":"booked","prospect_name":pname,
                         "prospect_email":pemail,"company":company,"phone":phone,"booking_url":url})
        await notify_owner("booked", {"prospect_name":pname,"prospect_email":pemail,"company":company})
        return f"Done! Booking link sent to {pemail}. See you on the call!" if sent else f"Booking link: {url}"
    elif name == "log_outcome":
        outcome = args.get("outcome","unknown")
        call_log.append({"timestamp":datetime.now().isoformat(),"outcome":outcome,"phone":phone,
                         "notes":args.get("notes",""),"prospect_name":args.get("prospect_name",""),
                         "prospect_email":args.get("prospect_email","")})
        if outcome == "dnc": await notify_owner("dnc", {"phone":phone})
        return "Logged."
    return f"Unknown: {name}"

@app.get("/results")
async def results():
    return JSONResponse({"total":len(call_log),
                         "booked":sum(1 for c in call_log if c.get("outcome")=="booked"),
                         "not_interested":sum(1 for c in call_log if c.get("outcome")=="not_interested"),
                         "callback":sum(1 for c in call_log if c.get("outcome")=="callback_requested"),
                         "dnc":sum(1 for c in call_log if c.get("outcome")=="dnc"),
                         "calls":call_log})

@app.get("/health")
async def health():
    return {"status":"ok","calls_logged":len(call_log)}
