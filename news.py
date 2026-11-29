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

async def create_tts(text, output_file):
    # ניתן לשנות את הקצב (למשל "+10%" להאצה קלה, "+15%" להאצה משמעותית יותר, או "-10%" להאטה)
    communicate = edge_tts.Communicate(text, "he-IL-AvriNeural", rate="+12%")
    await communicate.save(output_file)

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

def is_shabbat_time(now_il):
    """True מהדלקת נרות בשישי ועד צאת השבת בשבת בערב."""
    weekday = now_il.weekday()

    if weekday == 4:      # שישי
        friday = now_il.date()
    elif weekday == 5:    # שבת
        friday = now_il.date() - timedelta(days=1)
    else:
        return False

    start = get_sunset(friday) - timedelta(minutes=40)
    end = get_sunset(friday + timedelta(days=1)) + timedelta(minutes=50)
    print(f"Shabbat window: {start:%a %H:%M} - {end:%a %H:%M}")
    return start <= now_il < end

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
    "https://www.maariv.co.il/Rss/RssFeedsMivzakim",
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
    "https://www.ice.co.il/rss.xml",
    "https://www.bizportal.co.il/rss/bizportalrss.xml",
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
        "max_age_seconds": 21600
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
    "https://www.maariv.co.il/Rss/RssFeedsMivzakim",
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
                data={"token": token, "path": "ivr2:/2/"},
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
                    "path": f"ivr2:/2/{new_number}.wav",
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
                "path": f"ivr2:/2/{marker_name}"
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
POLLS_KEEP_ACTIVE = 3

POLLS_MODEL = "gemini-3.5-flash-lite"

# שם תיקיית הסקר = קידומת + מספר. אצלך התיקיות נקראות 1, 2, 3... לכן הקידומת ריקה.
POLLS_FOLDER_PREFIX = ""

# False = יצירת הסקר וההימור בלי חיפוש בגוגל (לא צורך את מכסת ה-Search grounding, שאצלך נגמרה).
# True = עם חיפוש בגוגל (דורש מכסת חיפוש בחשבון Gemini).
POLLS_USE_SEARCH = False

# True = להריץ את הסקר וההימור מיד בריצה הבאה, לבדיקה. בשימוש רגיל להשאיר False.
POLLS_TEST_NOW = False
POLL_EXT = "3"   # שלוחת הסקרים
BET_EXT = "4"    # שלוחת ההימורים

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


def build_new_ini(ini_text, new_n, keep_active):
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

    new_numbers = old_numbers + [str(new_n)]
    if keep_active and len(new_numbers) > keep_active:
        new_numbers = new_numbers[-keep_active:]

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
    new_ini = build_new_ini(ini_text, new_n, POLLS_KEEP_ACTIVE)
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
            token, f"ivr2:/{ext}/{folder_name}/{key}.wav", f"{key}.wav", wav_bytes, convert_audio=True
        )
        if not ok:
            print(f"{label}: failed to upload {key}.wav - stopping before changing ext.ini.")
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

if __name__ == "__main__":
    main()
