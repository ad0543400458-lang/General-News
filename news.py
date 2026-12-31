import os
import re
import json
import hashlib
import pytz
import requests
import feedparser
import asyncio
import edge_tts
from datetime import datetime, timezone
from pydub import AudioSegment
from ai_editor import edit_news_with_ai
from google import genai
from google.genai import types
import html
import time

def _tts_chunks(text, limit=1200):
    sents = re.split(r'(?<=[.!?])\s+|\n+', text)
    chunks, cur = [], ""
    for s in sents:
        s = s.strip()
        if not s:
            continue
        if cur and len(cur) + len(s) + 1 > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        chunks.append(cur)
    return chunks


async def _tts_chunked(text, output_file):
    """הקראה במקטעים קצרים (אם הקראת הטקסט כולו נכשלת שוב ושוב) ואיחוד לקובץ אחד."""
    parts = []
    try:
        for i, ch in enumerate(_tts_chunks(text)):
            part = f"{output_file}.part{i}"
            for k in range(1, 4):
                try:
                    await edge_tts.Communicate(ch, "he-IL-AvriNeural", rate="+12%").save(part)
                    break
                except Exception:
                    if k == 3:
                        raise
                    await asyncio.sleep(3 * k)
            parts.append(part)
        with open(output_file, "wb") as out:
            for p in parts:
                with open(p, "rb") as fh:
                    out.write(fh.read())
    finally:
        for p in parts:
            try:
                os.remove(p)
            except Exception:
                pass


async def create_tts(text, output_file):
    # ניתן לשנות את הקצב (למשל "+10%" להאצה קלה, "+15%" להאצה משמעותית יותר, או "-10%" להאטה)
    last_error = None
    text = re.sub(r'(מחזור|המחזור|הסיבוב|הסבב)\s+ה?י["\u05f4]ד', r'\1 הארבעה עשר', text)
    waits = [5, 15, 30, 60]
    for attempt in range(1, 6):
        try:
            if attempt <= 2:
                communicate = edge_tts.Communicate(text, "he-IL-AvriNeural", rate="+12%")
                await communicate.save(output_file)
            else:
                print("TTS: trying chunked synthesis.")
                await _tts_chunked(text, output_file)
            return
        except Exception as e:
            last_error = e
            print(f"TTS attempt {attempt}/5 failed: {str(e)[:160]}")
            if attempt < 5:
                await asyncio.sleep(waits[attempt - 1])
    raise last_error

# ===========================
# הגדרות כלליות
# ===========================
TIMEZONE = pytz.timezone('Asia/Jerusalem')
HISTORY_FILE = 'seen_news.json'
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"


from zmanim.util.geo_location import GeoLocation
from zmanim.zmanim_calendar import ZmanimCalendar
from datetime import timedelta

GEO_LOCATION = GeoLocation(
    "Jerusalem", 31.778, 35.235, "Asia/Jerusalem", elevation=800
)

def get_sunset(day):
    """שעת השקיעה בירושלים לתאריך נתון, תמיד בשעון ישראל."""
    cal = ZmanimCalendar(geo_location=GEO_LOCATION)
    cal.date = day
    sunset = cal.sunset()
    if sunset.tzinfo is None:
        sunset = TIMEZONE.localize(sunset)
    return sunset.astimezone(TIMEZONE)

def _jcal(day):
    from zmanim.hebrew_calendar.jewish_calendar import JewishCalendar
    return JewishCalendar(day, in_israel=True)

YOM_TOV_NAMES = {"rosh_hashana", "yom_kippur", "succos", "shemini_atzeres", "simchas_torah", "pesach", "shavuos"}

def _stop_kind(day):
    """סוג יום ללא מהדורות: shabbat / chag / fast / None. (חג = יום טוב; צום = יום כיפור ותשעה באב)"""
    try:
        j = _jcal(day)
        kinds = set()
        if day.weekday() == 5:
            kinds.add("shabbat")
        sig = None
        try:
            sig = j.significant_day()
        except Exception:
            sig = None
        if sig in YOM_TOV_NAMES:
            kinds.add("fast" if (j.jewish_month == 7 and j.jewish_day == 10) else "chag")
        if sig == "tisha_beav":
            kinds.add("fast")
        if "chag" in kinds and "shabbat" in kinds:
            return "shabbat_chag"
        for k in ("chag", "fast", "shabbat"):
            if k in kinds:
                return k
    except Exception as ex:
        print(f"Holiday check failed: {ex}")
        return "shabbat" if day.weekday() == 5 else None
    return None

def _stop_window(day):
    """חלון ללא מהדורות ליום day: מהדלקת נרות בערב שלפניו ועד צאת היום."""
    start = get_sunset(day - timedelta(days=1)) - timedelta(minutes=40)
    end = get_sunset(day) + timedelta(minutes=(50 if _stop_kind(day) == "fast" else 40))
    return start, end

def stop_kind_now(now_il):
    """אם עכשיו בתוך חלון שבת/חג/צום: מחזיר את סוגו, אחרת None."""
    today = now_il.date()
    for d in (today, today + timedelta(days=1)):
        kind = _stop_kind(d)
        if kind:
            start, end = _stop_window(d)
            if start <= now_il < end:
                return kind
    return None

def is_shabbat_time(now_il):
    """True בשבת, בחג וביום צום (תשעה באב, יום כיפור): מהדלקת נרות ועד צאת היום."""
    kind = stop_kind_now(now_il)
    if kind:
        print(f"Stop window ({kind}) active.")
    return kind is not None

def holiday_info(now_il):
    """פרטי חג להתאמת פתיח וסיום: ברכה בחול המועד/חנוכה/פורים, סוג השבתה הבא, וסוג ההשבתה שהסתיימה."""
    info = {}
    try:
        today = now_il.date()
        j = _jcal(today)
        if _stop_kind(today):
            pass
        elif j.is_chol_hamoed():
            info["greeting"] = "גוט מויעד!"
        elif j.is_chanukah():
            info["greeting"] = "חנוכה שמח!"
        elif j.jewish_month in (12, 13) and j.jewish_day in (14, 15) and not _stop_kind(today) \
                and (j.jewish_month == (13 if j.is_jewish_leap_year() else 12)):
            info["greeting"] = "פריילעכן פורים!"
        nxt = now_il + timedelta(hours=1)
        info["next_kind"] = stop_kind_now(nxt)
        # מה הסתיים לאחרונה: היום (אם כבר הסתיים) או אתמול
        for d in (today, today - timedelta(days=1)):
            k = _stop_kind(d)
            if k and _stop_window(d)[1] <= now_il:
                info["after_kind"] = {"shabbat": "shabbat", "chag": "chag", "shabbat_chag": "chag", "fast": "fast"}[k]
                break
    except Exception as ex:
        print(f"holiday_info failed: {ex}")
    return info

# ===========================
# ניהול היסטוריה
# ===========================
def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading history file: {e}")
            return []
    return []

def save_history(history_list):
    try:
        with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(history_list[-5000:], f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Error saving history file: {e}")

STATE_FILE = 'state.json'

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading state file: {e}")
    return {}

def save_state(state):
    try:
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Error saving state file: {e}")

def clean_text_for_tts(text):
    text = re.sub(r'&+', ' ', text)
    text = re.sub(r'[\"\']', '', text)
    text = re.sub(r'[\-–—]', ' ', text)
    text = re.sub(r'[,;:]', ' ', text)
    text = re.sub(r'[\(\)\[\]\{\}]', '', text)
    text = re.sub(r'[^\w\s\u0590-\u05FF.]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text

# ===========================
# מאגרי מקורות
# ===========================
sources_general = [
    "https://news.google.com/rss/search?q=חדשות+היום&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=חדשות+בארץ&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ישראל&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=site:maariv.co.il+when:1d&hl=he&gl=IL&ceid=IL:he",
    "https://rss.walla.co.il/feed/22",
    "https://news.google.com/rss/search?q=דיווח+ראשוני&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=מבזק+חם&hl=he&gl=IL&ceid=IL:he"
]

sources_ramat_shlomo = [
    "https://news.google.com/rss/search?q=%22רמת+שלמה%22&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=רמת+שלמה+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=שכונת+רמת+שלמה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22רכס+שועפאט%22&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22חזון+איש%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22דרוק%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22אגרות+משה%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22גולדקנופף%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22לובביץ%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22זולטי%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22ברים%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22פטאל%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22כהנמן%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22הרשלר%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22קהילות+יעקב%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22שטפנשט%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22קלכהיים%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22ברכת+אברהם%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22סדיגורה%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22חדש%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22לופיאן%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22בוקסבוים%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22יגאל+ידין%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22מבוא+הברכה%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22קלואינימוס%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22טולדנו%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=%22מוצפי%22+ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+חדשות&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+מבזק&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+שכונות&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+כבישים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+עירייה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+תחבורה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+בנייה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+חדשות+חרדים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ירושלים+רמת+שלמה&hl=he&gl=IL&ceid=IL:he"
]

sources_economy = [
    "https://news.google.com/rss/search?q=site:ice.co.il+when:1d&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=site:bizportal.co.il+when:1d&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=כלכלה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=נדלן&hl=he&gl=IL&ceid=IL:he"
]

sources_transport = [
    "https://news.google.com/rss/search?q=תחבורה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=כבישים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=עומסי+תנועה&hl=he&gl=IL&ceid=IL:he"
]

sources_weather = [
    "https://news.google.com/rss/search?q=מזג+אוויר&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=תחזית+מזג+האוויר&hl=he&gl=IL&ceid=IL:he",
    # הזנה ישירה של תחזית מזג האוויר מ-Ynet ו-Walla (מכיל תחזית יומית מפורטת)
    "https://www.ynet.co.il/Integration/StoryRss185.xml",
    "https://rss.walla.co.il/feed/1",
    # חיפושים ממוקדים בגוגל חדשות
    "https://news.google.com/rss/search?q=%22תחזית+מזג+האוויר%22+הימים+הקרובים&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=תחזית+מזג+האוויר+השבוע&hl=he&gl=IL&ceid=IL:he"
]

# ===========================
# הגדרת השלוחות (Categories)
# ===========================
categories = {
    "1": {
        "name": "מהדורה כללית",
        "sources": list(set(sources_general + sources_economy + sources_transport + sources_weather)),
        "keywords": [],
        "max_age_seconds": 3600  # ברירת מחדל: שעה אחת
    },
    "2": {
        "name": "תמונת מצב",
        "sources": [],
        "keywords": [],
        "max_age_seconds": 86400
    },
    "5": {
        "name": "מזג אוויר",
        "sources": sources_weather,
        "keywords": [],
        "max_age_seconds": 21600
    },
    "6": {
        "name": "תחבורה",
        "sources": sources_transport,
        "keywords": [],
        "max_age_seconds": 7200  # תחבורה: רק ידיעות מהשעתיים האחרונות
    },
    "7": {
        "name": "כלכלה ונדל\"ן",
        "sources": sources_economy,
        "keywords": [],
        "max_age_seconds": 21600
    },
    "8": {
        "name": "רמת שלמה",
        "sources": sources_ramat_shlomo,
        "keywords": [],
        "max_age_seconds": 86400
    }
}


# ===========================
# קטע יומי: האמת שמאחורי הפוליטיקה
# ===========================
# שם המודל לקטע הזה. אם בלוג מופיעה שגיאה בנוגע לחיפוש או לכלים,
# החלף לשם של מודל חזק יותר מהרשימה ב-Google AI Studio.
TRUTH_MODEL = "gemini-3.5-flash-lite"

# False = בלי חיפוש בגוגל (לא צורך את מכסת ה-Search grounding). הקטע נבנה מציטוטים שמופיעים בכותרות.
# True = ינסה קודם עם חיפוש בגוגל (גם סתירות בין אמירות), ואם נכשל יעבור למצב שבלי חיפוש.
TRUTH_USE_SEARCH = False

TRUTH_HEADLINE_SOURCES = [
    "https://news.google.com/rss/search?q=פוליטיקה+ישראל&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=הכנסת&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ראש+הממשלה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=קואליציה+אופוזיציה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=שרים+הצהרה&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=site:maariv.co.il+when:1d&hl=he&gl=IL&ceid=IL:he",
    "https://rss.walla.co.il/feed/22",
]

# מילים שאסור שיופיעו בטקסט שהמודל כתב (כותרת / משפט ההבדל)
TRUTH_BANNED_WORDS = [
    "שיקר", "שקר", "משקר", "שקרן", "רמאי", "רמאות",
    "מושחת", "בוגד", "מניע", "תעמולה", "מניפולציה", "בגלל הבחירות",
]

HEB_MONTHS = [
    "", "ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
    "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר",
]

TRUTH_PROMPT = """
אתה חוקר עיתונאי זהיר ומדויק. התאריך היום: __TODAY__.

להלן כותרות מהיממה האחרונה:
__HEADLINES__

המשימה שלך:
1. בחר נושא פוליטי מרכזי אחד מתוך הכותרות.
2. השתמש בחיפוש באינטרנט כדי למצוא כתבות אמיתיות על הנושא ולהעתיק מהן ציטוטים מילוליים.
3. החזר אחד משלושה מצבים:

מצב "contradiction":
אדם אחד בעל תפקיד ציבורי, ושתי אמירות מפורשות שלו באותו נושא שסותרות זו את זו.
האמירה העדכנית פורסמה בשלושת הימים האחרונים. האמירה הקודמת פורסמה לפחות שבוע לפני כן.

מצב "two_sides":
אם אין סתירה מתועדת: שניים או שלושה ציטוטים מילוליים של בעלי תפקידים שונים,
בעלי עמדות מנוגדות באותו נושא, מכתבות שפורסמו בשלושת הימים האחרונים.

מצב "none":
אם אין חומר מתועד שעומד בכללים.

כללים מחייבים:
- כל ציטוט חייב להיות העתק מדויק, מילה במילה, מתוך טקסט הכתבה, באורך 5 עד 40 מילים. אסור לשנות, לקצר באמצע או לתקן ציטוט.
- לכל ציטוט יש לציין את כתובת ה-URL המלאה של הכתבה עצמה, ואת שם הדובר המלא כפי שמופיע בכתבה.
- אסור להסתמך על זיכרון או ידע כללי. רק על כתבות שמצאת עכשיו בחיפוש.
- אסור לייחס כוונות או מניעים, ואסור לכתוב שמישהו שיקר.
- בשדה difference כתוב משפט אחד עובדתי ותיאורי שמתאר במה נבדלות האמירות, בלי שיפוט ובלי הסבר למה.
- אם יש ספק, החזר none.

החזר JSON בלבד, בלי טקסט נוסף ובלי גדרות קוד, במבנה הבא:
{
  "mode": "contradiction",
  "headline": "כותרת קצרה ועניינית",
  "quotes": [
    {"speaker": "שם מלא", "quote": "ציטוט מילולי מדויק", "url": "https://..."},
    {"speaker": "שם מלא", "quote": "ציטוט מילולי מדויק", "url": "https://..."}
  ],
  "difference": "משפט תיאורי אחד"
}
"""


TRUTH_HEADLINES_PROMPT = """
אתה עורך עיתונאי זהיר ומדויק. התאריך היום: __TODAY__.

להלן כותרות פוליטיות מהימים האחרונים. לכל כותרת יש מספר ותאריך:
__ITEMS__

המשימה: מצא נושא פוליטי אחד שבו שניים או שלושה אנשי ציבור שונים מצוטטים בכותרות באמירות שונות או מנוגדות.
לכל ציטוט החזר את מספר הכותרת, את שם הדובר המלא כפי שהוא מופיע בכותרת, ואת הציטוט כפי שהוא מופיע בכותרת בתוך מרכאות.

כללים מחייבים:
- הציטוט חייב להיות העתק מדויק, תו אחר תו, מתוך הכותרת, ובתוך מרכאות בכותרת. אסור לשנות, לקצר או לתקן.
- אם שם הדובר המלא אינו מופיע בכותרת, אל תשתמש בכותרת הזו.
- אסור להסתמך על ידע חיצוני.
- אסור לייחס כוונות או מניעים, ואסור לכתוב שמישהו שיקר.
- בשדה difference כתוב משפט אחד עובדתי ותיאורי על במה נבדלות העמדות, בלי שיפוט.
- אם אין חומר מתאים, החזר mode none.

החזר JSON בלבד, בלי טקסט נוסף ובלי גדרות קוד, במבנה הבא:
{
  "mode": "two_sides",
  "headline": "כותרת קצרה ועניינית",
  "quotes": [
    {"id": 3, "speaker": "שם מלא", "quote": "ציטוט מדויק מהכותרת"},
    {"id": 7, "speaker": "שם מלא", "quote": "ציטוט מדויק מהכותרת"}
  ],
  "difference": "משפט תיאורי אחד"
}
"""


def parse_json_block(text):
    """מוציא אובייקט JSON מתוך טקסט (גם אם יש סביבו מילים או גדרות קוד)."""
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except Exception:
        return None


def normalize_for_match(text):
    """מנרמל טקסט להשוואה: בלי ניקוד, פיסוק, גרשיים ורווחים כפולים."""
    text = html.unescape(text or "")
    text = text.replace("\u05BE", " ")                 # מקף עברי
    text = re.sub(r'[\u0591-\u05C7]', '', text)        # ניקוד וטעמים
    text = re.sub(r'[^\w\s]', ' ', text)               # פיסוק וגרשיים
    text = re.sub(r'\s+', ' ', text).strip().lower()
    return text


def extract_publish_date(raw_html):
    """מנסה למצוא תאריך פרסום של כתבה מתוך ה-HTML. מחזיר date או None."""
    patterns = [
        r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})',
        r'property=["\']article:published_time["\']\s+content=["\'](\d{4}-\d{2}-\d{2})',
        r'content=["\'](\d{4}-\d{2}-\d{2})[^"\']*["\']\s+property=["\']article:published_time["\']',
        r'<time[^>]+datetime=["\'](\d{4}-\d{2}-\d{2})',
    ]
    for pattern in patterns:
        match = re.search(pattern, raw_html)
        if match:
            try:
                return datetime.strptime(match.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
    return None


def fetch_truth_page(url):
    """מוריד כתבה. מחזיר (טקסט נקי, תאריך פרסום). אם נכשל: ("", None)."""
    try:
        r = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "he-IL,he;q=0.9"},
            timeout=25,
            allow_redirects=True
        )
    except Exception as e:
        print(f"Truth fetch error for {url}: {e}")
        return "", None

    if r.status_code != 200:
        print(f"Truth fetch status {r.status_code} for {url}")
        return "", None

    raw_html = r.content.decode("utf-8", errors="ignore")[:1500000]
    pub_date = extract_publish_date(raw_html)

    cleaned = re.sub(r'(?is)<(script|style|noscript)[^>]*>.*?</\1>', ' ', raw_html)
    cleaned = re.sub(r'(?s)<[^>]+>', ' ', cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned, pub_date


def surname_of(speaker):
    parts = normalize_for_match(speaker).split()
    return parts[-1] if parts else ""


def verify_truth_quote(item):
    """בודק בקוד שהציטוט באמת מופיע בכתבה, ליד שם הדובר. מחזיר dict מאומת או None."""
    if not isinstance(item, dict):
        return None

    quote = (item.get("quote") or "").strip()
    speaker = (item.get("speaker") or "").strip()
    url = (item.get("url") or "").strip()

    word_count = len(quote.split())
    if word_count < 5 or word_count > 40:
        print("Truth verify: quote length out of range.")
        return None
    if len(speaker.split()) < 2 or not url.startswith("http"):
        print("Truth verify: missing full speaker name or URL.")
        return None

    page_text, pub_date = fetch_truth_page(url)
    if not page_text:
        return None

    page_norm = normalize_for_match(page_text)
    quote_norm = normalize_for_match(quote)
    pos = page_norm.find(quote_norm)
    if pos == -1:
        print(f"Truth verify: quote NOT found in {url}")
        return None

    surname = surname_of(speaker)
    window = page_norm[max(0, pos - 1500): pos + len(quote_norm) + 1500]
    if len(surname) < 2 or surname not in window:
        print(f"Truth verify: speaker name not near the quote in {url}")
        return None

    return {"speaker": speaker, "quote": quote, "url": url, "date": pub_date}


def has_banned_words(text):
    return any(word in text for word in TRUTH_BANNED_WORDS)


def speak_date(d):
    return f"בתאריך {d.day} ב{HEB_MONTHS[d.month]} {d.year}"


def is_recent(d, today):
    """האם התאריך בשלושת הימים האחרונים (עם מרווח קטן לשעון)."""
    return d is not None and -1 <= (today - d).days <= 3


def build_truth_text(data, now_il):
    """מאמת את מה שהמודל החזיר ומרכיב את טקסט הקטע. מחזיר (טקסט, רשימת קישורים) או None."""
    if not isinstance(data, dict):
        return None

    mode = data.get("mode")
    if mode not in ("contradiction", "two_sides"):
        print(f"Truth segment: model returned mode={mode}.")
        return None

    headline = (data.get("headline") or "").strip().rstrip(".")
    difference = (data.get("difference") or "").strip().rstrip(".")

    if not headline or has_banned_words(headline):
        print("Truth segment: bad or missing headline.")
        return None
    if has_banned_words(difference):
        difference = ""

    verified = []
    for q in (data.get("quotes") or [])[:3]:
        v = verify_truth_quote(q)
        if v:
            verified.append(v)

    today = now_il.date()

    if mode == "contradiction":
        if len(verified) != 2:
            print("Truth segment: contradiction needs two verified quotes.")
            return None

        a, b = verified
        if surname_of(a["speaker"]) != surname_of(b["speaker"]):
            print("Truth segment: the two quotes are not from the same speaker.")
            return None
        if a["date"] is None or b["date"] is None:
            print("Truth segment: missing publish date on a source.")
            return None

        first, second = sorted(verified, key=lambda v: v["date"])
        if (second["date"] - first["date"]).days < 7:
            print("Truth segment: quotes are less than a week apart.")
            return None
        if not is_recent(second["date"], today):
            print("Truth segment: the recent quote is not from the last few days.")
            return None

        parts = [
            "האמת שמאחורי הפוליטיקה.",
            f"{headline}.",
            f"{speak_date(first['date'])} נאמר מפי {first['speaker']}: {first['quote']}.",
            f"ואילו {speak_date(second['date'])} נאמר מפי {second['speaker']}: {second['quote']}.",
        ]
        used = [first, second]

    else:
        fresh = [v for v in verified if is_recent(v["date"], today)]
        distinct = []
        seen_names = set()
        for v in fresh:
            name = surname_of(v["speaker"])
            if name not in seen_names:
                seen_names.add(name)
                distinct.append(v)
        if len(distinct) < 2:
            print("Truth segment: two_sides needs two recent quotes from different speakers.")
            return None

        parts = [
            "האמת שמאחורי הפוליטיקה.",
            f"{headline}.",
            "הנה מה שנאמר בנושא בימים האחרונים.",
            f"{speak_date(distinct[0]['date'])} נאמר מפי {distinct[0]['speaker']}: {distinct[0]['quote']}.",
            f"מנגד, {speak_date(distinct[1]['date'])} נאמר מפי {distinct[1]['speaker']}: {distinct[1]['quote']}.",
        ]
        if len(distinct) >= 3:
            parts.append(
                f"ועוד, {speak_date(distinct[2]['date'])} נאמר מפי {distinct[2]['speaker']}: {distinct[2]['quote']}."
            )
        used = distinct[:3]

    if difference:
        parts.append(f"{difference}.")
    parts.append("אנחנו נמשיך לבדוק את העובדות שמאחורי הכותרות.")

    final_text = "\n\n".join(parts)
    if len(final_text) > 2500:
        print("Truth segment: text too long.")
        return None

    return final_text, [v["url"] for v in used]


def collect_truth_headlines(now_il):
    """אוסף כותרות מהיממה האחרונה כדי שהמודל יבחר נושא."""
    headlines = []
    seen_titles = set()

    for source in TRUTH_HEADLINE_SOURCES:
        try:
            feed = feedparser.parse(source, agent=USER_AGENT)
        except Exception as e:
            print(f"Truth RSS error: {e}")
            continue

        for item in feed.entries[:15]:
            if hasattr(item, "published_parsed") and item.published_parsed:
                published = datetime(*item.published_parsed[:6], tzinfo=timezone.utc).astimezone(TIMEZONE)
                if (now_il - published).total_seconds() > 36 * 3600:
                    continue

            title = getattr(item, "title", "").strip()
            title = re.sub(r'<.*?>', '', title)
            title = re.sub(r'\s*-\s*[^\-]+\s*$', '', title).strip()

            if len(title) < 15 or title in seen_titles:
                continue

            seen_titles.add(title)
            headlines.append(title)

    return headlines[:60]


def truth_research(client, headlines, now_il, only_two_sides=False):
    """שולח את הכותרות ל-Gemini (עם חיפוש באינטרנט) ומחזיר את ה-JSON שלו."""
    prompt = (
        TRUTH_PROMPT
        .replace("__TODAY__", now_il.strftime("%d.%m.%Y"))
        .replace("__HEADLINES__", "\n".join(f"- {h}" for h in headlines))
    )
    if only_two_sides:
        prompt += "\nהפעם החזר רק את המצב two_sides או none."

    retry_delays = [10, 30]
    for attempt in range(len(retry_delays) + 1):
        try:
            response = client.models.generate_content(
                model=TRUTH_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.2,
                ),
            )
            data = parse_json_block(response.text)
            if data:
                return data
            print("Truth research: could not read JSON from the model.")
            return None
        except Exception as e:
            print(f"Truth research attempt {attempt + 1} failed: {e}")
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])

    return None


