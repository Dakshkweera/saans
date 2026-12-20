"""Saans core: overnight risk model, the Hindi call script, and reply understanding.

Stdlib only. Shared by the Lambda functions, the local dev server and the evaluation harness.
"""
import json
import math
import re
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

# Rural, cold-prone districts where families heat closed rooms with angithis, coal stoves and gas heaters.
# (name, Hindi name, state, lat, lon, share of households relying on wood / coal / dung)
# ponytail: solid-fuel shares are ROUGH ESTIMATES for the prototype, not looked-up values.
# Replace with Census 2011 district fuel-use tables (HH-series) before anyone relies on them.
DISTRICTS = [
    ("Srinagar", "श्रीनगर", "J&K", 34.08, 74.80, 0.45), ("Kupwara", "कुपवाड़ा", "J&K", 34.53, 74.26, 0.85),
    ("Baramulla", "बारामूला", "J&K", 34.20, 74.34, 0.75), ("Anantnag", "अनंतनाग", "J&K", 33.73, 75.15, 0.75),
    ("Kulgam", "कुलगाम", "J&K", 33.64, 75.02, 0.80), ("Doda", "डोडा", "J&K", 33.15, 75.55, 0.85),
    ("Kathua", "कठुआ", "J&K", 32.37, 75.52, 0.70), ("Shimla", "शिमला", "Himachal", 31.10, 77.17, 0.55),
    ("Kullu", "कुल्लू", "Himachal", 31.96, 77.11, 0.70), ("Mandi", "मंडी", "Himachal", 31.71, 76.93, 0.75),
    ("Amritsar", "अमृतसर", "Punjab", 31.63, 74.87, 0.40), ("Bathinda", "बठिंडा", "Punjab", 30.21, 74.95, 0.50),
    ("Hisar", "हिसार", "Haryana", 29.15, 75.72, 0.60), ("Nuh", "नूंह", "Haryana", 28.10, 77.00, 0.85),
    ("Faridabad", "फ़रीदाबाद", "Haryana", 28.41, 77.31, 0.30), ("Bareilly", "बरेली", "Uttar Pradesh", 28.37, 79.43, 0.75),
    ("Meerut", "मेरठ", "Uttar Pradesh", 28.98, 77.71, 0.55), ("Kanpur Dehat", "कानपुर देहात", "Uttar Pradesh", 26.47, 79.98, 0.90),
    ("Gorakhpur", "गोरखपुर", "Uttar Pradesh", 26.76, 83.37, 0.80), ("Gaya", "गया", "Bihar", 24.79, 85.00, 0.90),
    ("Churu", "चूरू", "Rajasthan", 28.30, 74.95, 0.80), ("Dehradun", "देहरादून", "Uttarakhand", 30.32, 78.03, 0.35),
    # Ladakh and the rest of J&K
    ("Leh", "लेह", "Ladakh", 34.16, 77.58, 0.70), ("Kargil", "कारगिल", "Ladakh", 34.56, 76.13, 0.85),
    ("Budgam", "बडगाम", "J&K", 34.02, 74.72, 0.80), ("Pulwama", "पुलवामा", "J&K", 33.87, 74.90, 0.80),
    ("Ganderbal", "गांदरबल", "J&K", 34.23, 74.78, 0.80), ("Bandipora", "बांदीपोरा", "J&K", 34.42, 74.64, 0.85),
    ("Kishtwar", "किश्तवाड़", "J&K", 33.31, 75.77, 0.90), ("Poonch", "पुंछ", "J&K", 33.77, 74.09, 0.85),
    ("Rajouri", "राजौरी", "J&K", 33.38, 74.31, 0.80), ("Jammu", "जम्मू", "J&K", 32.73, 74.86, 0.40),
    # Himachal, Uttarakhand
    ("Chamba", "चंबा", "Himachal", 32.55, 76.13, 0.85), ("Kinnaur", "किन्नौर", "Himachal", 31.54, 78.27, 0.80),
    ("Lahaul-Spiti", "लाहौल-स्पीति", "Himachal", 32.57, 77.03, 0.80), ("Kangra", "कांगड़ा", "Himachal", 32.22, 76.32, 0.65),
    ("Sirmaur", "सिरमौर", "Himachal", 30.56, 77.30, 0.70), ("Uttarkashi", "उत्तरकाशी", "Uttarakhand", 30.73, 78.44, 0.85),
    ("Chamoli", "चमोली", "Uttarakhand", 30.41, 79.32, 0.85), ("Pithoragarh", "पिथौरागढ़", "Uttarakhand", 29.58, 80.22, 0.85),
    ("Almora", "अल्मोड़ा", "Uttarakhand", 29.60, 79.66, 0.80), ("Tehri Garhwal", "टिहरी गढ़वाल", "Uttarakhand", 30.38, 78.43, 0.80),
    # Punjab, Haryana
    ("Ludhiana", "लुधियाना", "Punjab", 30.90, 75.85, 0.35), ("Patiala", "पटियाला", "Punjab", 30.34, 76.39, 0.45),
    ("Gurdaspur", "गुरदासपुर", "Punjab", 32.04, 75.40, 0.55), ("Jalandhar", "जालंधर", "Punjab", 31.33, 75.58, 0.40),
    ("Karnal", "करनाल", "Haryana", 29.69, 76.99, 0.55), ("Rohtak", "रोहतक", "Haryana", 28.90, 76.61, 0.55),
    ("Sirsa", "सिरसा", "Haryana", 29.53, 75.03, 0.65), ("Kurukshetra", "कुरुक्षेत्र", "Haryana", 29.97, 76.88, 0.60),
    # Uttar Pradesh
    ("Saharanpur", "सहारनपुर", "Uttar Pradesh", 29.96, 77.55, 0.70), ("Agra", "आगरा", "Uttar Pradesh", 27.18, 78.01, 0.55),
    ("Etawah", "इटावा", "Uttar Pradesh", 26.78, 79.02, 0.85), ("Lucknow", "लखनऊ", "Uttar Pradesh", 26.85, 80.95, 0.35),
    ("Bahraich", "बहराइच", "Uttar Pradesh", 27.57, 81.60, 0.90), ("Jhansi", "झांसी", "Uttar Pradesh", 25.45, 78.57, 0.70),
    ("Prayagraj", "प्रयागराज", "Uttar Pradesh", 25.44, 81.85, 0.65), ("Varanasi", "वाराणसी", "Uttar Pradesh", 25.32, 82.97, 0.60),
    # Bihar, Jharkhand coal belt
    ("Patna", "पटना", "Bihar", 25.59, 85.14, 0.50), ("Muzaffarpur", "मुज़फ़्फ़रपुर", "Bihar", 26.12, 85.39, 0.85),
    ("Bhagalpur", "भागलपुर", "Bihar", 25.24, 86.98, 0.85), ("Purnia", "पूर्णिया", "Bihar", 25.78, 87.47, 0.90),
    ("Ranchi", "रांची", "Jharkhand", 23.34, 85.31, 0.60), ("Hazaribagh", "हज़ारीबाग", "Jharkhand", 23.99, 85.36, 0.85),
    ("Dhanbad", "धनबाद", "Jharkhand", 23.80, 86.43, 0.80),
    # Rajasthan, Madhya Pradesh
    ("Sri Ganganagar", "श्रीगंगानगर", "Rajasthan", 29.91, 73.88, 0.70), ("Jhunjhunu", "झुंझुनू", "Rajasthan", 28.13, 75.40, 0.75),
    ("Sikar", "सीकर", "Rajasthan", 27.61, 75.14, 0.75), ("Jaipur", "जयपुर", "Rajasthan", 26.91, 75.79, 0.40),
    ("Gwalior", "ग्वालियर", "Madhya Pradesh", 26.22, 78.18, 0.55), ("Sagar", "सागर", "Madhya Pradesh", 23.84, 78.74, 0.80),
    ("Bhopal", "भोपाल", "Madhya Pradesh", 23.26, 77.41, 0.40),
]
HINDI_NAME = {d[0]: d[1] for d in DISTRICTS}


