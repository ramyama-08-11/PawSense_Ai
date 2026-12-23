"""
PAWSENSE AI — Multilingual Natural Language Processing (NLP) Module

Provides a scalable, production-ready multilingual NLP pipeline supporting:
  - English, Kannada, Hindi, Tamil, Telugu, Malayalam, and Marathi
  - Extensible language registry for adding more languages cleanly

Pipeline components:
  1. Automatic Language Detection (Hybrid: Unicode Script Analysis + Pretrained
     langdetect n-gram Naive Bayes + Romanized/Code-Switched Lexical Classifier
     + Optional IndicLID adapter + Gemini Semantic Disambiguation)
  2. Text Preprocessing (Unicode NFC normalization, control-char cleanup,
     whitespace normalization preserving Indic matras & markdown)
  3. Tokenization (Script-aware sentence & word tokenization)
  4. Semantic & Context Understanding (Intent classification, urgency scoring,
     conversation history context builder)
  5. Neural Machine Translation (Optional IndicTrans2 adapter -> Pretrained
     Gemini 2.5 Flash veterinary-domain NMT -> deep-translator Google NMT
     fallback, with medical-entity & formatting preservation + DB/memory cache)
  6. Multilingual Natural Language Generation (NLG) with optional real-time
     Google Search grounding and script-consistency verification.
"""

import hashlib
import os
import re
import unicodedata
from collections import OrderedDict
from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Optional pretrained libraries detection (graceful degradation)
# ---------------------------------------------------------------------------
try:
    from langdetect import DetectorFactory, detect_langs, LangDetectException
    DetectorFactory.seed = 0  # Deterministic results
    HAS_LANGDETECT = True
except Exception:
    HAS_LANGDETECT = False
    LangDetectException = Exception  # type: ignore

try:
    from deep_translator import GoogleTranslator
    HAS_DEEP_TRANSLATOR = True
except Exception:
    HAS_DEEP_TRANSLATOR = False

# Check optional AI4Bharat IndicLID / IndicTrans2 compatibility
HAS_FASTTEXT = False
HAS_INDICTRANS2 = False
try:
    import fasttext  # noqa: F401
    HAS_FASTTEXT = True
except Exception:
    pass

try:
    import torch  # noqa: F401
    import transformers  # noqa: F401
    from IndicTransToolkit import IndicProcessor  # noqa: F401
    HAS_INDICTRANS2 = True
except Exception:
    pass

# Lazy singleton holders for optional heavy models
_indictrans_cache: Dict[str, Any] = {}
_indiclid_model: Any = None


# ---------------------------------------------------------------------------
# Scalable Supported Language Registry
# ---------------------------------------------------------------------------
SUPPORTED_LANGUAGES: Dict[str, Dict[str, Any]] = {
    "English": {
        "code": "en",
        "name": "English",
        "native_name": "English",
        "display_label": "English",
        "speech_code": "en-IN",
        "tts_fallback": "en-US",
        "indictrans_code": "eng_Latn",
        "script": "Latin",
        "tts_terms": ["english", "en-in", "en-us", "en-gb"],
        "stop_reading": "Stop reading",
        "script_range": None,
        "translator_code": "en",
    },
    "Kannada": {
        "code": "kn",
        "name": "Kannada",
        "native_name": "ಕನ್ನಡ",
        "display_label": "Kannada (ಕನ್ನಡ)",
        "speech_code": "kn-IN",
        "tts_fallback": "kn-IN",
        "indictrans_code": "kan_Knda",
        "script": "Kannada",
        "tts_terms": ["kannada", "kn-in", "kn", "ಕನ್ನಡ"],
        "stop_reading": "ಓದುವುದನ್ನು ನಿಲ್ಲಿಸಿ",
        "script_range": (0x0C80, 0x0CFF),
        "translator_code": "kn",
    },
    "Hindi": {
        "code": "hi",
        "name": "Hindi",
        "native_name": "हिन्दी",
        "display_label": "Hindi (हिन्दी)",
        "speech_code": "hi-IN",
        "tts_fallback": "hi-IN",
        "indictrans_code": "hin_Deva",
        "script": "Devanagari",
        "tts_terms": ["hindi", "hi-in", "hi", "हिन्दी", "हिंदी"],
        "stop_reading": "पढ़ना बंद करें",
        "script_range": (0x0900, 0x097F),
        "translator_code": "hi",
    },
    "Tamil": {
        "code": "ta",
        "name": "Tamil",
        "native_name": "தமிழ்",
        "display_label": "Tamil (தமிழ்)",
        "speech_code": "ta-IN",
        "tts_fallback": "ta-IN",
        "indictrans_code": "tam_Taml",
        "script": "Tamil",
        "tts_terms": ["tamil", "ta-in", "ta", "தமிழ்"],
        "stop_reading": "வாசிப்பதை நிறுத்து",
        "script_range": (0x0B80, 0x0BFF),
        "translator_code": "ta",
    },
    "Telugu": {
        "code": "te",
        "name": "Telugu",
        "native_name": "తెలుగు",
        "display_label": "Telugu (తెలుగు)",
        "speech_code": "te-IN",
        "tts_fallback": "te-IN",
        "indictrans_code": "tel_Telu",
        "script": "Telugu",
        "tts_terms": ["telugu", "te-in", "te", "తెలుగు"],
        "stop_reading": "చదవడం ఆపివేయి",
        "script_range": (0x0C00, 0x0C7F),
        "translator_code": "te",
    },
    "Malayalam": {
        "code": "ml",
        "name": "Malayalam",
        "native_name": "മലയാളം",
        "display_label": "Malayalam (മലയാളം)",
        "speech_code": "ml-IN",
        "tts_fallback": "ml-IN",
        "indictrans_code": "mal_Mlym",
        "script": "Malayalam",
        "tts_terms": ["malayalam", "ml-in", "ml", "മലയാളം"],
        "stop_reading": "വായന നിർത്തുക",
        "script_range": (0x0D00, 0x0D7F),
        "translator_code": "ml",
    },
    "Marathi": {
        "code": "mr",
        "name": "Marathi",
        "native_name": "मराठी",
        "display_label": "Marathi (मराठी)",
        "speech_code": "mr-IN",
        "tts_fallback": "mr-IN",
        "indictrans_code": "mar_Deva",
        "script": "Devanagari",
        "tts_terms": ["marathi", "mr-in", "mr", "मराठी"],
        "stop_reading": "वाचणे थांबवा",
        "script_range": (0x0900, 0x097F),
        "translator_code": "mr",
    },
}

CODE_TO_LANGUAGE: Dict[str, str] = {
    meta["code"]: name for name, meta in SUPPORTED_LANGUAGES.items()
}
INDICTRANS_CODE_MAP: Dict[str, str] = {
    meta["indictrans_code"]: name for name, meta in SUPPORTED_LANGUAGES.items()
}
ALIAS_TO_LANGUAGE: Dict[str, str] = {
    "auto": "Auto",
    "auto detect": "Auto",
    "auto-detect": "Auto",
    "detect": "Auto",
}
for _name, _meta in SUPPORTED_LANGUAGES.items():
    ALIAS_TO_LANGUAGE[_name.lower()] = _name
    ALIAS_TO_LANGUAGE[_meta["code"].lower()] = _name
    ALIAS_TO_LANGUAGE[_meta["native_name"].lower()] = _name
    ALIAS_TO_LANGUAGE[_meta["indictrans_code"].lower()] = _name

# Unicode script blocks for script-level detection
SCRIPT_BLOCKS: List[Tuple[str, int, int, Optional[str]]] = [
    ("Kannada", 0x0C80, 0x0CFF, "Kannada"),
    ("Tamil", 0x0B80, 0x0BFF, "Tamil"),
    ("Telugu", 0x0C00, 0x0C7F, "Telugu"),
    ("Malayalam", 0x0D00, 0x0D7F, "Malayalam"),
    ("Devanagari", 0x0900, 0x097F, None),  # Shared by Hindi & Marathi
]