def collect_truth_items(now_il):
    """אוסף כותרות מהימים האחרונים עם מספר, תאריך וקישור (למצב שבלי חיפוש)."""
    items = []
    seen_titles = set()

    for source in TRUTH_HEADLINE_SOURCES:
        try:
            feed = feedparser.parse(source, agent=USER_AGENT)
        except Exception as e:
            print(f"Truth RSS error: {e}")
            continue

        for entry in feed.entries[:25]:
            if not (hasattr(entry, "published_parsed") and entry.published_parsed):
                continue
            published = datetime(*entry.published_parsed[:6], tzinfo=timezone.utc).astimezone(TIMEZONE)
            if (now_il - published).total_seconds() > 4 * 24 * 3600:
                continue

            title = getattr(entry, "title", "").strip()
            title = re.sub(r'<.*?>', '', title)
            title = re.sub(r'\s+-\s+[^\-"\u201c\u201d\u05f4]{2,40}\s*$', '', title).strip()

            if len(title) < 15 or title in seen_titles:
                continue

            seen_titles.add(title)
            items.append({
                "id": len(items) + 1,
                "date": published.date(),
                "title": title,
                "link": getattr(entry, "link", ""),
            })

    return items[:80]


def verify_headline_quote(q, items_by_id):
    """בודק שהציטוט מופיע בתוך מרכאות בכותרת עצמה, ליד שם הדובר. מחזיר dict מאומת או None."""
    if not isinstance(q, dict):
        return None

    try:
        item = items_by_id.get(int(q.get("id")))
    except (TypeError, ValueError):
        item = None
    if not item:
        print("Truth headline verify: unknown headline id.")
        return None

    quote = (q.get("quote") or "").strip()
    speaker = (q.get("speaker") or "").strip()

    word_count = len(quote.split())
    if word_count < 3 or word_count > 40:
        print("Truth headline verify: quote length out of range.")
        return None
    if len(speaker.split()) < 2:
        print("Truth headline verify: need the full speaker name.")
        return None

    quote_norm = normalize_for_match(quote)
    segments = re.findall(r'["\u201c\u201d\u201e\u05f4\u00ab\u00bb]([^"\u201c\u201d\u201e\u05f4\u00ab\u00bb]{6,300})["\u201c\u201d\u201e\u05f4\u00ab\u00bb]', item["title"])
    if not any(quote_norm and quote_norm in normalize_for_match(seg) for seg in segments):
        print("Truth headline verify: quote is not inside quotation marks in the headline.")
        return None

    surname = surname_of(speaker)
    if len(surname) < 2 or surname not in normalize_for_match(item["title"]):
        print("Truth headline verify: speaker name is not in the headline.")
        return None

    return {"speaker": speaker, "quote": quote, "date": item["date"], "url": item["link"]}


def build_headline_truth_text(data, items, now_il):
    """מאמת ומרכיב קטע 'שני צדדים' מציטוטים שמופיעים בכותרות. מחזיר (טקסט, קישורים) או None."""
    if not isinstance(data, dict) or data.get("mode") != "two_sides":
        print(f"Truth segment (headlines mode): model returned mode={data.get('mode') if isinstance(data, dict) else None}.")
        return None

    headline = (data.get("headline") or "").strip().rstrip(".")
    difference = (data.get("difference") or "").strip().rstrip(".")

    if not headline or has_banned_words(headline):
        print("Truth segment (headlines mode): bad or missing headline.")
        return None
    if has_banned_words(difference):
        difference = ""

    by_id = {item["id"]: item for item in items}
    today = now_il.date()

    distinct = []
    seen_names = set()
    for q in (data.get("quotes") or [])[:3]:
        v = verify_headline_quote(q, by_id)
        if not v or not is_recent(v["date"], today):
            continue
        name = surname_of(v["speaker"])
        if name in seen_names:
            continue
        seen_names.add(name)
        distinct.append(v)

    if len(distinct) < 2:
        print("Truth segment (headlines mode): fewer than two verified quotes from different speakers.")
        return None

    parts = [
        "האמת שמאחורי הפוליטיקה.",
        f"{headline}.",
        "הנה מה שצוטט בנושא בכותרות בימים האחרונים.",
        f"{speak_date(distinct[0]['date'])} נאמר מפי {distinct[0]['speaker']}: {distinct[0]['quote']}.",
        f"ואילו {speak_date(distinct[1]['date'])} נאמר מפי {distinct[1]['speaker']}: {distinct[1]['quote']}.",
    ]
    if len(distinct) >= 3:
        parts.append(
            f"ועוד, {speak_date(distinct[2]['date'])} נאמר מפי {distinct[2]['speaker']}: {distinct[2]['quote']}."
        )
    if difference:
        parts.append(f"{difference}.")
    parts.append("אנחנו נמשיך לבדוק את העובדות שמאחורי הכותרות.")

    final_text = "\n\n".join(parts)
    if len(final_text) > 2500:
        print("Truth segment (headlines mode): text too long.")
        return None

    return final_text, [v["url"] for v in distinct if v["url"]]


def truth_from_headlines(client, now_il):
    """מצב שבלי חיפוש בגוגל: בונה את הקטע מציטוטים שמופיעים בכותרות."""
    items = collect_truth_items(now_il)
    if len(items) < 8:
        print("Truth segment (headlines mode): not enough headlines.")
        return None

    lines = "\n".join(f"{it['id']}. [{it['date']:%d.%m.%Y}] {it['title']}" for it in items)
    prompt = (
        TRUTH_HEADLINES_PROMPT
        .replace("__TODAY__", now_il.strftime("%d.%m.%Y"))
        .replace("__ITEMS__", lines)
    )

    data = None
    retry_delays = [10, 30]
    for attempt in range(len(retry_delays) + 1):
        try:
            response = client.models.generate_content(
                model=TRUTH_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(temperature=0.1),
            )
            data = parse_json_block(response.text)
            break
        except Exception as e:
            print(f"Truth headlines attempt {attempt + 1} failed: {e}")
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])

    if not data:
        print("Truth segment (headlines mode): no usable answer from the model.")
        return None

    return build_headline_truth_text(data, items, now_il)


def run_truth_segment(now_il):
    """קטע יומי: מחקר, אימות בקוד, והעלאה לשלוחה 2."""

    force = os.environ.get("TRUTH_FORCE") == "1"
    dry_run = os.environ.get("TRUTH_DRY_RUN") == "1"

    if now_il.hour != 14 and not force:
        return

    token = os.environ.get("YEMOT_TOKEN", "")
    api_key = os.environ.get("GEMINI_API_KEY", "")

    if not api_key or (not token and not dry_run):
        print("Truth segment skipped: missing API keys.")
        return

    date_tag = now_il.strftime("%Y%m%d")
    marker_name = f"truth_{date_tag}.txt"

    list_url = "https://www.call2all.co.il/ym/api/GetIVR2Dir"
    upload_url = "https://www.call2all.co.il/ym/api/UploadFile"

    mp3_name = "truth_segment.mp3"
    wav_name = "truth_segment.wav"

    try:
        files_data = {}

        if not dry_run:
            # בדיקה אם כבר נוצר קטע היום
            response = requests.post(
                list_url,
                data={"token": token, "path": "ivr2:/3/"},
                timeout=30
            )
            response.raise_for_status()

            files_data = response.json()
            existing_files = [
                f.get("name", "") for f in files_data.get("files", [])
            ]

            if marker_name in existing_files:
                print("Truth segment already uploaded today.")
                return

        client = genai.Client(api_key=api_key)
        result = None

        # מצב עם חיפוש בגוגל (רק אם הוגדר TRUTH_USE_SEARCH = True)
        if TRUTH_USE_SEARCH:
            headlines = collect_truth_headlines(now_il)
            if len(headlines) >= 5:
                # ניסיון ראשון: סתירה או שני צדדים. ניסיון שני: שני צדדים בלבד.
                for only_two_sides in (False, True):
                    data = truth_research(client, headlines, now_il, only_two_sides)
                    if not data:
                        continue
                    result = build_truth_text(data, now_il)
                    if result:
                        break

        # מצב שבלי חיפוש: ציטוטים מתוך הכותרות
        if not result:
            result = truth_from_headlines(client, now_il)

        if not result:
            print("Truth segment: no verified material today. Nothing uploaded.")
            return

        final_text, urls = result
        print("Truth segment text:\n" + final_text)
        print("Truth segment sources: " + ", ".join(urls))

        if dry_run:
            print("Truth segment dry run - nothing uploaded.")
            return

        # יצירת קובץ שמע
        asyncio.run(create_tts(final_text, mp3_name))

        audio = AudioSegment.from_mp3(mp3_name)
        audio = audio.set_frame_rate(8000)
        audio = audio.set_channels(1)
        audio = audio.set_sample_width(2)
        audio.export(wav_name, format="wav")

        # מציאת המספר הבא בשלוחה 2
        max_number = 0

        for file in files_data.get("files", []):
            name = file.get("name", "")
            match = re.match(r"^(\d+)\.wav$", name, re.IGNORECASE)

            if match:
                max_number = max(max_number, int(match.group(1)))

        new_number = str(max_number + 1).zfill(3)

        with open(wav_name, "rb") as audio_file:
            upload_response = requests.post(
                upload_url,
                files={"file": audio_file},
                data={
                    "token": token,
                    "path": f"ivr2:/3/{new_number}.wav",
                    "convertAudio": "1"
                },
                timeout=60
            )

        upload_response.raise_for_status()
        upload_data = upload_response.json()

        if upload_data.get("responseStatus") != "OK":
            raise RuntimeError(f"Yemot upload failed: {upload_data}")

        # סימון שהתהליך כבר בוצע היום. בקובץ נשמרים גם הטקסט והמקורות (לתיעוד).
        marker_content = final_text + "\n\n" + "\n".join(urls)
        marker_response = requests.post(
            upload_url,
            files={"file": (marker_name, marker_content.encode("utf-8"))},
            data={
                "token": token,
                "path": f"ivr2:/3/{marker_name}"
            },
            timeout=30
        )

        marker_response.raise_for_status()

        print(f"Truth segment uploaded successfully: 2/{new_number}.wav")

    except Exception as e:
        print(f"Truth segment failed: {e}")

    finally:
        for filename in [mp3_name, wav_name]:
            if os.path.exists(filename):
                os.remove(filename)


# ===========================
# סקר שבועי (שלוחה 3) והימור שבועי (שלוחה 4)
# ===========================
# POLLS_LIVE = True: הסקר וההימור באמת עולים לימות המשיח.
# (False = רק כתיבה ללוג של מה שהיה קורה, בלי לשנות כלום בימות המשיח.)
POLLS_LIVE = True

# כמה סקרים/הימורים פעילים בכל שלוחה (הישנים יוסרו מהרשימה, התיקיות שלהם נשארות)
POLLS_KEEP_ACTIVE = 3          # הימורים: כמה נשארים ברשימה
POLLS_CLOSED_EXTRA = ["Q{n}_hearing=tfr"]   # שורות נוספות לכל סקר/הימור סגור: אחרי "הסקר הסתיים" יושמע תפריט (תוצאות / שאלה / יציאה)
POLLS_OPEN_LAST = 5            # סקרים: כל הסקרים נשארים ברשימה, אבל רק N האחרונים פתוחים להצבעה
                               # (לשאר נכתב Q{n}_end=yes: "סקר זה הסתיים" ואז תוצאות)

POLLS_MODEL = "gemini-3.5-flash-lite"

# שם תיקיית הסקר = קידומת + מספר. אצלך התיקיות נקראות 1, 2, 3... לכן הקידומת ריקה.
POLLS_FOLDER_PREFIX = ""

# False = יצירת הסקר וההימור בלי חיפוש בגוגל (לא צורך את מכסת ה-Search grounding, שאצלך נגמרה).
# True = עם חיפוש בגוגל (דורש מכסת חיפוש בחשבון Gemini).
POLLS_USE_SEARCH = False

# True = להריץ את הסקר וההימור מיד בריצה הבאה, לבדיקה. בשימוש רגיל להשאיר False.
POLLS_TEST_NOW = False
POLL_EXT = "8"   # שלוחת הסקרים (בימות)
BET_EXT = "9"    # שלוחת ההימורים (בימות)

# מיפוי בין מזהה השלוחה בתוך הקוד לבין מספר השלוחה בימות המשיח.
# בקוד: 1 חדשות, 2 תמונת מצב, 5 מזג אוויר, 6 תחבורה, 7 נדל"ן, 8 רמת שלמה.
# בימות: 1 חדשות, 2 תמונת מצב, 3 האמת שמאחורי הפוליטיקה, 4 מזג אוויר, 6 תחבורה, 7 נדל"ן ושכונה (שתי מהדורות באותה שלוחה), 8 סקרים, 9 הימורים.
YEMOT_FOLDER = {"1": "1", "2": "2", "5": "4", "6": "6", "7": "7", "8": "7"}


def yf(folder):
    return YEMOT_FOLDER.get(str(folder), str(folder))


# רמת שלמה: ידיעת שכונה נכללת רק אם הטקסט מזכיר את רמת שלמה או רחוב שוודאי נמצא בה.
# אפשר להוסיף כאן עוד שמות רחובות שאתה בטוח שנמצאים ברמת שלמה.
RAMAT_SHLOMO_STREETS = ["רמת שלמה", "רמת-שלמה", "הרב ברים", "הרב פטאל", "ברכת אברהם", "משטפנשט", "שטפנשט"]


def ramat_shlomo_ok(text):
    t = re.sub(r"\s+", " ", text or "")
    return any(name in t for name in RAMAT_SHLOMO_STREETS)

# שמות קובצי השמע בתיקיית כל סקר/הימור. לחזרה לשמות הישנים: {"Q": "Q", "A": "A", "B": "B", "C": "C"}
POLL_FILE_NAMES = {"Q": "Q", "A": "A1", "B": "A2", "C": "A3"}

# שלוחה 6 (תחבורה): רק ידיעות שעוסקות בתנועה ובדרכים
TRAFFIC_KEYWORDS = [
    "כביש", "תנועה", "תאונה", "תאונת", "רכבת", "חסימ", "נחסם", "פקק", "עומס", "צומת", "גשר", "מחלף",
    "תחבורה", "נתיב", "אוטובוס", "נהג", "נהגים", "איילון", "מנהרה", "רק\"ל", "רכבת קלה", "מסילה",
    "אופנוע", "אופנוען", "רכב", "משאית", "פצוע", "הרוג", "נהרג", "נפגע", "הולך רגל", "מדרכה",
    "תחנה", "קו ", "קווים", "מטרו", "נתיבי איילון", "נתיבי ישראל", "מע\"צ", "דרך", "שביל", "חניה",
    "מוניות", "אופניים", "קורקינט", "נמל תעופה", "נתב\"ג", "טיסות",
]

YEMOT_API = "https://www.call2all.co.il/ym/api/"

POLL_HEADLINE_SOURCES = TRUTH_HEADLINE_SOURCES + [
    "https://news.google.com/rss/search?q=חדשות+היום&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=ביטחון+מדיניות&hl=he&gl=IL&ceid=IL:he",
    "https://news.google.com/rss/search?q=חברה+כלכלה&hl=he&gl=IL&ceid=IL:he",
]

# הימור לא יעסוק בפגיעה בבני אדם
BET_BANNED_WORDS = [
    "הרוג", "הרוגים", "נרצח", "יירצח", "ירצח", "ייהרג", "פיגוע",
    "מוות", "נפגעים", "אשפוז", "מחלה",
]

POLL_PROMPT = """
אתה עורך סקרים והימורי ניבוי (ללא כסף) לקו חדשות טלפוני בעברית. התאריך היום: __TODAY__.

להלן כותרות מהשבוע האחרון:
__HEADLINES__

השתמש בחיפוש באינטרנט כדי לבדוק מהם הנושאים המדוברים ביותר בישראל בשבעת הימים האחרונים,
ואיזה מהם עדיין אקטואלי היום.

צור שני פריטים, בשני נושאים שונים:

1. poll - סקר דעות: שאלה על נושא ציבורי אקטואלי, למשל "האם אתה תומך ב...".
   שלוש אפשרויות תשובה ניטרליות ומאוזנות (למשל תומך, מתנגד, אין לי דעה, או שלוש עמדות שונות).

2. bet - הימור ניבוי (בלי כסף): שאלה על אירוע עתידי שעדיין לא קרה והתוצאה שלו אינה ידועה היום.
   שלוש אפשרויות שאינן חופפות ומכסות את כל התוצאות האפשריות.
   בדוק בחיפוש שהאירוע עדיין לא התרחש ושהנושא עדיין רלוונטי היום.
   אסור הימור על אירוע שכבר קרה או שכבר הוכרע.

כללים:
- ניסוח ניטרלי, בלי מילים טעונות ובלי להכריע מראש.
- שאלה קצרה (עד 30 מילים), וכל אפשרות עד 10 מילים.
- אסור לשאול על אשמתו של אדם בשמו.
- בהימור: לא על פגיעה בבני אדם, הרוגים, פיגועים, מחלות או מוות של אדם. בלי כסף ובלי פרסים.
- הימנע מנושאי בידור, ספורט מקצועי, סמים, הימורים ורצח.
- אם אין נושא מתאים לאחד מהפריטים, החזר null באותו שדה.
- בהימור חובה evidence_url: כתובת של כתבה מהימים האחרונים שמראה שהאירוע עדיין לא התרחש,
  ו-evidence_summary: משפט קצר שמסביר זאת.

החזר JSON בלבד, בלי טקסט נוסף ובלי גדרות קוד, במבנה הבא:
{
  "poll": {"question": "שאלה", "options": ["אפשרות ראשונה", "אפשרות שנייה", "אפשרות שלישית"]},
  "bet": {"question": "שאלה", "options": ["אפשרות ראשונה", "אפשרות שנייה", "אפשרות שלישית"],
          "evidence_url": "https://...", "evidence_summary": "משפט קצר"}
}
"""


POLL_PROMPT_NO_SEARCH = """
אתה עורך סקרים והימורי ניבוי (ללא כסף) לקו חדשות טלפוני בעברית. התאריך היום: __TODAY__.

אין לך גישה לאינטרנט. להלן כותרות מהשבוע האחרון, וכל כותרת מסומנת בתאריך הפרסום שלה:
__HEADLINES__

בחר את הנושאים רק לפי הכותרות האלה. נושא "מדובר ביותר" הוא נושא שמופיע בכמה שיותר כותרות.

צור שני פריטים, בשני נושאים שונים:

1. poll - סקר דעות: שאלה על נושא ציבורי אקטואלי, למשל "האם אתה תומך ב...".
   שלוש אפשרויות תשובה ניטרליות ומאוזנות (למשל תומך, מתנגד, אין לי דעה, או שלוש עמדות שונות).

2. bet - הימור ניבוי (בלי כסף): שאלה על אירוע עתידי שעדיין לא קרה והתוצאה שלו אינה ידועה.
   שלוש אפשרויות שאינן חופפות ומכסות את כל התוצאות האפשריות.
   הנושא חייב להופיע בכותרות מארבעת הימים האחרונים, והכותרות חייבות להראות שהאירוע עדיין צפוי או תלוי ועומד.
   אסור הימור על אירוע שכבר קרה או שכבר הוכרע לפי הכותרות.

כללים:
- ניסוח ניטרלי, בלי מילים טעונות ובלי להכריע מראש.
- שאלה קצרה (עד 30 מילים), וכל אפשרות עד 10 מילים.
- אסור לשאול על אשמתו של אדם בשמו.
- בהימור: לא על פגיעה בבני אדם, הרוגים, פיגועים, מחלות או מוות של אדם. בלי כסף ובלי פרסים.
- הימנע מנושאי בידור, ספורט מקצועי, סמים, הימורים ורצח.
- אל תשתמש בידע שלא מופיע בכותרות.
- אם אין נושא מתאים לאחד מהפריטים, החזר null באותו שדה.
- בהימור חובה evidence_headline: העתק מדויק, תו אחר תו, של כותרת אחת מהרשימה (כולל התאריך בסוגריים מרובעים בתחילתה),
  מהימים האחרונים, שמראה שהאירוע עדיין צפוי.

החזר JSON בלבד, בלי טקסט נוסף ובלי גדרות קוד, במבנה הבא:
{
  "poll": {"question": "שאלה", "options": ["אפשרות ראשונה", "אפשרות שנייה", "אפשרות שלישית"]},
  "bet": {"question": "שאלה", "options": ["אפשרות ראשונה", "אפשרות שנייה", "אפשרות שלישית"],
          "evidence_headline": "[29.11.2026] כותרת מהרשימה"}
}
"""


def collect_week_headlines(now_il):
    """אוסף כותרות מ-8 הימים האחרונים כדי שהמודל יבחר נושאים."""
    headlines = []
    seen_titles = set()

    for source in POLL_HEADLINE_SOURCES:
        try:
            feed = feedparser.parse(source, agent=USER_AGENT)
        except Exception as e:
            print(f"Poll RSS error: {e}")
            continue

        for item in feed.entries[:30]:
            if not (hasattr(item, "published_parsed") and item.published_parsed):
                continue
            published = datetime(*item.published_parsed[:6], tzinfo=timezone.utc).astimezone(TIMEZONE)
            if (now_il - published).total_seconds() > 8 * 24 * 3600:
                continue

            title = getattr(item, "title", "").strip()
            title = re.sub(r'<.*?>', '', title)
            title = re.sub(r'\s*-\s*[^\-]+\s*$', '', title).strip()

            if len(title) < 15 or title in seen_titles:
                continue

            seen_titles.add(title)
            headlines.append(f"[{published:%d.%m.%Y}] {title}")

    return headlines[:80]


def poll_research(client, headlines, now_il):
    """שולח ל-Gemini (עם חיפוש באינטרנט) ומחזיר JSON עם סקר והימור."""
    prompt = (
        (POLL_PROMPT if POLLS_USE_SEARCH else POLL_PROMPT_NO_SEARCH)
        .replace("__TODAY__", now_il.strftime("%d.%m.%Y"))
        .replace("__HEADLINES__", "\n".join(f"- {h}" for h in headlines))
    )

    config_args = {"temperature": 0.3}
    if POLLS_USE_SEARCH:
        config_args["tools"] = [types.Tool(google_search=types.GoogleSearch())]

    retry_delays = [10, 30]
    for attempt in range(len(retry_delays) + 1):
        try:
            response = client.models.generate_content(
                model=POLLS_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(**config_args),
            )
            data = parse_json_block(response.text)
            if data:
                return data
            print("Poll research: could not read JSON from the model.")
            return None
        except Exception as e:
            print(f"Poll research attempt {attempt + 1} failed: {e}")
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])

    return None