def night_of(now=None):
    """A 'night' runs 07:00 to 07:00 IST, so a 01:30 retry still belongs to the evening it started."""
    now = now or datetime.now(IST)
    return (now.astimezone(IST) - timedelta(hours=7)).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- risk model
# Logistic model over overnight features. Each term is one physical reason a room gets sealed and heated:
#   cold        how far tonight's low falls below 8°C (people start burning fuel indoors)
#   cold_hours  how many of the 13 hours from 20:00 to 08:00 sit at or below 8°C (how long it burns)
#   calm_hours  hours with wind under 6 km/h (still air: doors stay shut, smoke does not clear)
#   spell       cold nights in the last three (fuel use and sealing build up through a cold spell)
#   fuel        share of homes heating with wood / coal / dung (the exposure itself)
# ponytail: weights are hand-set from these mechanisms, not fitted. Fit them on district-night incident
# counts (police and hospital CO cases) once collected; the feature pipeline stays the same.
WEIGHTS = {"bias": -3.0, "cold": 0.35, "cold_hours": 1.2, "calm_hours": 0.6, "spell": 0.25, "fuel": 1.5}
SEVERE, DANGER = 0.75, 0.45
NIGHT_HOURS = 13  # 20:00 .. 08:00, sunrise is the coldest hour