# Devanagari lexical/morphological markers for Hindi vs Marathi disambiguation
MARATHI_DEVA_MARKERS = {
    "आहे", "आहेत", "नाही", "माझा", "माझी", "माझे", "तुमचा", "तुमची",
    "कुत्रा", "कुत्र्याला", "कुत्री", "मांजर", "मांजरीला", "पाणी", "खात",
    "खात नाही", "जेवण", "जेवत", "औषध", "डॉक्टर", "कसा", "कशी", "काय",
    "का", "खूप", "थोडा", "ताप", "उलटी", "जुलाब", "सांगा", "दाखवा",
    "जवळचे", "रुग्णालय", "प्राणी", "कृपया", "पाहिजे", "करावे", "होत",
    "झाला", "झाली", "झाले", "त्याला", "तिला", "माझ्या", "तुमच्या", "याला",
}
HINDI_DEVA_MARKERS = {
    "है", "हैं", "नहीं", "मेरा", "मेरी", "मेरे", "आपका", "आपकी",
    "कुत्ता", "कुत्ते", "बिल्ली", "पानी", "खाना", "खा", "रहा", "रही",
    "रहे", "दवाई", "दवा", "बुखार", "उल्टी", "दस्त", "कैसे", "क्या",
    "क्यों", "बहुत", "थोड़ा", "बताएं", "बताओ", "दिखाएं", "नजदीकी",
    "अस्पताल", "पालतू", "कृपया", "चाहिए", "करें", "होता", "होती",
    "गया", "गई", "उसके", "उसको", "मुझे", "हमारा", "पशु", "चिकित्सक",
}

# Romanized Indic lexical markers (explicitly avoiding ambiguous English words like "pet", "ill", "is", "no")
ROMANIZED_MARKERS: Dict[str, Dict[str, float]] = {
    "Kannada": {
        "nanna": 2.5, "nannage": 2.5, "nanage": 2.5, "nimma": 2.0,
        "naayi": 3.0, "nayi": 2.5, "naayige": 3.0, "bekku": 3.0, "bekkige": 3.0,
        "oota": 3.0, "uta": 2.0, "madthilla": 3.5, "madutilla": 3.5, "madta": 2.5,
        "madtha": 2.5, "thintilla": 3.5, "tinalla": 3.0, "tinnutilla": 3.5,
        "illa": 1.8, "ide": 1.2, "agide": 2.5, "aagide": 2.5, "agthide": 2.8,
        "hege": 2.5, "enu": 2.5, "yaake": 2.8, "yake": 2.5, "neeru": 2.5,
        "kudithilla": 3.5, "jvara": 2.5, "jwara": 2.5, "vaanthi": 2.5,
        "vaanti": 2.5, "aushadhi": 2.0, "vaidya": 2.0, "aspatre": 2.5,
        "hattira": 2.5, "swalpa": 2.5, "tumba": 2.5, "gottilla": 3.0,
        "dayavittu": 3.0, "helu": 2.0, "heli": 2.5, "madi": 2.0, "beku": 2.5,
        "nodabeku": 3.0, "hogabeku": 3.0, "tindi": 2.5, "mari": 1.5,
        "rakta": 2.0, "charma": 2.0, "kivi": 2.0, "kannu": 2.5, "nagu": 1.5,
        "sari": 1.5, "madodu": 2.8, "thumba": 2.5, "aahara": 2.0, "prani": 2.2,
    },
    "Hindi": {
        "mera": 2.5, "meri": 2.5, "mere": 2.5, "hamara": 2.0, "aapka": 2.0,
        "kutta": 3.0, "kutte": 3.0, "kutti": 2.5, "billi": 3.0, "khana": 3.0,
        "nahi": 2.2, "nhi": 2.0, "kha": 2.0, "raha": 2.8, "rahi": 2.8,
        "rahe": 2.5, "kya": 2.5, "kyu": 2.5, "kyun": 2.5, "kaise": 2.5,
        "hai": 1.8, "hain": 2.0, "hota": 2.2, "hoti": 2.2, "karo": 2.5,
        "karna": 2.5, "karni": 2.5, "dawai": 3.0, "dava": 2.0, "bukhar": 3.0,
        "bimar": 2.8, "beemar": 2.8, "pani": 2.2, "peena": 2.5, "ulti": 2.2,
        "dast": 2.5, "batao": 2.8, "bataiye": 3.0, "chahiye": 2.8, "bohot": 2.8,
        "bahut": 2.5, "abhi": 2.0, "iske": 2.0, "uska": 2.0, "uske": 2.0,
        "mujhko": 2.5, "mujhe": 2.2, "kripya": 2.8, "nazdeeki": 3.0,
        "najdeeki": 3.0, "aspatal": 2.2, "dikhao": 2.5, "pashu": 2.0,
        "jaanwar": 2.5, "janwar": 2.5, "aaj": 1.8, "theek": 2.5, "dard": 2.5,
        "khujli": 3.0, "baal": 2.0, "jhad": 2.5, "tika": 2.5, "khabar": 2.0,
        "lagta": 2.2, "hoga": 2.0, "karen": 2.2, "peeta": 2.8, "pila": 2.0,
    },
    "Tamil": {
        "en": 1.2, "enna": 2.5, "enaku": 2.5, "enakku": 2.8, "enoda": 3.0,
        "ennoda": 3.0, "naai": 3.0, "naay": 2.5, "naaiku": 3.0, "poonai": 3.2,
        "puna": 2.0, "saapadu": 3.2, "sapadu": 3.0, "saapida": 3.5, "saapidala": 3.5,
        "sapidala": 3.5, "maatenguthu": 3.5, "matenguthu": 3.5, "maaten": 2.5,
        "illa": 1.5, "illai": 2.5, "iruku": 2.8, "irukku": 3.0, "eppadi": 3.0,
        "epdi": 2.8, "yen": 2.0, "konjam": 2.8, "romba": 3.0, "thanni": 2.8,
        "tanni": 2.5, "kudika": 2.8, "kudikala": 3.2, "kaichal": 3.0, "kaachal": 3.0,
        "marundhu": 3.0, "marundu": 2.8, "sollunga": 3.2, "sollu": 2.5,
        "paarunga": 3.0, "pannanum": 3.0, "kudukalam": 3.2, "vanakkam": 3.0,
        "veetla": 2.8, "vaanthi": 2.2, "nalla": 2.0, "pakathula": 3.0,
        "maruthuvamanai": 3.5, "aaguthu": 2.8, "valikuthu": 3.0, "vali": 1.8,
        "sari": 1.5, "kudunga": 2.8, "podanum": 2.8, "ungal": 2.0, "thevai": 2.5,
    },
    "Telugu": {
        "naa": 2.5, "naaku": 2.8, "naku": 2.5, "kukka": 3.2, "kukkaki": 3.5,
        "pilli": 3.2, "pilliki": 3.5, "tinatledu": 3.5, "thintaledu": 3.5,
        "thinaledu": 3.5, "tinadam": 3.0, "tinaledu": 3.2, "ledu": 2.8,
        "undi": 2.5, "unna": 2.2, "ela": 2.5, "enduku": 3.0, "emi": 2.5,
        "emiti": 2.8, "konchem": 2.8, "chaala": 3.0, "chala": 2.5, "neellu": 3.0,
        "neelu": 2.5, "taagatledu": 3.5, "tagatledu": 3.5, "jwaram": 2.8,
        "mandu": 2.8, "mandulu": 3.0, "cheppandi": 3.2, "cheppu": 2.5,
        "chudandi": 3.0, "cheyali": 3.0, "cheyyali": 3.0, "ivvandi": 3.0,
        "bagoledu": 3.2, "baagoledu": 3.2, "vantulu": 3.0, "vachindi": 2.8,
        "aakali": 3.0, "ekkada": 2.8, "daggara": 3.0, "aasupatri": 3.0,
        "aaharam": 2.5, "jantu": 2.0, "goppa": 2.0, "kavali": 2.8, "vellali": 2.8,
        "thintundi": 3.0, "tindi": 2.0, "kaadu": 2.5, "nenu": 2.5, "meeku": 2.5,
    },
    "Malayalam": {
        "ente": 3.0, "enikku": 3.0, "enikk": 2.8, "patti": 3.0, "pattikk": 3.5,
        "poocha": 3.2, "pucha": 2.5, "bhakshanam": 3.2, "kazhikkunnilla": 3.8,
        "kazhikkunilla": 3.5, "kazhikan": 2.8, "illa": 1.4, "undu": 2.5,
        "und": 2.0, "engane": 3.0, "enthukondu": 3.2, "enthu": 2.8, "entha": 2.8,
        "kurachu": 3.0, "valare": 3.0, "vellam": 3.0, "kudikkunnilla": 3.8,
        "kudikkunilla": 3.5, "marunnu": 3.2, "parayu": 2.8, "parayamo": 3.2,
        "parayan": 2.8, "nokku": 2.8, "cheyyanam": 3.2, "chardi": 3.0,
        "chardhi": 3.0, "veetil": 2.8, "aduthulla": 3.2, "aashupathri": 3.5,
        "aaharam": 2.2, "namaskaram": 3.0, "sukhamilla": 3.5, "vedana": 2.5,
        "pani": 1.5, "vannu": 2.5, "pokanam": 3.0, "avan": 2.0, "aval": 2.0,
        "njangal": 2.5, "ningal": 2.5, "tharam": 2.0, "aayittund": 3.0,
    },
    "Marathi": {
        "majha": 3.0, "majhi": 3.0, "majhe": 3.0, "maza": 3.0, "mazi": 3.0,
        "maze": 2.8, "mazya": 3.0, "majhya": 3.0, "kutra": 3.2, "kutryala": 3.5,
        "kutri": 3.0, "manjar": 3.2, "manjarila": 3.5, "jevan": 3.2, "jevat": 3.5,
        "khat": 2.8, "khato": 2.8, "khate": 2.8, "nahi": 2.0, "aahe": 3.0,
        "ahe": 2.8, "aahet": 3.0, "kasa": 2.5, "kashi": 2.8, "kay": 2.5,
        "kashamule": 3.2, "khup": 3.0, "thoda": 2.2, "pani": 2.0, "pit": 2.0,
        "taap": 2.8, "aushadh": 3.2, "sanga": 3.0, "dakhva": 3.2, "karave": 3.2,
        "karayche": 3.2, "hotay": 3.0, "zala": 3.0, "zali": 3.0, "zale": 3.0,
        "aajar": 3.0, "aajari": 3.2, "javalche": 3.2, "rugnalaya": 3.5,
        "pahije": 3.0, "tyala": 2.8, "tila": 2.8, "tumhala": 3.0, "mala": 2.2,
        "kuthla": 2.8, "konta": 2.8, "aajchya": 3.0, "julab": 3.0, "khaj": 2.8,
    },
}