def validate_poll_item(item, now_il, is_bet, headlines=None):
    """בודק שהסקר/ההימור תקינים. מחזיר {"question", "options"} או None."""
    if not isinstance(item, dict):
        return None

    question = (item.get("question") or "").strip()
    options = [str(o).strip().rstrip(".") for o in (item.get("options") or [])]

    if not question or len(options) != 3 or any(not o for o in options):
        print("Poll validate: need a question and exactly three options.")
        return None
    if len(set(options)) != 3:
        print("Poll validate: options are not distinct.")
        return None
    if len(question.split()) > 40 or any(len(o.split()) > 14 for o in options):
        print("Poll validate: text too long.")
        return None

    all_text = question + " " + " ".join(options)
    if has_banned_words(all_text):
        print("Poll validate: banned word found.")
        return None

    if is_bet:
        if any(word in all_text for word in BET_BANNED_WORDS):
            print("Bet validate: topic involves harm to people.")
            return None

        if POLLS_USE_SEARCH:
            url = (item.get("evidence_url") or "").strip()
            if not url.startswith("http"):
                print("Bet validate: no evidence URL.")
                return None

            page_text, pub_date = fetch_truth_page(url)
            if not page_text or not is_recent(pub_date, now_il.date()):
                print("Bet validate: evidence page missing or not recent.")
                return None
        else:
            # בלי חיפוש: חובה כותרת מהרשימה, מהימים האחרונים, שמראה שהנושא חי
            evidence = (item.get("evidence_headline") or "").strip()
            if not evidence or evidence not in (headlines or []):
                print("Bet validate: evidence headline is not one of the provided headlines.")
                return None
            m = re.match(r'^\[(\d{2}\.\d{2}\.\d{4})\]', evidence)
            try:
                evidence_date = datetime.strptime(m.group(1), "%d.%m.%Y").date() if m else None
            except ValueError:
                evidence_date = None
            if not is_recent(evidence_date, now_il.date()):
                print("Bet validate: evidence headline is not recent.")
                return None

    return {"question": question, "options": options}


def build_poll_audio_texts(item):
    """הטקסטים לארבעת קובצי השמע: Q (שאלה + כל האפשרויות), ו-A, B, C (כל אפשרות לבד)."""
    question = item["question"].strip()
    if question[-1] not in "?.!":
        question += "?"
    o = item["options"]
    spoken = (
        f"{question} לאפשרות {o[0]} הקש 1. "
        f"לאפשרות {o[1]} הקש 2. "
        f"לאפשרות {o[2]} הקש 3."
    )
    return {"Q": spoken, "A": o[0], "B": o[1], "C": o[2]}


def yemot_list_names(token, path):
    """רשימת שמות הקבצים והתיקיות בשלוחה."""
    try:
        res = requests.post(
            YEMOT_API + "GetIVR2Dir",
            data={"token": token, "path": path},
            timeout=30
        ).json()
    except Exception as e:
        print(f"Yemot list error for {path}: {e}")
        return []

    names = []
    if isinstance(res, dict):
        for value in res.values():
            if isinstance(value, list):
                for entry in value:
                    if isinstance(entry, dict) and entry.get("name"):
                        names.append(str(entry["name"]))
                    elif isinstance(entry, str):
                        names.append(entry)
    return names


def yemot_download_text(token, path):
    try:
        r = requests.get(
            YEMOT_API + "DownloadFile",
            params={"token": token, "path": path},
            timeout=30
        )
        if r.status_code != 200:
            print(f"Yemot download status {r.status_code} for {path}")
            return None
        text = r.content.decode("utf-8", errors="ignore")
        if text.lstrip().startswith("{") and '"responseStatus"' in text[:300]:
            print(f"Yemot download error for {path}: {text[:200]}")
            return None
        return text
    except Exception as e:
        print(f"Yemot download error for {path}: {e}")
        return None


def yemot_upload_bytes(token, path, filename, content, convert_audio=False):
    data = {"token": token, "path": path}
    if convert_audio:
        data["convertAudio"] = "1"
    try:
        r = requests.post(
            YEMOT_API + "UploadFile",
            files={"file": (filename, content)},
            data=data,
            timeout=60
        )
        res = r.json()
        if res.get("responseStatus") == "OK":
            return True
        print(f"Yemot upload failed for {path}: {res}")
    except Exception as e:
        print(f"Yemot upload error for {path}: {e}")
    return False


def yemot_create_dir(token, path):
    try:
        r = requests.get(
            YEMOT_API + "CreateIVR2Dir",
            params={"token": token, "path": path},
            timeout=30
        )
        print(f"CreateIVR2Dir {path}: {r.text[:200]}")
    except Exception as e:
        print(f"CreateIVR2Dir error for {path}: {e}")


def tts_to_wav_bytes(text, tag):
    mp3_name = f"poll_{tag}.mp3"
    wav_name = f"poll_{tag}.wav"
    try:
        asyncio.run(create_tts(text, mp3_name))
        audio = AudioSegment.from_mp3(mp3_name)
        audio = audio.set_frame_rate(8000).set_channels(1).set_sample_width(2)
        audio.export(wav_name, format="wav")
        with open(wav_name, "rb") as f:
            return f.read()
    finally:
        for filename in (mp3_name, wav_name):
            if os.path.exists(filename):
                os.remove(filename)


def build_new_ini(ini_text, new_n, keep_active, open_last=None, restore=()):
    """מוסיף את שאלה מספר new_n ל-ext.ini של שלוחת הסקר. מחזיר טקסט חדש או None."""
    newline = "\r\n" if "\r\n" in ini_text else "\n"
    lines = ini_text.splitlines()

    numbers_idx = None
    old_numbers = []
    for i, line in enumerate(lines):
        m = re.match(r'^\s*seker_questions_numbers\s*=\s*(.*?)\s*$', line)
        if m:
            numbers_idx = i
            old_numbers = [x.strip() for x in m.group(1).split(".") if x.strip()]
            break

    if numbers_idx is None:
        print("ext.ini: seker_questions_numbers line not found.")
        return None

    # החדש בתחילת הרשימה, כדי שיושמע ראשון. נשארים האחרונים בלבד
    old_sorted = sorted(old_numbers, key=lambda x: int(x) if x.isdigit() else -1, reverse=True)
    if open_last:
        # סקרים: כל הסקרים שיש להם הגדרות נשארים ברשימה (כולל כאלה שהוסרו בעבר)
        old_sorted = sorted(set(old_sorted) | {str(x) for x in restore}, key=lambda x: int(x) if x.isdigit() else -1, reverse=True)
    new_numbers = [str(new_n)] + [x for x in old_sorted if x != str(new_n)]
    if keep_active and not open_last and len(new_numbers) > keep_active:
        new_numbers = new_numbers[:keep_active]

    out = list(lines)
    out[numbers_idx] = "seker_questions_numbers=" + ".".join(new_numbers)

    # שכפול ההגדרות של השאלה האחרונה הקיימת (Q2_... הופך ל-Q3_...)
    digits = [int(x) for x in old_numbers if x.isdigit()]
    clone = []
    if digits:
        prev = max(digits)
        for line in lines:
            m = re.match(rf'^\s*Q{prev}_(.+)$', line)
            if m:
                clone.append(f"Q{new_n}_{m.group(1)}")
    if not clone:
        clone = [f"Q{new_n}_key_ok=123"]

    insert_at = len(out)
    for i, line in enumerate(out):
        if re.match(r'^\s*Q\d+_', line):
            insert_at = i + 1
    out[insert_at:insert_at] = clone

    if open_last:
        # סגירת הסקרים שאינם בין N האחרונים, ופתיחת אלה שכן
        open_set = set(new_numbers[:open_last])
        out = [ln for ln in out if not re.match(r'^\s*Q\d+_end\s*=', ln)]
        closing = []
        for n in new_numbers[open_last:]:
            closing.append(f"Q{n}_end=yes")
            closing += [x.replace("{n}", str(n)) for x in POLLS_CLOSED_EXTRA]
        if POLLS_CLOSED_EXTRA:
            out = [ln for ln in out if not any(re.match(r'^\s*' + re.escape(x.replace("{n}", r"\d+").split("=")[0]).replace(r"\\d\+", r"\d+") + r'\s*=', ln) for x in POLLS_CLOSED_EXTRA)]
        pos = len(out)
        for i, line in enumerate(out):
            if re.match(r'^\s*Q\d+_', line):
                pos = i + 1
        out[pos:pos] = closing

    return newline.join(out) + newline


def publish_poll(token, ext, item, label, dry_run):
    """יוצר תיקיית סקר חדשה בשלוחה, מעלה 4 קבצי שמע ומעדכן את ext.ini."""
    names = yemot_list_names(token, f"ivr2:/{ext}/") if token else []
    ini_path = f"ivr2:/{ext}/ext.ini"
    ini_text = yemot_download_text(token, ini_path) if token else None

    if not ini_text or "seker_questions" not in ini_text:
        print(f"{label}: could not read a seker_questions ext.ini in extension {ext}. Skipping.")
        return False

    existing_numbers = []
    for name in names:
        m = re.match(rf'^{re.escape(POLLS_FOLDER_PREFIX)}(\d+)$', name)
        if m:
            existing_numbers.append(int(m.group(1)))
    m = re.search(r'seker_questions_numbers\s*=\s*([\d.]*)', ini_text)
    if m:
        existing_numbers += [int(x) for x in m.group(1).split(".") if x.isdigit()]

    new_n = (max(existing_numbers) if existing_numbers else 0) + 1
    folder_name = f"{POLLS_FOLDER_PREFIX}{new_n}"
    restore = [n for n in existing_numbers if re.search(rf'(?m)^\s*Q{n}_', ini_text)]
    new_ini = build_new_ini(ini_text, new_n, None, POLLS_OPEN_LAST, restore)
    if new_ini is None:
        return False

    texts = build_poll_audio_texts(item)

    print(f"--- {label}: extension {ext}, new folder {folder_name} ---")
    for key in ("Q", "A", "B", "C"):
        print(f"{key}.wav: {texts[key]}")
    print("ext.ini before:\n" + ini_text)
    print("ext.ini after:\n" + new_ini)

    if dry_run:
        print(f"{label}: dry run - nothing was changed in Yemot.")
        return True

    yemot_create_dir(token, f"ivr2:/{ext}/{folder_name}")

    for key in ("Q", "A", "B", "C"):
        wav_bytes = tts_to_wav_bytes(texts[key], f"{ext}_{key}")
        ok = yemot_upload_bytes(
            token, f"ivr2:/{ext}/{folder_name}/{POLL_FILE_NAMES[key]}.wav", f"{POLL_FILE_NAMES[key]}.wav",
            wav_bytes, convert_audio=True
        )
        if not ok:
            print(f"{label}: failed to upload {POLL_FILE_NAMES[key]}.wav - stopping before changing ext.ini.")
            return False

    # גיבוי ext.ini, עדכון, ובדיקה שהעדכון נקלט
    yemot_upload_bytes(token, f"ivr2:/{ext}/ext_backup.txt", "ext_backup.txt", ini_text.encode("utf-8"))

    if not yemot_upload_bytes(token, ini_path, "ext.ini", new_ini.encode("utf-8")):
        print(f"{label}: failed to update ext.ini.")
        return False

    check = yemot_download_text(token, ini_path)
    if check is None or check.replace("\r\n", "\n").strip() != new_ini.replace("\r\n", "\n").strip():
        print(f"{label}: ext.ini check failed - restoring the previous version.")
        yemot_upload_bytes(token, ini_path, "ext.ini", ini_text.encode("utf-8"))
        return False

    print(f"{label}: published as {folder_name} in extension {ext}.")
    return True


def run_weekly_polls(now_il, state):
    """כל שבוע בחצות שבין ראשון לשני: סקר לשלוחה 3 והימור לשלוחה 4, מנושאי השבוע."""
    force = POLLS_TEST_NOW or os.environ.get("POLLS_FORCE") == "1"

    # כל שבוע בחצות שבין יום ראשון ליום שני (יום שני בשעה 00:00)
    if not force and not (now_il.weekday() == 0 and now_il.hour == 0):
        return

    token = os.environ.get("YEMOT_TOKEN", "")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("Polls skipped: missing GEMINI_API_KEY.")
        return

    dry_run = not POLLS_LIVE
    if not dry_run and not token:
        print("Polls skipped: missing YEMOT_TOKEN.")
        return

    week_key = now_il.strftime("%G-W%V")
    if POLLS_LIVE and state.get("last_poll_week") == week_key:
        print("Weekly polls already published this week.")
        return

    try:
        headlines = collect_week_headlines(now_il)
        if len(headlines) < 10:
            print("Polls: not enough headlines.")
            return

        client = genai.Client(api_key=api_key)
        data = poll_research(client, headlines, now_il)
        if not data:
            print("Polls: no data from the model.")
            return

        poll = validate_poll_item(data.get("poll"), now_il, False, headlines)
        bet = validate_poll_item(data.get("bet"), now_il, True, headlines)

        published_any = False

        if poll:
            try:
                published_any = publish_poll(token, POLL_EXT, poll, "Poll", dry_run) or published_any
            except Exception as e:
                print(f"Poll publish failed: {e}")
        else:
            print("Polls: no valid poll this week.")

        if bet:
            try:
                published_any = publish_poll(token, BET_EXT, bet, "Bet", dry_run) or published_any
            except Exception as e:
                print(f"Bet publish failed: {e}")
        else:
            print("Polls: no valid bet this week.")

        if published_any and POLLS_LIVE:
            state["last_poll_week"] = week_key
            save_state(state)

    except Exception as e:
        print(f"Weekly polls failed: {e}")


def main():
    old_news = load_history()
    old_news_set = set(old_news)
    now_il = datetime.now(TIMEZONE)

    # שעות הפעלה מוגדרות לכל שלוחה (None = רץ בכל שעה)
    SCHEDULED_HOURS = {
        "1": None,              # שעה-שעה (רציף)
        "5": [0, 7, 14, 19],      # רמת שלמה: 4 פעמים ביום בלבד
        "6": [0, 7, 14, 19],
        "7": [0, 7, 14, 19],
        "8": [0, 7, 14, 19]
    }

    # חלון איסוף מורחב לשלוחה 1 בשעות המהדורות המרכזיות
    extended_windows_folder_1 = {
        7: 7 * 3600,   # מהדורת בוקר
        14: 7 * 3600,  # מהדורת צהריים
        19: 5 * 3600,  # מהדורת ערב
        0: 17 * 3600   # מהדורת חצות
    }

    state = load_state()

    # אם זו השבת - עוצרים את הריצה, ורושמים שדילגנו
    if is_shabbat_time(now_il):
        print("Shabbat mode active - skipping regular news run.")
        state["skipped_for_shabbat"] = True
        save_state(state)
        return

    # האם זו המהדורה הראשונה אחרי שבת?
    first_after_shabbat = state.get("skipped_for_shabbat", False)

    # האם זו המהדורה האחרונה לפני שבת? (בעוד שעה כבר שבת)
    last_before_shabbat = is_shabbat_time(now_il + timedelta(hours=1))

    # קטע יומי: האמת שמאחורי הפוליטיקה
    run_truth_segment(now_il)

    # סקר שבועי והימור שבועי (בחצות שבין ראשון לשני)
    run_weekly_polls(now_il, state)
    
    for folder, category in categories.items():
        # בדיקה אם השלוחה מתוכננת לרוץ בשעה הנוכחית
        allowed_hours = SCHEDULED_HOURS.get(str(folder))
        if allowed_hours is not None and now_il.hour not in allowed_hours:
            print(f"Skipping folder {folder} ({category['name']}) - not scheduled for hour {now_il.hour}")
            continue

        

        raw_items = []
        new_fingerprints = []
        seen = set()
        keywords = category.get("keywords", [])

        # קביעת טווח זמנים לאיסוף ידיעות
        if str(folder) == "1":
            max_age = extended_windows_folder_1.get(now_il.hour, 3600)

            # המהדורה הראשונה אחרי שבת: אוספים מאז המהדורה האחרונה שעלתה
            if first_after_shabbat and state.get("last_edition_ts"):
                try:
                    last_ts = datetime.fromisoformat(state["last_edition_ts"])
                    gap = (now_il - last_ts).total_seconds()
                    max_age = max(max_age, min(gap, 36 * 3600))
                except Exception as e:
                    print(f"Could not read last edition time: {e}")
        else:
            max_age = category.get("max_age_seconds", 21600)

        # סריקת מקורות השלוחה
        for source in category["sources"]:
            try:
                feed = feedparser.parse(source, agent=USER_AGENT)
            except Exception as e:
                print(f"Error parsing {source}: {e}")
                continue

            for item in feed.entries[:30]:
                if hasattr(item, "published_parsed") and item.published_parsed:
                    published = datetime(*item.published_parsed[:6], tzinfo=timezone.utc)
                    israel_time = published.astimezone(TIMEZONE)
                else:
                    israel_time = now_il

                age_seconds = (now_il - israel_time).total_seconds()
                if age_seconds > max_age or age_seconds < -300:
                    continue

                original_title = item.title.strip()
                clean_title = re.sub(r'\s*-\s*[^\-]+\s*$', '', original_title)
                clean_title = re.sub(r'<.*?>|[A-Za-z]+', '', clean_title)

                link = getattr(item, "link", "")
                summary = getattr(item, "summary", getattr(item, "content", [{}])[0].get("value", ""))
                summary = re.sub(r'<.*?>|[A-Za-z]+', '', summary)

                clean_title_fmt = clean_text_for_tts(clean_title)
                clean_summary_fmt = clean_text_for_tts(summary)

                if len(clean_summary_fmt) < 15:
                    news_content = clean_title_fmt
                else:
                    news_content = clean_summary_fmt

                news_content = clean_text_for_tts(news_content)
                if not news_content or len(news_content) < 10:
                    continue

                # סינון לפי מילות מפתח במידה ובלוק המילות מפתח מוגדר
                if keywords:
                    found_keyword = any(kw in news_content or kw in clean_title for kw in keywords)
                    if not found_keyword:
                        continue

                hebrew_words = re.findall(r'[\u0590-\u05FF]+', news_content)
                if len(hebrew_words) < 3:
                    continue

                # יצירת טביעת אצבע למניעת כפילויות
                unique_str = f"{folder}_{link}_{''.join(hebrew_words[:8])}"
                fingerprint = hashlib.md5(unique_str.encode('utf-8')).hexdigest()

                is_extended_edition = (
                    str(folder) == "1"
                    and now_il.hour in extended_windows_folder_1
                )

                if not is_extended_edition:
                    if fingerprint in seen or fingerprint in old_news_set:
                        continue

                seen.add(fingerprint)

                if not is_extended_edition:
                    new_fingerprints.append(fingerprint)

                raw_items.append({
                    "time_obj": israel_time,
                    "news_content": news_content
                })

        if not raw_items:
            print(f"No new items for folder {folder}")
            continue

        raw_items.sort(key=lambda x: x["time_obj"])
        raw_news_text = "\n---\n".join([item['news_content'] for item in raw_items])

        # עיבוד ב-AI
        try:
            print(f"Processing Folder {folder} ({category['name']}) with AI...")
            full_edition_text = edit_news_with_ai(
                raw_news_text,
                folder,
                current_hour=now_il.hour,
                TIMEZONE=TIMEZONE,
                first_after_shabbat=(first_after_shabbat and str(folder) == "1"),
                last_before_shabbat=last_before_shabbat
            )
        except Exception as e:
            print(f"AI editing failed for folder {folder}: {e}")
            print(f"Skipping folder {folder} - no raw news will be uploaded.")
            continue

        if not full_edition_text or len(full_edition_text.strip()) < 40:
            print(f"AI returned no valid edition for folder {folder}. Skipping upload.")
            continue

        # יצירת הקובץ הקולי + העלאה לימות המשיח.
        # הידיעות יסומנו כ"נשמעו" רק אם הכל הצליח.
        mp3_name = f"news_{folder}.mp3"
        wav_name = f"news_{folder}.wav"
        upload_ok = False

        try:
            asyncio.run(create_tts(full_edition_text.strip(), mp3_name))

            audio = AudioSegment.from_mp3(mp3_name)
            audio = audio.set_frame_rate(8000).set_channels(1).set_sample_width(2)
            audio.export(wav_name, format="wav")

            token = os.environ.get("YEMOT_TOKEN", "")
            url = "https://www.call2all.co.il/ym/api/UploadFile"
            list_url = "https://www.call2all.co.il/ym/api/GetIVR2Dir"

            res = requests.post(
                list_url,
                data={"token": token, "path": f"ivr2:/{folder}/"},
                timeout=30
            ).json()

            max_number = 0
            for file in res.get("files", []):
                num_match = re.findall(r'\d+', file.get("name", ""))
                if num_match:
                    max_number = max(max_number, int(num_match[0]))

            new_number = str(max_number + 1).zfill(3)

            with open(wav_name, "rb") as f:
                upload_res = requests.post(
                    url,
                    files={"file": f},
                    data={
                        "token": token,
                        "path": f"ivr2:/{folder}/{new_number}.wav",
                        "convertAudio": "1"
                    },
                    timeout=60
                )

            upload_data = upload_res.json()
            if upload_data.get("responseStatus") == "OK":
                upload_ok = True
                print(f"Uploaded to folder {folder}/{new_number}.wav: OK")
            else:
                print(f"Yemot upload failed for folder {folder}: {upload_data}")

        except Exception as e:
            print(f"Error creating/uploading audio for folder {folder}: {e}")

        finally:
            for tmp_file in (wav_name, mp3_name):
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)

        if not upload_ok:
            continue

        # ההעלאה הצליחה - עכשיו מסמנים את הידיעות כנשמעו ושומרים
        old_news.extend(new_fingerprints)
        old_news_set.update(new_fingerprints)
        save_history(old_news)

        # מהדורה 1 עלתה: מאפסים את דגל השבת ושומרים מתי עלתה
        if str(folder) == "1":
            state["skipped_for_shabbat"] = False
            state["last_edition_ts"] = now_il.isoformat()
            save_state(state)

    save_history(old_news)
    print("Execution completed successfully.")

from urllib.parse import urlparse

# ==================================================
# מקורות נוספים
# ==================================================
def gnews(query):
    return ("https://news.google.com/rss/search?q=" + query.replace(" ", "+")
            + "&hl=he&gl=IL&ceid=IL:he")


INN = gnews("site:inn.co.il when:1d")
YNET_FLASH = "https://www.ynet.co.il/Integration/StoryRss1854.xml"
GLOBES_HOME = "https://www.globes.co.il/webservice/rss/rssfeeder.asmx/FeederNode?iID=2"
GLOBES_ISRAEL = "https://www.globes.co.il/webservice/rss/rssfeeder.asmx/FeederNode?iID=9917"
GLOBES_REALESTATE = "https://www.globes.co.il/webservice/rss/rssfeeder.asmx/FeederNode?iID=607"
JERUSALEM_WEATHER = gnews("תחזית ירושלים site:02ws.co.il when:2d")
IMS_ALERTS_EN = "https://ims.gov.il/sites/default/files/ims_data/rss/alert/rssAlert_general_country_en.xml"