def features(temps, winds, past_lows, fuel):
    return {"min_c": round(min(temps), 1), "cold_hours": sum(t <= 8 for t in temps),
            "calm_hours": sum(w < 6 for w in winds), "spell": sum(t <= 6 for t in past_lows), "fuel": fuel}


def score(f):
    """Returns (probability-like score 0..1, per-feature contribution to the logit)."""
    parts = {
        "cold": WEIGHTS["cold"] * (8 - f["min_c"]),
        "cold_hours": WEIGHTS["cold_hours"] * f["cold_hours"] / NIGHT_HOURS,
        "calm_hours": WEIGHTS["calm_hours"] * f["calm_hours"] / NIGHT_HOURS,
        "spell": WEIGHTS["spell"] * f["spell"],
        "fuel": WEIGHTS["fuel"] * f["fuel"],
    }
    z = WEIGHTS["bias"] + sum(parts.values())
    return round(1 / (1 + math.exp(-z)), 3), {k: round(v, 2) for k, v in parts.items()}


def level(p):
    return "severe" if p >= SEVERE else "danger" if p >= DANGER else "safe"


def fetch_tonight(districts=DISTRICTS):
    """Tonight's hourly forecast for every district in one Open-Meteo call (free, no key), scored."""
    q = urllib.parse.urlencode({
        "latitude": ",".join(str(d[3]) for d in districts), "longitude": ",".join(str(d[4]) for d in districts),
        "hourly": "temperature_2m,wind_speed_10m", "daily": "temperature_2m_min",
        "timezone": "Asia/Kolkata", "past_days": 3, "forecast_days": 2,
    })
    with urllib.request.urlopen(f"https://api.open-meteo.com/v1/forecast?{q}", timeout=20) as r:
        data = json.load(r)
    data = data if isinstance(data, list) else [data]
    start = 72 + 20  # hourly arrays start at 00:00 three days ago; tonight 20:00 is index 92
    rows = []
    for (name, _hi, state, lat, lon, fuel), d in zip(districts, data):
        temps = [t for t in d["hourly"]["temperature_2m"][start:start + NIGHT_HOURS] if t is not None]
        winds = [w for w in d["hourly"]["wind_speed_10m"][start:start + NIGHT_HOURS] if w is not None]
        if not temps:  # forecast gap for this point: skip rather than guess
            continue
        past = [t for t in d["daily"]["temperature_2m_min"][:3] if t is not None]
        f = features(temps, winds, past, fuel)
        p, parts = score(f)
        rows.append({"district": name, "hi": HINDI_NAME[name], "state": state, "lat": lat, "lon": lon,
                     **f, "temps": temps, "score": p, "risk": level(p), "why": parts})
    return rows