# Veterinary intent keyword mapping (multilingual + romanized)
INTENT_PATTERNS: Dict[str, List[str]] = {
    "emergency": [
        r"\b(emergency|urgent|seizure|unconscious|collapse|bleeding|poison|toxic|chocolate|choking|not breathing|difficulty breathing|can't breathe|blood|hit by car|bitten|snake)\b",
        r"(तुर्ंत|आपातकाल|खून|जहर|बेहोश|सांस)",
        r"(ತುರ್ತು|ರಕ್ತ|ವಿಷ|ಪ್ರಜ್ಞೆ|ಉಸಿರಾಟ)",
        r"(அவசரம்|ரத்தம்|விஷம்|மயக்கம்|மூச்சு)",
        r"(అత్యవసర|రక్తం|విషం|స్పృహ|శ్వాస)",
        r"(അടിയന്തര|രക്തം|വിഷം|ബോധം|ശ്വാസം)",
        r"(तातडीचे|रक्त|विष|बेशुद्ध|श्वास)",
    ],
    "symptom_check": [
        r"\b(vomit|vomiting|diarrhea|sneez|cough|fever|itch|rash|limp|not eating|won't eat|no appetite|letharg|weak|pain|swelling|discharge|wound|injury|scratch|hair loss)\b",
        r"\b(ulti|dast|bukhar|khujli|bimar|beemar|jvara|jwara|vaanthi|kaichal|jwaram|vantulu|chardi|taap|julab|madthilla|thintilla|saapidala|tinatledu|kazhikkunnilla|jevat)\b",
        r"(उल्टी|दस्त|बुखार|खुजली|बीमार|दर्द|खा नहीं)",
        r"(ಜ್ವರ|ವಾಂತಿ|ತಿನ್ನುತ್ತಿಲ್ಲ|ಊಟ|ತುರಿಕೆ|ನೋವು)",
        r"(காய்ச்சல்|வாந்தி|சாப்பிடல|வலி|அரிப்பு)",
        r"(జ్వరం|వాంతులు|తినడం లేదు|నొప్పి|దురద)",
        r"(പനി|ഛർദ്ദി|കഴിക്കുന്നില്ല|വേദന|ചൊറിച്ചിൽ)",
        r"(ताप|उलटी|जुलाब|खात नाही|दुखत|खाज)",
    ],
    "diet_nutrition": [
        r"\b(diet|food|feed|feeding|meal|nutrition|eat|treats|recipe|water|hydrat)\b",
        r"\b(khana|aahara|oota|saapadu|bhakshanam|jevan|aaharam|tindi)\b",
        r"(आहार|खाना|भोजन|खिलाएं)",
        r"(ಆಹಾರ|ಊಟ|ತಿಂಡಿ)",
        r"(உணவு|சாப்பாடு)",
        r"(ఆహారం|భోజనం)",
        r"(ഭക്ഷണം|ആഹാരം)",
        r"(आहार|जेवण|खाणे)",
    ],
    "vaccination": [
        r"\b(vaccin|immuniz|shot|rabies|parvo|dhpp|dhppl|fvrcp|booster|deworm)\b",
        r"\b(tika|teeka)\b",
        r"(टीका|वैक्सीन|रेबीज)",
        r"(ಲಸಿಕೆ|ರೇಬೀಸ್)",
        r"(தடுப்பூசி|ரேபிஸ்)",
        r"(టీకా|వ్యాక్సిన్|రేబిస్)",
        r"(വാക്സിൻ|കുത്തിവെപ്പ്)",
        r"(लस|लसीकरण|रेबीज)",
    ],
    "medication": [
        r"\b(medicine|medication|drug|tablet|syrup|dosage|dose|antibiotic|mg|ml|prescription|amoxicillin|metronidazole|painkiller)\b",
        r"\b(dawai|dava|aushadh|aushadhi|marundhu|marundu|mandu|marunnu)\b",
        r"(दवा|दवाई|खुराक|गोली)",
        r"(ಔಷಧ|ಮಾತ್ರೆ|ಡೋಸ್)",
        r"(மருந்து|மாத்திரை)",
        r"(మందు|మాత్ర|డోస్)",
        r"(മരുന്ന്|ഗുളിക)",
        r"(औषध|गोळी|डोस)",
    ],
    "training_behavior": [
        r"\b(train|training|potty|bark|bite|anxi|stress|sit|stay|obedien|aggres|behavior|behaviour|sleep|crate)\b",
        r"(प्रशिक्षण|व्यवहार|डर|चिंता)",
        r"(ತರಬೇತಿ|ನಡವಳಿಕೆ|ಭಯ)",
        r"(பயிற்சி|நடத்தை|பயம்)",
        r"(శిక్షణ|ప్రవర్తన|భయం)",
        r"(പരിശീലനം|സ്വഭാവം)",
        r"(प्रशिक्षण|वर्तन|भीती)",
    ],
    "vet_search": [
        r"\b(vet|vets|veterinar\w*|animal\s+hospital|pet\s+hospital|pet\s+clinic|dog\s+clinic|cat\s+clinic|dog\s+hospital|cat\s+hospital|animal\s+clinic|animal\s+doctor|pet\s+doctor)\b",
        r"\b(find|show|search|locate|get|list|where(?:\s+is|\s+are)?|any|nearest|nearby|near\s+me|close\s+by|closest|around\s+me|local|emergency)\b.*\b(vet|veterinar\w*|hospital|hospitals|clinic|clinics|doctor)\b",
        r"\b(hospital|hospitals|clinic|clinics|vet|veterinar\w*)\b.*\b(near|nearby|nearest|close|around|location|pin\s*code|area|city|in\s+[a-z0-9])\b",
        r"(पशु\s*अस्पताल|पशु\s*चिकित्सक|जानवर\w*\s*का?\s*अस्पताल|नजदीकी\s*अस्पताल|पास\s*का\s*अस्पताल|आसपास\s*अस्पताल|वेट\s*क्लीनिक|वेट\s*हॉस्पिटल|पालतू\s*अस्पताल|आपातकालीन\s*पशु|क्लिनिक)",
        r"\b(nazdeeki|najdeeki|paas\s+ka|mere\s+paas)\b.*\b(vet|hospital|clinic|aspatal|doctor|pashu)\b",
        r"(ಪಶು\s*ಆಸ್ಪತ್ರೆ|ಪಶು\s*ವೈದ್ಯ|ಹತ್ತಿರದ\s*ಆಸ್ಪತ್ರೆ|ಹತ್ತಿರದ\s*ಕ್ಲಿನಿಕ್|ಪ್ರಾಣಿ\s*ಆಸ್ಪತ್ರೆ|ತುರ್ತು\s*ಪಶು|ವೆಟರ್ನರಿ|ಕ್ಲಿನಿಕ್|ಆಸ್ಪತ್ರೆ\s*ತೋರಿಸಿ|ವೈದ್ಯರು)",
        r"\b(hattirada|hattira|nanna\s+hattira)\b.*\b(vet|hospital|clinic|aspatre|pashu|vaidya)\b",
        r"(கால்நடை\s*மருத்துவமனை|கால்நடை\s*மருத்துவர்|அருகிலுள்ள\s*மருத்துவமனை|அருகில்\s*கிளினிக்|விலங்கு\s*மருத்துவமனை|அவசர\s*கால்நடை|மருத்துவமனை\s*காட்டு|கிளினிக்)",
        r"\b(pakathula|arugil|en\s+arugil)\b.*\b(vet|hospital|clinic|maruthuvamanai)\b",
        r"(పశు\s*వైద్యశాల|పశువుల\s*ఆసుపత్రి|పశు\s*వైద్యుడు|దగ్గరలోని\s*ఆసుపత్రి|దగ్గరలోని\s*క్లినిక్|నా\s*దగ్గర|అత్యవసర\s*పశు|ఆసుపత్రి\s*చూపించు|క్లినిక్)",
        r"\b(daggara|daggarloni|naa\s+daggara)\b.*\b(vet|hospital|clinic|aasupatri|pashu)\b",
        r"(മൃഗാശുപത്രി|അടുത്തുള്ള\s*മൃഗാശുപത്രി|വെറ്ററിനറി|ക്ലിനിക്ക്)",
        r"(जवळचे\s*पशु|पशु\s*रुग्णालय|जवळचे\s*रुग्णालय|क्लिनिक)",
    ],
}