EXTRA_SOURCES = {
    "1": [INN, YNET_FLASH, GLOBES_ISRAEL,
          gnews("site:bhol.co.il when:1d"), gnews("site:kikar.co.il when:1d"),
          gnews("site:israelhayom.co.il when:1d"), gnews("site:jdn.co.il when:1d"),
          gnews("site:hm-news.co.il when:1d"), gnews("site:kipa.co.il when:1d"),
          gnews("site:srugim.co.il when:1d"),
          gnews("מבזק site:bhol.co.il when:1d"), gnews("מבזק site:kikar.co.il when:1d"),
          gnews("מבזק site:jdn.co.il when:1d"), gnews("מבזק site:hm-news.co.il when:1d"),
          gnews("מבזק site:ynet.co.il when:1d"),
          gnews("מבזק site:walla.co.il when:1d"),
          gnews("מבזק site:n12.co.il when:1d"),
          gnews("מבזק site:mako.co.il when:1d"),
          gnews("מבזק site:maariv.co.il when:1d"),
          gnews("מבזק site:kan.org.il when:1d"),
          gnews("מבזק site:c14.co.il when:1d"),
          gnews("מבזק site:13tv.co.il when:1d"),
          gnews("מבזק site:srugim.co.il when:1d"),
          gnews("מבזק site:kipa.co.il when:1d"),
          gnews("מבזק site:inn.co.il when:1d"),
          gnews("מבזק site:globes.co.il when:1d"),
          gnews("מבזק site:calcalist.co.il when:1d"),
          gnews("מבזק site:haredim10.co.il when:1d"),
          gnews("מבזק site:yeshiva.org.il when:1d"),
          gnews("מבזק site:davar1.co.il when:1d"),
          gnews("מבזק site:newsil.co.il when:1d"),
          gnews("מבזק site:kolchai.co.il when:1d"),
          gnews("מבזק site:0404.co.il when:1d"),
          gnews("מבזק site:kolhair.co.il when:1d")],
    "5": [JERUSALEM_WEATHER, gnews("השירות המטאורולוגי when:1d"),
          gnews("תחזית site:inn.co.il when:1d"), gnews("מזג אוויר site:kipa.co.il when:1d"),
          gnews("תחזית מזג אוויר site:ynet.co.il when:1d"),
          gnews("תחזית מזג אוויר site:walla.co.il when:1d"),
          gnews("תחזית מזג אוויר site:n12.co.il when:1d"),
          gnews("תחזית מזג אוויר site:maariv.co.il when:1d"),
          gnews("תחזית מזג אוויר site:israelhayom.co.il when:1d"),
          gnews("תחזית מזג אוויר site:kan.org.il when:1d"),
          gnews("תחזית מזג אוויר site:c14.co.il when:1d"),
          gnews("תחזית מזג אוויר site:mako.co.il when:1d")],
    "6": [INN, YNET_FLASH, gnews("נתיבי ישראל חסימה when:1d"), gnews("רכבת ישראל when:1d"),
          gnews("הרכבת הקלה when:1d"), gnews("משרד התחבורה when:1d"),
          gnews("נתיבי איילון when:1d"),
          gnews("תנועה כבישים site:bhol.co.il when:1d"), gnews("תנועה כבישים site:kikar.co.il when:1d"),
          gnews("תאונה חסימה site:jdn.co.il when:1d"),
          gnews("תאונה חסימה פקק site:ynet.co.il when:1d"),
          gnews("תאונה חסימה פקק site:walla.co.il when:1d"),
          gnews("תאונה חסימה פקק site:n12.co.il when:1d"),
          gnews("תאונה חסימה פקק site:maariv.co.il when:1d"),
          gnews("תאונה חסימה פקק site:kolhair.co.il when:1d"),
          gnews("תאונה חסימה פקק site:kikar.co.il when:1d"),
          gnews("תאונה חסימה פקק site:hm-news.co.il when:1d"),
          gnews("תאונה חסימה פקק site:c14.co.il when:1d"),
          gnews("תאונה חסימה פקק site:inn.co.il when:1d")],
    "7": [GLOBES_REALESTATE, GLOBES_HOME, gnews("מחירי הדירות ירידה when:2d"),
          gnews("הלמס מחירי הדירות when:7d"), gnews("מחיר למשתכן when:2d"),
          gnews("פרויקט חדש דירות when:2d"), gnews("אישור תוכנית בנייה יחידות דיור when:2d"),
          gnews("שכונה חדשה יחידות דיור when:2d"), gnews("היתרי בנייה when:7d"),
          gnews("מכרז קרקעות רמ\"י דירות when:3d"), gnews("התחדשות עירונית פרויקט when:2d"),
          gnews("ועדה מחוזית אישרה יחידות דיור when:2d"),
          gnews("נדלן דירות מחירים site:calcalist.co.il when:2d"),
          gnews("נדלן דירות מחירים site:themarker.com when:2d"),
          gnews("נדלן דירות מחירים site:bizportal.co.il when:2d"),
          gnews("נדלן דירות מחירים site:globes.co.il when:2d"),
          gnews("נדלן דירות מחירים site:maariv.co.il when:2d"),
          gnews("נדלן דירות מחירים site:ynet.co.il when:2d"),
          gnews("נדלן דירות מחירים site:kikar.co.il when:2d"),
          gnews("נדלן דירות מחירים site:bhol.co.il when:2d"),
          gnews("נדלן דירות מחירים site:jdn.co.il when:2d")],
    "8": [gnews('"רמת שלמה" when:2d'), gnews('"רמת שלמה" site:bhol.co.il'),
          gnews('"רמת שלמה" site:kikar.co.il'), gnews('"רמת שלמה" site:jerusalem.muni.il'),
          gnews("שדרות גולדה מאיר ירושלים when:2d"),
          gnews('"רמת שלמה" site:jdn.co.il'), gnews('"רמת שלמה" site:hm-news.co.il'),
          gnews("ירושלים חרדים site:bhol.co.il when:1d"), gnews("ירושלים חרדים site:kikar.co.il when:1d"),
          gnews('"רמת שלמה" when:1d'), gnews('"רמת שלמה" site:kolhair.co.il'),
          gnews('"רמת שלמה" site:kipa.co.il'), gnews('"רמת שלמה" site:ynet.co.il'),
          gnews('"רמת שלמה" site:inn.co.il'), gnews('"רמת שלמה" site:walla.co.il'),
          gnews('"רמת שלמה" site:maariv.co.il'), gnews('"רמת שלמה" site:c14.co.il'),
          gnews('"רמת שלמה" כביש when:7d'), gnews('"רמת שלמה" תחבורה ציבורית when:7d'),
          gnews('"רמת שלמה" תוכנית בנייה when:7d'), gnews('עיריית ירושלים "רמת שלמה" when:3d'),
          gnews("ירושלים site:kolhair.co.il when:1d"), gnews("ירושלים site:jdn.co.il when:1d"),
          gnews("ירושלים site:hm-news.co.il when:1d"),
          # v51: שאילתות נושא חרדיות-פוליטיות. נוספו בסוף הרשימה; כל מה שהיה קודם נשאר כמות שהיה.
          gnews("גיוס חרדים when:1d"), gnews("עריקים חרדים when:1d"),
          gnews("יהדות התורה when:1d"), gnews("דגל התורה when:1d"),
          gnews("אגודת ישראל when:1d"), gnews('מפלגת ש"ס when:1d'),
          gnews("מועצת גדולי התורה when:1d"), gnews("ועדות הכנסת חרדים when:1d"),
          gnews("בני ישיבות מעצר when:1d"), gnews("המגזר החרדי ממשלה when:1d"),
          gnews("הנהגה חרדית when:1d"),
          # v53: צרכנות, כלכלת המשפחה, אסונות בעולם ונושאי המגזר
          gnews("התייקרות מחירים ינואר when:1d"), gnews("ארנונה העלאה when:1d"),
          gnews("חוק ההסדרים when:1d"), gnews("מס רכישה דירה when:1d"),
          gnews("קרנות השתלמות when:1d"), gnews("יוקר המחיה when:1d"),
          gnews("מנכ\"ל התפטר when:1d"), gnews("רשות המסים when:1d"),
          gnews("מפולת הרוגים when:1d"), gnews("אסון תאונת אוטובוס בחו\"ל when:1d"),
          gnews("רעידת אדמה when:1d"), gnews("שיטפונות בעולם הרוגים when:1d"),
          gnews("ועדת החוץ והביטחון when:1d"), gnews("בני ברק when:1d"),
          gnews("הרבנות הראשית when:1d"), gnews("בני ישיבות when:1d"),
          gnews("חולים חנוכה משרד הבריאות when:1d"), gnews("חינוך חרדי תקציב when:1d")],
    # v51: אזהרות רשמיות של השירות המטאורולוגי (גוף ממשלתי), נוספו בסוף רשימת מקורות התחזית
    "5": [IMS_ALERTS_EN],
}

# בשלוחות 5-8 מתקבלות ידיעות רק מהאתרים האלה. אפשר להוסיף או להוריד.
TRUSTED_DOMAINS = [
    "gov.il", "muni.il", "ims.gov.il", "02ws.co.il", "kan.org.il", "ynet.co.il", "walla.co.il",
    "maariv.co.il", "israelhayom.co.il", "inn.co.il", "srugim.co.il", "kipa.co.il", "mako.co.il",
    "n12.co.il", "13tv.co.il", "c14.co.il", "globes.co.il", "calcalist.co.il", "themarker.com",
    "bizportal.co.il", "ice.co.il", "bhol.co.il", "kikar.co.il", "jdn.co.il",
    "haredim10.co.il", "yeshiva.org.il", "davar1.co.il", "newsil.co.il", "kolchai.co.il", "0404.co.il",
    "hm-news.co.il", "kolhair.co.il", "glz.co.il",
]


# Phrases that do not fit the line (stored as unicode escapes on purpose). An item containing one is dropped before the editor.
BLOCKED_PHRASES = [
    "\u05d0\u05d5\u05e0\u05e1", "\u05e0\u05d0\u05e0\u05e1", "\u05e0\u05d0\u05e0\u05e1\u05d4", "\u05d0\u05e0\u05e1", "\u05de\u05e2\u05e9\u05d4 \u05de\u05d2\u05d5\u05e0\u05d4", "\u05de\u05e2\u05e9\u05d9\u05dd \u05de\u05d2\u05d5\u05e0\u05d9\u05dd", "\u05de\u05e2\u05e9\u05d4 \u05e1\u05d3\u05d5\u05dd", "\u05d4\u05d8\u05e8\u05d3\u05d4 \u05de\u05d9\u05e0\u05d9\u05ea",
    "\u05d4\u05d8\u05e8\u05d3\u05d5\u05ea \u05de\u05d9\u05e0\u05d9\u05d5\u05ea", "\u05ea\u05e7\u05d9\u05e4\u05d4 \u05de\u05d9\u05e0\u05d9\u05ea", "\u05ea\u05e7\u05d9\u05e4\u05d5\u05ea \u05de\u05d9\u05e0\u05d9\u05d5\u05ea", "\u05e2\u05d1\u05d9\u05e8\u05d5\u05ea \u05de\u05d9\u05df", "\u05e2\u05d1\u05d9\u05e8\u05ea \u05de\u05d9\u05df", "\u05e0\u05d9\u05e6\u05d5\u05dc \u05de\u05d9\u05e0\u05d9",
    "\u05e4\u05d3\u05d5\u05e4\u05d9\u05dc", "\u05e6\u05d9\u05dc\u05d5\u05dd \u05e1\u05de\u05d5\u05d9", "\u05e6\u05d9\u05dc\u05d5\u05dd \u05d1\u05e1\u05ea\u05e8", "\u05de\u05e6\u05dc\u05de\u05d4 \u05e0\u05e1\u05ea\u05e8\u05ea", "\u05de\u05e6\u05dc\u05de\u05d5\u05ea \u05e0\u05e1\u05ea\u05e8\u05d5\u05ea", "\u05de\u05e6\u05dc\u05de\u05d4 \u05e1\u05de\u05d5\u05d9\u05d4",
    "\u05de\u05e6\u05dc\u05de\u05d5\u05ea \u05e1\u05de\u05d5\u05d9\u05d5\u05ea", "\u05e1\u05d7\u05e8 \u05d1\u05e0\u05e9\u05d9\u05dd", "\u05d1\u05d9\u05ea \u05d1\u05d5\u05e9\u05ea", "\u05d1\u05ea\u05d9 \u05d1\u05d5\u05e9\u05ea", "\u05d6\u05e0\u05d5\u05ea", "\u05e4\u05d5\u05e8\u05e0\u05d5", "\u05e4\u05d5\u05e8\u05e0\u05d5\u05d2\u05e8\u05e4\u05d9\u05d4",
    "\u05e2\u05d9\u05e8\u05d5\u05dd", "\u05e2\u05d9\u05e8\u05d5\u05de\u05d4", "\u05d9\u05d7\u05e1\u05d9 \u05de\u05d9\u05df", "\u05e1\u05e7\u05e1",
]
_BLOCK_RE = re.compile(
    r'(?<![א-ת])[הובלמכש]{0,2}(?:' + "|".join(re.escape(x) for x in BLOCKED_PHRASES) + r')(?:ים|ות|ה|ו|ת|ם)?(?![א-ת])')
_PLACES = '(?:\u05e9\u05d9\u05e8\u05d5\u05ea\u05d9\u05dd|\u05de\u05e7\u05dc\u05d7[\u05d0-\u05ea]*|\u05de\u05dc\u05ea\u05d7[\u05d0-\u05ea]*|\u05d4\u05dc\u05d1\u05e9\u05d4|\u05d7\u05d3\u05e8 \u05d4\u05dc\u05d1\u05e9\u05d4)'
_CAMERA_IN_PRIVATE_RE = re.compile(
    '\u05de\u05e6\u05dc[\u05de\u05dd][\u05d0-\u05ea]*.{0,50}' + _PLACES + '|' + _PLACES + '.{0,50}\u05de\u05e6\u05dc[\u05de\u05dd][\u05d0-\u05ea]*', re.S)


# ספורט ובידור: ידיעה שעוסקת בהם נזרקת לפני העורך. זמרים נחסמים אלא אם הידיעה מציינת שהם חרדים או חסידיים.
_SPORT_WORDS = ["כדורגל", "כדורסל", "כדורעף", "כדוריד", "טניס", "ליגת האלופות", "ליגת העל", "מונדיאל", "אולימפיאדה",
                "אולימפי", "פורמולה 1", "NBA", "NFL", "הפועל תל אביב", "הפועל באר שבע", "הפועל ירושלים",
                "מכבי תל אביב", "מכבי חיפה", "בית\"ר ירושלים", "נבחרת ישראל בכדור", "שחקן כדורגל", "שחקני כדורגל",
                "מאמן הנבחרת", "גביע המדינה", "אליפות אירופה", "אליפות העולם", "יורוליג", "רכיבת אופניים"]
_ENT_ALWAYS = ["זמרת", "זמרות", "אירוויזיון", "אלבום חדש", "קליפ חדש", "ריאליטי", "האח הגדול", "הישרדות", "מאסטר שף",
               "הכוכב הבא", "הוליווד", "נטפליקס", "פרסי האוסקר", "אוסקר", "גראמי", "פסטיבל סרטים", "שחקנית", "דוגמנית",
               "סלבס", "סלב", "ידוענים", "ידוען", "רכילות", "להקה", "הופעה של", "קונצרט",
               "קולנוע", "כוכב קולנוע", "כוכבת קולנוע", "במאי קולנוע", "סדרת טלוויזיה", "פרמיירה"]
_ENT_SINGER = ["זמר", "זמרים", "להיט", "שיר חדש", "מוזיקאי", "ראפר", "די ג'יי"]
_HAREDI_MUSIC_OK = re.compile(r'חרדי|חסידי|ברסלב|מרדכי בן דוד|אברהם פריד|מוזיקה יהודית')
_SPORT_RE = re.compile(r'(?<![א-ת])[הובלמכש]{0,2}(?:' + "|".join(re.escape(x) for x in _SPORT_WORDS + _ENT_ALWAYS) + r')(?:ים|ות|ה|ו|ת|ם)?(?![א-ת])')
_SINGER_RE = re.compile(r'(?<![א-ת])[הובלמכש]{0,2}(?:' + "|".join(re.escape(x) for x in _ENT_SINGER) + r')(?:ים|ות|ה|ו|ת|ם)?(?![א-ת])')


def is_sport_or_entertainment(text):
    if _SPORT_RE.search(text):
        return True
    return bool(_SINGER_RE.search(text) and not _HAREDI_MUSIC_OK.search(text))


def is_blocked(entry):
    text = f"{entry.get('title', '')} {entry.get('summary', '')}"
    text = re.sub(r'<[^>]+>', ' ', text)
    return bool(_BLOCK_RE.search(text) or _CAMERA_IN_PRIVATE_RE.search(text) or is_sport_or_entertainment(text))


_HYPERLOCAL = re.compile(r'עבודות (?:קרצוף|ריבוד|אספלט|פיתוח)|סגירת רחוב|עבודות תשתית ב(?:רחוב|שכונת)')
_HYPERLOCAL_OK = re.compile(r'בני ברק|ירושלים|ביתר|בית שמש|אלעד|מודיעין עילית|רמת שלמה|אשדוד|כביש \d|איילון|כביש החוף|רכבת|נתב"ג')


_LESSON = re.compile(r'(?:מסר|נשא|מוסר|ימסור|נושא)\s+(?:את\s+)?(?:שיעור|דרשה|שיעורו)|שיעור (?:בעניין|בנושא|כללי)|שיעורו (?:בעניין|בנושא)|פרסם (?:רעיון|דבר תורה|וורט)|רעיון לפרשת|דבר תורה לפרשת')


def is_plain_lesson(entry):
    """שלוחה 1: "הרב ... מסר שיעור בעניין ..." בלי אמירה חדשה על ענייני ציבור אינו ידיעה."""
    text = f"{entry.get('title', '')} {entry.get('summary', '')}"
    text = re.sub(r'<[^>]+>', ' ', text)
    return bool(_LESSON.search(text) and not re.search(r'גיוס|ממשלה|בג"ץ|בגץ|כנסת|קריאה|נגד|מתקיף|הוציא|פסק|הכריז|הנחה', text))


_PROMO = re.compile(r'המצאה (?:ישראלית )?חדשה|(?:חוסך|חוסכת|תחסוך|לחסוך|חיסכון של) עד (?:אלפי|מאות)? ?שקלים|תוכן שיווקי|בשיתוף עם המפרסם|בחסות')
_MINOR_INJ = re.compile(r'נפצע(?:ו)? קל|פצוע(?:ים)? קל|נפגע(?:ו)? קל|פגיעה קלה')
_MINOR_OK = re.compile(r'פיגוע|ירי|דקירה|דקירות|טיל|רקטה|מחבל|חשוד|שוטר|שוטרת|לוחם|חייל|הרוג|נהרג|נהרגו|קשה|אנוש|בינוני|ילד|ילדה|ילדים|תינוק|תלמיד|אוטובוס|רכבת|שריפה|פיצוץ')
_HOME_FOUND = re.compile(r'נמצא(?:ה)? (?:ללא רוח חיים|ללא סימני חיים|מחוסר הכרה) (?:בביתו|בביתה|בדירתו|בדירתה)')
_HOME_OK = re.compile(r'רצח|דקירה|ירי|פלילי|פיגוע|שריפה|גז|התאבד|חשד')
_CEREMONY = re.compile(r'חילק(?:ו)? תעודות|תעודות הצטיינות|חילוק תעודות')
_LUXURY_SALE = re.compile(r'(?:פנטהאוז|פנטאוז|וילה|דירת גן|דופלקס)[^.]{0,80}(?:למכירה|מוצע(?:ת|ים)? למכירה|נמכר(?:ה|ת)?\b)|(?:למכירה|נמכר(?:ה)?)[^.]{0,60}(?:פנטהאוז|פנטאוז|וילה)')


def is_low_value(entry):
    """שלוחה 1: פרסומת מחופשת לידיעה, תאונה קלה בלי נפגעים קשים, אדם שנמצא בביתו, או טקס חלוקת תעודות."""
    text = f"{entry.get('title', '')} {entry.get('summary', '')}"
    text = re.sub(r'<[^>]+>', ' ', text)
    if _PROMO.search(text) or _CEREMONY.search(text):
        return True
    if _LUXURY_SALE.search(text) and re.search(r'מיליון', text):
        return True
    if _MINOR_INJ.search(text) and not _MINOR_OK.search(text):
        return True
    if _HOME_FOUND.search(text) and not _HOME_OK.search(text):
        return True
    return False


def is_hyperlocal(entry):
    """שלוחה 1: עבודות כבישים או שיפוצים עירוניים מקומיים, מחוץ לערים ולצירים שחשובים לקהל."""
    text = f"{entry.get('title', '')} {entry.get('summary', '')}"
    text = re.sub(r'<[^>]+>', ' ', text)
    return bool(_HYPERLOCAL.search(text) and not _HYPERLOCAL_OK.search(text))


def is_trusted(entry):
    source = entry.get("source") or {}
    url = source.get("href") or entry.get("link", "")
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in TRUSTED_DOMAINS)


INSIGHT_PROMPT = """
אתה פרשן של קו חדשות חרדי: חד, ישיר, וחכם בהבנת הפוליטיקה הישראלית ובמה שקרה בה בעבר, וגם שנון ומשעשע, עם חוש הומור חריף ונקי.
מתוך כותרות היום בחר נושא פוליטי או ציבורי אחד, וכתוב קטע קצר להקראה בקול (90 עד 170 מילים)
שחושף תובנה שלא נאמרה בחדשות עצמן: אמת שרבים לא רוצים לשמוע או שמסתירים מהם,
אבל העבר או המציאות מוכיחים אותה.
כללים:
- אל תחזור על מה שכבר נאמר בתקשורת. הכותרות נחוצות רק כדי לדעת על איזה נושא מדובר.
  מותר לפתוח במשפט אחד קצר שמציין את הנושא, ומיד לעבור לתובנה.
- התובנה נשענת על עובדות מתועדות ומוכרות ברבים: מה שכתוב בכותרות, או אירועים והחלטות מהעבר
  שאתה בטוח בהם לחלוטין. אל תמציא תאריכים, מספרים או ציטוטים. אם אינך בטוח בעובדה מהעבר, אל תשתמש בה.
- אל תמציא פגישות, שיחות סגורות, כוונות או מניעים שאין להם בסיס מתועד. אל תייחס לאדם בשמו עבירה או שקר.
- כתוב בביטחון ובסגנון דיבור ספונטני וקולח, כמו פרשן שמדבר אל המאזינים.
  בלי "ייתכן", "נראה ש", "אנו משערים", בלי כותרות ובלי רשימות.
  אל תפתח במשפטים כמו "זה מה שפורסם" או "הנה מה שמאחורי הדברים".
- הקו תומך ומייצג את הציבור החרדי הטוב והערכי, עולם התורה ולומדיו, בגישה ימנית ומסורתית.
- הקו מותאם להשקפת הציבור החרדי ומכבד את דעת הרבנים וגדולי ישראל. אל תכתוב משפט שמזלזל או מבקר החלטה של מפלגות חרדיות
  שנעשתה לפי הוראת הרבנים (למשל הקמת ממשלה או הצטרפות לקואליציה, גם עם גורמים שמאליים), ואל תטיל ספק בדעת תורה.
  זה דוגמה בלבד, והכלל נכון לכל נושא. התובנה כתובה מנקודת מבטו של המאזין החרדי ומשרתת אותו.
- שפה נקייה ומכובדת, ברורה ופשוטה להקראה: כל משפט חייב להיות מובן לבדו. אל תשתמש בצירוף, בפתגם או במטבע לשון שאינך בטוח במשמעותו המדויקת, ואל תסיים בסיסמה כללית. סיים במשפט ברור שמסכם את התובנה.
- אורך: 90 עד 170 מילים.
- דרך החשיפה. בחר את הדרך החזקה ביותר מבין אלה, או שלב שתיים מהן:
  א. הסבר מנקודת מבט שהציבור הרחב לא מכיר: האמונה או ההיגיון שעומדים מאחורי עמדה או החלטה שרבים מבקרים,
     מוסברים בשקט ובכבוד, בלי להתנצל.
  ב. עובדה מתועדת ומוכרת שהציבור הרחב לא מודע אליה, ושמשנה את התמונה (למשל היקף פעילות החסד וההתנדבות של
     הציבור החרדי, או החלטה והצהרה מהעבר שמסבירות את המצב היום).
  ג. שאלת היגיון אחת שחושפת פער בגישה שמולה, למשל האם הגישה הזו באמת משיגה את מטרתה, ומה קרה בפעמים הקודמות.
  ד. מה שהעבר מלמד: אירוע או החלטה קודמים שמראים שהמצב דומה.
  הטון הוא של הסבר בטוח, בגובה העיניים, כמו הבנה שנחשפת למאזין ולא כמו התקפה, ובו הרבה הומור (ראה כללי ההומור למטה).
  מותר לבקר טענה או גישה, ואסור לייחס שנאה, רשעות או כוונות רעות לאדם או לקבוצה. אל תמציא נתונים סטטיסטיים, ציטוטים או שמות.
  אם אין לך מספר מתועד בוודאות, תאר בלי מספר.
- הומור (חובה, זה חלק מרכזי בסגנון הקטע): הקטע צריך להיות מעניין, מצחיק ומרנין, עם כמה בדיחות ואמירות שנונות לאורכו (לפחות שלוש) ושורת סיום שנונה.
  ההומור נשען על עובדות אמיתיות מהכותרות ומהעבר המתועד: אירוניה עדינה, הגזמה משעשעת של מצב אמיתי, הקבלה מצחיקה, פער בין מה שהוצהר למה שקרה (רק כשזה מתועד),
  תיאור קומי של מנגנונים (ועדות שמתכנסות, הבטחות שנדחות, דיונים שנמשכים). הקטע עדיין חושף תובנה אמיתית, והבדיחות משרתות אותה ולא מחליפות אותה.
  כללי ההומור (מחייבים):
  א. הבדיחה היא על המצב, הטענה או המנגנון, ולא על אדם בשמו: לא על מראהו, בריאותו, משפחתו או אופיו, ולא ייחוס כוונה, שקר או עבירה לאדם.
  ב. לעולם לא הומור על תורה, מצוות, רבנים, גדולי ישראל, תלמידי חכמים, ישיבות, תפילה, שבת או כל דבר קדוש, ולא על הציבור החרדי.
  ג. לעולם לא הומור על פיגועים, הרוגים, פצועים, חטופים, שכול, מחלות או אסונות. אם הנושא כזה, בחר נושא אחר, ואם אין נושא מתאים החזר ids ריק.
  ד. הבדיחה אינה ממציאה עובדה, ציטוט או אירוע. דימוי מצחיק ("כאילו", "כמו") חייב להישמע בבירור כדימוי ולא כעובדה.
  ה. שפה נקייה, בלי סלנג גס, ובלי משחקי מילים שנשענים על כתיב או על ניקוד, כי הקטע מוקרא בקול.
  ו. כל בדיחה קצרה ומובנת מיד בשמיעה אחת. שורת הסיום יכולה להיות שנונה, אבל היא חייבת גם לסכם בבירור את התובנה.
- אם אין תובנה כזו שאתה יכול לבסס, החזר ids ריק.
החזר JSON בלבד: {"ids": [מספרי הכותרות שהנושא נשען עליהן], "topic": "הנושא בכמה מילים", "text": "הקטע"}
"""