# ---------------------------------------------------------------- the call script
def temp_words(t):
    n = round(t)
    return f"माइनस {abs(n)}" if n < 0 else str(n)


def message(district, min_c):
    """District-level, not per-person: every home in a district hears the same audio, so Polly runs once per
    district per night and the mp3 is served from the S3/CloudFront cache for every other call."""
    return (
        "नमस्ते। यह साँस की ओर से ज़रूरी सूचना है। "
        f"आज रात {HINDI_NAME.get(district, district)} में पारा {temp_words(min_c)} डिग्री तक गिरेगा। "
        "सोने से पहले अंगीठी या कोयले की सिगड़ी कमरे से बाहर रख दीजिए। "
        "हीटर चला रहे हैं, तो एक खिड़की थोड़ी खुली रखिए। "
        "बंद कमरे में इसकी गैस सोते हुए जान ले लेती है, और इसकी कोई गंध नहीं होती। "
        "क्या आप अंगीठी बाहर रख देंगे?"
    )


SAY = {
    "done": "बहुत अच्छा। धन्यवाद। सुरक्षित रहिए, शुभ रात्रि।",
    "later": "ठीक है, बस सोने से पहले ज़रूर रख दीजिए। अंगीठी अंदर और दरवाज़ा बंद, तो खतरा है। क्या सोने से पहले रख देंगे?",
    "refused": "मैं समझती हूँ, ठंड बहुत है। तो कम से कम एक खिड़की थोड़ी खुली रखिए, और अंगीठी बिस्तर से दूर रखिए। "
               "क्या आप खिड़की खुली रखेंगे?",
    "confused": "मैं धीरे से बताती हूँ। आज बहुत ठंड है। अंगीठी कमरे के बाहर रखिए। खिड़की थोड़ी खुली रखिए। "
                "क्या आप ऐसा करेंगे?",
    "symptoms": "ये गैस के लक्षण हो सकते हैं। अभी सबको उठाइए और तुरंत बाहर खुली हवा में जाइए। "
                "अंगीठी बुझा दीजिए। मैं आपके पड़ोसी को अभी बुला रही हूँ।",
    "final": "ठीक है। सुरक्षित रहिए। अंगीठी कमरे के बाहर, खिड़की थोड़ी खुली। शुभ रात्रि।",
    "neighbour": "ज़रूरी सूचना। आपके पड़ोसी {name} जी के घर में गैस के लक्षण हैं। "
                 "कृपया अभी उनके घर जाइए, दरवाज़ा और खिड़की खोलिए, और सबको बाहर निकालिए।",
}
INTENTS = ["done", "later", "refused", "confused", "symptoms"]
FOLLOW_UP = {"later", "refused", "confused"}  # one more listening turn before the call ends


# ---------------------------------------------------------------- reply understanding
def norm(text):
    """Collapse the spelling variation speech-to-text produces: nukta, chandrabindu vs anusvara, case, spaces."""
    t = unicodedata.normalize("NFC", text or "").lower().replace("\u093c", "").replace("ँ", "ं")
    return re.sub(r"\s+", " ", t).strip()