# Protected veterinary terms (kept exact during NMT where applicable)
MEDICAL_TERM_REGEX = re.compile(
    r"\b("
    r"DHPPL|DHPP|DA2PP|FVRCP|PCV|Bordetella|Leptospirosis|Parvovirus|Parvo|"
    r"Distemper|Rabies|Giardia|Coccidia|Ringworm|Mange|Scabies|Dermatitis|"
    r"Amoxicillin|Clavamox|Metronidazole|Cephalexin|Enrofloxacin|Baytril|"
    r"Doxycycline|Ivermectin|Prednisolone|Meloxicam|Carprofen|Gabapentin|"
    r"Maropitant|Cerenia|Ondansetron|Famotidine|Bravecto|NexGard|Simparica|"
    r"Frontline|Drontal|Milbemax|Apoquel|Cytopoint|Benadryl|Diphenhydramine|"
    r"Cetirizine|Omega-3|EPA|DHA|ORS|CBC|X-ray|ECG|MRI|IV"
    r")\b",
    re.IGNORECASE,
)

# Dosages, temperatures, measurements, phone numbers, URLs
DOSAGE_REGEX = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mg/kg|ml/kg|mcg/kg|mg|mcg|ml|mL|g|kg|lb|lbs|oz|IU|cc|drops?|tablets?|tabs?|capsules?|caps?|days?|hours?|hrs?|weeks?|months?|years?|°F|°C|%|km|bpm|x/day|times?\s+a\s+day)\b"
    r"|\bq\d+h\b|\bBID\b|\bTID\b|\bSID\b|\bPRN\b",
    re.IGNORECASE,
)

HTML_CARD_REGEX = re.compile(r'<div\s+class="pdf-chat-card"[\s\S]*?</div>\s*(?=[\n\r]|$)', re.IGNORECASE)
CODE_BLOCK_REGEX = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
URL_REGEX = re.compile(r"https?://[^\s)\]>]+")
PHONE_REGEX = re.compile(r"\+?\d[\d\s\-()]{7,}\d")


# ---------------------------------------------------------------------------
# In-memory LRU translation cache (paired with SQLite TranslationCache)
# ---------------------------------------------------------------------------
class _LRUCache:
    def __init__(self, max_size: int = 512):
        self._max_size = max_size
        self._store: OrderedDict[str, Dict[str, Any]] = OrderedDict()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        val = self._store.get(key)
        if val is not None:
            self._store.move_to_end(key)
        return val

    def set(self, key: str, value: Dict[str, Any]) -> None:
        self._store[key] = value
        self._store.move_to_end(key)
        while len(self._store) > self._max_size:
            self._store.popitem(last=False)


_mem_cache = _LRUCache(max_size=512)


# ---------------------------------------------------------------------------
# Public Registry & Capability Helpers
# ---------------------------------------------------------------------------
def get_supported_languages() -> List[Dict[str, Any]]:
    """Return list of supported language descriptors for API/UI."""
    return [
        {
            "key": name,
            "code": meta["code"],
            "name": meta["name"],
            "native_name": meta["native_name"],
            "display_label": meta["display_label"],
            "speech_code": meta["speech_code"],
            "indictrans_code": meta["indictrans_code"],
            "script": meta["script"],
            "tts_terms": meta["tts_terms"],
            "stop_reading": meta["stop_reading"],
        }
        for name, meta in SUPPORTED_LANGUAGES.items()
    ]


def normalize_language_name(lang: Optional[str], allow_auto: bool = True) -> str:
    """Normalize any alias, ISO code, or native name to canonical language name."""
    if not lang:
        return "Auto" if allow_auto else "English"
    raw = str(lang).strip().lower()
    if raw in ALIAS_TO_LANGUAGE:
        mapped = ALIAS_TO_LANGUAGE[raw]
        if mapped == "Auto" and not allow_auto:
            return "English"
        return mapped
    # Partial prefix match (e.g., 'kn-IN' -> 'kn')
    if "-" in raw or "_" in raw:
        prefix = re.split(r"[-_]", raw)[0]
        if prefix in CODE_TO_LANGUAGE:
            return CODE_TO_LANGUAGE[prefix]
    return "Auto" if allow_auto else "English"


def get_language_meta(lang: str) -> Dict[str, Any]:
    """Return metadata dict for a language name/code (defaults to English)."""
    canon = normalize_language_name(lang, allow_auto=False)
    return SUPPORTED_LANGUAGES.get(canon, SUPPORTED_LANGUAGES["English"])


def get_nlp_capabilities() -> Dict[str, Any]:
    """Report which pretrained NLP backends are active in this environment."""
    use_local_it2 = os.getenv("USE_LOCAL_INDICTRANS2", "").lower() in ("1", "true", "yes")
    return {
        "supported_languages": list(SUPPORTED_LANGUAGES.keys()),
        "unicode_script_lid": True,
        "langdetect_lid": HAS_LANGDETECT,
        "indiclid_fasttext": HAS_FASTTEXT,
        "indictrans2_local": HAS_INDICTRANS2 and use_local_it2,
        "indictrans2_installed": HAS_INDICTRANS2,
        "deep_translator_nmt": HAS_DEEP_TRANSLATOR,
        "gemini_nmt_nlg": True,
        "persistent_cache": True,
    }


def make_cache_key(text: str, source_lang: str, target_lang: str) -> str:
    """Generate deterministic SHA-256 key for translation caching."""
    payload = f"{source_lang}|{target_lang}|{text}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Text Preprocessing & Tokenization
# ---------------------------------------------------------------------------
def preprocess_text(text: str) -> str:
    """
    Unicode-safe preprocessing for English and Indic scripts:
      - NFC normalization (combines Indic base chars & vowel signs cleanly)
      - Strips invisible zero-width chars / stray control chars (keeps \n and \t)
      - Normalizes excessive spaces while preserving paragraph & markdown structure
    """
    if not text:
        return ""
    s = unicodedata.normalize("NFC", str(text))
    # Strip control characters except newline/tab, and remove BOM / zero-width chars
    cleaned_chars = []
    for ch in s:
        cp = ord(ch)
        if ch in ("\n", "\t"):
            cleaned_chars.append(ch)
        elif ch == "\r":
            continue
        elif cp in (0xFEFF, 0x200B, 0x200E, 0x200F, 0x00AD):
            continue
        elif unicodedata.category(ch) == "Cc":
            continue
        else:
            cleaned_chars.append(ch)
    s = "".join(cleaned_chars)
    # Collapse horizontal spaces per line while preserving line breaks
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in s.split("\n")]
    s = "\n".join(lines)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def compute_script_distribution(text: str) -> Dict[str, Any]:
    """Analyze character distribution across Latin and Indic Unicode script blocks."""
    counts: Dict[str, int] = {
        "Latin": 0,
        "Devanagari": 0,
        "Kannada": 0,
        "Tamil": 0,
        "Telugu": 0,
        "Malayalam": 0,
        "Other": 0,
    }
    total_alpha = 0
    for ch in text:
        cp = ord(ch)
        cat = unicodedata.category(ch)
        if not (cat.startswith("L") or cat.startswith("M")):
            continue
        matched = False
        for s_name, start, end, _ in SCRIPT_BLOCKS:
            if start <= cp <= end:
                counts[s_name] += 1
                total_alpha += 1
                matched = True
                break
        if not matched:
            if (0x0041 <= cp <= 0x005A) or (0x0061 <= cp <= 0x007A) or (0x00C0 <= cp <= 0x024F):
                counts["Latin"] += 1
                total_alpha += 1
            elif cat.startswith("L"):
                counts["Other"] += 1
                total_alpha += 1

    ratios = {k: (round(v / total_alpha, 4) if total_alpha > 0 else 0.0) for k, v in counts.items()}
    return {
        "counts": counts,
        "ratios": ratios,
        "total_alpha": total_alpha,
    }