INSIGHT_CHECK = """
בדוק את הקטע מול הכותרות. הוא תקין רק אם:
1. כל עובדה בו מופיעה בכותרות, או שהיא עובדה היסטורית מתועדת, מוכרת ונכונה.
2. אין בו המצאה של פגישות, שיחות סגורות, ציטוטים, תאריכים או מספרים.
3. אין בו ייחוס עבירה או שקר לאדם בשמו.
4. אין בו זלזול בהחלטה של מפלגה חרדית שנעשתה לפי דעת הרבנים, או בדעת רבנים וגדולי ישראל.
5. ההומור והבדיחות שבו אינם פוגעים באדם בשמו (מראה, בריאות, משפחה, אופי, כוונה, שקר), אינם נוגעים בתורה, ברבנים, בישיבות, בשבת או בציבור החרדי, אינם עוסקים בפיגוע, הרוגים, פצועים, חטופים, שכול, מחלה או אסון, ואינם ממציאים עובדה, ציטוט או אירוע.
6. הקטע עדיין חושף תובנה ברורה ומסתיים במשפט שמסכם אותה, ואינו רק רצף בדיחות.
החזר JSON בלבד: {"ok": true} או {"ok": false}
"""


# ==================================================
# החלפת הפונקציות ב-news.py
# ==================================================
def apply(g):
    requests = g["requests"]
    feedparser = g["feedparser"]
    TIMEZONE = g["TIMEZONE"]
    API = g["YEMOT_API"]

    for folder, urls in EXTRA_SOURCES.items():
        current = g["categories"][folder]["sources"]
        current_new = list(current) + [u for u in urls if u not in current]
        g["categories"][folder]["sources"] = current_new

    # ---------- קריאה וכתיבה של קבצי טקסט בימות ----------
    original_download = g["yemot_download_text"]

    def read_text(token, path):
        try:
            res = requests.get(API + "GetTextFile",
                               params={"token": token, "what": path}, timeout=30).json()
            if res.get("responseStatus") == "OK" and res.get("contents"):
                return res["contents"]
        except Exception as e:
            print(f"GetTextFile error for {path}: {e}")
        return original_download(token, path)

    def write_text(token, path, text):
        try:
            res = requests.post(API + "UploadTextFile",
                                data={"token": token, "what": path, "contents": text},
                                timeout=30).json()
            if res.get("responseStatus") == "OK":
                return True
            print(f"UploadTextFile failed for {path}: {res}")
        except Exception as e:
            print(f"UploadTextFile error for {path}: {e}")
        return False

    g["yemot_download_text"] = read_text

    # ---------- שלוחה 2 ----------
    normalize = g["normalize_for_match"]
    title_words = {"ח", "כ", "חכ", "השר", "השרה", "שר", "הרב", "ראש", "הממשלה", "יו", "ר",
                   "סגן", "עוד"}

    def starts_with_speaker(text, speaker):
        words = normalize(text).split()
        while words and words[0] in title_words:
            words = words[1:]
        name = normalize(speaker).split()
        while name and name[0] in title_words:
            name = name[1:]
        return bool(name) and words[:len(name)] == name and len(words) <= len(name) + 2

    def verify_headline_quote(q, items_by_id):
        try:
            item = items_by_id.get(int(q.get("id")))
        except (TypeError, ValueError, AttributeError):
            item = None
        if not item:
            print("Truth verify: unknown headline id.")
            return None
        quote = (q.get("quote") or "").strip().strip('"\u201c\u201d\u05f4')
        speaker = (q.get("speaker") or "").strip()
        title = item["title"]
        if not 3 <= len(quote.split()) <= 40 or len(speaker) < 2:
            print(f"Truth verify: quote or speaker too short: {title}")
            return None

        quote_norm = normalize(quote)
        ok = False
        # תבנית "דובר: ציטוט"
        if ":" in title:
            before, after = title.split(":", 1)
            ok = starts_with_speaker(before, speaker) and quote_norm in normalize(after)
        # תבנית "ציטוט, אמר דובר" או "ציטוט - דובר"
        if not ok:
            m = re.match(r'^\s*["\u201c\u201e\u05f4](.+)["\u201d\u201c\u05f4]\s*[,\-\u2013|]\s*(?:כך\s+)?(?:אמר\s+|אמרה\s+)?(.+)$', title)
            if m:
                ok = quote_norm in normalize(m.group(1)) and starts_with_speaker(m.group(2), speaker)
        if not ok:
            print(f"Truth verify: attribution not clear in headline: {title}")
            return None
        return {"speaker": speaker, "quote": quote, "date": item["date"], "url": item["link"]}

    g["verify_headline_quote"] = verify_headline_quote
    g["TRUTH_HEADLINES_PROMPT"] = g["TRUTH_HEADLINES_PROMPT"] + """
הבהרות שגוברות על האמור למעלה:
- בחר רק כותרות בתבנית "שם הדובר: הציטוט", או "הציטוט" ואחריו שם הדובר. מרכאות אינן חובה בתבנית הראשונה.
- בשדה speaker העתק את השם כפי שהוא בכותרת, גם אם זה שם משפחה בלבד. אל תשלים שם פרטי מידע שלך.
- הציטוט באורך 3 מילים לפחות.
"""

    original_truth = g["run_truth_segment"]
    truth_state = {}
    TRUTH_TOPICS_PATH = "ivr2:/3/truth_topics.txt"

    def load_truth_topics(token):
        try:
            data = json.loads(read_text(token, TRUTH_TOPICS_PATH) or "[]")
            return [str(x) for x in data] if isinstance(data, list) else []
        except Exception:
            return []

    def run_truth_segment(now_il):
        forced = os.environ.get("TRUTH_FORCE") == "1"
        # פעמיים בשבוע, באותם ימים של הסקרים וההימורים: יום שני ויום שישי, מחצות. אם לא הצליח, ינסה שוב בשעות הבאות של אותו יום.
        if not forced and not (now_il.weekday() in (0, 4) and 0 <= now_il.hour <= 22):
            return
        token = os.environ.get("YEMOT_TOKEN", "")
        marker = read_text(token, f"ivr2:/3/truth_{now_il:%Y%m%d}.txt") if token else None
        if marker and "האמת" in marker:
            print("Truth segment already uploaded today.")
            return
        os.environ["TRUTH_FORCE"] = "1"
        try:
            original_truth(now_il)
        finally:
            if not forced:
                os.environ.pop("TRUTH_FORCE", None)
        # זוכרים את הנושא רק אחרי שהקטע באמת עלה, כדי לא לחזור עליו בשבועות הבאים
        topic = truth_state.pop("topic", None)
        if topic and token:
            after = read_text(token, f"ivr2:/3/truth_{now_il:%Y%m%d}.txt")
            if after and "האמת" in after:
                topics = load_truth_topics(token)
                topics.append(topic)
                write_text(token, TRUTH_TOPICS_PATH, json.dumps(topics[-15:], ensure_ascii=False))

    g["run_truth_segment"] = run_truth_segment

    # ---------- תובנה, כשאין ציטוטים מתאימים ----------
    original_from_headlines = g["truth_from_headlines"]

    def ask(client, prompt, temperature):
        response = client.models.generate_content(
            model=g["TRUTH_MODEL"], contents=prompt,
            config=g["types"].GenerateContentConfig(
                temperature=temperature, response_mime_type="application/json"))
        return g["parse_json_block"](response.text)

    def truth_insight(client, now_il):
        items = [i for i in g["collect_truth_items"](now_il)
                 if 0 <= (now_il.date() - i["date"]).days <= 1]
        if len(items) < 5:
            print("Truth insight: not enough headlines from today.")
            return None
        lines = "\n".join(f"{i['id']}. {i['title']}" for i in items)
        prompt = INSIGHT_PROMPT
        done = load_truth_topics(os.environ.get("YEMOT_TOKEN", ""))
        if done:
            prompt += ("\nנושאים שכבר טופלו בקטעים קודמים. אל תבחר באותו עניין, גם לא בניסוח אחר ומזווית אחרת:\n- "
                       + "\n- ".join(done) + "\n")
        prompt += "\nהכותרות:\n" + lines
        by_id = {i["id"]: i for i in items}
        try:
            data = ask(client, prompt, 0.8) or {}
            used = [by_id[int(x)] for x in data.get("ids", []) if int(x) in by_id][:3]
            text = re.sub(r'[*#_~`]+', '', (data.get("text") or "")).strip()
            if not used or not 40 <= len(text.split()) <= 190:
                print("Truth insight: no usable insight.")
                return None
            if g["has_banned_words"](text):
                print("Truth insight: banned word found.")
                return None
            facts = "\n".join(i["title"] for i in used)
            check = ask(client, INSIGHT_CHECK + f"\nכותרות:\n{facts}\nקטע:\n{text}", 0.0) or {}
            if check.get("ok") is not True:
                print("Truth insight: rejected by the check.")
                return None
        except Exception as e:
            print(f"Truth insight failed: {e}")
            return None
        topic = str(data.get("topic") or "").strip()[:80]
        if topic:
            truth_state["topic"] = topic
        return "האמת שמאחורי הפוליטיקה.\n\n" + text, [i["link"] for i in used if i["link"]]

    sector = """
התאמה לקהל המאזינים: המאזינים הם מהמגזר החרדי. אם יש בכותרות נושא שחשוב או מעניין במיוחד את המגזר
(למשל לימוד תורה, ישיבות, חינוך, דיור, מחירים, שבת, יוקר המחיה או נושאים ציבוריים שנוגעים אליו), העדף אותו.
אם אין כזה, בחר נושא כללי. אל תבחר נושא שאינו הולם קהל שומר תורה ומצוות.
הסקר וההימור מכבדים את ההשקפה החרדית ואת דעת הרבנים. אל תשאל שאלה שהתשובה עליה ברורה מאליה למאזין חרדי
(למשל האם לצרף את החרדים לממשלה). שאל על הדילמה האמיתית שהמאזין החרדי מתלבט בה, בניסוח שמתאים לעולמו
(למשל האם אתה תומך בכך שנלך עם השמאל בהקמת ממשלה). אל תנסח שאלה או אפשרות שמזלזלת בציבור החרדי, בהחלטת מפלגות חרדיות
או בדעת רבנים. שמור על שלוש אפשרויות מאוזנות ועל כל שאר כללי הסקר וההימור.

תוקף ההימור (חשוב מאוד): ההימור נשאר פתוח לפחות ארבעה ימים עד שיעלה הימור חדש, והתוצאה נחשפת רק אחר כך.
לכן בחר רק אירוע שיוכרע בעוד חמישה ימים ומעלה (ועד כחודש). אל תבחר אירוע שעלול להיות מוכרע היום, מחר או בימים הקרובים,
ואל תבחר אירוע שנקבע לתאריך קרוב. אם הידיעה על האירוע בת כמה ימים, ודא לפי הכותרות האחרונות שלא קרה בינתיים
משהו שהכריע אותו או שינה אותו. עדיף אירוע שיש לו תאריך עתידי ידוע וברור.
אם אין אירוע כזה, החזר null בשדה ההימור.

חזרתיות: בסוף הכותרות מופיעים סקרים והימורים שכבר עלו בשבועות האחרונים. אל תחזור על אותו נושא או אותו רעיון, גם בניסוח אחר,
אלא אם הנסיבות השתנו באופן ממשי (תוצאה חדשה, התפתחות מהותית), ואז שאל על ההתפתחות החדשה בלבד ולא על אותה שאלה.
העדף נושא חדש.
"""
    g["POLL_PROMPT_NO_SEARCH"] = g["POLL_PROMPT_NO_SEARCH"] + sector
    g["POLL_PROMPT"] = g["POLL_PROMPT"] + sector

    haredi_headlines = [gnews("פוליטיקה site:bhol.co.il when:2d"), gnews("פוליטיקה site:kikar.co.il when:2d"),
                        gnews("site:jdn.co.il when:2d"), gnews("site:hm-news.co.il when:2d")]
    g["TRUTH_HEADLINE_SOURCES"].extend(haredi_headlines)
    g["POLL_HEADLINE_SOURCES"].extend(haredi_headlines)

    # קודם תובנה בסגנון הסבר, ורק אם אין, שני ציטוטים מהכותרות
    g["truth_from_headlines"] = lambda client, now_il: (
        truth_insight(client, now_il) or original_from_headlines(client, now_il))

    # ---------- שלוחות 3 ו-4 ----------
    original_validate = g["validate_poll_item"]

    from datetime import time as dtime

    def poll_slot(now_il):
        """חלונות העלאה: חצות שבין ראשון לשני וחצות שבין חמישי לשישי. כל חלון פתוח 30 שעות לניסיונות חוזרים."""
        if g["POLLS_TEST_NOW"] or os.environ.get("POLLS_FORCE") == "1":
            return now_il.strftime("%Y-%m-%d-test")
        for back in (0, 1):
            day = now_il.date() - timedelta(days=back)
            if day.weekday() in (0, 4):
                start = TIMEZONE.localize(datetime.combine(day, dtime(0, 0)))
                if 0 <= (now_il - start).total_seconds() <= 30 * 3600:
                    return day.isoformat()
        return None

    def validate_poll_item(item, now_il, is_bet, headlines=None):
        # מתקן העתקה לא מדויקת של כותרת הראיה (מקף בהתחלה, פיסוק)
        if is_bet and isinstance(item, dict) and headlines:
            wanted = normalize((item.get("evidence_headline") or "").lstrip("- "))
            for h in headlines:
                if wanted and normalize(h) == wanted:
                    item = dict(item, evidence_headline=h)
                    break
        return original_validate(item, now_il, is_bet, headlines)

    def poll_history_path():
        return f"ivr2:/{g['POLL_EXT']}/poll_history.txt"

    def load_poll_history(token):
        if not token:
            return []
        try:
            txt = read_text(token, poll_history_path())
            data = json.loads(txt) if txt else []
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def save_poll_history(token, kind, question, week):
        try:
            hist = load_poll_history(token)
            hist.append({"d": week, "kind": "סקר" if kind == "poll" else "הימור", "q": question})
            write_text(token, poll_history_path(), json.dumps(hist[-30:], ensure_ascii=False))
        except Exception as e:
            print(f"Poll history save failed: {e}")

    def run_weekly_polls(now_il, state):
        week = poll_slot(now_il)
        if week is None:
            return
        # בתוך החלון רץ בכל שעה עד שהסקר וההימור עלו
        token = os.environ.get("YEMOT_TOKEN", "")
        api_key = os.environ.get("GEMINI_API_KEY", "")
        if not token or not api_key:
            print("Polls skipped: missing YEMOT_TOKEN or GEMINI_API_KEY.")
            return

        pending = []
        for key, ext, label in (("poll", g["POLL_EXT"], "Poll"), ("bet", g["BET_EXT"], "Bet")):
            marker = f"ivr2:/{ext}/marker_{week}.txt"
            # שני סימונים (בימות וב-state.json) כדי למנוע העלאה כפולה
            if state.get(f"done_{key}") == week or (read_text(token, marker) or "").startswith("published"):
                print(f"{label}: already published for this slot.")
            else:
                pending.append((key, ext, label, marker))
        if not pending:
            return

        try:
            headlines = g["collect_week_headlines"](now_il)
            if len(headlines) < 10:
                print("Polls: not enough headlines.")
                return
            client = g["genai"].Client(api_key=api_key)
            data = g["poll_research"](client, headlines, now_il)
            if not data:
                print("Polls: no data from the model.")
                return
        except Exception as e:
            print(f"Weekly polls failed: {e}")
            return

        for key, ext, label, marker in pending:
            try:
                item = validate_poll_item(data.get(key), now_il, key == "bet", headlines)
                if not item:
                    print(f"{label}: not valid, will try again next run.")
                    continue
                # בלי יכולת לשמור סימון לא מעלים, כדי שלא ייווצרו כפילויות בכל שעה
                if g["POLLS_LIVE"] and (not write_text(token, marker, "pending")
                                        or read_text(token, marker) is None):
                    print(f"{label}: cannot save marker file in extension {ext}. Not publishing.")
                    continue
                if g["publish_poll"](token, ext, item, label, not g["POLLS_LIVE"]):
                    if g["POLLS_LIVE"]:
                        write_text(token, marker, "published")
                        save_poll_history(token, key, item["question"], week)
                        state[f"done_{key}"] = week
                        g["save_state"](state)
                else:
                    print(f"{label}: publish failed, see messages above.")
            except Exception as e:
                print(f"{label} publish failed: {e}")

    def poll_research(client, headlines, now_il):
        """כמו המקורית, עם פלט JSON מובנה, ניסיונות חוזרים והדפסת התשובה כשהיא לא נקראת."""
        use_search = g["POLLS_USE_SEARCH"]
        hist_block = ""
        try:
            hist = load_poll_history(os.environ.get("YEMOT_TOKEN", ""))
            if hist:
                hist_block = ("\n\nסקרים והימורים שכבר עלו בשבועות האחרונים (אל תחזור עליהם):\n"
                              + "\n".join(f"- ({x.get('kind')}) {x.get('q')}" for x in hist[-14:]) + "\n")
        except Exception as e:
            print(f"Poll history load failed: {e}")
        prompt = ((g["POLL_PROMPT"] if use_search else g["POLL_PROMPT_NO_SEARCH"])
                  .replace("__TODAY__", now_il.strftime("%d.%m.%Y"))
                  .replace("__HEADLINES__", "\n".join(f"- {h}" for h in headlines) + hist_block))
        cfg = {"temperature": 0.3}
        if use_search:
            cfg["tools"] = [g["types"].Tool(google_search=g["types"].GoogleSearch())]
        else:
            cfg["response_mime_type"] = "application/json"
        for attempt in range(1, 5):
            try:
                response = client.models.generate_content(
                    model=g["POLLS_MODEL"], contents=prompt,
                    config=g["types"].GenerateContentConfig(**cfg))
                data = g["parse_json_block"](response.text)
                if data:
                    return data
                print(f"Poll research attempt {attempt}: could not read JSON. Start of answer: "
                      f"{(response.text or '')[:300]!r}")
            except Exception as e:
                print(f"Poll research attempt {attempt} failed: {e}")
            if attempt < 4:
                g["time"].sleep(10)
        return None

    g["poll_research"] = poll_research
    g["validate_poll_item"] = validate_poll_item
    g["run_weekly_polls"] = run_weekly_polls

    # ---------- איסוף הידיעות והעלאה ----------
    g["main"] = lambda: upgraded_main(g)


# ==================================================
# צינתוק על אירוע חריג מאוד (שלוחה 1, בריצה השעתית)
# ==================================================
TZINTUK_PROMPT = """
אתה עורך משמרת בקו חדשות חרדי. לפניך ידיעות מהשעה האחרונה בלבד.
קבע אם קרה אירוע חריג ודרמטי במיוחד שמצדיק להקפיץ את המאזינים בצינתוק.
דוגמאות שכן: הכרזה פוליטית מכרעת (כמו הכרזת ראש מפלגה על כניסה או פרישה מהמרוץ, פירוק קואליציה, הכרעה על בחירות),
תקיפה גדולה או חריגה של ישראל או נגד ישראל, אסון כבד, פיגוע רב נפגעים, החלטה דרמטית של הממשלה או של בית המשפט העליון.
דוגמאות שלא: חדשות רגילות, התפתחות במו"מ שממשיך, ציטוט או התבטאות או ביקורת (גם של שגריר או איש ציבור זר), סקר,
תוכנית כלכלית או רפורמה, מעצר או חקירה, תאונה, חדשות חוץ (גם אם יש פצועים) שאין להן השפעה ישירה על ישראל, ידיעה בודדת שלא אומתה,
מינוי, טקס או השבעה, וכן הודעה על כוונה או על צעד עתידי ("מחר יובא לאישור", "בכוונת", "צפוי"). צינתוק רק על דבר שכבר קרה בפועל.
תנאים מחייבים: האירוע מופיע לפחות בשתי ידיעות נפרדות ממקורות שונים, והוא חדש ולא התפתחות קטנה של אירוע ישן.
תן ציון חומרה מ-1 עד 10. 9 ומעלה רק לאירוע שהוא כותרת ראשית בכל התקשורת, כזה שרוב המאזינים ירצו לדעת עליו מיד
(למשל מלחמה, תקיפה גדולה, אסון כבד, פיגוע רב נפגעים, נפילת ממשלה, הכרזה מכרעת על בחירות או על מהלך פוליטי היסטורי).
בספק, תן ציון נמוך מ-9. אל תמציא דבר שלא כתוב בידיעות.
החזר JSON בלבד: {"severity": מספר 1 עד 10, "alert": true או false, "topic": "נושא האירוע בכמה מילים", "reason": "משפט אחד"}
"""
TZINTUK_DEFAULT_LIST = "tzl:111"   # רשימת הצינתוק של שלוחה 9. אפשר לשנות כאן, או דרך המשתנה TZINTUK_PHONES
TZINTUK_STATE_NAME = "tzintuk_state.txt"
TZINTUK_MAX_PER_DAY = 2
TZINTUK_MIN_GAP_HOURS = 3


def tzintuk_state_path():
    return f"ivr2:/{POLL_EXT}/{TZINTUK_STATE_NAME}"


def tzintuk_load(token):
    text = yemot_download_text(token, tzintuk_state_path())
    try:
        return json.loads(text) if text else {}
    except Exception:
        return {}


def tzintuk_recent_topics(state, now_il, days=7):
    out = []
    for h in state.get("history", []) or []:
        try:
            if (now_il - datetime.fromisoformat(h["ts"])).total_seconds() <= days * 86400:
                out.append(h["topic"])
        except Exception:
            continue
    return out