# Early carbon-monoxide symptoms in Devanagari and romanised Hinglish. Deliberately broad: a false alarm
# costs a neighbour's knock, a miss costs a family. Negations ("chakkar nahi") still match, on purpose.
# Patterns get the same nukta/chandrabindu folding as the text (not lower(), which would turn \S into \s).
# Up to two words may sit between body part and complaint: "sar mein bahut dard", "neend bahut zyada aa rahi".
SYMPTOM_PATTERNS = [p.replace("\u093c", "").replace("ँ", "ं") for p in [
    r"चक्कर", r"chakk?ar", r"dizz",
    r"(?<!\S)(सर|सिर|sar|sir)(\s+\S+){0,2}?\s+(दर्द|dard|भारी|bhari|bhaari|फट|phat)", r"headache",
    r"उल्टी|उलटी|ult[iy]|vomit|जी मिचला|ji mich|ghabrah|घबराहट|nause",
    r"बेहोश|behosh|unconscious|faint",
    r"(उठ|ut+h)\s*(नहीं|nahi|nhi)\s*(रह|rah|पा|pa)", r"(नींद|neend|nind)(\s+\S+){0,2}?\s*(बहुत|bahut|बड़ी|आ रही|aa rahi)",
    r"सुस्ती|susti",
    r"(सांस|saa?ns)\s*(लेने|lene)?\s*(में|mein|me)?\s*(दिक्कत|तकलीफ|नहीं|फूल|dikkat|takl|nahi|phool)",
    r"दम\s*घुट|dam\s*ghut|घुटन|ghutan",
]]
_SYMPTOM_RE = re.compile("|".join(f"(?:{p})" for p in SYMPTOM_PATTERNS))

_LEX = {
    "refused": ["नहीं रखेंगे", "नहीं रखूंगा", "नहीं रखूंगी", "अंदर ही", "andar hi", "nahi rakh", "nahi rakhenge",
                "ज़रूरत नहीं", "जरूरत नहीं", "zarurat nahi", "jarurat nahi", "कुछ नहीं होता", "kuch nahi hota"],
    "later": ["बाद में", "baad me", "थोड़ी देर", "thodi der", "सोने से पहले", "sone se pehle", "खाना खा", "khana kha",
              "अभी नहीं", "abhi nahi", "later", "रख देंगे", "rakh denge", "कर देंगे", "kar denge"],
    "done": ["रख दी", "रख दिया", "रख दिये", "rakh di", "rakh diya", "बाहर रख", "bahar rakh", "खोल दी", "खोल दिया",
             "khol di", "खुली है", "khuli hai", "हाँ", "हां", "haan", "han ji", "ji haan", "ठीक है", "theek hai",
             "thik hai", "ok", "बुझा दी", "bujha di", "जलाई नहीं", "nahi jalai", "heater nahi"],
}
_LEX = {k: [norm(w) for w in v] for k, v in _LEX.items()}


def symptom_hits(text):
    return [m.group(0) for m in _SYMPTOM_RE.finditer(norm(text))]


def rule_intent(text):
    """Keyword fallback when the model is unavailable. Order matters: symptoms > refused > later > done."""
    t = norm(text)
    if symptom_hits(t):
        return "symptoms"
    if not t:
        return "confused"
    for intent in ("refused", "later", "done"):
        if any(w in t for w in _LEX[intent]):
            return intent
    return "confused"


# Speech-to-text by an audio model on Bedrock, used when Transcribe streaming is unavailable. Naming the words a
# reply usually holds keeps rare ones right (without it "चक्कर", dizziness, came back as "चक्र").
HEAR_PROMPT = ("Transcribe this phone reply exactly as spoken. It is Hindi, possibly mixed with English. The caller was "
               "asked to move a coal angithi out of the room; replies often use words like अंगीठी, रख दी, बाहर, बाद में, "
               "नहीं, ठंड, चक्कर, सिर दर्द, उल्टी, सांस, घबराहट, नींद. Write Hindi words in Devanagari. "
               "Output only the transcript.")