def tokenize_text(text: str) -> Dict[str, Any]:
    """
    Script-aware sentence and word tokenizer supporting English & Indic scripts.
    Keeps Indic combining vowel marks (matras), viramas, anusvara, and decimal dosages intact.
    """
    clean = preprocess_text(text)
    if not clean:
        return {"sentences": [], "tokens": [], "token_count": 0, "sentence_count": 0}

    # Sentence split on ., !, ?, danda (।), double danda (॥), or newlines
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?।॥])\s+|\n+", clean)
        if s and s.strip()
    ]
    # Word tokens keeping Unicode letters + combining marks + numbers/decimals/hyphens
    tokens = re.findall(
        r"[\u0900-\u0D7F]+|\d+(?:[.,]\d+)?(?:\s?(?:mg|ml|kg|g|°[CF]|%))?|[A-Za-z]+(?:['’\-][A-Za-z]+)*",
        clean,
    )
    return {
        "sentences": sentences,
        "tokens": tokens,
        "token_count": len(tokens),
        "sentence_count": len(sentences),
    }


# ---------------------------------------------------------------------------
# 2. Automatic Language Detection (Hybrid Pretrained Pipeline)
# ---------------------------------------------------------------------------
def _disambiguate_devanagari(text: str) -> Tuple[str, float, str]:
    """Distinguish Marathi vs Hindi inside Devanagari script using langdetect + lexical markers."""
    mr_score = 0.0
    hi_score = 0.0

    # 'ळ' (U+0933) is strongly characteristic of Marathi (rare in standard Hindi)
    if "ळ" in text:
        mr_score += 3.5

    tokens = set(re.findall(r"[\u0900-\u097F]+", text))
    for marker in MARATHI_DEVA_MARKERS:
        if " " in marker:
            if marker in text:
                mr_score += 2.2
        elif marker in tokens:
            mr_score += 1.6

    for marker in HINDI_DEVA_MARKERS:
        if " " in marker:
            if marker in text:
                hi_score += 2.2
        elif marker in tokens:
            hi_score += 1.6

    # Consult pretrained langdetect probability if available
    ld_lang = None
    ld_prob = 0.0
    if HAS_LANGDETECT:
        try:
            langs = detect_langs(text)
            for item in langs:
                if item.lang == "mr":
                    mr_score += item.prob * 3.0
                    if ld_prob < item.prob:
                        ld_lang, ld_prob = "Marathi", item.prob
                elif item.lang == "hi":
                    hi_score += item.prob * 3.0
                    if ld_prob < item.prob:
                        ld_lang, ld_prob = "Hindi", item.prob
        except LangDetectException:
            pass

    if mr_score > hi_score:
        conf = min(0.99, max(0.60, 0.55 + (mr_score - hi_score) * 0.12))
        return "Marathi", round(conf, 3), "devanagari_marathi_hybrid"
    if hi_score > mr_score:
        conf = min(0.99, max(0.60, 0.55 + (hi_score - mr_score) * 0.12))
        return "Hindi", round(conf, 3), "devanagari_hindi_hybrid"
    if ld_lang:
        return ld_lang, round(max(0.55, ld_prob), 3), "langdetect_devanagari"
    # Default Devanagari fallback to Hindi (larger speaker base) with lower confidence
    return "Hindi", 0.52, "devanagari_default"


def _score_romanized_languages(text: str) -> Dict[str, float]:
    """Score Latin-script text for romanized Indian languages (Kanglish, Hinglish, Tanglish, etc.)."""
    lower = text.lower()
    words = re.findall(r"[a-z]+", lower)
    if not words:
        return {}
    scores: Dict[str, float] = {}
    for lang, lex in ROMANIZED_MARKERS.items():
        score = 0.0
        matched_words = 0
        for w in words:
            if w in lex:
                score += lex[w]
                matched_words += 1
        # Reward multiple distinct marker matches
        if matched_words >= 2:
            score += matched_words * 0.5
        if score > 0:
            scores[lang] = round(score, 2)
    return scores