def _topic_similar(a, b):
    wa = set(re.findall(r"[\u0590-\u05FF]{3,}", a or ""))
    wb = set(re.findall(r"[\u0590-\u05FF]{3,}", b or ""))
    if not wa or not wb:
        return False
    return len(wa & wb) / min(len(wa), len(wb)) >= 0.6


def tzintuk_judge(g, now_il, raw_items):
    """מחזיר {"topic":...} אם יש אירוע חריג מאוד שאפשר לצנתק עליו, אחרת None. לא שולח כלום."""
    token = os.environ.get("YEMOT_TOKEN", "")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    phones = os.environ.get("TZINTUK_PHONES", "").strip() or TZINTUK_DEFAULT_LIST
    if not (token and api_key and phones):
        print("Tzintuk: disabled (missing YEMOT_TOKEN, GEMINI_API_KEY or TZINTUK_PHONES).")
        return None
    if now_il.hour >= 23 or now_il.hour < 6:
        print("Tzintuk: night hours, not checking.")
        return None
    recent = [i for i in raw_items if (now_il - i["time_obj"]).total_seconds() <= 75 * 60]
    if len(recent) < 2:
        return None
    state = tzintuk_load(token)
    today = now_il.date().isoformat()
    count = state.get("count", 0) if state.get("date") == today else 0
    if count >= TZINTUK_MAX_PER_DAY:
        print("Tzintuk: daily limit reached.")
        return None
    try:
        last = datetime.fromisoformat(state["last"]) if state.get("last") else None
        if last and (now_il - last).total_seconds() < TZINTUK_MIN_GAP_HOURS * 3600:
            print("Tzintuk: too soon after the previous one.")
            return None
    except Exception:
        pass
    text = "\n---\n".join(i["news_content"].replace("---", " ") for i in recent)
    hist = tzintuk_recent_topics(state, now_il)
    prev = state.get("topic", "")
    if prev and prev not in hist:
        hist.append(prev)
    prompt = TZINTUK_PROMPT + (
        "\nאירועים שכבר צונתק עליהם בשבוע האחרון:\n" + "\n".join("- " + h for h in hist)
        + "\nאל תחזיר alert=true על אחד מהאירועים האלה, כולל התפתחויות נוספות שלו (נפגעים נוספים, תגובות, מעצרים, חקירה). "
        "אירוע חדש מאותו סוג, במקום אחר או בזמן אחר, נחשב אירוע נפרד." if hist else "")
    try:
        data = None
        last_err = None
        for wait in (0, 8, 20):
            if wait:
                time.sleep(wait)
            try:
                client = g["genai"].Client(api_key=api_key)
                resp = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    config=g["types"].GenerateContentConfig(
                        system_instruction=prompt, temperature=0.0, response_mime_type="application/json"),
                    contents=text)
                data = json.loads(resp.text or "{}")
                break
            except Exception as e:
                last_err = e
                print(f"Tzintuk: judge attempt failed: {e}")
        if data is None:
            raise last_err
    except Exception as e:
        print(f"Tzintuk: judge failed: {e}")
        return None
    print(f"Tzintuk judge: {data}")
    try:
        severity = float(data.get("severity", 0)) if isinstance(data, dict) else 0
    except Exception:
        severity = 0
    if isinstance(data, dict) and data.get("alert") is True and severity >= 9 and data.get("topic"):
        if any(_topic_similar(str(data["topic"]), h) for h in hist):
            print(f"Tzintuk: topic matches an event already alerted this week, skipping: {data['topic']}")
            return None
        return {"topic": str(data["topic"])[:120], "reason": str(data.get("reason", ""))[:240]}
    return None


def tzintuk_send(now_il, alert, test=False):
    """שולח צינתוק דרך ה-API של ימות המשיח ושומר סימון רק אם הוא הצליח."""
    token = os.environ.get("YEMOT_TOKEN", "")
    phones = os.environ.get("TZINTUK_PHONES", "").strip() or TZINTUK_DEFAULT_LIST
    param = os.environ.get("TZINTUK_PARAM", "phones").strip() or "phones"
    if not (token and phones):
        print("Tzintuk: missing YEMOT_TOKEN or TZINTUK_PHONES.")
        return False
    data = {"token": token, param: phones}
    caller = os.environ.get("TZINTUK_CALLER_ID", "").strip()
    if caller:
        data["callerId"] = caller
    try:
        res = requests.post(YEMOT_API + "RunTzintuk", data=data, timeout=60).json()
    except Exception as e:
        print(f"Tzintuk: send error: {e}")
        return False
    print(f"Tzintuk response: {res}")
    if not (isinstance(res, dict) and res.get("responseStatus") == "OK"):
        return False
    if not test:
        state = tzintuk_load(token)
        today = now_il.date().isoformat()
        count = state.get("count", 0) if state.get("date") == today else 0
        hist = [h for h in tzintuk_recent_topics(state, now_il) and state.get("history", [])
                if (now_il - datetime.fromisoformat(h["ts"])).total_seconds() <= 7 * 86400]
        hist.append({"ts": now_il.isoformat(), "topic": alert.get("topic", "")})
        new_state = {"date": today, "count": count + 1, "last": now_il.isoformat(),
                     "topic": alert.get("topic", ""), "history": hist}
        yemot_upload_bytes(token, f"ivr2:/{POLL_EXT}/{TZINTUK_STATE_NAME}", TZINTUK_STATE_NAME,
                           json.dumps(new_state, ensure_ascii=False).encode("utf-8"))
    return True



def next_edition_number(token, folder):
    """מספר הקובץ הבא בשלוחה. לא נסמך על רשימת הקבצים בלבד, כי היא לפעמים מתעכבת או חוזרת ריקה.
    לוקח את הגבוה מבין הרשימה לבין מספר שנשמר בקובץ lastnum.txt, ובודק שהקובץ לא קיים כדי לא לדרוס."""
    folder = yf(folder)
    listed = 0
    got_listing = False
    try:
        res = requests.post(YEMOT_API + "GetIVR2Dir",
                            data={"token": token, "path": f"ivr2:/{folder}/"}, timeout=15).json()
        files = res.get("files", []) if isinstance(res, dict) else []
        for file in files:
            found = re.findall(r"\d+", file.get("name", ""))
            if found:
                listed = max(listed, int(found[0]))
        got_listing = bool(files)
    except Exception as e:
        print(f"Folder {folder}: file listing failed: {e}")
    saved = 0
    text = yemot_download_text(token, f"ivr2:/{folder}/lastnum.txt")
    if text and text.strip().isdigit():
        saved = int(text.strip())
    if not got_listing and not saved:
        return None
    number = max(listed, saved) + 1
    for _ in range(50):
        if yemot_download_text(token, f"ivr2:/{folder}/{str(number).zfill(3)}.wav") is None:
            return str(number).zfill(3)
        number += 1
    return None



def _ims_item_time(item):
    """בפיד האזהרות של השירות המטאורולוגי אין תמיד תאריך פרסום; השעה נמצאת במזהה הפריט."""
    from email.utils import parsedate_to_datetime
    for key in ("published", "id", "guid", "updated"):
        v = item.get(key)
        if v:
            try:
                d = parsedate_to_datetime(str(v))
                if d.tzinfo is None:
                    d = d.replace(tzinfo=timezone.utc)
                return d
            except Exception:
                pass
    return None


def build_ai_text(entry, source_url, published):
    """הטקסט שנשלח לעורך: כותרת ותקציר מלאים, כולל פיסוק, שמות לועזיים ושעה."""
    def clean(text):
        text = re.sub(r'<[^>]+>', ' ', text or "")
        text = text.replace("&nbsp;", " ").replace("&quot;", '"').replace("&#39;", "'")
        return re.sub(r'\s+', ' ', text.replace("&amp;", "&")).strip()

    title = clean(entry.get("title", ""))
    if "news.google.com" in source_url:
        # בגוגל חדשות התקציר הוא רק הכותרת ושם האתר
        text = re.sub(r'\s+-\s+[^\-]{2,40}$', '', title)
    else:
        summary = clean(entry.get("summary", ""))[:3000]
        text = title + (". " + summary if summary and summary != title else "")
    if "02ws.co.il" in source_url:
        text = "תחזית לירושלים בלבד: " + text
    if "ims.gov.il" in source_url:
        text = re.sub(r'https?://\S+', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        text = "אזהרה רשמית של השירות המטאורולוגי (מנוסחת באנגלית, יש להקריא בעברית): " + text
    return f"[{published:%d.%m %H:%M}] {text}"


def shabbat_start_if_just_ended(g, now_il):
    """אם עכשיו בתוך כשעה מצאת שבת/חג/צום, מחזיר את שעת תחילת ההשבתה. אחרת None.
    זיהוי לפי השעון בלבד, כך שהמהדורה המיוחדת תעלה גם אם state.json לא נשמר בין ריצות."""
    day = now_il.date()
    if not g["_stop_kind"](day):
        return None
    start, end = g["_stop_window"](day)
    if end <= now_il < end + timedelta(minutes=100):
        d = day
        while g["_stop_kind"](d - timedelta(days=1)):
            d -= timedelta(days=1)
        return g["_stop_window"](d)[0]
    return None



# ==================================================
# תחזית אמיתית מנתוני מודל (Open-Meteo, חינמי וללא מפתח)
# ==================================================
WEATHER_CITIES = [("ירושלים", 31.77, 35.21), ("בני ברק (מישור החוף)", 32.08, 34.83),
                  ("חיפה (צפון)", 32.79, 34.99), ("באר שבע (דרום)", 31.25, 34.79)]
_WEEKDAYS_HE = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


def _weather_desc(code):
    try:
        c = int(code)
    except Exception:
        return ""
    if c == 0:
        return "בהיר"
    if c in (1, 2):
        return "מעונן חלקית"
    if c == 3:
        return "מעונן"
    if c in (45, 48):
        return "ערפל"
    if 51 <= c <= 57:
        return "טפטוף"
    if 61 <= c <= 67:
        return "גשם"
    if 71 <= c <= 77:
        return "שלג"
    if 80 <= c <= 82:
        return "ממטרים"
    if c in (85, 86):
        return "ממטרי שלג"
    if c >= 95:
        return "סופת רעמים"
    return ""


_WX_MODELS = ["ecmwf_ifs025", "icon_seamless", "gfs_seamless"]
_WX_VARS = ["temperature_2m_max", "temperature_2m_min", "precipitation_sum", "precipitation_probability_max",
            "wind_speed_10m_max", "weather_code"]


def _open_meteo(params):
    for attempt in range(3):
        try:
            resp = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=25)
            if resp.status_code == 200:
                return resp.json()
            print(f"Weather API status {resp.status_code}")
        except Exception as e:
            print(f"Weather API error: {e}")
        time.sleep(3)
    return None


def _merge_models(loc):
    """ממוצע בין כמה מודלי תחזית (או מודל יחיד אם זה מה שחזר). מחזיר מילון של רשימות לפי יום."""
    d = loc.get("daily") or {}
    dates = d.get("time") or []
    out = {"time": dates}
    for v in _WX_VARS:
        series = [d[k] for k in [v + "_" + m for m in _WX_MODELS] + [v] if d.get(k)]
        merged = []
        for i in range(len(dates)):
            vals = [s[i] for s in series if i < len(s) and s[i] is not None]
            if not vals:
                merged.append(None)
            elif v == "weather_code":
                merged.append(max(vals))
            else:
                merged.append(sum(vals) / len(vals))
        out[v] = merged
    return out


def weather_item(now_il):
    """פריט ידיעה עם תחזית אמיתית לארבעה ימים בכמה ערים: ממוצע של כמה מודלים, עם בדיקות היגיון. מחזיר None אם המקור לא זמין."""
    try:
        base = {
            "latitude": ",".join(str(c[1]) for c in WEATHER_CITIES),
            "longitude": ",".join(str(c[2]) for c in WEATHER_CITIES),
            "daily": ",".join(_WX_VARS),
            "timezone": "Asia/Jerusalem", "forecast_days": 4,
        }
        data = _open_meteo(dict(base, models=",".join(_WX_MODELS)))
        merged = None
        if data is not None:
            if isinstance(data, dict):
                data = [data]
            try:
                merged = [_merge_models(loc) for loc in data]
                if not all(m["time"] and any(x is not None for x in m["temperature_2m_max"]) for m in merged):
                    merged = None
            except Exception as e:
                print(f"Weather merge failed: {e}")
                merged = None
        if merged is None:
            print("Weather: multi-model request unusable, falling back to the default model.")
            data = _open_meteo(base)
            if data is None:
                return None
            if isinstance(data, dict):
                data = [data]
            merged = [_merge_models(loc) for loc in data]
        # ימים: [עיר][יום] -> מילון
        days = []
        for loc in merged:
            row = []
            for i, ds in enumerate(loc["time"][:4]):
                row.append({k: loc[k][i] for k in _WX_VARS} | {"date": ds, "i": i})
            days.append(row)
        # בדיקת היגיון: מינימום של אזור החוף או הצפון לא יהיה נמוך ממינימום ירושלים, ומקסימום לא נמוך ממינימום
        for ci, (name, _, _) in enumerate(WEATHER_CITIES):
            for di, day in enumerate(days[ci]):
                if day["temperature_2m_max"] is not None and day["temperature_2m_min"] is not None \
                        and day["temperature_2m_max"] < day["temperature_2m_min"]:
                    day["temperature_2m_max"] = day["temperature_2m_min"] = None
                if ci in (1, 2) and day["temperature_2m_min"] is not None:
                    jer = days[0][di]["temperature_2m_min"] if di < len(days[0]) else None
                    if jer is not None and day["temperature_2m_min"] < jer:
                        print(f"Weather sanity: {name} min {day['temperature_2m_min']:.1f} is below Jerusalem {jer:.1f}; dropping the minimum.")
                        day["temperature_2m_min"] = None
        lines = []
        for (name, _, _), row in zip(WEATHER_CITIES, days):
            parts = []
            for day in row:
                d0 = datetime.strptime(day["date"], "%Y-%m-%d").date()
                label = "היום" if day["i"] == 0 else ("מחר" if day["i"] == 1 else "יום " + _WEEKDAYS_HE[d0.weekday()])
                tmax, tmin = day["temperature_2m_max"], day["temperature_2m_min"]
                if tmax is None:
                    continue
                rain, prob, wind = day["precipitation_sum"], day["precipitation_probability_max"], day["wind_speed_10m_max"]
                desc = _weather_desc(day["weather_code"]) if day["weather_code"] is not None else ""
                s = f"{label}: {desc + ', ' if desc else ''}מקסימום {round(tmax)}"
                if tmin is not None:
                    s += f", מינימום {round(tmin)}"
                if rain is not None and rain >= 0.5:
                    s += f", גשם {rain:.0f} מ\"מ" if rain >= 1 else ", גשם קל"
                    if prob is not None:
                        s += f" (סיכוי {round(prob)} אחוז)"
                elif prob is not None and prob >= 40:
                    s += f", סיכוי לגשם {round(prob)} אחוז"
                if wind is not None and wind >= 40:
                    s += f", רוח חזקה עד {round(wind)} קמ\"ש"
                parts.append(s)
            if parts:
                lines.append(f"{name} - " + "; ".join(parts))
        if not lines:
            return None
        text = (f"[{now_il:%d.%m %H:%M}] תחזית מזג אוויר מנתוני מודל תחזית אוטומטי (ממוצע של כמה מודלים, "
                f"לא פרסום של השירות המטאורולוגי), טמפרטורות במעלות צלזיוס. אם חסר מינימום לעיר, אמור רק מקסימום:\n" + "\n".join(lines))
        return {"time_obj": now_il, "news_content": text}
    except Exception as e:
        print(f"Weather item failed: {e}")
        return None


# ---------- לוח תפקידים (נגזר מהידיעות), תאריך עברי ----------
ROSTER_PATH = "ivr2:/1/roster.json"
ROSTER_TITLES_NEWS = ["ראש הממשלה", "שר הביטחון", "שר החוץ", "שר האוצר", "ראש האופוזיציה", "הרמטכ\"ל", "נשיא המדינה",
                      "שר הפנים", "השר לביטחון לאומי", "השר לביטחון פנים", "יושב ראש הכנסת", "שרת התחבורה", "שר התחבורה"]
_ROSTER_STOP = set("""אמר אמרה מסר מסרה הודיע הודיעה ציין ציינה הגיב הגיבה הורה הורתה פנה פנתה נפגש נפגשה קבע קבעה אישר אישרה החליט החליטה
הבהיר הבהירה טען טענה תקף תקפה הדגיש הדגישה בירך בירכה יוביל יוביל יעביר הוסיף הוסיפה כתב כתבה ביקש ביקשה שוחח שוחחה לשעבר היוצא היוצאת
הנכנס הנכנסת הצהיר הצהירה הזהיר הזהירה דרש דרשה קרא קראה יגיע יגיעו צפוי צפויה עם על את של כי אם גם אך לא
בממשלה בממשלת הממשלה הקודמת הקודם הרפורמים להיערך לתקיפה קורא קורא לדחות לדחות שהוא שהיא אדריכל הצרפתי הבריטי האמריקאי הרוסי
האיראני הסעודי התורכי המצרי הגרמני בקואליציה בכנסת בישראל באיראן בלבנון בסוריה ברפורמה בתקציב מול ליד אחרי לפני בעקבות לקראת
נגד בעד כדי אבל או בין עד מאז כמו""".split())
_ROSTER_STOP |= {"היה", "היו", "יהיה", "כוח", "הרב"}
_ROSTER_ALLOW = {"הרצי", "הלוי"}


def _roster_name_ok(name):
    """שם תקין לבעל תפקיד: שתי מילים, בלי מילות קישור, פעלים, הטיות של 'ה' + גנטיליק, ובלי תחילית 'בממשל'."""
    parts = name.split()
    if len(parts) != 2:
        return False
    for w in parts:
        if w in _ROSTER_STOP:
            return False
        if w in _ROSTER_ALLOW:
            continue
        if re.match(r"^ה[\u05d0-\u05ea]{2,}י$", w):
            return False
        if re.match(r"^(?:בממשל|להי|לה[\u05d0-\u05ea]{3,}|לת[\u05d0-\u05ea]{3,}ה$)", w):
            return False
    return True


def build_roster(token, raw_text):
    """מחלץ מהידיעות מי מחזיק בתפקידים מרכזיים (השם הנפוץ ביותר אחרי כל תפקיד), ממזג עם לוח שמור בימות. מחזיר מילון תפקיד->שם."""
    stored = {}
    if token:
        try:
            txt = yemot_download_text(token, ROSTER_PATH)
            stored = json.loads(txt) if txt else {}
        except Exception:
            stored = {}
    found = {}
    for title in ROSTER_TITLES_NEWS:
        counts = {}
        for m in re.finditer(r'(?<![\u05d0-\u05ea])[\u05d5\u05dc\u05d1\u05de\u05db\u05e9]{0,2}' + re.escape(title).replace(r"\ ", " ") + r'[,\s]+([\u05d0-\u05ea\']{2,})\s+([\u05d0-\u05ea\']{2,})', raw_text):
            w1, w2 = m.group(1), m.group(2)
            if w1 in _ROSTER_STOP or w2 in _ROSTER_STOP:
                continue
            name = f"{w1} {w2}"
            if not _roster_name_ok(name):
                continue
            counts[name] = counts.get(name, 0) + 1
        if counts:
            best, c = max(counts.items(), key=lambda kv: kv[1])
            if c >= 2 or (c >= 1 and title not in stored):
                found[title] = best
    stored = {k: v for k, v in stored.items() if isinstance(v, str) and _roster_name_ok(v)}
    roster = dict(stored)
    roster.update(found)
    if token and roster != stored:
        try:
            yemot_upload_bytes(token, ROSTER_PATH, "roster.json", json.dumps(roster, ensure_ascii=False).encode("utf-8"))
        except Exception as e:
            print(f"Roster save failed: {e}")
    print(f"Roster: {roster}")
    return roster


_HEB_MONTHS = {1: "ניסן", 2: "אייר", 3: "סיוון", 4: "תמוז", 5: "אב", 6: "אלול", 7: "תשרי", 8: "חשוון", 9: "כסלו",
               10: "טבת", 11: "שבט", 12: "אדר", 13: "אדר שני"}
_HEB_DAY_LETTERS = {1: "אָלֶף", 2: "בֵּית", 3: "גִּימֶל", 4: "דָּלֶת", 5: "הֵא", 6: "וָו", 7: "זַיִן", 8: "חֵית",
                    9: "טֵית", 10: "יוֹד", 11: "יוֹד אָלֶף", 12: "יוֹד בֵּית", 13: "יוֹד גִּימֶל", 14: "יוֹד דָּלֶת",
                    15: "טֶט וָו", 16: "טֶט זַיִן", 17: "יוֹד זַיִן", 18: "יוֹד חֵית", 19: "יוֹד טֵית",
                    20: "כַּף", 21: "כַּף אָלֶף", 22: "כַּף בֵּית", 23: "כַּף גִּימֶל", 24: "כַּף דָּלֶת",
                    25: "כַּף הֵא", 26: "כַּף וָו", 27: "כַּף זַיִן", 28: "כַּף חֵית", 29: "כַּף טֵית", 30: "לָמֶד"}
# חודש עם ניקוד ואות ההיחס "ב", כדי שההקראה תהיה נכונה
_HEB_MONTHS_IN = {1: "בְּנִיסָן", 2: "בְּאִיָּיר", 3: "בְּסִיוָן", 4: "בְּתַמּוּז", 5: "בְּאָב", 6: "בֶּאֱלוּל",
                  7: "בְּתִשְׁרֵי", 8: "בְּחֶשְׁוָן", 9: "בְּכִסְלֵו", 10: "בְּטֵבֵת", 11: "בִּשְׁבָט",
                  12: "בַּאֲדָר", 13: "בַּאֲדָר שֵׁנִי"}


def hebrew_date_str(now_il):
    """"יום שני, עשרים ואחד בכסלו" לפתיח של עדכוני בוקר."""
    try:
        jc = _jcal(now_il.date())
        m, d = jc.jewish_month, jc.jewish_day
        if m == 12 and jc.is_jewish_leap_year():
            in_month = "בַּאֲדָר רִאשׁוֹן"
        else:
            in_month = _HEB_MONTHS_IN[m]
        day_words = _HEB_DAY_LETTERS.get(d, str(d))
        return f"יום {_WEEKDAYS_HE[now_il.weekday()]}, {day_words} {in_month}"
    except Exception as e:
        print(f"Hebrew date failed: {e}")
        return ""


FLASH_PROMPT = """
אתה עורך משמרת בקו חדשות חרדי. קרה אירוע חריג מאוד, והמאזינים קיבלו צינתוק. כתוב עדכון מיוחד קצר להקראה בקול.
האירוע: {topic}. {reason}
כללים:
1. סכם את האירוע מתחילתו ועד מה שידוע ברגע זה, לפי סדר זמנים, רק על סמך הידיעות שקיבלת והמהדורות הקודמות שמופיעות בסוף. אסור להמציא פרט, מספר, שם או ציטוט.
   כלול: מה קרה, איפה ומתי, מספר נפגעים או היקף הנזק אם נמסר, תגובות רשמיות ופעולות כוחות הביטחון, וההתפתחויות האחרונות לפי סדר זמנים.
2. אם יש פרטים שעדיין לא ידועים, אמור זאת במשפט קצר ("בשלב זה טרם נמסר...") ולא יותר.
3. נפגעים: מספרים כפי שנמסרו בלבד, בלשון מכובדת ובלי תיאורים גרפיים. אם הנתונים סותרים בין ידיעות, אמור "על פי הדיווחים הראשוניים" וציין את הטווח.
4. הכותרת "מבזק חריג בחדשות המידע, השעה…" כבר הוקראה לפני הטקסט שלך, ולכן אל תפתח בכותרת, בהכרזה או בדרמטיזציה. פתח ישירות בסיפור האירוע מתחילתו, לפי סדר זמנים, עד מה שידוע ברגע זה. אל תכתוב "כך התפתח האירוע" או "להלן ההשתלשלות".
5. אורך: מאה עשרים עד מאתיים וחמישים מילים, בלי כותרות, בלי רשימות ובלי סימני עיצוב.
6. אל תוסיף דעה, ניתוח, משפטי תמיכה או הערכות. אל תקריא את שם האתר או המקור. אם נאמר שם של גורם רשמי, ציין את תפקידו כפי שכתוב בידיעות בלבד.
7. אל תכלול תוכן שאינו הולם קהל שומר תורה ומצוות (בידור, ספורט, תיאורים לא צנועים).
8. אם הידיעות אינן מאפשרות לכתוב עדכון אמין, החזר בדיוק: NO_NEWS
"""