SYSTEM_PROMPT = """You classify a villager's spoken reply (Hindi, Hinglish or romanised Hindi, transcribed by speech-to-text, so expect spelling errors) to a bedtime safety call that said:
"Tonight is very cold. Put the angithi (coal brazier) outside the room before sleeping, or keep a window open. Will you?"
Intents:
- done: agrees, has moved it outside, put it out, will keep a window open, or simply says yes
- later: will do it but not now (after dinner, before sleeping), or hesitant
- refused: will keep it inside, says it is not needed or that nothing happens
- confused: did not understand, asks who is calling, unrelated or empty reply
- symptoms: anyone in the home has headache, dizziness, nausea, vomiting, heavy head, unusual sleepiness, cannot wake up, breathlessness, suffocation or confusion. Symptoms override every other intent.
Always call record_reply exactly once."""

TOOL = {"tools": [{"toolSpec": {
    "name": "record_reply",
    "description": "Record the classified intent of the reply.",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": INTENTS},
            "confidence": {"type": "number", "description": "0 to 1"},
            "symptoms": {"type": "array", "items": {"type": "string"},
                         "description": "symptoms mentioned, in English, empty if none"},
            "gist": {"type": "string", "description": "the reply in short English"},
        },
        "required": ["intent", "confidence", "symptoms", "gist"],
    }}}}], "toolChoice": {"any": {}}}

LOW_CONFIDENCE = 0.6


def decide(text, model):
    """Fuse the model's reading with the safety layer. `model` is the tool input dict, or None if unavailable.
    Returns (intent, source)."""
    if model is None or model.get("intent") not in INTENTS:
        return rule_intent(text), "rules"
    if symptom_hits(text) and model["intent"] != "symptoms":
        return "symptoms", "safety-rule"            # the model can never talk us out of a symptom word
    if model["intent"] == "done" and float(model.get("confidence", 0)) < LOW_CONFIDENCE:
        return "confused", "low-confidence"         # an unsure "yes" is not a yes: ask again
    return model["intent"], "model"


if __name__ == "__main__":
    hot = features([12] * 13, [10] * 13, [12, 12, 12], 0.3)
    bitter = features([-4] * 13, [2] * 13, [-3, -2, -4], 0.85)
    assert level(score(hot)[0]) == "safe" and level(score(bitter)[0]) == "severe"
    assert score(features([2] * 13, [3] * 13, [2] * 3, 0.9))[0] > score(features([2] * 13, [3] * 13, [2] * 3, 0.3))[0]
    assert night_of(datetime(2026, 12, 21, 1, 30, tzinfo=IST)) == "2026-12-20"
    assert rule_intent("हाँ, अंगीठी बाहर रख दी") == "done"
    assert rule_intent("मुझे चक्कर आ रहा है, हाँ रख दी") == "symptoms"
    assert rule_intent("sar mein dard hai") == rule_intent("सिर में बहुत दर्द") == "symptoms"
    assert rule_intent("sirf thoda kaam hai, rakh di") == "done"
    assert rule_intent("बाद में रख देंगे") == "later"
    assert rule_intent("नहीं, अंदर ही रहेगी") == "refused"
    assert rule_intent("") == "confused"
    assert decide("haan rakh di par chakkar aa raha", {"intent": "done", "confidence": 0.9}) == ("symptoms", "safety-rule")
    assert decide("haan", {"intent": "done", "confidence": 0.3}) == ("confused", "low-confidence")
    assert decide("haan", None) == ("done", "rules")
    assert temp_words(-3.6) == "माइनस 4"
    print("self-check ok")
    import sys
    if "--offline" in sys.argv:
        sys.exit()
    for r in sorted(fetch_tonight(), key=lambda r: -r["score"]):
        print(f"{r['district']:<13} low {r['min_c']:>5}  cold-h {r['cold_hours']:>2}  calm-h {r['calm_hours']:>2}  "
              f"spell {r['spell']}  fuel {r['fuel']:.2f}  ->  {r['score']:.2f} {r['risk']}")