def detect_language(text: str, use_ai_refiner: bool = False, ai_callable: Optional[Callable[[str], str]] = None) -> Dict[str, Any]:
    """
    Detect the language of user input (native scripts, English, mixed-language,
    and romanized regional languages typed in English letters).
    """
    clean = preprocess_text(text)
    if not clean:
        return {
            "language": "English",
            "code": "en",
            "confidence": 0.0,
            "script": "Latin",
            "is_mixed": False,
            "is_romanized": False,
            "secondary_languages": [],
            "method": "empty_default",
            "needs_ai_disambiguation": False,
        }

    dist = compute_script_distribution(clean)
    ratios = dist["ratios"]
    indic_scripts = ["Kannada", "Tamil", "Telugu", "Malayalam", "Devanagari"]
    indic_total_ratio = sum(ratios.get(s, 0.0) for s in indic_scripts)
    latin_ratio = ratios.get("Latin", 0.0)

    # Sort active Indic scripts by ratio
    active_indic = sorted(
        [(s, ratios[s]) for s in indic_scripts if ratios[s] > 0.05],
        key=lambda x: x[1],
        reverse=True,
    )

    # Case A: Native Indic script is present
    if active_indic:
        dom_script, dom_ratio = active_indic[0]
        is_mixed = latin_ratio >= 0.12 or len(active_indic) > 1
        secondary: List[str] = []
        if latin_ratio >= 0.12:
            secondary.append("English")
        for s_name, _ in active_indic[1:]:
            if s_name == "Devanagari":
                d_lang, _, _ = _disambiguate_devanagari(clean)
                secondary.append(d_lang)
            else:
                secondary.append(s_name)

        if dom_script == "Devanagari":
            lang_name, conf, method = _disambiguate_devanagari(clean)
        else:
            lang_name = dom_script
            conf = round(min(0.99, 0.72 + dom_ratio * 0.27), 3)
            method = "unicode_script"

        # If mixed with significant Latin/Indic, note it
        if is_mixed:
            method += "+mixed"

        return {
            "language": lang_name,
            "code": SUPPORTED_LANGUAGES[lang_name]["code"],
            "confidence": conf,
            "script": dom_script,
            "is_mixed": is_mixed,
            "is_romanized": False,
            "secondary_languages": secondary,
            "method": method,
            "needs_ai_disambiguation": False,
        }

    # Case B: Latin script (English, Romanized regional language, or Code-switched)
    rom_scores = _score_romanized_languages(clean)
    best_rom_lang = None
    best_rom_score = 0.0
    if rom_scores:
        sorted_rom = sorted(rom_scores.items(), key=lambda x: x[1], reverse=True)
        best_rom_lang, best_rom_score = sorted_rom[0]

    words = re.findall(r"[A-Za-z]+", clean)
    word_count = len(words)
    # Count common English words to identify code-switching
    common_en = {
        "my", "the", "is", "are", "not", "dog", "cat", "puppy", "kitten", "pet",
        "food", "eating", "eat", "drinking", "drink", "water", "fever", "sick",
        "vomiting", "vomit", "cough", "cold", "sneezing", "medicine", "doctor",
        "vet", "hospital", "clinic", "near", "nearby", "find", "help", "please",
        "what", "why", "how", "when", "where", "can", "should", "give", "today",
        "since", "yesterday", "days", "week", "old", "months", "years", "very",
        "and", "for", "with", "has", "have", "been", "from", "this", "that",
    }
    en_word_hits = sum(1 for w in words if w.lower() in common_en)
    en_ratio = (en_word_hits / word_count) if word_count else 0.0

    # Strong romanized regional signal
    if best_rom_lang and best_rom_score >= 2.8:
        is_mixed = en_ratio >= 0.20
        conf = round(min(0.95, 0.58 + best_rom_score * 0.04), 3)
        secondary = ["English"] if is_mixed else []
        return {
            "language": best_rom_lang,
            "code": SUPPORTED_LANGUAGES[best_rom_lang]["code"],
            "confidence": conf,
            "script": "Latin",
            "is_mixed": is_mixed,
            "is_romanized": True,
            "secondary_languages": secondary,
            "method": "romanized_lexical" + ("+mixed" if is_mixed else ""),
            "needs_ai_disambiguation": best_rom_score < 4.5,
        }

    # Try pretrained langdetect for Latin-script input
    ld_detected = None
    ld_conf = 0.0
    if HAS_LANGDETECT and len(clean) >= 8:
        try:
            preds = detect_langs(clean)
            if preds:
                top = preds[0]
                if top.lang in CODE_TO_LANGUAGE:
                    ld_detected = CODE_TO_LANGUAGE[top.lang]
                    ld_conf = round(float(top.prob), 3)
        except LangDetectException:
            pass

    # If AI semantic refiner requested for ambiguous Latin input
    ambiguous_latin = (
        (best_rom_lang is not None and best_rom_score >= 1.5)
        or (ld_detected is None and en_ratio < 0.25 and word_count >= 2)
    )
    if use_ai_refiner and ai_callable and ambiguous_latin:
        try:
            ai_prompt = (
                "Identify the primary language of the following pet-care message. "
                "The user may have typed a regional Indian language using English (Latin) letters "
                "or mixed it with English (e.g., Kanglish, Hinglish, Tanglish, Tenglish, Manglish, Marathi). "
                "Reply with ONLY ONE word from: English, Kannada, Hindi, Tamil, Telugu, Malayalam, Marathi.\n\n"
                f"Message: {clean[:400]}"
            )
            ai_raw = (ai_callable(ai_prompt) or "").strip()
            ai_lang = normalize_language_name(ai_raw.split()[0] if ai_raw else "", allow_auto=False)
            if ai_lang in SUPPORTED_LANGUAGES:
                is_rom = ai_lang != "English" and indic_total_ratio < 0.05
                return {
                    "language": ai_lang,
                    "code": SUPPORTED_LANGUAGES[ai_lang]["code"],
                    "confidence": 0.88,
                    "script": "Latin",
                    "is_mixed": is_rom and en_ratio >= 0.20,
                    "is_romanized": is_rom,
                    "secondary_languages": ["English"] if (is_rom and en_ratio >= 0.20) else [],
                    "method": "gemini_semantic_lid",
                    "needs_ai_disambiguation": False,
                }
        except Exception:
            pass

    if ld_detected == "English" and ld_conf >= 0.70:
        return {
            "language": "English",
            "code": "en",
            "confidence": ld_conf,
            "script": "Latin",
            "is_mixed": bool(best_rom_lang and best_rom_score >= 1.5),
            "is_romanized": False,
            "secondary_languages": [best_rom_lang] if (best_rom_lang and best_rom_score >= 1.5) else [],
            "method": "langdetect",
            "needs_ai_disambiguation": ambiguous_latin,
        }

    # Check moderate romanized signal
    if best_rom_lang and best_rom_score >= 1.5:
        return {
            "language": best_rom_lang,
            "code": SUPPORTED_LANGUAGES[best_rom_lang]["code"],
            "confidence": round(min(0.75, 0.45 + best_rom_score * 0.08), 3),
            "script": "Latin",
            "is_mixed": en_ratio >= 0.20,
            "is_romanized": True,
            "secondary_languages": ["English"] if en_ratio >= 0.20 else [],
            "method": "romanized_lexical_weak",
            "needs_ai_disambiguation": True,
        }

    return {
        "language": ld_detected or "English",
        "code": SUPPORTED_LANGUAGES[ld_detected or "English"]["code"],
        "confidence": ld_conf if ld_detected else 0.75,
        "script": "Latin",
        "is_mixed": False,
        "is_romanized": False,
        "secondary_languages": [],
        "method": "langdetect" if ld_detected else "latin_default",
        "needs_ai_disambiguation": ambiguous_latin,
    }