def flash_edition(g, raw_text, alert, prev_ctx, now_il):
    """עדכון מיוחד קצר על אירוע חריג (בריצת חצי השעה). מחזיר טקסט להקראה או ריק."""
    import ai_editor
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return ""
    system = FLASH_PROMPT.format(topic=alert.get("topic", ""), reason=alert.get("reason", ""))
    contents = raw_text
    if prev_ctx:
        contents += "\n\n=== מהדורות קודמות (להקשר בלבד) ===\n" + prev_ctx
    text = ""
    for attempt, wait in enumerate((10, 20, 40), 1):
        try:
            client = g["genai"].Client(api_key=api_key)
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                config=g["types"].GenerateContentConfig(system_instruction=system, temperature=0.2),
                contents=contents)
            text = (resp.text or "").strip()
            break
        except Exception as e:
            print(f"Flash edition attempt {attempt}/3 failed: {e}")
            if attempt < 3:
                time.sleep(wait)
    if not text or "NO_NEWS" in text:
        return ""
    body = ai_editor.prepare_text_for_tts(text)
    spoken = ai_editor.spoken_time(now_il.hour, now_il.minute) or f"{now_il:%H:%M}"
    intro = "מִבְזָק חָרִיג בְּחַדְשׁוֹת הַמֵּידָע. " + ai_editor.apply_pronunciation(f"השעה {spoken}.")
    outro = "עד כאן המבזק החריג."
    return f"{intro}\n\n{body}\n\n{outro}"


SITUATION_MODEL = "gemini-3.5-flash-lite"
SITUATION_HISTORY_PATH = "ivr2:/2/topics_history.txt"

SITUATION_PICK_PROMPT = """אתה עורך של קו חדשות חרדי. לפניך כותרות היום. בחר נושא אחד שהמאזין הממוצע, שאינו עוקב מקרוב אחרי החדשות, לא מבין את הרקע שלו, ושיש לו היסטוריה או תהליך שכדאי להסביר: פרשה משפטית או פוליטית, מהלך חקיקה, מערכה או חזית, משבר כלכלי או ציבורי, רפורמה.
כללים: הנושא חייב להיות מופיע בכותרות של היום. אל תבחר נושא שכבר הוסבר ברשימה "נושאים שהוסברו בעבר". העדף נושא גדול ומוכר, עם היסטוריה ידועה ומבוססת שאפשר להסביר בביטחון (ולא נושא טכני או נישתי). אל תבחר רכילות, ספורט, תרבות חילונית, אירוע מקומי קטן או נושא שאינו הולם קהל שומר תורה ומצוות.
החזר בדיוק שתי שורות, ובלי שום דבר אחר:
TOPIC: כותרת הנושא בקצרה (עד שמונה מילים)
FOCUS: משפט אחד שמבהיר מה בדיוק להסביר
אם אין נושא מתאים, החזר רק: NO_TOPIC
"""

SITUATION_WRITE_PROMPT = """אתה כותב קטע הסבר קצר להקראה בקול בקו חדשות חרדי, בסגנון ערך באנציקלופדיה: מה זה, איך זה התחיל, איך זה התפתח עד היום, ומה המשמעות. הקהל לא עוקב מקרוב אחרי החדשות ולא מכיר את הרקע.
הנושא: {topic}
מוקד ההסבר: {focus}
מבנה: (1) משפט פתיחה שמסביר במה מדובר ולמה זה בחדשות היום. (2) הרקע וההתפתחות לפי סדר זמנים, מההתחלה ועד היום. (3) המצב היום, על פי הכותרות שלמטה בלבד. (4) מה המשמעות ומה האפשרויות הידועות להמשך, בלי תחזיות ובלי השערות.
כללים:
- אורך: ארבע מאות וחמישים עד שש מאות וחמישים מילים. בלי כותרות, בלי רשימות, בלי סימני עיצוב.
- דיוק מעל הכול: כתוב רק עובדות מבוססות וידועות. אם אינך בטוח בתאריך, במספר, בשם או בציטוט, אל תכתוב אותו, או כתוב במילים כלליות ("לפני כמה שנים", "בשנים האחרונות"). המצב של היום נלקח רק מהכותרות.
- בנושא משפטי: כבוד מלא לחזקת החפות. "לפי כתב האישום", "הוא מכחיש". בלי שיפוט ובלי הטיה לאף צד ואף מפלגה.
- בנושא גיוס חרדים: ניסוח קר ועובדתי, בלי מילות שבח והישג, ומותר משפט אחד מיוחס שהציבור החרדי ורבניו מתנגדים לגיוס מתוך דאגה ללימוד התורה ולשמירת המצוות.
- לשון דיבור תקנית ומכובדת, משפטים קצרים וברורים, מספרים במילים. אל תזכיר מקורות או אתרים. בלי הומור.
- אל תכלול תוכן שאינו הולם קהל שומר תורה ומצוות.
- אל תפתח במילים "בנוסף" או "כמו כן", ואל תאמר שאתה מסביר: פשוט התחל.
- אם אי אפשר לכתוב הסבר אמין, החזר בדיוק: NO_NEWS
כותרות היום:
{headlines}
"""

SITUATION_CHECK_PROMPT = """אתה בודק עובדות קפדן. לפניך טקסט הסבר להקראה, והכותרות של היום. עבור על הטקסט והסר או נסח מחדש בצורה כללית כל פרט ספציפי (תאריך, מספר, שם, ציטוט, שם של תפקיד) שאינך בטוח בו לגמרי או שאינו מבוסס. פרט שמופיע בכותרות נשאר. אל תוסיף מידע חדש, ואל תקצר את הטקסט יותר מהנדרש.
החזר את הטקסט המתוקן בלבד, באותו סגנון, בלי הערות ובלי הסברים.
הטקסט:
{text}

כותרות היום:
{headlines}
"""


def _gen_text(g, system, contents, temperature=0.3, tries=3):
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return ""
    for attempt in range(1, tries + 1):
        try:
            client = g["genai"].Client(api_key=api_key)
            resp = client.models.generate_content(
                model=SITUATION_MODEL,
                config=g["types"].GenerateContentConfig(system_instruction=system, temperature=temperature),
                contents=contents)
            return (resp.text or "").strip()
        except Exception as e:
            print(f"Situation call attempt {attempt}/{tries} failed: {e}")
            if attempt < tries:
                time.sleep(10 * attempt)
    return ""


def situation_edition(g, now_il, token):
    """תמונת מצב: הסבר רקע על נושא אחד מחדשות היום. מחזיר טקסט להקראה או ריק."""
    import ai_editor
    from concurrent.futures import ThreadPoolExecutor
    feedparser = g["feedparser"]
    def _fetch(src):
        try:
            return feedparser.parse(src, agent=g["USER_AGENT"]).entries[:25]
        except Exception:
            return []
    titles, seen_t = [], set()
    with ThreadPoolExecutor(max_workers=8) as ex:
        for entries in ex.map(_fetch, sources_general):
            for it in entries:
                try:
                    if not getattr(it, "published_parsed", None):
                        continue
                    pub = datetime(*it.published_parsed[:6], tzinfo=timezone.utc).astimezone(now_il.tzinfo)
                    if (now_il - pub).total_seconds() > 24 * 3600:
                        continue
                    if is_blocked(it) or is_hyperlocal(it) or is_low_value(it) or is_plain_lesson(it):
                        continue
                    t = re.sub(r'\s*-\s*[^\-]+\s*$', '', it.title.strip())
                    t = re.sub(r'<.*?>|[A-Za-z]+', '', t).strip()
                    key = " ".join(re.findall(r'[\u0590-\u05FF]{3,}', t)[:6])
                    if len(t) < 12 or key in seen_t:
                        continue
                    seen_t.add(key)
                    titles.append(t)
                except Exception:
                    continue
    print(f"Situation: {len(titles)} headlines")
    if len(titles) < 8:
        return ""
    headlines = "\n".join("- " + t for t in titles[:80])
    hist_txt = yemot_download_text(token, SITUATION_HISTORY_PATH) if token else ""
    hist = [l.strip() for l in (hist_txt or "").splitlines() if l.strip()][-30:]
    draft = ""
    topic = focus = ""
    tried = []
    for _round in range(3):
        pick = _gen_text(g, SITUATION_PICK_PROMPT + "\nנושאים שהוסברו בעבר או שנכשלו:\n"
                         + ("\n".join(hist + tried) or "(אין)"),
                         "כותרות היום:\n" + headlines, temperature=0.2)
        m_t = re.search(r"TOPIC:\s*(.+)", pick or "")
        m_f = re.search(r"FOCUS:\s*(.+)", pick or "")
        if not m_t or "NO_TOPIC" in (pick or ""):
            print("Situation: no suitable topic.")
            break
        topic = m_t.group(1).strip().strip('"')
        focus = (m_f.group(1).strip() if m_f else topic)
        print(f"Situation topic (round {_round + 1}): {topic}")
        out = _gen_text(g, SITUATION_WRITE_PROMPT.format(topic=topic, focus=focus, headlines=headlines),
                        "כתוב את ההסבר.", temperature=0.3)
        n_words = len((out or "").split())
        if out and "NO_NEWS" not in out and n_words >= 150:
            draft = out
            break
        print(f"Situation: draft rejected ({n_words} words, NO_NEWS={'NO_NEWS' in (out or '')}). Trying another topic.")
        tried.append(topic)
    if not draft:
        print("Situation: no reliable draft.")
        return ""
    checked = _gen_text(g, SITUATION_CHECK_PROMPT.format(text=draft, headlines=headlines), "בדוק ותקן.", temperature=0.1)
    if checked and len(checked.split()) >= max(150, int(len(draft.split()) * 0.6)):
        draft = checked
    else:
        print("Situation: check pass unusable, using draft.")
    try:
        draft = ai_editor.clean_v56(draft)
    except Exception as e:
        print(f"Situation clean failed: {e}")
    draft = re.sub(r"[*#]+", "", draft)
    body = ai_editor.prepare_text_for_tts(draft)
    spoken = ai_editor.spoken_time(now_il.hour, now_il.minute) or f"{now_il:%H:%M}"
    topic_spoken = ai_editor.apply_pronunciation(topic)
    intro = ai_editor.apply_pronunciation(f"אתם מאזינים לתמונת מצב, השעה {spoken}. הנושא: {topic_spoken}.")
    outro = "עד כאן תמונת מצב. תודה שהאזנתם."
    if token:
        try:
            hist = (hist + [topic])[-30:]
            yemot_upload_bytes(token, SITUATION_HISTORY_PATH, "topics_history.txt", "\n".join(hist).encode("utf-8"))
        except Exception as e:
            print(f"Situation history save failed: {e}")
    return f"{intro}\n\n{body}\n\n{outro}"
PREV_EDITIONS_PATH = "ivr2:/1/prev_editions.txt"
WEEK_EDITIONS_PATH = "ivr2:/1/week_editions.txt"
WEEK_DAYS = 7


def load_week_editions(token, now_il):
    """כל המהדורות מהשבוע האחרון (נוסח מקוצר), לסינון חזרות בקוד ולסימון ידיעות שכבר נאמרו."""
    if not token:
        return ""
    txt = yemot_download_text(token, WEEK_EDITIONS_PATH)
    if not txt:
        return ""
    try:
        items = json.loads(txt)
    except Exception:
        return ""
    out = []
    for it in items:
        try:
            ts = datetime.fromisoformat(it["ts"])
            if 0 < (now_il - ts).total_seconds() <= WEEK_DAYS * 86400:
                out.append(it["text"])
        except Exception:
            continue
    return "\n".join(out)


def _entry_kind(it, ts):
    """סוג המהדורה השמורה: midnight / extended / regular. רשומות ישנות בלי סוג נקבעות לפי השעה."""
    k = it.get("kind")
    if k in ("midnight", "extended", "regular"):
        return k
    if ts.hour == 0:
        return "midnight"
    return "extended" if ts.hour in (7, 14, 19) else "regular"


def load_prev_editions(token, now_il, mode="regular"):
    """הקשר לעורך, לפי סוג המהדורה הנוכחית:
    regular - עד 4 המהדורות האחרונות (כל סוג) מ-8 השעות האחרונות.
    extended - רק המהדורה המורחבת או מהדורת חצות הקודמת (עד 60 שעות אחורה).
    midnight - רק מהדורת חצות הקודמת (עד 60 שעות אחורה)."""
    if not token:
        return ""
    txt = yemot_download_text(token, PREV_EDITIONS_PATH)
    if not txt:
        return ""
    try:
        items = json.loads(txt)
    except Exception:
        return ""
    parsed = []
    for it in items:
        try:
            ts = datetime.fromisoformat(it["ts"])
            parsed.append((ts, _entry_kind(it, ts), it["text"]))
        except Exception:
            continue
    parsed.sort(key=lambda x: x[0])
    if mode == "regular":
        out = [f"[מהדורת {ts:%H:%M}] {t}" for ts, k, t in parsed[-4:]
               if (now_il - ts).total_seconds() <= 8 * 3600]
        return "\n\n".join(out)
    wanted = ("midnight",) if mode == "midnight" else ("midnight", "extended")
    for ts, k, t in reversed(parsed):
        if k in wanted and 0 < (now_il - ts).total_seconds() <= 60 * 3600:
            label = "מהדורת חצות הקודמת" if k == "midnight" else "המהדורה המורחבת הקודמת"
            return f"[{label}, {ts:%d.%m %H:%M}] {t}"
    return ""


def load_since_editions(token, now_il):
    """מהדורה מורחבת או מהדורת חצות: כל המהדורות הרגילות והקצרות שנאמרו מאז המהדורה המורחבת (או חצות) הקודמת.
    משמש לבדיקת השלמה: המורחבת חייבת לכלול גם מה שנאמר בהן."""
    if not token:
        return ""
    txt = yemot_download_text(token, PREV_EDITIONS_PATH)
    if not txt:
        return ""
    try:
        items = json.loads(txt)
    except Exception:
        return ""
    parsed = []
    for it in items:
        try:
            ts = datetime.fromisoformat(it["ts"])
            parsed.append((ts, _entry_kind(it, ts), it["text"]))
        except Exception:
            continue
    parsed.sort(key=lambda x: x[0])
    last = None
    for ts, k, t in reversed(parsed):
        if k in ("midnight", "extended") and 0 < (now_il - ts).total_seconds() <= 60 * 3600:
            last = ts
            break
    if last is None:
        return ""
    out = [f"[מהדורה של {ts:%H:%M}] {t}" for ts, k, t in parsed
           if k == "regular" and last < ts < now_il]
    return "\n\n".join(out)[-12000:]


def _norm_words(s):
    out = set()
    for w in re.findall(r'[\u05d0-\u05ea0-9]{3,}', s):
        if len(w) > 4 and w[0] in "הובלמכש":
            w = w[1:]
        if len(w) >= 4 or w.isdigit():
            out.add(w)
    return out


def tag_repeated(raw_text, prev_ctx, tag_text="כבר דווח במהדורה קודמת"):
    """מסמן ידיעות שרוב המילים המייחדות שלהן כבר נאמרו במהדורות הקודמות. לא מוחק: העורך יכלול אותן רק אם יש בהן עובדה חדשה."""
    if not prev_ctx:
        return raw_text
    prev = _norm_words(prev_ctx)
    chunks = raw_text.split("\n---\n")
    tagged = 0
    for i, c in enumerate(chunks):
        if "תחזית מזג אוויר מנתוני מודל" in c:
            continue
        body = re.sub(r"^\s*\[[^\]]*\]\s*", "", c).split(" פירוט: ")[0]
        w = _norm_words(body)
        if len(w) >= 8 and len(w & prev) / len(w) >= 0.55:
            m = re.match(r"^(\s*\[[^\]]*\]\s*)", c)
            tag = f"({tag_text}; כלול רק אם יש בו עובדה חדשה) "
            chunks[i] = (m.group(1) + tag + c[m.end():]) if m else tag + c
            tagged += 1
    if tagged:
        print(f"Tagged {tagged} item(s) as already reported in previous editions.")
    return "\n---\n".join(chunks)


def save_prev_edition(token, now_il, edition, kind="regular", eh=None):
    if not token or not edition:
        return
    items = []
    txt = yemot_download_text(token, PREV_EDITIONS_PATH)
    if txt:
        try:
            items = json.loads(txt)
        except Exception:
            items = []
    body = re.sub(r"\s+", " ", edition).strip()[:4500]
    items.append({"ts": now_il.isoformat(), "kind": kind, "text": body,
                  "eh": (now_il.hour if eh is None else eh)})
    # שומרים: 6 מהדורות רגילות אחרונות, 3 מורחבות ושתי מהדורות חצות
    keep = []
    counts = {"regular": 6, "extended": 3, "midnight": 2}
    seen_k = {"regular": 0, "extended": 0, "midnight": 0}
    for it in reversed(items):
        try:
            k = _entry_kind(it, datetime.fromisoformat(it["ts"]))
        except Exception:
            continue
        if seen_k[k] < counts[k]:
            seen_k[k] += 1
            keep.append(it)
    items = list(reversed(keep))
    yemot_upload_bytes(token, PREV_EDITIONS_PATH, "prev_editions.txt",
                       json.dumps(items, ensure_ascii=False).encode("utf-8"))
    # זיכרון שבועי (מקוצר), רק לסינון חזרות
    try:
        wk = []
        wtxt = yemot_download_text(token, WEEK_EDITIONS_PATH)
        if wtxt:
            wk = json.loads(wtxt)
        wk.append({"ts": now_il.isoformat(), "kind": kind, "text": re.sub(r"\s+", " ", edition).strip()[:3000]})
        wk = [w for w in wk if (now_il - datetime.fromisoformat(w["ts"])).total_seconds() <= WEEK_DAYS * 86400]
        yemot_upload_bytes(token, WEEK_EDITIONS_PATH, "week_editions.txt",
                           json.dumps(wk, ensure_ascii=False).encode("utf-8"))
    except Exception as e:
        print(f"Week memory save failed: {e}")


# ==================================================
# קריאת גוף הכתבה (גרסה 48)
# ==================================================
# רוב המקורות הם חיפושי Google News, שמחזירים רק כותרת. כאן הקו פותח את הכתבה עצמה ומעביר לעורך את הפסקאות הראשונות.
# בלי ספריות חדשות ובלי קריאות נוספות ל-Gemini. כל כשל בדרך משאיר את הידיעה עם הכותרת בלבד, כמו קודם.
# כדי לכבות לגמרי: ENRICH_MAX_ITEMS = 0
ENRICH_MAX_ITEMS = 40        # כמה ידיעות לכל היותר מועשרות בכל ריצה
ENRICH_TIME_BUDGET = 45      # תקרת זמן כוללת בשניות. מעבר לכך ממשיכים עם מה שנאסף
ENRICH_BODY_CHARS = 1300     # כמה תווים מהכתבה נשלחים לעורך
ENRICH_FOLDERS = ("1", "7", "8")
_ENRICH_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_BOILER = re.compile(r'כל הזכויות|קראו עוד|קרא עוד|לכתבה המלאה|הירשמו|הרשמו|תגובות|שתפו|פרסומת|'
                     r'cookie|עוגיות|הצטרפו|עקבו אחרינו|לחצו כאן|צפו גם|מומלץ|בקרוב')
_gn_fail = {"n": 0, "ok": 0}


def _gn_resolve(url):
    """מפענח קישור של Google News לכתובת האתר האמיתי. מחזיר None אם לא הצליח."""
    import base64
    from urllib.parse import quote, urlparse as _up
    path = _up(url).path
    if "/articles/" not in path and "/read/" not in path:
        return url
    gid = path.rstrip("/").split("/")[-1]
    # פורמט ישן: הכתובת מקודדת בתוך המזהה
    try:
        raw = base64.urlsafe_b64decode(gid + "=" * (-len(gid) % 4))
        if raw.startswith(b"\x08\x13\x22"):
            raw = raw[3:]
        if raw.endswith(b"\xd2\x01\x00"):
            raw = raw[:-3]
        m = re.search(rb'https?://[\x21-\x7e]+', raw)
        if m:
            return m.group(0).decode()
    except Exception:
        pass
    # פורמט חדש: בקשה ל-batchexecute
    hdr = {"User-Agent": _ENRICH_UA, "Cookie": "CONSENT=YES+cb"}
    r = requests.get(f"https://news.google.com/rss/articles/{gid}", headers=hdr, timeout=(5, 8))
    sg = re.search(r'data-n-a-sg="([^"]+)"', r.text)
    ts = re.search(r'data-n-a-ts="([^"]+)"', r.text)
    if not (sg and ts):
        return None
    inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
             '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"%s",%s,"%s"]' % (gid, ts.group(1), sg.group(1)))
    payload = json.dumps([[["Fbv4je", inner]]])
    r2 = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                       headers={**hdr, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                       data="f.req=" + quote(payload), timeout=(5, 8))
    parts = r2.text.split("\n\n")
    data = json.loads(parts[1])
    return json.loads(data[0][2])[1]


def _article_text(url, title):
    """מחזיר פסקאות פתיחה של הכתבה, או מחרוזת ריקה."""
    r = requests.get(url, headers={"User-Agent": _ENRICH_UA, "Accept-Language": "he-IL,he;q=0.9"},
                     timeout=(5, 9), stream=True)
    if r.status_code != 200 or "html" not in r.headers.get("content-type", "").lower():
        return ""
    buf = b""
    for chunk in r.iter_content(65536):
        buf += chunk
        if len(buf) > 600000:
            break
    r.close()
    page = buf.decode("utf-8", errors="replace")
    text = ""
    # 1. JSON-LD: articleBody
    m = re.search(r'"articleBody"\s*:\s*"((?:[^"\\]|\\.)*)"', page)
    if m:
        try:
            text = json.loads('"' + m.group(1) + '"')
        except Exception:
            text = ""
    # 2. פסקאות
    if len(text) < 200:
        cleaned = re.sub(r'(?is)<(script|style|nav|header|footer|aside|form|noscript)\b.*?</\1>', ' ', page)
        paras = []
        for p in re.findall(r'(?is)<p\b[^>]*>(.*?)</p>', cleaned):
            p = html.unescape(re.sub(r'(?s)<[^>]+>', ' ', p))
            p = re.sub(r'\s+', ' ', p).strip()
            if len(p) >= 45 and len(re.findall(r'[\u0590-\u05FF]+', p)) >= 6 and not _BOILER.search(p):
                paras.append(p)
        text = " ".join(paras)
    # 3. תיאור מטא
    if len(text) < 120:
        md = (re.search(r'(?is)<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']+)', page)
              or re.search(r'(?is)<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:description|description)["\']', page))
        if md:
            text = html.unescape(md.group(1))
    text = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', text))).strip()
    # הגנה מדף שגוי (הסכמת עוגיות, דף שגיאה): חייבות להיות מילים משותפות עם הכותרת
    tw = {w for w in re.findall(r'[\u0590-\u05FF]{3,}', title)}
    if len(tw & set(re.findall(r'[\u0590-\u05FF]{3,}', text[:2500]))) < 2:
        return ""
    if len(text) <= len(title) + 40:
        return ""
    return text[:ENRICH_BODY_CHARS].rsplit(" ", 1)[0]


def _enrich_one(item):
    link, title = item.get("link", ""), item.get("title", "")
    if not link:
        return ""
    url = link
    if "news.google.com" in link:
        if _gn_fail["n"] >= 6 and _gn_fail["ok"] == 0:
            return ""   # Google חוסם: מפסיקים לנסות
        try:
            url = _gn_resolve(link)
        except Exception:
            url = None
        if not url or "google.com" in url:
            _gn_fail["n"] += 1
            return ""
        _gn_fail["ok"] += 1
    return _article_text(url, title)


def enrich_items(raw_items, folder, deadline_s=None):
    """מוסיף לכל ידיעה (עד התקרה) את הפירוט מהכתבה. מחזיר כמה הועשרו."""
    if ENRICH_MAX_ITEMS <= 0 or str(folder) not in ENRICH_FOLDERS:
        return 0
    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as _TO
    _gn_fail["n"] = 0
    _gn_fail["ok"] = 0
    cands, seen_sets = [], []
    for it in reversed(raw_items):                   # מהחדשה לישנה
        if not it.get("link") or len(it["news_content"]) > 400 or " פירוט: " in it["news_content"]:
            continue
        ws = set(re.findall(r'[\u0590-\u05FF]{4,}', it.get("title", "")))
        if len(ws) >= 3 and any(len(ws & s) / max(1, min(len(ws), len(s))) >= 0.6 for s in seen_sets):
            continue                                  # אותו אירוע ממקור אחר: מעשירים רק אחד
        seen_sets.append(ws)
        cands.append(it)
        if len(cands) >= ENRICH_MAX_ITEMS:
            break
    if not cands:
        return 0
    start = time.time()
    budget = deadline_s or ENRICH_TIME_BUDGET
    done = 0
    ex = ThreadPoolExecutor(max_workers=8)
    futs = {ex.submit(_enrich_one, it): it for it in cands}
    try:
        for f in as_completed(futs, timeout=budget):
            it = futs[f]
            try:
                body = f.result()
            except Exception:
                body = ""
            if body:
                it["news_content"] = it["news_content"] + " פירוט: " + body.replace("---", " ")
                done += 1
    except _TO:
        print("Enrichment: time budget reached, continuing with what was collected.")
    ex.shutdown(wait=False, cancel_futures=True)
    print(f"Enrichment: {done}/{len(cands)} items got article text in {time.time() - start:.0f}s")
    return done


def upgraded_main(g):
    """כמו main המקורי. ההבדלים: טקסט מלא לעורך, וסינון אתרים בשלוחות 5-8."""
    TIMEZONE = g["TIMEZONE"]
    feedparser = g["feedparser"]
    requests = g["requests"]
    clean_tts = g["clean_text_for_tts"]
    is_shabbat_time = g["is_shabbat_time"]
    save_state = g["save_state"]
    save_history = g["save_history"]

    print("news.py version: 68")
    old_news = g["load_history"]()
    old_news_set = set(old_news)
    now_il = datetime.now(TIMEZONE)

    scheduled_hours = {"1": None, "2": [19], "5": [0, 7, 14, 19], "6": [0, 7, 14, 19],
                       "7": [0, 7, 14, 19], "8": [0, 7, 14, 19]}
    extended = {7: 7 * 3600, 14: 7 * 3600, 19: 5 * 3600, 0: 24 * 3600}

    state = g["load_state"]()

    if is_shabbat_time(now_il):
        print("Shabbat mode active - skipping regular news run.")
        state["skipped_for_shabbat"] = True
        save_state(state)
        return

    shabbat_start = shabbat_start_if_just_ended(g, now_il)
    if shabbat_start is not None and state.get("motzei_done") == now_il.date().isoformat():
        shabbat_start = None  # המהדורה המיוחדת של הערב הזה כבר עלתה
    first_after_shabbat = state.get("skipped_for_shabbat", False) or shabbat_start is not None
    if first_after_shabbat:
        print("First edition after Shabbat: special opening and extended edition.")
    last_before_shabbat = is_shabbat_time(now_il + timedelta(hours=1))

    g["run_truth_segment"](now_il)
    g["run_weekly_polls"](now_il, state)

    if os.environ.get("TZINTUK_TEST") == "1":
        # בדיקה ידנית בלבד: שולח צינתוק אחד ולא נספר במגבלה היומית
        print("Tzintuk test requested.")
        tzintuk_send(now_il, {"topic": "test"}, test=True)

    # הרצת חצי שעה (ניסיון חוזר): רצה רק על שלוחות שהמהדורה של השעה הנוכחית שלהן לא הושלמה
    hour_key = now_il.strftime("%Y-%m-%d %H")
    is_retry_run = now_il.minute >= 25
    yemot_token = os.environ.get("YEMOT_TOKEN", "")

    def done_path(f):
        return f"ivr2:/{yf(f)}/done_marker.txt" if str(f) != "8" else "ivr2:/7/done_marker_8.txt"

    def is_done(f, key=None):
        # הסימון נשמר בימות (ולא בקובץ מקומי), כדי שיישמר בין הרצות
        key = key or hour_key
        if state.get(f"done_{f}") == key:
            return True
        if not yemot_token:
            return False
        txt = yemot_download_text(yemot_token, done_path(f))
        return bool(txt) and txt.strip() == key

    def mark_done(f, key=None):
        key = key or hour_key
        state[f"done_{f}"] = key
        save_state(state)
        if yemot_token:
            try:
                yemot_upload_bytes(yemot_token, done_path(f), "done_marker.txt", key.encode("utf-8"))
            except Exception as e:
                print(f"Done marker save failed for folder {f}: {e}")

    # ---- v57: ריצה שהתעכבה, ומניעת מהדורה כפולה באותה שעה ----
    FORCE_ED = os.environ.get("FORCE_EDITION") == "1"
    run_start = time.time()
    base_prev = (now_il - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    key_prev = base_prev.strftime("%Y-%m-%d %H")

    def tlog(msg):
        print(f"[{int(time.time() - run_start)}s] {msg}")

    def saved_edition_hours():
        """זוגות (תאריך, שעת מהדורה) של מהדורות שלוחה 1 השמורות. None אם הקריאה נכשלה."""
        if not yemot_token:
            return None
        txt = yemot_download_text(yemot_token, PREV_EDITIONS_PATH)
        if not txt:
            return None
        try:
            items = json.loads(txt)
        except Exception:
            return None
        out = set()
        for it in items:
            try:
                ts = datetime.fromisoformat(it["ts"])
                out.add((ts.date().isoformat(), int(it.get("eh", ts.hour))))
            except Exception:
                continue
        return out

    def catchup_for(f):
        """אם הריצה התחילה בשעה הראשונה שאחרי שעת מהדורה מורחבת (או מהדורת שלוחה 5-8) שלא הושלמה, מחזיר את שעת המהדורה שהוחמצה.
        בכל ספק (שגיאת קריאה מימות) לא מבצע."""
        if FORCE_ED or not yemot_token or now_il.minute >= 50:
            return None
        h = base_prev.hour
        allowed_f = [0, 7, 14, 19] if str(f) == "1" else scheduled_hours.get(str(f))
        if not allowed_f or h not in allowed_f:
            return None
        if first_after_shabbat or is_shabbat_time(now_il - timedelta(hours=1)):
            return None
        marker = yemot_download_text(yemot_token, done_path(f))
        if marker is None:
            return None
        if marker.strip() == key_prev or state.get(f"done_{f}") == key_prev:
            return None
        if str(f) == "1":
            hrs = saved_edition_hours()
            if hrs is None or (base_prev.date().isoformat(), h) in hrs:
                return None
        return h

    for folder, category in g["categories"].items():
        allowed = scheduled_hours.get(str(folder))
        cu_hour = None
        if now_il.hour not in (allowed or [now_il.hour]) or str(folder) == "1":
            try:
                cu_hour = catchup_for(folder)
            except Exception as e:
                print(f"Catch-up check failed for folder {folder}: {e}")
                cu_hour = None
        if cu_hour is None and allowed is not None and now_il.hour not in allowed:
            print(f"Skipping folder {folder} - not scheduled for hour {now_il.hour}")
            continue
        eff_hour = cu_hour if cu_hour is not None else now_il.hour
        eff_key = key_prev if cu_hour is not None else hour_key
        late_s = (now_il - base_prev).total_seconds() if cu_hour is not None else 0
        tlog(f"Folder {folder}: start (edition hour {eff_hour})")
        flash_mode = False
        if cu_hour is not None:
            print(f"Catch-up: the {cu_hour}:00 edition of folder {folder} was not completed. Producing it now.")
        elif is_retry_run and is_done(folder):
            if str(folder) == "1":
                # המהדורה השעתית כבר עלתה: בריצת חצי השעה בודקים רק אם קרה אירוע חריג מאוד
                flash_mode = True
                print("Half-hour run: folder 1 already done. Checking for a major event only.")
            else:
                print(f"Retry run: folder {folder} already completed for this hour. Skipping.")
                continue
        elif is_retry_run:
            print(f"Retry run: folder {folder} was not completed this hour. Trying again.")
        elif is_done(folder) and not FORCE_ED:
            print(f"Folder {folder}: this hour's edition was already completed. Skipping (no duplicate).")
            continue

        if str(folder) == "2":
            token2 = os.environ.get("YEMOT_TOKEN", "")
            try:
                edition2 = situation_edition(g, now_il, token2)
            except Exception as e:
                print(f"Situation edition failed: {e}")
                edition2 = ""
            if not edition2:
                print("Folder 2: no edition produced. Not marking done, so the retry run can try again.")
                continue
            mp3_2, wav_2 = "news_2.mp3", "news_2.wav"
            ok2 = False
            try:
                asyncio.run(g["create_tts"](edition2.strip(), mp3_2))
                audio2 = g["AudioSegment"].from_mp3(mp3_2).set_frame_rate(8000).set_channels(1).set_sample_width(2)
                audio2.export(wav_2, format="wav")
                n2 = next_edition_number(token2, folder)
                if n2 is None:
                    print("Folder 2: could not determine a safe file number. Not uploading.")
                else:
                    with open(wav_2, "rb") as f2:
                        up2 = requests.post(g["YEMOT_API"] + "UploadFile", files={"file": f2},
                                            data={"token": token2, "path": f"ivr2:/{yf(folder)}/{n2}.wav",
                                                  "convertAudio": "1"}, timeout=60).json()
                    if up2.get("responseStatus") == "OK":
                        ok2 = True
                        print(f"Uploaded situation picture to folder 2/{n2}.wav: OK")
                        yemot_upload_bytes(token2, f"ivr2:/{yf(folder)}/lastnum.txt", "lastnum.txt", str(int(n2)).encode("utf-8"))
                    else:
                        print(f"Yemot upload failed for folder 2: {up2}")
            except Exception as e:
                print(f"Error creating/uploading situation picture: {e}")
            finally:
                for tmp in (wav_2, mp3_2):
                    if os.path.exists(tmp):
                        os.remove(tmp)
            if ok2:
                mark_done(folder, eff_key)
            continue

        raw_items, new_fingerprints, seen = [], [], set()
        keywords = category.get("keywords", [])
        if str(folder) == "6" and not keywords:
            keywords = TRAFFIC_KEYWORDS

        if str(folder) == "1":
            max_age = extended.get(eff_hour, 5400 if is_retry_run else 3600) + late_s
            if first_after_shabbat and state.get("last_edition_ts"):
                try:
                    last_ts = datetime.fromisoformat(state["last_edition_ts"])
                    gap = (now_il - last_ts).total_seconds()
                    max_age = max(max_age, min(gap, 36 * 3600))
                except Exception as e:
                    print(f"Could not read last edition time: {e}")
            if first_after_shabbat:
                # מהדורת מוצאי שבת מכסה את כל השבת, גם אם לא נשמר זמן המהדורה האחרונה
                since = ((now_il - shabbat_start).total_seconds() + 3600) if shabbat_start else 30 * 3600
                max_age = max(max_age, min(since, 36 * 3600))
            if flash_mode:
                max_age = 40 * 60   # רק מה שפורסם מאז המהדורה השעתית
        else:
            max_age = category.get("max_age_seconds", 21600) + late_s

        for source in category["sources"]:
            try:
                feed = feedparser.parse(source, agent=g["USER_AGENT"])
            except Exception as e:
                print(f"Error parsing {source}: {e}")
                continue
            if not feed.entries and "news.google.com" not in source:
                print(f"Warning: no entries from {source}")

            for item in feed.entries[:(100 if (str(folder) == "1" and first_after_shabbat) else 30)]:
                if getattr(item, "published_parsed", None):
                    published = datetime(*item.published_parsed[:6], tzinfo=timezone.utc)
                    israel_time = published.astimezone(TIMEZONE)
                elif "ims.gov.il" in source and _ims_item_time(item):
                    israel_time = _ims_item_time(item).astimezone(TIMEZONE)
                else:
                    continue  # ידיעה בלי תאריך פרסום לא נחשבת חדשה

                age = (now_il - israel_time).total_seconds()
                if age > max_age or age < -300:
                    continue

                if str(folder) in ("5", "6", "7", "8") and not is_trusted(item):
                    continue

                if is_blocked(item):
                    continue
                if str(folder) == "1" and (is_hyperlocal(item) or is_plain_lesson(item) or is_low_value(item)):
                    continue

                # החישוב המקורי נשמר לצורך טביעת האצבע, כדי שההיסטוריה תישאר בתוקף
                clean_title = re.sub(r'\s*-\s*[^\-]+\s*$', '', item.title.strip())
                clean_title = re.sub(r'<.*?>|[A-Za-z]+', '', clean_title)
                link = getattr(item, "link", "")
                summary = getattr(item, "summary", getattr(item, "content", [{}])[0].get("value", ""))
                summary = re.sub(r'<.*?>|[A-Za-z]+', '', summary)
                title_fmt = clean_tts(clean_title)
                summary_fmt = clean_tts(summary)
                content = clean_tts(title_fmt if len(summary_fmt) < 15 else summary_fmt)
                _is_ims = "ims.gov.il" in source
                if _is_ims:
                    # אזהרות השירות המטאורולוגי כתובות באנגלית: לא מסירים אותיות לועזיות ולא דורשים מילים בעברית
                    _t = re.sub(r'<[^>]+>', ' ', item.title.strip())
                    _s = re.sub(r'<[^>]+>', ' ', getattr(item, "summary", "") or "")
                    clean_title = re.sub(r'\s+', ' ', _t).strip()
                    content = re.sub(r'\s+', ' ', _t + " " + _s).strip()
                if not content or len(content) < 10:
                    continue
                if keywords and not any(k in content or k in clean_title for k in keywords):
                    continue
                words = re.findall(r'[\u0590-\u05FF]+', content)
                if _is_ims and len(words) < 3:
                    words = re.findall(r'[A-Za-z0-9]+', content)
                if len(words) < 3:
                    continue

                fingerprint = hashlib.md5(
                    f"{folder}_{link}_{''.join(words[:8])}".encode("utf-8")).hexdigest()

                is_extended = str(folder) == "1" and eff_hour in extended and not flash_mode
                # מהדורה מורחבת רשאית לכלול ידיעות ששודרו קודם (סיכום היום), אבל בכל מקרה היא נרשמת כ"שודרה",
                # כדי שהמהדורה הרגילה הבאה לא תחזור עליהן.
                if fingerprint in seen or (not is_extended and fingerprint in old_news_set):
                    continue
                seen.add(fingerprint)
                new_fingerprints.append(fingerprint)

                raw_items.append({"time_obj": israel_time,
                                  "news_content": build_ai_text(item, source, israel_time),
                                  "link": link, "title": clean_title})

        if str(folder) == "5":
            w_item = weather_item(now_il)
            if w_item:
                raw_items.append(w_item)

        if not raw_items:
            print(f"No new items for folder {folder}")
            if not flash_mode:
                mark_done(folder, eff_key)
            continue

        raw_items.sort(key=lambda x: x["time_obj"])
        tz_alert = None
        if str(folder) == "1":
            try:
                tz_alert = tzintuk_judge(g, now_il, raw_items)
            except Exception as e:
                print(f"Tzintuk check failed: {e}")
            if flash_mode and not tz_alert:
                print("Half-hour run: no major event. Nothing published.")
                continue
            if (eff_hour in (0, 7, 14, 19) or first_after_shabbat) and not flash_mode:
                w_item = weather_item(now_il)
                if w_item:
                    raw_items.append(w_item)
        try:
            enrich_items(raw_items, folder)
        except Exception as e:
            print(f"Enrichment failed (continuing with titles): {e}")
        if str(folder) == "8":
            _before = len(raw_items)
            raw_items = [i for i in raw_items if ramat_shlomo_ok(i["news_content"])]
            print(f"Ramat Shlomo filter: kept {len(raw_items)} of {_before} items.")
            if not raw_items:
                if not flash_mode:
                    old_news.extend(new_fingerprints)
                    old_news_set.update(new_fingerprints)
                    mark_done(folder, eff_key)
                continue
        # "---" משמש כמפריד, לכן מוסר מתוך הידיעות עצמן
        raw_text = "\n---\n".join(i["news_content"].replace("---", " ") for i in raw_items)
        if str(folder) in ("6", "7", "8"):
            # בשלוחות האלה לא מקריאים שעות פרסום, ולכן העורך לא מקבל את התאריך והשעה שבסוגריים.
            # במקומם: סימון רק לידיעה מיום קודם, והסדר הכרונולוגי (הישנה ראשונה).
            def _plain(item):
                body = re.sub(r"^\[[^\]]*\]\s*", "", item["news_content"]).replace("---", " ")
                days = (now_il.date() - item["time_obj"].astimezone(TIMEZONE).date()).days
                if (now_il - item["time_obj"]).total_seconds() < 12 * 3600:
                    return body  # פחות מחצי יממה: עדיין "היום", גם אם עבר חצות
                if days == 1:
                    return "(מאתמול) " + body
                if days > 1:
                    return f"(מלפני {days} ימים) " + body
                return body
            raw_text = ("הידיעות מסודרות מהישנה לחדשה, והאחרונה היא העדכנית ביותר.\n"
                        + "\n---\n".join(_plain(i) for i in raw_items))

        prev_ctx = ""
        week_ctx = ""
        since_ctx = ""
        prev_mode = "regular"
        roster_now = {}
        if str(folder) == "1":
            try:
                roster_now = build_roster(os.environ.get("YEMOT_TOKEN", ""), raw_text)
            except Exception as e:
                print(f"Roster failed: {e}")
            try:
                if flash_mode:
                    prev_mode = "regular"
                elif eff_hour == 0:
                    prev_mode = "midnight"
                elif eff_hour in extended or first_after_shabbat:
                    prev_mode = "extended"
                else:
                    prev_mode = "regular"
                prev_ctx = load_prev_editions(os.environ.get("YEMOT_TOKEN", ""), now_il, prev_mode)
                if prev_mode in ("extended", "midnight"):
                    since_ctx = load_since_editions(os.environ.get("YEMOT_TOKEN", ""), now_il)
                    print(f"Editions since the previous extended: {len(since_ctx)} chars")
                print(f"Previous editions context ({prev_mode}): {len(prev_ctx)} chars")
                week_ctx = ""
                if prev_mode == "regular" and not flash_mode:
                    week_ctx = load_week_editions(os.environ.get("YEMOT_TOKEN", ""), now_il)
                    print(f"Week memory: {len(week_ctx)} chars")
                raw_text = tag_repeated(raw_text, (week_ctx or prev_ctx) if prev_mode == "regular" else prev_ctx, {
                    "regular": "כבר דווח במהדורה קודמת",
                    "extended": "כבר דווח במהדורה המורחבת הקודמת",
                    "midnight": "כבר דווח במהדורת חצות הקודמת"}[prev_mode])
            except Exception as e:
                print(f"Previous editions load failed: {e}")
        tlog(f"Folder {folder}: collected {len(raw_items)} items")
        try:
            print(f"Processing Folder {folder} ({category['name']}) with AI, {len(raw_items)} items...")
            if flash_mode:
                print(f"Flash edition for major event: {tz_alert['topic']}")
                edition = flash_edition(g, raw_text, tz_alert, prev_ctx, now_il)
            else:
                edition = g["edit_news_with_ai"](
                    raw_text, folder, current_hour=eff_hour, TIMEZONE=TIMEZONE,
                    first_after_shabbat=(first_after_shabbat and str(folder) == "1"),
                    last_before_shabbat=last_before_shabbat,
                    holiday=(g["holiday_info"](now_il) if str(folder) == "1" else None),
                    lead_hint=((tz_alert or {}).get("topic", "") + " - " + (tz_alert or {}).get("reason", "")
                               if (str(folder) == "1" and tz_alert) else ""),
                    previous_editions=prev_ctx, prev_mode=prev_mode, since_editions=since_ctx,
                    repeat_memory=(week_ctx if str(folder) == "1" else ""),
                    roster=(roster_now if str(folder) == "1" else None),
                    hebrew_date=(hebrew_date_str(now_il) if (str(folder) in ("5", "6") and 6 <= eff_hour <= 9) or (str(folder) == "1" and eff_hour == 7 and not first_after_shabbat) else ""))
        except Exception as e:
            print(f"AI editing failed for folder {folder}: {e}")
            continue

        if not edition or len(edition.strip()) < 40:
            print(f"AI returned no valid edition for folder {folder}. Skipping upload.")
            # הודעה תקינה של "אין חדשות מתאימות" נחשבת הושלמה, כדי שהרצת חצי השעה לא תנסה שוב
            if flash_mode:
                continue
            mark_done(folder, eff_key)
            continue

        tlog(f"Folder {folder}: edition written, starting audio")
        mp3_name, wav_name = f"news_{folder}.mp3", f"news_{folder}.wav"
        upload_ok = False
        try:
            asyncio.run(g["create_tts"](edition.strip(), mp3_name))
            tlog(f"Folder {folder}: audio ready")
            audio = g["AudioSegment"].from_mp3(mp3_name)
            audio = audio.set_frame_rate(8000).set_channels(1).set_sample_width(2)
            audio.export(wav_name, format="wav")

            token = os.environ.get("YEMOT_TOKEN", "")
            new_number = next_edition_number(token, folder)
            if new_number is None:
                print(f"Folder {folder}: could not determine a safe file number. Not uploading.")
                continue

            with open(wav_name, "rb") as f:
                upload = requests.post(
                    g["YEMOT_API"] + "UploadFile", files={"file": f},
                    data={"token": token, "path": f"ivr2:/{yf(folder)}/{new_number}.wav",
                          "convertAudio": "1"},
                    timeout=60).json()
            if upload.get("responseStatus") == "OK":
                upload_ok = True
                print(f"Uploaded to folder {folder}/{new_number}.wav: OK")
                tlog(f"Folder {folder}: uploaded")
                yemot_upload_bytes(token, f"ivr2:/{yf(folder)}/lastnum.txt", "lastnum.txt", str(int(new_number)).encode("utf-8"))
            else:
                print(f"Yemot upload failed for folder {folder}: {upload}")
        except Exception as e:
            print(f"Error creating/uploading audio for folder {folder}: {e}")
        finally:
            for tmp in (wav_name, mp3_name):
                if os.path.exists(tmp):
                    os.remove(tmp)

        if not upload_ok:
            continue

        if not flash_mode:
            old_news.extend(new_fingerprints)
            old_news_set.update(new_fingerprints)
            save_history(old_news)
            mark_done(folder, eff_key)

        if str(folder) == "1":
            try:
                _kind = ("regular" if flash_mode else "midnight" if eff_hour == 0
                         else "extended" if (eff_hour in extended or first_after_shabbat) else "regular")
                save_prev_edition(os.environ.get("YEMOT_TOKEN", ""), now_il, edition, _kind, eh=eff_hour)
            except Exception as e:
                print(f"Previous edition save failed: {e}")

        if str(folder) == "1" and tz_alert:
            try:
                print(f"Tzintuk: sending for: {tz_alert['topic']}")
                tzintuk_send(now_il, tz_alert)
            except Exception as e:
                print(f"Tzintuk send failed: {e}")

        if str(folder) == "1" and not flash_mode:
            state["skipped_for_shabbat"] = False
            state["last_edition_ts"] = now_il.isoformat()
            if first_after_shabbat:
                state["motzei_done"] = now_il.date().isoformat()
            save_state(state)

    save_history(old_news)
    print("Execution completed successfully.")


if __name__ == "__main__":
    apply(globals())
    main()