# ---------------------------------------------------------------------------
# 3. Semantic & Context Understanding
# ---------------------------------------------------------------------------
def analyze_intent_and_context(text: str, recent_messages: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """
    Extract clinical/functional intent, urgency level, and key entities from
    multilingual user text while summarizing recent conversation context.
    """
    clean = preprocess_text(text)
    lower = clean.lower()
    matched_intents: List[str] = []

    for intent, patterns in INTENT_PATTERNS.items():
        for pat in patterns:
            if re.search(pat, lower, re.IGNORECASE):
                matched_intents.append(intent)
                break

    primary_intent = matched_intents[0] if matched_intents else "general_care"
    if "emergency" in matched_intents:
        urgency = "emergency"
    elif "symptom_check" in matched_intents or "medication" in matched_intents:
        urgency = "medium"
    else:
        urgency = "low"

    medical_terms = list(dict.fromkeys(m.group(0) for m in MEDICAL_TERM_REGEX.finditer(clean)))
    dosages = list(dict.fromkeys(m.group(0) for m in DOSAGE_REGEX.finditer(clean)))

    return {
        "primary_intent": primary_intent,
        "intents": matched_intents or ["general_care"],
        "urgency": urgency,
        "medical_terms": medical_terms,
        "dosages": dosages,
        "has_context": bool(recent_messages),
        "context_turns": len(recent_messages) if recent_messages else 0,
    }


def detect_vet_search_intent(text: str) -> Tuple[bool, Optional[str]]:
    """
    Detect whether the user is asking for nearby veterinary hospitals/clinics
    across English, Kannada, Hindi, Tamil, Telugu, Malayalam, and Marathi
    (including romanized queries). Also extracts an optional city/area/PIN code
    if explicitly mentioned in the query (e.g. 'vet hospital in Indiranagar' or
    'pet clinic near 560001').
    """
    if not text:
        return False, None
    clean = preprocess_text(text)
    lower = clean.lower()

    matched = False
    for pat in INTENT_PATTERNS.get("vet_search", []):
        if re.search(pat, lower, re.IGNORECASE):
            matched = True
            break

    # Exclude purely informational vaccine/diet/symptom questions that merely say "vet"
    # without asking to find/locate/show a hospital/clinic/nearby vet.
    if matched:
        loc_verbs_or_nouns = re.search(
            r"\b(find|show|search|locate|nearest|nearby|near|close|closest|around|where|address|directions|map|hospital|hospitals|clinic|clinics|emergency|list)\b"
            r"|\b(hattirada|hattira|aspatre|daggara|daggarloni|aasupatri|nazdeeki|najdeeki|paas|aspatal|pakathula|arugil|maruthuvamanai|aduthulla|aashupathri|javalche|rugnalaya)\b"
            r"|(ಹತ್ತಿರ|ಆಸ್ಪತ್ರೆ|ಕ್ಲಿನಿಕ್|ತೋರಿಸಿ|ಎಲ್ಲಿ|ಹುಡುಕಿ|ತುರ್ತು)"
            r"|(नजदीक|पास|अस्पताल|क्लिनिक|दिखा|कहाँ|कहां|खोज|आपात)"
            r"|(அருகி|மருத்துவமனை|கிளினிக்|காட்டு|எங்கே|அவசர)"
            r"|(దగ్గర|ఆసుపత్రి|వైద్యశాల|క్లినిక్|చూపి|ఎక్కడ|అత్యవసర)"
            r"|(അടുത്ത|മൃഗാശുപത്രി|ക്ലിനിക്ക്|എവിടെ)"
            r"|(जवळ|रुग्णालय|क्लिनिक|दाखवा|कुठे)",
            lower,
            re.IGNORECASE,
        )
        if not loc_verbs_or_nouns:
            matched = False

    if not matched:
        return False, None

    # Extract explicit location / PIN code if present (e.g., "in Mysuru", "near 560001")
    location_query = None
    pin_match = re.search(r"\b(\d{5,6})\b", clean)
    if pin_match:
        location_query = pin_match.group(1)
    else:
        loc_match = re.search(
            r"\b(?:in|at|near|around)\s+([A-Za-z][A-Za-z\s,.\-]{2,40}?)(?:\s*$|[?.!,])",
            clean,
            re.IGNORECASE,
        )
        if loc_match:
            candidate = loc_match.group(1).strip(" ,.?!")
            skip_words = {
                "me", "my location", "my area", "here", "this area", "the area",
                "town", "city", "emergency", "my place", "my house", "my home",
                "now", "today", "open", "24 hours", "24/7",
            }
            if candidate.lower() not in skip_words and len(candidate) >= 3:
                location_query = candidate

    return True, location_query


def build_context_window(messages: Optional[List[Any]], max_turns: int = 6) -> str:
    """Build a compact plain-text conversation history window for contextual NLG."""
    if not messages:
        return ""
    slice_msgs = messages[-max_turns:]
    lines = []
    for m in slice_msgs:
        role = getattr(m, "role", None) or (m.get("role") if isinstance(m, dict) else "user")
        content = getattr(m, "content", None) or (m.get("content") if isinstance(m, dict) else "")
        if not content:
            continue
        # Strip embedded HTML cards from history context
        snippet = re.sub(r"<[^>]+>", " ", str(content))
        snippet = re.sub(r"\s+", " ", snippet).strip()
        if len(snippet) > 350:
            snippet = snippet[:350] + "..."
        speaker = "User" if role == "user" else "PawSense"
        lines.append(f"{speaker}: {snippet}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. Formatting & Medical Entity Preservation for Safe NMT
# ---------------------------------------------------------------------------
def protect_protected_spans(text: str) -> Tuple[str, Dict[str, str]]:
    """
    Replace HTML cards, code blocks, URLs, phone numbers, dosages, and key
    veterinary drug/vaccine names with inert placeholders before NMT.
    """
    placeholders: Dict[str, str] = {}
    counter = [0]

    def _stash(match: re.Match) -> str:
        key = f"__PSKEEP{counter[0]}__"
        counter[0] += 1
        placeholders[key] = match.group(0)
        return key

    protected = text
    for pattern in (HTML_CARD_REGEX, CODE_BLOCK_REGEX, URL_REGEX, PHONE_REGEX, DOSAGE_REGEX, MEDICAL_TERM_REGEX):
        protected = pattern.sub(_stash, protected)

    return protected, placeholders


def restore_protected_spans(text: str, placeholders: Dict[str, str]) -> str:
    """Restore stashed medical terms, dosages, URLs, code, and HTML cards verbatim."""
    restored = text
    for key, original in placeholders.items():
        # Tolerate minor whitespace inserted around placeholder tokens by NMT engines
        flex_pattern = re.compile(re.escape(key).replace(r"__", r"__\s*"), re.IGNORECASE)
        if key in restored:
            restored = restored.replace(key, original)
        elif flex_pattern.search(restored):
            restored = flex_pattern.sub(lambda _m, orig=original: orig, restored)
    return restored


def _verify_numeric_preservation(source: str, translated: str) -> bool:
    """Check that numeric dosage/measurement values survived translation."""
    src_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", source))
    if not src_nums:
        return True
    # Only enforce ASCII digits check when source had ASCII digits
    tgt_nums = set(re.findall(r"\b\d+(?:\.\d+)?\b", translated))
    return src_nums.issubset(tgt_nums)


def _needs_script_enforcement(text: str, target_lang: str) -> bool:
    """Check whether model output drifted out of the requested native Indic script."""
    if target_lang == "English" or target_lang not in SUPPORTED_LANGUAGES:
        return False
    meta = SUPPORTED_LANGUAGES[target_lang]
    if not meta.get("script_range"):
        return False
    dist = compute_script_distribution(text)
    if dist["total_alpha"] < 20:
        return False
    target_script = meta["script"]
    return dist["ratios"].get(target_script, 0.0) < 0.25


# ---------------------------------------------------------------------------
# 5. Neural Machine Translation (IndicTrans2 -> Gemini NMT -> deep-translator)
# ---------------------------------------------------------------------------
def _translate_with_indictrans2(text: str, source_lang: str, target_lang: str) -> Optional[str]:
    """Optional local AI4Bharat IndicTrans2 inference when installed & enabled."""
    if not HAS_INDICTRANS2:
        return None
    if os.getenv("USE_LOCAL_INDICTRANS2", "").lower() not in ("1", "true", "yes"):
        return None

    try:
        import torch
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        from IndicTransToolkit import IndicProcessor

        src_code = get_language_meta(source_lang)["indictrans_code"]
        tgt_code = get_language_meta(target_lang)["indictrans_code"]

        if src_code == "eng_Latn" and tgt_code != "eng_Latn":
            model_name = "ai4bharat/indictrans2-en-indic-dist-200M"
        elif src_code != "eng_Latn" and tgt_code == "eng_Latn":
            model_name = "ai4bharat/indictrans2-indic-en-dist-200M"
        else:
            model_name = "ai4bharat/indictrans2-indic-indic-dist-320M"

        if model_name not in _indictrans_cache:
            tokenizer = AutoTokenizer.from_pretrained(model_name, trust_remote_code=True)
            model = AutoModelForSeq2SeqLM.from_pretrained(model_name, trust_remote_code=True)
            processor = IndicProcessor(inference=True)
            _indictrans_cache[model_name] = (tokenizer, model, processor)

        tokenizer, model, processor = _indictrans_cache[model_name]
        batch = processor.preprocess_batch([text], src_lang=src_code, tgt_lang=tgt_code)
        inputs = tokenizer(batch, truncation=True, padding="longest", return_tensors="pt")
        with torch.no_grad():
            outputs = model.generate(**inputs, use_cache=True, min_length=0, max_length=512, num_beams=3)
        decoded = tokenizer.batch_decode(outputs, skip_special_tokens=True, clean_up_tokenization_spaces=True)
        post = processor.postprocess_batch(decoded, lang=tgt_code)
        return post[0].strip() if post else None
    except Exception as exc:
        print(f"[NLP] IndicTrans2 translation failed, falling back: {exc}")
        return None


def _chunk_text_for_nmt(text: str, max_chars: int = 3800) -> List[str]:
    """Split long markdown text cleanly along paragraph/line boundaries for NMT APIs."""
    if len(text) <= max_chars:
        return [text]
    chunks: List[str] = []
    current: List[str] = []
    cur_len = 0
    for para in text.split("\n\n"):
        if len(para) > max_chars:
            # Split oversize paragraph by lines
            for line in para.split("\n"):
                if cur_len + len(line) + 1 > max_chars and current:
                    chunks.append("\n".join(current))
                    current, cur_len = [], 0
                current.append(line)
                cur_len += len(line) + 1
        else:
            if cur_len + len(para) + 2 > max_chars and current:
                chunks.append("\n\n".join(current))
                current, cur_len = [], 0
            current.append(para)
            cur_len += len(para) + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _translate_with_deep_translator(text: str, source_lang: str, target_lang: str) -> Optional[str]:
    """Pretrained Google Neural Machine Translation via deep-translator (zero API key required)."""
    if not HAS_DEEP_TRANSLATOR:
        return None
    try:
        src_code = "auto" if source_lang == "Auto" else get_language_meta(source_lang)["translator_code"]
        tgt_code = get_language_meta(target_lang)["translator_code"]
        translator = GoogleTranslator(source=src_code, target=tgt_code)
        chunks = _chunk_text_for_nmt(text, max_chars=3800)
        translated_chunks = []
        for ch in chunks:
            if not ch.strip():
                translated_chunks.append(ch)
                continue
            res = translator.translate(ch)
            if not res:
                return None
            translated_chunks.append(res)
        return "\n\n".join(translated_chunks).strip()
    except Exception as exc:
        print(f"[NLP] deep-translator NMT failed: {exc}")
        return None


def _translate_with_gemini(
    text: str,
    source_lang: str,
    target_lang: str,
    gemini_callable: Callable[[str], str],
) -> Optional[str]:
    """Domain-adapted veterinary Neural Machine Translation using existing Gemini API."""
    tgt_meta = get_language_meta(target_lang)
    native_label = tgt_meta["native_name"]
    src_hint = f"from {source_lang} " if source_lang and source_lang != "Auto" else ""

    nmt_prompt = (
        f"You are an expert veterinary medical translator performing faithful Neural Machine Translation "
        f"{src_hint}into {target_lang} ({native_label}).\n\n"
        f"STRICT RULES:\n"
        f"1. Translate ONLY the provided text into natural, accurate {target_lang} ({native_label} script).\n"
        f"2. DO NOT answer the text, DO NOT regenerate new advice, and DO NOT add extra commentary or intro/outro.\n"
        f"3. Preserve ALL Markdown formatting (headings, bold **...**, italic *...*, bullet points, numbered lists, line breaks).\n"
        f"4. Preserve ALL placeholders like __PSKEEP0__, __PSKEEP1__ EXACTLY as written — do not alter or translate them.\n"
        f"5. Preserve ALL numbers, dosages, vaccination schedules, medication names, hospital names, addresses, phone numbers, and URLs.\n"
        f"6. Preserve emergency warnings and veterinary disclaimers accurately.\n\n"
        f"TEXT TO TRANSLATE:\n{text}"
    )
    try:
        out = gemini_callable(nmt_prompt)
        if not out:
            return None
        cleaned = out.strip()
        # Reject obvious API error text
        if cleaned.startswith("⚠️ Google API Error:") or cleaned.startswith("To use the AI, please add"):
            return None
        if cleaned.startswith("API Error:") or cleaned.startswith("I’m ready to help, but I didn’t receive"):
            return None
        return cleaned
    except Exception as exc:
        print(f"[NLP] Gemini NMT failed: {exc}")
        return None


def translate_text(
    text: str,
    target_lang: str,
    source_lang: str = "Auto",
    gemini_callable: Optional[Callable[[str], str]] = None,
    cache_getter: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    cache_setter: Optional[Callable[[str, str, str, str, str, str], None]] = None,
    protect_entities: bool = True,
) -> Dict[str, Any]:
    """
    Translate text into target_lang using cached multi-tier NMT with medical safety:
      1. In-memory & persistent DB translation cache
      2. Optional local IndicTrans2 (when installed & enabled)
      3. Gemini 2.5 Flash veterinary-domain NMT (when callable provided)
      4. deep-translator Google NMT fallback
      5. Graceful fallback returning original text with warning notification
    """
    clean_text = preprocess_text(text)
    if not clean_text:
        return {
            "translated_text": "",
            "source_language": "English",
            "target_language": normalize_language_name(target_lang, allow_auto=False),
            "provider": "noop",
            "cached": False,
            "fallback_used": False,
            "warning": None,
        }

    norm_target = normalize_language_name(target_lang, allow_auto=False)
    norm_source = normalize_language_name(source_lang, allow_auto=True)
    if norm_source == "Auto":
        det = detect_language(clean_text)
        norm_source = det["language"] if not det.get("is_romanized") else det["language"]
        detected_romanized = det.get("is_romanized", False)
    else:
        detected_romanized = False

    # Short-circuit only if source == target AND text already uses target script (not romanized)
    if norm_source == norm_target and not detected_romanized and not _needs_script_enforcement(clean_text, norm_target):
        return {
            "translated_text": clean_text,
            "source_language": norm_source,
            "target_language": norm_target,
            "provider": "identity",
            "cached": False,
            "fallback_used": False,
            "warning": None,
        }

    cache_key = make_cache_key(clean_text, norm_source, norm_target)

    # Check in-memory LRU cache
    mem_hit = _mem_cache.get(cache_key)
    if mem_hit:
        return {**mem_hit, "cached": True}

    # Check persistent DB cache
    if cache_getter:
        try:
            db_hit = cache_getter(cache_key)
            if db_hit and db_hit.get("translated_text"):
                result = {
                    "translated_text": db_hit["translated_text"],
                    "source_language": db_hit.get("source_language", norm_source),
                    "target_language": norm_target,
                    "provider": db_hit.get("provider", "db_cache"),
                    "cached": True,
                    "fallback_used": False,
                    "warning": None,
                }
                _mem_cache.set(cache_key, {**result, "cached": False})
                return result
        except Exception as exc:
            print(f"[NLP] DB cache read failed: {exc}")

    # Protect formatting, HTML cards, URLs, phones, dosages & veterinary drug names
    placeholders: Dict[str, str] = {}
    payload_text = clean_text
    if protect_entities:
        payload_text, placeholders = protect_protected_spans(clean_text)

    translated_raw: Optional[str] = None
    provider = "none"

    # Tier 1: Optional local IndicTrans2
    if not translated_raw:
        res_it2 = _translate_with_indictrans2(payload_text, norm_source, norm_target)
        if res_it2:
            translated_raw = res_it2
            provider = "indictrans2"

    # Tier 2: Pretrained Gemini veterinary-domain NMT
    if not translated_raw and gemini_callable:
        res_gem = _translate_with_gemini(payload_text, norm_source, norm_target, gemini_callable)
        if res_gem:
            translated_raw = res_gem
            provider = "gemini_nmt"

    # Tier 3: Pretrained Google NMT via deep-translator (works even without Gemini key)
    if not translated_raw:
        res_dt = _translate_with_deep_translator(payload_text, norm_source, norm_target)
        if res_dt:
            translated_raw = res_dt
            provider = "google_nmt"

    if translated_raw:
        final_text = restore_protected_spans(translated_raw, placeholders) if protect_entities else translated_raw
        warning = None
        if not _verify_numeric_preservation(clean_text, final_text):
            warning = (
                "Some numerical values may have been formatted differently during translation. "
                "Please double-check dosages and schedules against the original response."
            )
        result = {
            "translated_text": final_text,
            "source_language": norm_source,
            "target_language": norm_target,
            "provider": provider,
            "cached": False,
            "fallback_used": False,
            "warning": warning,
        }
        # Persist in memory & DB caches
        _mem_cache.set(cache_key, result)
        if cache_setter:
            try:
                cache_setter(cache_key, norm_source, norm_target, clean_text, final_text, provider)
            except Exception as exc:
                print(f"[NLP] DB cache write failed: {exc}")
        return result

    # Fallback: preserve original response safely with clear notification
    return {
        "translated_text": clean_text,
        "source_language": norm_source,
        "target_language": norm_target,
        "provider": "fallback_original",
        "cached": False,
        "fallback_used": True,
        "warning": (
            f"Translation to {norm_target} is temporarily unavailable. "
            "Showing the original response instead so no medical guidance is lost."
        ),
    }


# ---------------------------------------------------------------------------
# 6. Multilingual System Prompt Builder & Full Workflow Orchestrator
# ---------------------------------------------------------------------------
def build_multilingual_system_instruction(
    target_language: str,
    detection_info: Dict[str, Any],
    intent_info: Dict[str, Any],
    custom_instructions: str = "",
    context_text: str = "",
) -> str:
    """Build a rich, safe, multilingual veterinary prompt with context & intent."""
    meta = get_language_meta(target_language)
    native_name = meta["native_name"]
    script = meta["script"]
    detected_lang = detection_info.get("language", "English")
    is_mixed = detection_info.get("is_mixed", False)
    is_romanized = detection_info.get("is_romanized", False)

    parts = [
        "You are Pawsense, a premium multilingual AI petcare expert. "
        "Provide helpful, empathetic, evidence-based, and safe veterinary triage advice.",
        "",
        "PLATFORM CAPABILITIES: PawSense HAS a built-in automated Veterinary Clinical PDF Generator "
        "and an AI Pet Image Studio. NEVER say 'as an AI language model I cannot create, convert, or "
        "generate PDF files or images'.",
        "",
        f"LANGUAGE DIRECTIVE (CRITICAL):",
        f"- Detected user input language: {detected_lang}"
        + (" (mixed/code-switched with English)" if is_mixed else "")
        + (" (typed using English/Latin letters)" if is_romanized else "")
        + ".",
        f"- Required response language: {target_language} ({native_name}).",
    ]

    if target_language != "English":
        parts.append(
            f"- You MUST write your ENTIRE response naturally in {target_language} using authentic {script} script "
            f"({native_name}). Do NOT answer in English unless quoting a medicine name, vaccine code (e.g., DHPP, Rabies), "
            f"dosage (e.g., 5 ml, 10 mg), hospital name, address, or URL."
        )
    else:
        parts.append("- Respond clearly and naturally in English.")

    parts.extend([
        "",
        "MEDICAL ACCURACY & SAFETY RULES:",
        "- Preserve medication names, dosages, numerical values, and vaccination schedules verbatim.",
        "- Never present observations as confirmed medical diagnoses; recommend a licensed veterinarian when appropriate.",
        f"- Detected query intent: {intent_info.get('primary_intent', 'general_care')} | Urgency: {intent_info.get('urgency', 'low')}.",
    ])

    if intent_info.get("urgency") == "emergency":
        parts.append(
            "- EMERGENCY WARNING: Clearly highlight immediate emergency veterinary attention and first-aid precautions FIRST."
        )

    if context_text:
        parts.extend([
            "",
            "RECENT CONVERSATION CONTEXT (for follow-up continuity):",
            context_text,
        ])

    if custom_instructions:
        parts.extend(["", f"USER PREFERENCES: {custom_instructions}"])

    return "\n".join(parts) + "\n\n"
